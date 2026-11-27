"""Cap, derating and quota-integrity rules."""

from __future__ import annotations

from tests.conftest import Yard


def make_yard(yard: Yard, specs: list[tuple[str, int]], cap: int):
    """Create one pile+vehicle per (label, max_w) spec, then set the cap."""
    piles, vehicles = [], []
    for label, max_w in specs:
        pile = yard.pile()
        piles.append(pile)
        vehicles.append(yard.vehicle(pile, label, 0, max_w))
    yard.set_cap(cap)
    return piles, vehicles


def submit_all(yard: Yard, *pairs: tuple[int, int]) -> dict:
    r = yard.submit({v: t for v, t in pairs})
    assert r.status_code == 200, r.text
    return r.json()


def confirm(yard: Yard, pile: int) -> int:
    command_id = yard.send_ok(pile)["command"]["id"]
    outcome = yard.receipt_ok(command_id, "success")
    assert outcome["status"] == "confirmed", outcome
    return command_id


def test_increasing_dispatch_must_fit_under_cap(yard: Yard) -> None:
    """A's unconfirmed decrease does not make room for B's increase."""
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 700), ("B", 700)], cap=1000)
    submit_all(yard, (v1, 600), (v2, 400))
    confirm(yard, p1)
    assert yard.state()["occupation_w"] == 600

    # B at 400 fits exactly into the remaining 400 W.
    assert yard.pile_view(p2)["can_dispatch"] is True

    # A is told to back off to zero; that targets every watt of its 600 W, but
    # until the receipt arrives it still occupies 600 W.
    assert yard.set_target(v1, 0).status_code == 200
    # B's real goal is 700 W.  A whole-yard submission must keep the sum under
    # the cap (700 <= 1000 is fine), but the dispatch cannot fit.
    assert yard.set_target(v2, 700).status_code == 200
    r = yard.send(p2)
    assert r.status_code == 409
    assert r.json()["error"] == "would_exceed_cap"
    assert r.json()["expected_occupation_w"] == 1300  # 600 + 700

    # A's decrease is allowed over/at cap; only its success receipt releases
    # the 600 W.
    decrease = yard.send_ok(p1)
    assert decrease["command"]["target_w"] == 0
    assert yard.state()["occupation_w"] == 600  # upper bound still 600
    yard.receipt_ok(decrease["command"]["id"], "success")
    assert yard.state()["available_w"] == 1000

    # Now B's 700 W fits.
    assert yard.send_ok(p2)["occupation_after_w"] == 700


def test_exact_fit_is_allowed(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 600), ("B", 400)], cap=1000)
    submit_all(yard, (v1, 600), (v2, 400))
    confirm(yard, p1)
    assert yard.send_ok(p2)["occupation_after_w"] == 1000


def test_cap_reduction_below_occupation_is_accepted_and_reported(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 400), ("B", 400)], cap=1000)
    submit_all(yard, (v1, 400), (v2, 400))
    confirm(yard, p1)
    confirm(yard, p2)
    assert yard.state()["occupation_w"] == 800

    state = yard.set_cap(500)
    assert state["cap_w"] == 500
    assert state["occupation_w"] == 800
    assert state["over_cap_w"] == 300
    assert state["available_w"] == 0
    # Targets survive the derate untouched.
    assert state["target_sum_w"] == 800
    assert state["target_sum_over_cap_w"] == 300
    assert yard.vehicle_view(v1)["target_w"] == 400
    assert yard.vehicle_view(v1)["confirmed_w"] == 400


def test_derated_yard_sheds_load_in_non_increasing_steps(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 400), ("B", 400)], cap=1000)
    submit_all(yard, (v1, 400), (v2, 400))
    confirm(yard, p1)
    confirm(yard, p2)
    yard.set_cap(500)
    assert yard.state()["over_cap_w"] == 300

    # Increasing dispatches are refused while over cap.
    # A decrease on A is admissible, still occupying its upper bound (400).
    assert yard.set_target(v1, 0).status_code == 200
    sent = yard.send_ok(p1)
    assert sent["command"]["target_w"] == 0
    assert sent["occupation_after_w"] == 800
    assert yard.state()["over_cap_w"] == 300

    # B wants to go up from 400 to 400 only; zero delta.  Revise it to 0 too.
    assert yard.set_target(v2, 0).status_code == 200
    shed = yard.send_ok(p2)
    assert shed["command"]["target_w"] == 0
    assert yard.state()["occupation_w"] == 800

    # Stepwise confirmation brings the yard back under cap.
    yard.receipt_ok(sent["command"]["id"], "success")
    state = yard.state()
    assert state["occupation_w"] == 400
    assert state["over_cap_w"] == 0
    assert state["available_w"] == 100

    yard.receipt_ok(shed["command"]["id"], "success")
    assert yard.state()["occupation_w"] == 0


def test_derated_yard_refuses_any_increase_that_would_breach_cap(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 400), ("B", 400)], cap=1000)
    submit_all(yard, (v1, 400), (v2, 400))
    confirm(yard, p1)  # A confirmed 400
    yard.set_cap(700)  # 100 W over; B's still-unsent target of 400 is preserved

    # Dispatching B's existing 400 W increase would land at 800 W > 700 W.
    r = yard.send(p2)
    assert r.status_code == 409
    assert r.json()["error"] == "would_exceed_cap"
    assert r.json()["expected_occupation_w"] == 800
    assert yard.pile_view(p2)["block_reason"] == "would_exceed_cap"

    # Re-submitting a whole-yard set is capped by target sum; 400 + 300 = 700.
    assert yard.submit({v1: 400, v2: 300}).status_code == 200
    assert yard.send_ok(p2)["occupation_after_w"] == 700

    # Going back up is impossible both as a target revision and as a dispatch.
    assert yard.set_target(v2, 400).status_code == 422  # target sum 800 > 700
    assert yard.set_target(v1, 300).status_code == 200  # decrease is fine
    assert yard.set_target(v2, 400).status_code == 200  # sum back to 700


def test_in_flight_decrease_is_not_free_headroom_for_another_pile(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 400), ("B", 700)], cap=1000)
    submit_all(yard, (v1, 400), (v2, 600))
    confirm(yard, p1)
    confirm(yard, p2)
    assert yard.state()["occupation_w"] == 1000
    assert yard.state()["available_w"] == 0

    # A is being decreased from 400 to 0, but the drop is not confirmed yet.
    assert yard.set_target(v1, 0).status_code == 200
    decrease = yard.send_ok(p1)
    assert decrease["command"]["target_w"] == 0
    assert yard.state()["occupation_w"] == 1000  # upper bound unchanged
    assert yard.state()["in_flight_w"] == 0  # a decrease reserves no extra quota
    assert yard.state()["available_w"] == 0

    # B wants 700.  If the in-flight 400 W decrease were counted as headroom,
    # the expected 700 W would fit under a 1000 W cap; it must not be.
    assert yard.set_target(v2, 700).status_code == 200
    r = yard.send(p2)
    assert r.status_code == 409
    assert r.json()["error"] == "would_exceed_cap"
    assert r.json()["expected_occupation_w"] == 1100

    # Only after A's success receipt is the capacity genuinely free.
    yard.receipt_ok(decrease["command"]["id"], "success")
    assert yard.state()["occupation_w"] == 600
    assert yard.state()["available_w"] == 400
    assert yard.send_ok(p2)["occupation_after_w"] == 700


def test_pending_increase_is_reserved_immediately(yard: Yard) -> None:
    (p1, p2, p3), (v1, v2, v3) = make_yard(
        yard, [("A", 700), ("B", 400), ("C", 400)], cap=1000
    )
    submit_all(yard, (v1, 600), (v2, 300), (v3, 100))
    confirm(yard, p1)  # A: 600 W confirmed, 400 W free
    sent_b = yard.send_ok(p2)  # B: 300 W pending, nothing confirmed yet
    assert sent_b["occupation_after_w"] == 900
    assert yard.state()["in_flight_w"] == 300
    assert yard.state()["confirmed_w"] == 600
    assert yard.state()["available_w"] == 100

    # C's 200 W would fit only if B's unconfirmed 300 W were ignored.
    assert yard.set_target(v1, 0).status_code == 200  # plan A off
    assert yard.set_target(v3, 200).status_code == 200  # plan sum now 500
    r = yard.send(p3)
    assert r.status_code == 409
    assert r.json()["error"] == "would_exceed_cap"
    assert r.json()["expected_occupation_w"] == 1100  # 600 + 300 + 200

    # A's decrease is admissible; its upper bound still occupies 600 W.
    decrease = yard.send(p1)
    assert decrease.status_code == 201
    assert yard.state()["occupation_w"] == 900
    assert yard.send(p3).status_code == 409

    # Confirming A's decrease releases the 600 W, and C then fits.
    yard.receipt_ok(decrease.json()["command"]["id"], "success")
    assert yard.state()["occupation_w"] == 300  # B still pending
    assert yard.send_ok(p3)["occupation_after_w"] == 500


def test_cap_can_be_raised_again(yard: Yard) -> None:
    (p1,), (v1,) = make_yard(yard, [("A", 400)], cap=100)
    assert yard.state()["cap_w"] == 100
    yard.set_cap(1000)
    submit_all(yard, (v1, 400))
    assert yard.send_ok(p1)["occupation_after_w"] == 400


def test_zero_cap_blocks_increases_but_allows_zero_targets(yard: Yard) -> None:
    (p1,), (v1,) = make_yard(yard, [("A", 100)], cap=1000)
    submit_all(yard, (v1, 100))
    confirm(yard, p1)
    yard.set_cap(0)
    assert yard.state()["over_cap_w"] == 100

    # Re-planning upward is refused outright by the submission-time cap check.
    assert yard.set_target(v1, 100).status_code == 422

    # Shedding to zero is a decrease: dispatchable, and it keeps occupying the
    # old confirmed value until the success receipt arrives.
    assert yard.set_target(v1, 0).status_code == 200
    shed = yard.send_ok(p1)
    assert shed["command"]["target_w"] == 0
    assert shed["occupation_after_w"] == 100
    yard.receipt_ok(shed["command"]["id"], "success")
    assert yard.state()["occupation_w"] == 0
    assert yard.state()["available_w"] == 0
    assert yard.state()["over_cap_w"] == 0


def test_occupation_equals_confirmed_plus_in_flight(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 400), ("B", 400)], cap=1000)
    submit_all(yard, (v1, 300), (v2, 300))
    confirm(yard, p1)  # A confirmed 300
    assert yard.set_target(v1, 100).status_code == 200
    yard.send_ok(p1)  # A pending decrease: in_flight 0, occupation 300
    yard.send_ok(p2)  # B pending increase: in_flight 300, occupation 300

    state = yard.state()
    assert state["confirmed_w"] == 300
    assert state["in_flight_w"] == 300
    assert state["occupation_w"] == 600
    assert state["occupation_w"] == state["confirmed_w"] + state["in_flight_w"]
    assert state["available_w"] == 400

    # A's pending decrease still occupies 300, not 100.
    assert yard.vehicle_view(v1)["pending_upper_w"] == 300
    assert yard.vehicle_view(v1)["occupation_w"] == 300
    assert yard.vehicle_view(v2)["pending_upper_w"] == 300


def test_management_view_distinguishes_target_confirmed_and_in_flight(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 400), ("B", 400)], cap=1000)
    submit_all(yard, (v1, 300), (v2, 200))
    confirm(yard, p1)  # A: confirmed 300

    assert yard.set_target(v1, 350).status_code == 200  # goal revised, not sent
    yard.send_ok(p2)  # B: 200 in flight

    a = yard.vehicle_view(v1)
    b = yard.vehicle_view(v2)
    assert (a["target_w"], a["confirmed_w"], a["pending_upper_w"]) == (350, 300, None)
    assert a["lead_reason"] == "ready_to_dispatch"
    assert (b["target_w"], b["confirmed_w"], b["pending_upper_w"]) == (200, 0, 200)
    assert b["lead_reason"] == "awaiting_receipt"
    assert b["occupation_w"] == 200

    pile = yard.pile_view(p2)
    assert pile["pending_target_w"] == 200
    assert pile["occupation_w"] == 200
    assert pile["can_dispatch"] is False
    assert pile["block_reason"] == "pile_busy"

    listed = yard.client.get("/api/piles").json()
    assert listed["state"]["occupation_w"] == 500
    assert listed["state"]["confirmed_w"] == 300
    assert listed["state"]["in_flight_w"] == 200


def test_pile_view_reports_cap_block_for_unsent_target(yard: Yard) -> None:
    (p1, p2), (v1, v2) = make_yard(yard, [("A", 400), ("B", 400)], cap=1000)
    submit_all(yard, (v1, 400), (v2, 400))
    confirm(yard, p1)
    # 400 W free, B wants 400: exactly fits.
    assert yard.pile_view(p2)["can_dispatch"] is True
    assert yard.pile_view(p2)["block_reason"] is None

    yard.set_cap(700)  # 100 W over once A is at 400
    p2_view = yard.pile_view(p2)
    assert p2_view["can_dispatch"] is False
    assert p2_view["block_reason"] == "would_exceed_cap"
    # Lowering B's target to A-free levels restores dispatchability.
    assert yard.set_target(v2, 0).status_code == 200
    assert yard.pile_view(p2)["can_dispatch"] is True

    assert yard.pile_view(p1)["lead_reason"] == "in_sync"
