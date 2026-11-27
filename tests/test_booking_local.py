"""Local reservation rules: half-open overlap, maintenance blocks, check-in.

These use a single in-process app; no cross-yard traffic is involved.
"""

from __future__ import annotations


def _book(client, pile_id, start, end, customer="fleet-1"):
    return client.post(
        "/api/reservations",
        json={"pile_id": pile_id, "customer": customer,
              "start_min": start, "end_min": end},
    )


def _block(client, pile_id, start, end, reason="service"):
    return client.post(
        "/api/maintenance",
        json={"pile_id": pile_id, "reason": reason,
              "start_min": start, "end_min": end},
    )


def test_half_open_windows_and_overlap(client) -> None:
    p1 = client.post("/api/piles", json={"label": "p1"}).json()["id"]
    p2 = client.post("/api/piles", json={"label": "p2"}).json()["id"]

    ok = _book(client, p1, 10, 20)
    assert ok.status_code == 201, ok.text

    # Back-to-back half-open windows do not overlap.
    assert _book(client, p1, 20, 30).status_code == 201
    # Touching at the lower bound also conflicts (15 lies inside [10,20)).
    conflict = _book(client, p1, 15, 25)
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "slot_conflict"
    # An enclosing window conflicts too.
    assert _book(client, p1, 5, 40).status_code == 409
    # The other pile is unaffected.
    assert _book(client, p2, 10, 20).status_code == 201


def test_invalid_windows_are_422(client) -> None:
    p1 = client.post("/api/piles").json()["id"]
    bad = _book(client, p1, 30, 30)
    assert bad.status_code == 422
    bad2 = _book(client, p1, 30, 20)
    assert bad2.status_code == 422
    unknown = _book(client, 9999, 0, 10)
    assert unknown.status_code == 404


def test_maintenance_shares_the_same_overlap_rule(client) -> None:
    p1 = client.post("/api/piles").json()["id"]
    assert _book(client, p1, 10, 20).status_code == 201

    # A later-registered block cannot overlap a live reservation.
    blocked = _block(client, p1, 15, 25)
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "slot_conflict"
    # Adjacent block is fine.
    assert _block(client, p1, 20, 30).status_code == 201
    # Two blocks cannot overlap either.
    assert _block(client, p1, 25, 35).status_code == 409
    # And a booking cannot overlap an existing block.
    assert _book(client, p1, 22, 28).status_code == 409
    assert _book(client, p1, 30, 40).status_code == 201


def test_moved_away_row_occupies_nothing_but_checked_in_keeps_slot(client) -> None:
    p1 = client.post("/api/piles").json()["id"]
    r = _book(client, p1, 10, 20).json()
    # Mark moved_away directly through the service shape used by the saga.
    with client.app.state.database.transaction() as conn:
        conn.execute(
            "UPDATE reservations SET status = 'moved_away', moved_request_id = 'r1' WHERE id = ?",
            (r["id"],),
        )
    # The slot is immediately reusable.
    again = _book(client, p1, 10, 20, customer="fleet-2")
    assert again.status_code == 201, again.text

    p2 = client.post("/api/piles").json()["id"]
    r2 = _book(client, p2, 40, 50).json()
    assert client.post(f"/api/reservations/{r2['id']}/check-in").status_code == 200
    # Checked-in reservation keeps occupying the slot until the window ends.
    assert _book(client, p2, 45, 55).status_code == 409


def test_check_in_is_single_use_and_local_only(client) -> None:
    p1 = client.post("/api/piles").json()["id"]
    r = _book(client, p1, 10, 20).json()
    first = client.post(f"/api/reservations/{r['id']}/check-in")
    assert first.status_code == 200
    assert first.json()["reservation"]["status"] == "checked_in"
    second = client.post(f"/api/reservations/{r['id']}/check-in")
    assert second.status_code == 409
    assert second.json()["error"] == "already_checked_in"

    missing = client.post("/api/reservations/9999/check-in")
    assert missing.status_code == 404

    view = client.get(f"/api/reservations/{r['id']}").json()
    assert view["can_check_in"] is False


def test_frozen_reservation_cannot_check_in(client) -> None:
    p1 = client.post("/api/piles").json()["id"]
    r = _book(client, p1, 10, 20).json()
    with client.app.state.database.transaction() as conn:
        conn.execute(
            "INSERT INTO transfers (request_id, content_hash, reservation_id, "
            "destination_station, dest_pile_id, start_min, end_min, status, "
            "created_at, updated_at) VALUES "
            "('req-x', 'h', ?, 'other', 7, 10, 20, 'processing', 't', 't')",
            (r["id"],),
        )
    denied = client.post(f"/api/reservations/{r['id']}/check-in")
    assert denied.status_code == 409
    assert denied.json()["error"] == "transfer_processing"
    view = client.get(f"/api/reservations/{r['id']}").json()
    assert view["can_check_in"] is False


def test_checked_in_reservation_cannot_be_transferred(client) -> None:
    p1 = client.post("/api/piles").json()["id"]
    r = _book(client, p1, 10, 20).json()
    client.post(f"/api/reservations/{r['id']}/check-in")
    # A transfer request against an unknown station still fails on the
    # reservation state first; use the service to assert the rule directly.
    with client.app.state.database.transaction() as conn:
        from yard import booking_service
        from yard.booking_models import TransferRequest

        body = TransferRequest(
            request_id="req-y", reservation_id=r["id"],
            destination_station="nope", dest_pile_id=1,
            start_min=10, end_min=20,
        )
        import pytest
        from yard.service import ApiError

        with pytest.raises(ApiError) as exc:
            booking_service.open_transfer(conn, body, "yard-a")
        assert exc.value.code == "reservation_checked_in"
