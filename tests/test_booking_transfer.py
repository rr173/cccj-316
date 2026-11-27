"""Two-yard transfer saga: idempotency, failure and crash/retry semantics.

Both yards are real uvicorn servers with separate SQLite files; the only
coordination channel is the peer HTTP API, with a fault-injecting transport
that can drop a response at any saga step.
"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from booking_harness import two_yards  # noqa: E402,F401


def _transfer_body(rid, dest_pile, start=40, end=60, request_id="req-1"):
    return {
        "request_id": request_id,
        "reservation_id": rid,
        "destination_station": "yard-b",
        "dest_pile_id": dest_pile,
        "start_min": start,
        "end_min": end,
    }


# ---------------------------------------------------------------------------
# Basic saga behaviour
# ---------------------------------------------------------------------------


def test_destination_conflict_fails_and_restores_origin(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]
    # Occupy the destination window with another customer.
    yard_b.book(pb, 50, 70, "other-fleet")

    r = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "failed"
    assert r.json()["transfer"]["failure_code"] == "slot_conflict"

    # Origin reservation and its slot are fully usable again.
    view = yard_a.reservation(rid)
    assert view["status"] == "booked" and view["can_check_in"] is True
    assert yard_a.check_in(rid).status_code == 200
    # No reservation was ever created at the destination.
    assert [x for x in yard_b.reservations() if x["customer"] == "fleet-1"] == []
    # The rejected reserve never created a hold either.
    assert yard_b.inbound() == []


def test_unknown_destination_pile_is_definite_failure(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa = yard_a.pile("a1")
    rid = yard_a.book(pa, 10, 30)["id"]
    r = yard_a.transfer("req-1", rid, "yard-b", 9999, 40, 60)
    assert r.json()["status"] == "failed"
    assert r.json()["transfer"]["failure_code"] == "not_found"
    assert yard_a.reservation(rid)["can_check_in"] is True


def test_invalid_station_is_rejected_before_any_saga_row(two_yards) -> None:
    yard_a, _yard_b = two_yards
    pa = yard_a.pile("a1")
    rid = yard_a.book(pa, 10, 30)["id"]
    # A transfer onto this same station is a client error.
    self_move = yard_a.transfer("req-self", rid, "yard-a", pa, 40, 60)
    assert self_move.status_code == 422
    assert self_move.json()["error"] == "self_transfer"
    # An unconfigured station is a 404.
    unknown = yard_a.transfer("req-unknown", rid, "yard-z", pa, 40, 60)
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "unknown_station"
    # Neither failure left a processing saga or froze the reservation.
    assert yard_a.http.get("/api/transfers").json()["transfers"] == []
    assert yard_a.reservation(rid)["can_check_in"] is True
    # The rejected request ids are reusable since no saga was opened.
    ok = yard_a.transfer("req-self", rid, "yard-b", _yard_b.pile("b1"), 40, 60)
    assert ok.json()["status"] == "succeeded"


def test_same_request_id_different_payload_rejected(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    first = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert first.json()["status"] == "succeeded"
    # Same key, different content -> 409, no new saga.
    changed = yard_a.transfer("req-1", rid, "yard-b", pb, 41, 61)
    assert changed.status_code == 409
    assert changed.json()["error"] == "transfer_request_conflict"


def test_terminal_saga_replay_is_idempotent(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    first = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60).json()
    replay = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60).json()
    assert replay["status"] == "succeeded"
    assert replay["transfer"]["new_reservation_id"] == \
        first["transfer"]["new_reservation_id"]
    # Exactly one destination reservation and one inbound saga row.
    assert len(yard_b.reservations()) == 1
    assert len(yard_b.inbound()) == 1


# ---------------------------------------------------------------------------
# Response lost at every step: retry must reach a definite outcome
# ---------------------------------------------------------------------------


def test_reserve_response_lost_then_retry_succeeds(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    # Let the destination commit its hold locally, then lose the response.
    yard_a.flaky.lose_response_once_paths.add("/api/inbound/reserve")
    first = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert first.json()["status"] == "processing"
    # Both slots stay protected: the origin reservation is frozen and the
    # destination slot rejects an overlapping local booking.
    assert yard_a.reservation(rid)["can_check_in"] is False
    conflict = yard_b.book_raw(pb, 45, 55, "intruder")
    assert conflict.status_code == 409
    # The origin slot also cannot be stolen while the move is undecided.
    assert yard_a.book_raw(pa, 15, 25, "intruder").status_code == 409

    # Retry the identical request: the saga resumes and completes.
    retry = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert retry.json()["status"] == "succeeded", retry.text
    assert len(yard_b.inbound()) == 1  # the hold was never taken twice
    assert yard_b.inbound()[0]["status"] == "committed"
    assert yard_a.reservation(rid)["status"] == "moved_away"
    # Origin slot is bookable again now.
    assert yard_a.book(pa, 15, 25, "next-customer")["status"] == "booked"


def test_commit_response_lost_then_retry_completes(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    yard_a.flaky.lose_response_once_paths.add("/api/inbound/commit")
    first = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert first.json()["status"] == "processing"
    # The destination has already created the reservation, but the origin has
    # not yet retired its own: never two check-in-able copies...
    dest = yard_b.reservations()
    assert len(dest) == 1 and dest[0]["can_check_in"] is True
    # ...and the origin one stays frozen meanwhile.
    assert yard_a.reservation(rid)["can_check_in"] is False

    retry = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert retry.json()["status"] == "succeeded"
    assert len(yard_b.reservations()) == 1  # commit did not double-create
    assert yard_a.reservation(rid)["status"] == "moved_away"
    # The recovery path was: replay reserve (returns the already-committed
    # hold) -> complete locally, without issuing a second commit.
    assert sum(c.endswith("/api/inbound/reserve") for c in yard_a.flaky.calls) == 2
    assert sum(c.endswith("/api/inbound/commit") for c in yard_a.flaky.calls) == 1


def test_repeated_blackout_keeps_everything_protected_until_recovery(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    yard_a.flaky.blackout_paths.add("/api/inbound/reserve")
    for _ in range(3):
        r = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
        assert r.json()["status"] == "processing"
    # The destination never created a hold because the calls never arrived;
    # the origin still protects its own slot.
    assert yard_a.book_raw(pa, 12, 14, "x").status_code == 409
    assert yard_a.reservation(rid)["can_check_in"] is False

    yard_a.flaky.blackout_paths.clear()
    done = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert done.json()["status"] == "succeeded"


def test_blackout_does_not_block_unrelated_local_work(two_yards) -> None:
    """A network outage must not stop either yard serving local requests."""
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    yard_a.flaky.blackout_paths.add("/api/inbound/reserve")
    stuck = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert stuck.json()["status"] == "processing"

    # Both yards keep accepting unrelated local bookings and maintenance work.
    pa2 = yard_a.pile("a2")
    assert yard_a.book(pa2, 100, 110, "local-a")["status"] == "booked"
    pb2 = yard_b.pile("b2")
    assert yard_b.book(pb2, 100, 110, "local-b")["status"] == "booked"
    assert yard_b.maintenance(pb2, 120, 130).status_code == 201
    # Existing dispatch/power business is untouched.
    assert yard_a.http.get("/api/yard").status_code == 200


# ---------------------------------------------------------------------------
# Competition: no double redemption, no duplicate reservations
# ---------------------------------------------------------------------------


def test_check_in_and_transfer_race_cannot_both_win(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    def transfer():
        return yard_a.transfer("req-race", rid, "yard-b", pb, 40, 60).status_code

    def check_in():
        return yard_a.check_in(rid).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(transfer)
        f2 = pool.submit(check_in)
        codes = {f1.result(), f2.result()}
    # Exactly one wins; the loser gets a 409.
    assert codes <= {200, 409} and 200 in codes
    assert codes == {200, 409}

    final = yard_a.reservation(rid)
    if final["status"] == "checked_in":
        # Check-in won: nothing transferred.
        assert yard_b.reservations() == []
    else:
        # Transfer won: the origin is moved away and the destination owns one
        # reservation; the check-in cannot be redone.
        assert final["status"] == "moved_away"
        assert len(yard_b.reservations()) == 1
        assert yard_a.check_in(rid).status_code == 409


def test_two_concurrent_transfers_cannot_redeem_one_reservation(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(yard_a.transfer, "req-a", rid, "yard-b", pb, 40, 60)
        f2 = pool.submit(yard_a.transfer, "req-b", rid, "yard-b", pb, 70, 90)
        r1, r2 = f1.result(), f2.result()
    statuses = sorted((r1.status_code, r2.status_code))
    assert statuses == [200, 409]
    # At most one effective destination reservation.
    assert len(yard_b.reservations()) == 1
    transfers = yard_a.http.get("/api/transfers").json()["transfers"]
    processing = [t for t in transfers if t["status"] == "processing"]
    assert processing == []


def test_inbound_hold_blocks_later_booking_and_block(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    yard_a.flaky.lose_response_once_paths.add("/api/inbound/reserve")
    stuck = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert stuck.json()["status"] == "processing"

    # The reserved destination slot rejects both a booking and a block.
    assert yard_b.book_raw(pb, 45, 55, "x").status_code == 409
    assert yard_b.maintenance(pb, 45, 55).status_code == 409
    # Back-to-back maintenance is still allowed (half-open boundary).
    assert yard_b.maintenance(pb, 60, 70).status_code == 201


def test_stale_duplicate_message_cannot_affect_later_booking(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]
    done = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert done.json()["status"] == "succeeded"

    # A redelivered raw reserve for the same saga key is answered idempotently
    # and cannot create a second hold/reservation.
    redelivered = yard_b.http.post(
        "/api/inbound/reserve",
        json={
            "origin_station": "yard-a",
            "request_id": "req-1",
            "origin_reservation_id": rid,
            "dest_pile_id": pb,
            "start_min": 40,
            "end_min": 60,
            "customer": "fleet-1",
        },
    )
    assert redelivered.status_code == 200
    assert redelivered.json()["inbound_transfer"]["status"] == "committed"
    assert len(yard_b.reservations()) == 1

    # A conflicting redelivery with the same key is rejected.
    tampered = yard_b.http.post(
        "/api/inbound/reserve",
        json={
            "origin_station": "yard-a",
            "request_id": "req-1",
            "origin_reservation_id": rid,
            "dest_pile_id": pb,
            "start_min": 41,
            "end_min": 61,
            "customer": "fleet-1",
        },
    )
    assert tampered.status_code == 409
    assert tampered.json()["error"] == "inbound_request_conflict"


def test_failed_move_can_be_retried_with_a_new_request_id(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]
    yard_b.book(pb, 50, 70, "blocker")

    failed = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert failed.json()["status"] == "failed"

    # Free the destination and retry the same reservation with a fresh key.
    # (The old key remains pinned to its original content.)
    blocker = [r for r in yard_b.reservations() if r["customer"] == "blocker"][0]
    with yard_b.raw_db() as conn:
        conn.execute("DELETE FROM reservations WHERE id = ?", (blocker["id"],))
        conn.commit()
    again = yard_a.transfer("req-2", rid, "yard-b", pb, 40, 60)
    assert again.json()["status"] == "succeeded", again.text
