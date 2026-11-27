"""Input validation and error-shape rules."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import Yard


@pytest.mark.parametrize("min_w,max_w", [(500, 100), (0, -1)])
def test_declared_band_must_be_sane(yard: Yard, min_w: int, max_w: int) -> None:
    pile = yard.pile()
    r = yard.client.post(
        f"/api/piles/{pile}/vehicles", json={"label": "A", "min_w": min_w, "max_w": max_w}
    )
    assert r.status_code == 422
    assert r.json()["error"] == "invalid_request"
    assert yard.pile_view(pile)["vehicle_id"] is None


def test_watts_must_be_integers_not_floats_or_strings(yard: Yard) -> None:
    a = yard.add("A", 0, 100)
    for bad in (12.5, "100", True):
        r = yard.submit({a: bad})
        assert r.status_code == 422, bad
        assert r.json()["error"] == "invalid_request"
    assert yard.vehicle_view(a)["target_w"] == 0


def test_negative_cap_is_rejected_and_cap_is_unchanged(yard: Yard) -> None:
    before = yard.state()["cap_w"]
    r = yard.client.put("/api/yard/cap", json={"cap_w": -1})
    assert r.status_code == 422
    assert yard.state()["cap_w"] == before


def test_one_pile_holds_one_vehicle(yard: Yard) -> None:
    pile = yard.pile()
    yard.vehicle(pile, "A", 0, 100)
    r = yard.client.post(
        f"/api/piles/{pile}/vehicles", json={"label": "B", "min_w": 0, "max_w": 100}
    )
    assert r.status_code == 409
    assert r.json()["error"] == "pile_occupied"


def test_unknown_ids_are_404_everywhere(yard: Yard) -> None:
    assert yard.client.get("/api/piles/999").status_code == 404
    assert yard.client.get("/api/vehicles/999").status_code == 404
    assert yard.client.get("/api/commands/999").status_code == 404
    assert yard.send(999).status_code == 404


def test_range_cannot_be_narrowed_below_the_current_target(yard: Yard) -> None:
    a = yard.add("A", 0, 500)
    yard.submit({a: 400})
    r = yard.client.put(f"/api/vehicles/{a}/range", json={"min_w": 0, "max_w": 300})
    assert r.status_code == 409
    assert r.json()["error"] == "target_outside_new_range"
    # A zero target is always valid, so narrowing is then allowed.
    assert yard.set_target(a, 0).status_code == 200
    assert yard.client.put(
        f"/api/vehicles/{a}/range", json={"min_w": 0, "max_w": 300}
    ).status_code == 200


def test_range_cannot_be_narrowed_below_confirmed_power(yard: Yard) -> None:
    a = yard.add("A", 0, 500)
    yard.submit({a: 400})
    command_id = yard.send_ok(yard.vehicle_view(a)["pile_id"])["command"]["id"]
    yard.receipt_ok(command_id, "success")
    yard.set_target(a, 0)

    r = yard.client.put(f"/api/vehicles/{a}/range", json={"min_w": 0, "max_w": 300})
    assert r.status_code == 409
    assert "confirmed power 400" in r.json()["message"]


def test_range_cannot_be_narrowed_below_an_in_flight_command_target(yard: Yard) -> None:
    a = yard.add("A", 0, 500)
    yard.submit({a: 400})
    yard.send_ok(yard.vehicle_view(a)["pile_id"])
    r = yard.client.put(f"/api/vehicles/{a}/range", json={"min_w": 0, "max_w": 300})
    assert r.status_code == 409
    assert "pending command target 400" in r.json()["message"]


def test_error_envelope_is_uniform(yard: Yard) -> None:
    r = yard.send(4242)
    body = r.json()
    assert set(body) >= {"error", "message"}
    assert isinstance(body["message"], str)


def test_health_endpoint(client: TestClient) -> None:
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
