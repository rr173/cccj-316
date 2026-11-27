"""Whole-yard target submission rules."""

from __future__ import annotations

from tests.conftest import Yard


def test_new_vehicle_starts_at_zero_confirmed_and_zero_target(yard: Yard) -> None:
    a = yard.add("A", min_w=10, max_w=100)
    view = yard.vehicle_view(a)
    assert view["confirmed_w"] == 0
    assert view["target_w"] == 0
    assert view["pending_command_id"] is None
    assert view["occupation_w"] == 0


def test_whole_yard_submission_fills_in_all_vehicles(yard: Yard) -> None:
    a = yard.add("A", 10, 100)
    b = yard.add("B", 20, 200)
    r = yard.submit({a: 100, b: 200})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["target_sum_w"] == 300
    assert body["state"]["cap_w"] == 1000
    assert {v["id"]: v["target_w"] for v in body["vehicles"]} == {a: 100, b: 200}
    # Targets are not in force until dispatched and confirmed.
    assert body["state"]["confirmed_w"] == 0
    assert body["state"]["occupation_w"] == 0


def test_submission_must_cover_every_vehicle(yard: Yard) -> None:
    a = yard.add("A", 10, 100)
    b = yard.add("B", 20, 200)
    r = yard.submit({a: 50})
    assert r.status_code == 422
    assert r.json()["error"] == "incomplete_target_set"
    # Nothing changed.
    assert yard.vehicle_view(a)["target_w"] == 0
    assert yard.vehicle_view(b)["target_w"] == 0


def test_submission_rejects_unknown_vehicle(yard: Yard) -> None:
    a = yard.add("A", 10, 100)
    r = yard.submit({a: 50, 9999: 50})
    assert r.status_code == 422
    assert r.json()["error"] == "unknown_vehicle"


def test_submission_rejects_duplicate_vehicle(yard: Yard) -> None:
    a = yard.add("A", 10, 100)
    r = yard.client.put(
        "/api/targets",
        json={"targets": [{"vehicle_id": a, "target_w": 10}, {"vehicle_id": a, "target_w": 20}]},
    )
    assert r.status_code == 422
    assert r.json()["error"] == "duplicate_vehicle"


def test_target_must_be_zero_or_inside_declared_band(yard: Yard) -> None:
    a = yard.add("A", 50, 100)
    assert yard.submit({a: 0}).status_code == 200
    assert yard.submit({a: 50}).status_code == 200
    assert yard.submit({a: 100}).status_code == 200
    for bad in (1, 49, 101):
        r = yard.submit({a: bad})
        assert r.status_code == 422, bad
        assert r.json()["error"] == "target_out_of_range"


def test_target_sum_may_not_exceed_cap_at_submission(yard: Yard) -> None:
    a = yard.add("A", 0, 600)
    b = yard.add("B", 0, 600)
    yard.set_cap(1000)
    r = yard.submit({a: 600, b: 500})
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "target_sum_exceeds_cap"
    assert body["target_sum_w"] == 1100
    assert body["cap_w"] == 1000
    assert yard.vehicle_view(a)["target_w"] == 0
    assert yard.vehicle_view(b)["target_w"] == 0


def test_target_sum_exactly_at_cap_is_accepted(yard: Yard) -> None:
    a = yard.add("A", 0, 600)
    b = yard.add("B", 0, 400)
    assert yard.submit({a: 600, b: 400}).status_code == 200


def test_single_target_revision_is_checked_against_current_cap(yard: Yard) -> None:
    a = yard.add("A", 0, 600)
    b = yard.add("B", 0, 600)
    yard.submit({a: 500, b: 400})
    r = yard.set_target(b, 600)
    assert r.status_code == 422
    assert r.json()["error"] == "target_sum_exceeds_cap"
    assert yard.vehicle_view(b)["target_w"] == 400


def test_a_rejected_submission_does_not_move_the_yard_version(yard: Yard) -> None:
    a = yard.add("A", 0, 600)
    before = yard.state()["version"]
    assert yard.submit({a: 700}).status_code == 422
    assert yard.state()["version"] == before


def test_repeating_the_same_submission_is_accepted(yard: Yard) -> None:
    a = yard.add("A", 0, 300)
    assert yard.submit({a: 200}).status_code == 200
    again = yard.submit({a: 200})
    assert again.status_code == 200
    assert again.json()["vehicles"][0]["target_w"] == 200
