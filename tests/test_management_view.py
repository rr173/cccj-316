"""What the management console can see: targets vs confirmed vs in flight."""

from __future__ import annotations

from tests.conftest import Yard


def _setup(yard: Yard):
    pile_a = yard.pile("A")
    pile_b = yard.pile("B")
    a = yard.vehicle(pile_a, "A", 0, 600)
    b = yard.vehicle(pile_b, "B", 0, 600)
    yard.set_cap(1000)
    assert yard.submit({a: 600, b: 400}).status_code == 200
    return pile_a, pile_b, a, b


def test_max_dispatchable_target_accounts_for_the_rest_of_the_yard(yard: Yard) -> None:
    pile_a, pile_b, a, b = _setup(yard)
    # Nothing is confirmed yet, so the whole cap is free: B could be raised all
    # the way to 1000 W (well above its declared band, which caps it at 600).
    assert yard.vehicle_view(b)["max_dispatchable_target_w"] == 600  # clipped to its band
    assert yard.state()["occupation_w"] == 0

    # Confirm A at 600, so slack is 400; B can reach 400, not 401.
    command_id = yard.send_ok(pile_a)["command"]["id"]
    yard.receipt_ok(command_id, "success")
    b_view = yard.vehicle_view(b)
    assert b_view["max_dispatchable_target_w"] == 400

    # A can go up to 600 - 400 = no room beyond confirmed 600... i.e. 600.
    a_view = yard.vehicle_view(a)
    assert a_view["max_dispatchable_target_w"] == 600  # 600 confirmed + 400 slack, clipped
    # Raising A's target above 1000 is impossible anyway (band max 600).
    assert yard.set_target(a, 600).status_code == 200

    # Dispatch B at 400 and the slack is gone: max dispatchable for A is its
    # own confirmed power (a non-increasing command).
    yard.send_ok(pile_b)
    assert yard.vehicle_view(a)["max_dispatchable_target_w"] == 600
    assert yard.vehicle_view(a)["can_dispatch"] is True

    # B has a command out: no figure to promise.
    assert yard.vehicle_view(b)["max_dispatchable_target_w"] is None


def test_lead_reason_blocked_by_cap_appears_when_over_cap(yard: Yard) -> None:
    pile_a, pile_b, a, b = _setup(yard)
    yard.receipt_ok(yard.send_ok(pile_a)["command"]["id"], "success")  # A: 600 W
    yard.set_cap(500)  # 100 W over; targets stay at 600 / 400

    # B's goal is a 400 W increase and the yard has no free quota at all.
    b_view = yard.vehicle_view(b)
    assert b_view["block_reason"] == "would_exceed_cap"
    assert b_view["lead_reason"] == "blocked_by_cap"
    assert b_view["max_dispatchable_target_w"] == 0  # 0 + max(0, 500 - 600)

    # The old plan (600 + 400) is above the new cap, so any submission has to
    # come in under it.
    assert yard.submit({a: 0, b: 400}).status_code == 200  # sum 400 <= 500
    a_view = yard.vehicle_view(a)
    assert a_view["can_dispatch"] is True  # 0 <= confirmed 600, a decrease
    assert a_view["lead_reason"] == "ready_to_dispatch"

    # B still wants an increase of 0 -> 400 and the yard is still full.
    b_view = yard.vehicle_view(b)
    assert b_view["can_dispatch"] is False
    assert b_view["lead_reason"] == "blocked_by_cap"

    # Once A's decrease is confirmed, the quota really is available.
    yard.receipt_ok(yard.send_ok(pile_a)["command"]["id"], "success")
    b_view = yard.vehicle_view(b)
    assert b_view["can_dispatch"] is True
    assert b_view["block_reason"] is None
    assert b_view["lead_reason"] == "ready_to_dispatch"


def test_pile_view_mirrors_vehicle_view(yard: Yard) -> None:
    pile_a, pile_b, a, b = _setup(yard)
    yard.receipt_ok(yard.send_ok(pile_a)["command"]["id"], "success")
    yard.set_target(a, 100)
    yard.send_ok(pile_a)  # decrease in flight on A
    yard.send_ok(pile_b)  # increase in flight on B

    pa = yard.pile_view(pile_a)
    pb = yard.pile_view(pile_b)
    assert pa["target_w"] == 100 and pa["confirmed_w"] == 600
    assert pa["pending_target_w"] == 100 and pa["pending_upper_w"] == 600
    assert pa["occupation_w"] == 600
    assert pb["pending_upper_w"] == 400 and pb["occupation_w"] == 400

    state = yard.state()
    assert state["occupation_w"] == 1000
    assert state["confirmed_w"] == 600
    assert state["in_flight_w"] == 400
    assert state["available_w"] == 0
    assert state["pending_command_count"] == 2


def test_empty_pile_reports_no_vehicle_reason(yard: Yard) -> None:
    pile = yard.pile()
    view = yard.pile_view(pile)
    assert view["vehicle_id"] is None
    assert view["block_reason"] == "no_vehicle"
    assert view["can_dispatch"] is False
    assert view["occupation_w"] == 0


def test_version_changes_on_every_accepted_mutation(yard: Yard) -> None:
    pile = yard.pile()
    v0 = yard.state()["version"]
    a = yard.vehicle(pile, "A", 0, 100)
    v1 = yard.state()["version"]
    assert v1 > v0
    assert yard.submit({a: 50}).status_code == 200
    v2 = yard.state()["version"]
    assert v2 > v1
    command_id = yard.send_ok(pile)["command"]["id"]
    v3 = yard.state()["version"]
    assert v3 > v2
    yard.receipt_ok(command_id, "success")
    assert yard.state()["version"] > v3

    # A duplicate receipt is recorded but does not move version.
    before = yard.state()["version"]
    yard.receipt_ok(command_id, "success")
    assert yard.state()["version"] == before
