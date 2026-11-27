"""Dispatch and receipt lifecycle."""

from __future__ import annotations

from tests.conftest import Yard


def _one(yard: Yard, cap: int = 1000, max_w: int = 500) -> tuple[int, int]:
    pile = yard.pile()
    vehicle = yard.vehicle(pile, "A", 0, max_w)
    yard.set_cap(cap)
    return pile, vehicle


def test_dispatch_does_not_change_confirmed_power(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 400})
    sent = yard.send_ok(pile)
    assert sent["command"]["status"] == "pending"
    assert sent["command"]["target_w"] == 400
    assert sent["reserved_extra_w"] == 400
    assert sent["occupation_before_w"] == 0
    assert sent["occupation_after_w"] == 400

    view = yard.vehicle_view(vehicle)
    assert view["target_w"] == 400
    assert view["confirmed_w"] == 0
    assert view["pending_target_w"] == 400
    assert view["pending_upper_w"] == 400
    assert view["lead_reason"] == "awaiting_receipt"


def test_success_receipt_moves_confirmed_power(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 400})
    sent = yard.send_ok(pile)
    outcome = yard.receipt_ok(sent["command"]["id"], "success")
    assert outcome["applied"] is True
    assert outcome["status"] == "confirmed"
    assert outcome["command"]["status"] == "succeeded"

    view = yard.vehicle_view(vehicle)
    assert view["confirmed_w"] == 400
    assert view["pending_command_id"] is None
    assert view["lead_reason"] == "in_sync"
    assert yard.state()["occupation_w"] == 400
    assert yard.state()["in_flight_w"] == 0


def test_success_receipt_may_state_the_target_explicitly(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 400})
    sent = yard.send_ok(pile)
    assert yard.receipt_ok(sent["command"]["id"], "success", 400)["applied"] is True


def test_success_receipt_may_confirm_at_or_below_the_instruction(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 400})
    sent = yard.send_ok(pile)
    outcome = yard.receipt_ok(sent["command"]["id"], "success", 250)
    assert outcome["status"] == "confirmed"
    view = yard.vehicle_view(vehicle)
    assert view["confirmed_w"] == 250
    # The plan is not rewritten; the gap shows up as a target above confirmed.
    assert view["target_w"] == 400
    assert view["lead_reason"] == "ready_to_dispatch"
    assert yard.state()["occupation_w"] == 250


def test_success_receipt_above_the_instruction_is_refused(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 400})
    sent = yard.send_ok(pile)
    r = yard.receipt(sent["command"]["id"], "success", 450)
    assert r.status_code == 409
    assert r.json()["error"] == "confirm_exceeds_instruction"
    assert yard.vehicle_view(vehicle)["confirmed_w"] == 0
    assert yard.client.get(f"/api/commands/{sent['command']['id']}").json()["status"] == "pending"


def test_explicit_failure_keeps_old_value_and_frees_quota(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 300})
    yard.receipt_ok(yard.send_ok(pile)["command"]["id"], "success")

    yard.set_target(vehicle, 500)
    sent = yard.send_ok(pile)
    assert sent["occupation_after_w"] == 500
    outcome = yard.receipt_ok(sent["command"]["id"], "failure")
    assert outcome["status"] == "failed"
    assert outcome["applied"] is True

    view = yard.vehicle_view(vehicle)
    assert view["confirmed_w"] == 300
    assert view["pending_command_id"] is None
    # The goal stays as planned; only confirmed power is authoritative.
    assert view["target_w"] == 500
    assert yard.state()["occupation_w"] == 300


def test_unknown_result_keeps_the_command_pending_and_quota_occupied(yard: Yard) -> None:
    pile, vehicle = _one(yard, cap=1000, max_w=600)
    yard.submit({vehicle: 600})
    sent = yard.send_ok(pile)
    command_id = sent["command"]["id"]

    outcome = yard.receipt_ok(command_id, "unknown")
    assert outcome["status"] == "still_pending"
    assert outcome["applied"] is False
    assert outcome["command"]["status"] == "pending"
    view = yard.vehicle_view(vehicle)
    assert view["confirmed_w"] == 0
    assert view["pending_upper_w"] == 600
    assert yard.state()["occupation_w"] == 600
    assert yard.state()["available_w"] == 400

    # Waiting for an explicit receipt for the same command: no second command.
    assert yard.send(pile).status_code == 409

    final = yard.receipt_ok(command_id, "success")
    assert final["status"] == "confirmed"
    assert yard.vehicle_view(vehicle)["confirmed_w"] == 600


def test_one_outstanding_command_per_pile(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 400})
    yard.send_ok(pile)
    r = yard.send(pile)
    assert r.status_code == 409
    assert r.json()["error"] == "pile_busy"
    assert len(yard.commands(status="pending")) == 1


def test_pile_with_no_vehicle_cannot_be_dispatched(yard: Yard) -> None:
    pile = yard.pile()
    r = yard.send(pile)
    assert r.status_code == 409
    assert r.json()["error"] == "pile_empty"


def test_sending_unknown_pile_is_404(yard: Yard) -> None:
    assert yard.send(424242).status_code == 404


def test_expected_target_mismatch_is_refused(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 300})
    r = yard.send(pile, expected=200)
    assert r.status_code == 409
    assert r.json()["error"] == "target_changed"
    assert yard.send_ok(pile)["command"]["target_w"] == 300


def test_revising_a_target_while_pending_does_not_touch_the_command(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 300})
    sent = yard.send_ok(pile)
    command_id = sent["command"]["id"]

    assert yard.set_target(vehicle, 450).status_code == 200
    view = yard.vehicle_view(vehicle)
    assert view["target_w"] == 450
    assert view["pending_target_w"] == 300
    assert view["pending_upper_w"] == 300
    assert view["lead_reason"] == "awaiting_receipt_then_dispatch"

    # The old command is immutable: confirming it lands 300, not 450.
    yard.receipt_ok(command_id, "success")
    view = yard.vehicle_view(vehicle)
    assert view["confirmed_w"] == 300
    assert view["target_w"] == 450
    assert view["lead_reason"] == "ready_to_dispatch"

    # The revised goal is then dispatched as a new command with a later seq.
    second = yard.send_ok(pile)
    assert second["command"]["seq"] > sent["command"]["seq"]
    assert second["command"]["target_w"] == 450


def test_duplicate_receipt_is_recorded_but_not_applied(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 300})
    command_id = yard.send_ok(pile)["command"]["id"]
    yard.receipt_ok(command_id, "success")

    # A second success for the same command must not move anything.
    dup = yard.receipt_ok(command_id, "success")
    assert dup["applied"] is False
    assert dup["status"] == "stale"
    assert dup["state"]["version"] == yard.state()["version"]

    # Neither must a failure or unknown for that command.
    for result in ("failure", "unknown"):
        out = yard.receipt_ok(command_id, result)
        assert out["applied"] is False
        assert out["status"] == "stale"

    assert yard.vehicle_view(vehicle)["confirmed_w"] == 300
    assert len(yard.client.get("/api/receipts").json()["receipts"]) == 4


def test_late_receipt_cannot_land_on_a_newer_command(yard: Yard) -> None:
    pile, vehicle = _one(yard, cap=1000, max_w=600)
    yard.submit({vehicle: 200})
    old_id = yard.send_ok(pile)["command"]["id"]
    yard.receipt_ok(old_id, "failure")  # explicit failure, old value (0) kept

    yard.set_target(vehicle, 600)
    new_id = yard.send_ok(pile)["command"]["id"]
    assert new_id != old_id

    # The piled-up receipt for the old command arrives late.
    late = yard.receipt_ok(old_id, "success")
    assert late["applied"] is False
    assert late["status"] == "stale"
    view = yard.vehicle_view(vehicle)
    assert view["confirmed_w"] == 0
    assert view["pending_command_id"] == new_id

    # The new command still needs its own explicit receipt.
    assert yard.receipt_ok(new_id, "success")["status"] == "confirmed"
    assert yard.vehicle_view(vehicle)["confirmed_w"] == 600


def test_receipt_for_unknown_command_is_404(yard: Yard) -> None:
    r = yard.receipt(123456, "success")
    assert r.status_code == 404


def test_command_content_is_immutable(yard: Yard) -> None:
    pile, vehicle = _one(yard)
    yard.submit({vehicle: 250})
    sent = yard.send_ok(pile)
    yard.set_target(vehicle, 350)
    yard.receipt_ok(sent["command"]["id"], "failure")
    reread = yard.client.get(f"/api/commands/{sent['command']['id']}").json()
    assert reread["target_w"] == 250
    assert reread["confirmed_at_send_w"] == 0
    assert reread["status"] == "failed"


def test_unknown_pile_result_keeps_pile_busy_until_explicit_receipt(yard: Yard) -> None:
    pile, vehicle = _one(yard, cap=1000, max_w=600)
    yard.submit({vehicle: 500})
    command_id = yard.send_ok(pile)["command"]["id"]
    yard.receipt_ok(command_id, "unknown")
    yard.receipt_ok(command_id, "unknown")
    assert yard.pile_view(pile)["pending_command_id"] == command_id
    assert len(yard.commands(status="pending")) == 1
