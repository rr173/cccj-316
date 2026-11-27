"""Smoke test: happy-path transfer between two independent yards over HTTP."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from booking_harness import two_yards  # noqa: E402,F401


def test_happy_path(two_yards) -> None:
    yard_a, yard_b = two_yards
    pa = yard_a.pile("a1")
    pb = yard_b.pile("b1")

    booking = yard_a.book(pa, 10, 30, "fleet-x")
    rid = booking["id"]
    assert booking["status"] == "booked"
    assert booking["can_check_in"] is True

    r = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "succeeded", body
    assert body["transfer"]["new_reservation_id"]

    # Origin reservation retired, old slot free again.
    origin = yard_a.reservation(rid)
    assert origin["status"] == "moved_away"
    assert origin["can_check_in"] is False
    assert origin["moved_request_id"] == "req-1"
    # The old window can be rebooked immediately.
    again = yard_a.book(pa, 10, 30, "fleet-y")
    assert again["status"] == "booked"

    # Destination holds the new reservation.
    dest = yard_b.reservations()
    assert len(dest) == 1
    assert dest[0]["start_min"] == 40 and dest[0]["end_min"] == 60
    assert dest[0]["customer"] == "fleet-x"
    assert dest[0]["can_check_in"] is True

    # Moved-away origin reservation cannot be checked in.
    denied = yard_a.check_in(rid)
    assert denied.status_code == 409

    # Destination reservation can be checked in once.
    ok = yard_b.check_in(dest[0]["id"])
    assert ok.status_code == 200
    twice = yard_b.check_in(dest[0]["id"])
    assert twice.status_code == 409
