"""Reservations and the existing power-dispatch business coexist independently.

The booking feature adds no dispatch or real-arrival behaviour, and a transfer
must not touch cap accounting, commands or receipts.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from booking_harness import two_yards  # noqa: E402,F401


def test_dispatch_business_untouched_by_booking_and_transfer(two_yards) -> None:
    yard_a, yard_b = two_yards
    # Power business on yard A.
    pile = yard_a.pile("power-pile")
    vid = yard_a.http.post(
        f"/api/piles/{pile}/vehicles",
        json={"label": "car-1", "min_w": 0, "max_w": 600},
    ).json()["id"]
    yard_a.http.put("/api/targets", json={"targets": [{"vehicle_id": vid, "target_w": 300}]})
    before = yard_a.http.get("/api/yard").json()

    # Booking + transfer on the same yard.
    booking_pile = yard_a.pile("booking-pile")
    dest_pile = yard_b.pile("dest-pile")
    rid = yard_a.book(booking_pile, 10, 30)["id"]
    transfer = yard_a.transfer("req-1", rid, "yard-b", dest_pile, 40, 60)
    assert transfer.json()["status"] == "succeeded"

    # Cap accounting is byte-for-byte unchanged by the saga.
    after = yard_a.http.get("/api/yard").json()
    assert after["target_sum_w"] == before["target_sum_w"]
    assert after["occupation_w"] == before["occupation_w"]
    assert after["cap_w"] == before["cap_w"]

    # Dispatch and receipts still work exactly as before.
    cmd = yard_a.http.post(f"/api/piles/{pile}/commands", json={})
    assert cmd.status_code == 201, cmd.text
    command_id = cmd.json()["command"]["id"]
    receipt = yard_a.http.post(
        f"/api/commands/{command_id}/receipt",
        json={"result": "success", "confirmed_w": 300},
    )
    assert receipt.status_code == 200
    assert receipt.json()["status"] == "confirmed"
    assert yard_a.http.get(f"/api/vehicles/{vid}").json()["confirmed_w"] == 300


def test_check_in_does_not_create_commands(two_yards) -> None:
    yard_a, _yard_b = two_yards
    pile = yard_a.pile("p")
    rid = yard_a.book(pile, 0, 10)["id"]
    assert yard_a.check_in(rid).status_code == 200
    # Pure booking核销: no command or dispatch side effects.
    assert yard_a.http.get("/api/commands").json()["commands"] == []
    assert yard_a.http.get("/api/yard").json()["occupation_w"] == 0
