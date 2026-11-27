"""Idempotency keys for every prepaid mutation.

A successful request re-sent with the same ``request_id`` and identical content
must replay the stored response and apply nothing twice.  The same key with
different content, or a correction key reused against an older version, is
rejected.  Keys are also global across operation types.
"""

from __future__ import annotations

from tests.conftest import Yard


def _open(yard: Yard, authorized: int = 300, start: int = 100) -> tuple[int, int]:
    pile = yard.pile()
    yard.vehicle(pile, "car", 0, 500)
    reservation = yard.book_checkin(pile)
    yard.enable_prepaid(pile)
    yard.topup("fleet-1", 1000, request_id="top-1")
    opened = yard.open_session(pile, reservation["id"], authorized, start, request_id="open-1")
    assert opened.status_code == 201, opened.text
    return pile, opened.json()["session"]["id"]


def test_topup_request_id_replays_without_double_credit(yard: Yard) -> None:
    first = yard.topup("fleet-1", 500, request_id="t-1")
    assert first.json()["replayed"] is False
    assert first.json()["topup"]["request_id"] == "t-1"

    replay = yard.topup("fleet-1", 500, request_id="t-1")
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    # Only one top-up row and one credit.
    assert len(yard.client.get("/api/events").json()["events"]) == 1
    assert yard.account("fleet-1")["topup_wh"] == 500

    # Same key, different amount or customer is a conflict.
    diff_amount = yard.topup("fleet-1", 501, request_id="t-1")
    assert diff_amount.status_code == 409
    assert diff_amount.json()["error"] == "prepaid_request_conflict"
    diff_customer = yard.topup("fleet-2", 500, request_id="t-1")
    assert diff_customer.status_code == 409
    assert yard.account("fleet-1")["topup_wh"] == 500


def test_open_session_request_id_replays_and_never_creates_two_sessions(
    yard: Yard,
) -> None:
    pile = yard.pile()
    yard.vehicle(pile, "car", 0, 500)
    reservation = yard.book_checkin(pile)
    yard.enable_prepaid(pile)
    yard.topup("fleet-1", 1000)
    payload = dict(
        reservation_id=reservation["id"], authorized_wh=300, start_reading_wh=50
    )
    first = yard.open_session(pile, **payload, request_id="open-1")
    assert first.status_code == 201
    sid = first.json()["session"]["id"]

    replay = yard.open_session(pile, **payload, request_id="open-1")
    assert replay.status_code == 201
    assert replay.json()["replayed"] is True
    assert replay.json()["session"]["id"] == sid
    assert len(yard.client.get("/api/prepaid/sessions").json()["sessions"]) == 1

    changed = yard.open_session(pile, reservation["id"], 301, 50, request_id="open-1")
    assert changed.status_code == 409
    assert changed.json()["error"] == "prepaid_request_conflict"


def test_reading_request_id_replays_without_duplicate_rows(yard: Yard) -> None:
    _pile, sid = _open(yard)
    first = yard.reading(sid, 200, request_id="read-1")
    assert first.status_code == 200
    assert first.json()["replayed"] is False

    replay = yard.reading(sid, 200, request_id="read-1")
    assert replay.json()["replayed"] is True
    rows = yard.client.get(f"/api/prepaid/sessions/{sid}/readings").json()["readings"]
    assert len(rows) == 1

    # Same key carrying a different reading is rejected.
    conflict = yard.reading(sid, 210, request_id="read-1")
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "prepaid_request_conflict"
    assert yard.session(sid)["last_reading_wh"] == 200


def test_settlement_request_id_replays_and_cannot_settle_twice(yard: Yard) -> None:
    _pile, sid = _open(yard)
    first = yard.settle(sid, 250, request_id="set-1")
    assert first.status_code == 200
    assert first.json()["replayed"] is False
    assert first.json()["settlement"]["consumed_wh"] == 150

    replay = yard.settle(sid, 250, request_id="set-1")
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert len(yard.settlements(sid)) == 1

    # A *different* key on the now-settled session is a normal state conflict.
    again = yard.settle(sid, 250, request_id="set-2")
    assert again.status_code == 409
    assert again.json()["error"] == "session_not_open"


def test_correction_request_id_replays_and_old_version_keys_are_rejected(
    yard: Yard,
) -> None:
    _pile, sid = _open(yard, start=0)
    yard.settle(sid, 300, request_id="set-1")
    first = yard.correct(sid, 1, 320, request_id="cor-1")
    assert first.status_code == 200
    assert first.json()["settlement"]["version"] == 2

    replay = yard.correct(sid, 1, 320, request_id="cor-1")
    assert replay.json()["replayed"] is True
    assert len(yard.settlements(sid)) == 2

    # The same key cannot be recycled to start another correction.
    recycled = yard.correct(sid, 2, 330, request_id="cor-1")
    assert recycled.status_code == 409
    assert recycled.json()["error"] == "prepaid_request_conflict"

    # A brand-new key that still names the superseded version 1 is rejected.
    stale = yard.correct(sid, 1, 310, request_id="cor-2")
    assert stale.status_code == 409
    assert stale.json()["error"] == "settlement_version_superseded"


def test_request_ids_are_shared_across_operation_types(yard: Yard) -> None:
    _pile, sid = _open(yard)
    assert yard.topup("fleet-1", 100, request_id="shared-key").status_code == 200
    # The same key may not front a different operation even with valid content.
    clash = yard.reading(sid, 150, request_id="shared-key")
    assert clash.status_code == 409
    assert clash.json()["error"] == "prepaid_request_conflict"
    assert clash.json()["existing_operation"] == "topup"


def test_requests_without_ids_are_not_deduplicated(yard: Yard) -> None:
    assert yard.topup("fleet-1", 100).status_code == 200
    assert yard.topup("fleet-1", 100).status_code == 200
    assert yard.account("fleet-1")["topup_wh"] == 200

    _pile, sid = _open(yard)
    assert yard.reading(sid, 150).status_code == 200
    assert yard.reading(sid, 160).status_code == 200
    assert len(
        yard.client.get(f"/api/prepaid/sessions/{sid}/readings").json()["readings"]
    ) == 2


def test_replay_survives_after_restart(db_path: str) -> None:
    from fastapi.testclient import TestClient

    from yard.api import create_app

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        pile = yard.pile()
        yard.vehicle(pile, "car", 0, 500)
        reservation = yard.book_checkin(pile)
        yard.enable_prepaid(pile)
        yard.topup("fleet-1", 1000, request_id="top-1")
        yard.open_session(
            pile, reservation["id"], 300, 0, request_id="open-1"
        )

    # Restart the process over the same SQLite file.
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        replay = yard.topup("fleet-1", 1000, request_id="top-1")
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        assert yard.account("fleet-1")["topup_wh"] == 1000
        sessions = client.get("/api/prepaid/sessions").json()["sessions"]
        assert len(sessions) == 1
        # A conflicting reuse is still rejected after the restart.
        clash = yard.topup("fleet-1", 999, request_id="top-1")
        assert clash.status_code == 409
