"""Regression: prepaid management must not change the original yard business.

Piles that never enable prepaid keep the exact dispatch/receipt/cap flow, and
the prepaid feature adds nothing to reservations, maintenance, transfers or the
power totals.  The two businesses operate side by side on the same database.
"""

from __future__ import annotations

from tests.conftest import Yard


def test_non_prepaid_pile_keeps_the_original_dispatch_flow(yard: Yard) -> None:
    pile = yard.pile("plain")
    vehicle = yard.vehicle(pile, "car", 0, 500)
    yard.set_cap(1000)
    yard.submit({vehicle: 300})
    # No session id anywhere: the original endpoint signature still works.
    sent = yard.send_ok(pile)
    assert sent["command"]["target_w"] == 300
    outcome = yard.receipt_ok(sent["command"]["id"], "success")
    assert outcome["status"] == "confirmed"
    assert yard.vehicle_view(vehicle)["confirmed_w"] == 300
    # The pile still reports prepaid management off and no prepaid side effects.
    assert yard.pile_view(pile)["prepaid_enabled"] is False
    assert yard.client.get("/api/prepaid/sessions").json()["sessions"] == []


def test_cap_accounting_ignores_prepaid_energy(yard: Yard) -> None:
    # A prepaid pile runs a full energy session; the watt totals must only ever
    # reflect real dispatched/confirmed power, never Wh authorizations.
    pile = yard.pile("prepaid")
    vehicle = yard.vehicle(pile, "car", 0, 500)
    reservation = yard.book_checkin(pile)
    yard.enable_prepaid(pile)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation["id"], 300, 0).json()["session"]["id"]

    before = yard.state()
    yard.submit({vehicle: 200})
    yard.receipt_ok(
        yard.send_with_session(pile, sid).json()["command"]["id"], "success"
    )
    yard.reading(sid, 280)  # Wh bookkeeping only
    after = yard.state()
    # Only the 200 W confirmed power moves the power totals.
    assert after["confirmed_w"] == before["confirmed_w"] + 200
    assert after["occupation_w"] == 200
    # Wh figures live in a separate ledger and never enter the watt view.
    assert "available_wh" not in after


def test_prepaid_and_plain_piles_coexist_under_one_cap(yard: Yard) -> None:
    yard.set_cap(700)
    prepaid_pile = yard.pile("prepaid")
    pv = yard.vehicle(prepaid_pile, "p-car", 0, 500)
    plain_pile = yard.pile("plain")
    tv = yard.vehicle(plain_pile, "t-car", 0, 500)

    reservation = yard.book_checkin(prepaid_pile)
    yard.enable_prepaid(prepaid_pile)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(prepaid_pile, reservation["id"], 300, 0).json()[
        "session"
    ]["id"]

    # Per-vehicle revisions keep each plan inside the 700 W cap: the prepaid
    # pile confirms 400 W, leaving only 300 W of slack for the plain pile's
    # later 400 W goal.
    assert yard.set_target(pv, 400).status_code == 200
    first = yard.send_with_session(prepaid_pile, sid)
    assert first.status_code == 201
    yard.receipt_ok(first.json()["command"]["id"], "success")
    # Revise the prepaid pile's plan down to zero (its 400 W stays confirmed
    # until a decrease receipt), then give the plain pile a 400 W goal: the
    # plan sum is legal, but dispatch cannot fit into the 300 W slack.
    assert yard.set_target(pv, 0).status_code == 200
    assert yard.set_target(tv, 400).status_code == 200
    blocked = yard.send(plain_pile)
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "would_exceed_cap"
    # A zero command on the prepaid pile needs no session and stays admissible.
    assert yard.send(prepaid_pile).status_code == 201


def test_bookings_maintenance_and_checkin_are_unaffected(yard: Yard) -> None:
    pile = yard.pile()
    yard.vehicle(pile, "car", 0, 500)
    yard.enable_prepaid(pile)
    # Maintenance and overlapping-window rules still apply on a prepaid pile.
    block = yard.client.post(
        "/api/maintenance",
        json={"pile_id": pile, "reason": "service",
              "start_min": 100, "end_min": 200},
    )
    assert block.status_code == 201
    conflict = yard.client.post(
        "/api/reservations",
        json={"pile_id": pile, "customer": "fleet-1",
              "start_min": 150, "end_min": 250},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "slot_conflict"
    # A normal booking and check-in still work outside the maintenance window.
    reservation = yard.client.post(
        "/api/reservations",
        json={"pile_id": pile, "customer": "fleet-1",
              "start_min": 0, "end_min": 60},
    ).json()
    checkin = yard.client.post(f"/api/reservations/{reservation['id']}/check-in")
    assert checkin.status_code == 200
    assert checkin.json()["reservation"]["status"] == "checked_in"


def test_receipt_rules_are_unchanged_inside_a_prepaid_session(yard: Yard) -> None:
    pile = yard.pile()
    vehicle = yard.vehicle(pile, "car", 0, 500)
    reservation = yard.book_checkin(pile)
    yard.enable_prepaid(pile)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation["id"], 300, 0).json()["session"]["id"]
    yard.submit({vehicle: 300})
    command_id = yard.send_with_session(pile, sid).json()["command"]["id"]
    # The original "cannot confirm above the instruction" rule still holds.
    over = yard.receipt(command_id, "success", 350)
    assert over.status_code == 409
    assert over.json()["error"] == "confirm_exceeds_instruction"
    # One outstanding command per pile still holds even on a prepaid pile.
    assert yard.send_with_session(pile, sid).status_code == 409
    yard.receipt_ok(command_id, "success", 250)  # below instruction is fine
    assert yard.vehicle_view(vehicle)["confirmed_w"] == 250


def test_enabling_prepaid_does_not_touch_existing_commands_or_targets(
    yard: Yard,
) -> None:
    pile = yard.pile()
    vehicle = yard.vehicle(pile, "car", 100, 500)
    yard.submit({vehicle: 300})
    yard.set_cap(1000)
    # Enable only while idle (confirmed 0, no pending command): nothing moves.
    before = yard.vehicle_view(vehicle)
    assert yard.enable_prepaid(pile).status_code == 200
    after = yard.vehicle_view(vehicle)
    assert after["target_w"] == before["target_w"] == 300
    assert after["confirmed_w"] == before["confirmed_w"] == 0
    assert after["pending_command_id"] is None
    # Original target revision endpoints still behave.
    assert yard.set_target(vehicle, 450).status_code == 200
    assert yard.vehicle_view(vehicle)["target_w"] == 450


def test_prepaid_events_and_version_bump_follow_the_existing_audit_pattern(
    yard: Yard,
) -> None:
    pile = yard.pile()
    yard.vehicle(pile, "car", 0, 500)
    reservation = yard.book_checkin(pile)
    v0 = yard.state()["version"]
    yard.enable_prepaid(pile)
    yard.topup("fleet-1", 100)
    sid = yard.open_session(pile, reservation["id"], 50, 0).json()["session"]["id"]
    yard.reading(sid, 20)
    yard.settle(sid, 20)
    assert yard.state()["version"] > v0
    kinds = {e["kind"] for e in yard.client.get("/api/events").json()["events"]}
    assert {
        "prepaid_enabled",
        "prepaid_topup",
        "prepaid_session_opened",
        "prepaid_reading",
        "prepaid_session_settled",
    } <= kinds
