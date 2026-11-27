"""Model-based check: the API must match a tiny independent reference model.

The reference model is written from the rules in the README, not from the
service code, and is compared after every random step.  This catches drift in
the derived quota figures that the example-based tests might miss.
"""

from __future__ import annotations

import random

import pytest

from tests.conftest import Yard

CAP_INITIAL = 1000


class Model:
    def __init__(self) -> None:
        self.cap = CAP_INITIAL
        self.target: dict[int, int] = {}
        self.confirmed: dict[int, int] = {}
        self.pending: dict[int, tuple[int, int]] = {}  # vehicle -> (command_id, target)
        self.command_status: dict[int, str] = {}
        self.next_command = 1

    # -- derived ---------------------------------------------------------

    def occupation(self, v: int) -> int:
        if v in self.pending:
            return max(self.confirmed[v], self.pending[v][1])
        return self.confirmed[v]

    def totals(self) -> dict:
        confirmed = sum(self.confirmed.values())
        in_flight = sum(
            max(0, t - self.confirmed[v]) for v, (_, t) in self.pending.items()
        )
        occ = sum(self.occupation(v) for v in self.target)
        return {
            "cap_w": self.cap,
            "target_sum_w": sum(self.target.values()),
            "target_sum_over_cap_w": max(0, sum(self.target.values()) - self.cap),
            "confirmed_w": confirmed,
            "in_flight_w": in_flight,
            "occupation_w": occ,
            "available_w": max(0, self.cap - occ),
            "over_cap_w": max(0, occ - self.cap),
            "vehicle_count": len(self.target),
            "pending_command_count": len(self.pending),
        }

    def can_dispatch(self, v: int) -> bool:
        if v in self.pending:
            return False
        delta = self.target[v] - self.confirmed[v]
        return delta <= 0 or sum(self.occupation(x) for x in self.target) + delta <= self.cap

    # -- operations (mirroring the public contract) ----------------------

    def submit(self, targets: dict[int, int]) -> bool:
        if sum(targets.values()) > self.cap:
            return False
        self.target.update(targets)
        return True

    def set_target(self, v: int, t: int) -> bool:
        total = sum(self.target.values()) - self.target[v] + t
        if total > self.cap:
            return False
        self.target[v] = t
        return True

    def send(self, v: int) -> bool:
        if v in self.pending or not self.can_dispatch(v):
            return False
        cid = self.next_command
        self.next_command += 1
        self.pending[v] = (cid, self.target[v])
        self.command_status[cid] = "pending"
        return True

    def receipt(self, cid: int, result: str) -> bool:
        if self.command_status.get(cid) != "pending":
            return False
        v = next(v for v, (c, _) in self.pending.items() if c == cid)
        if result == "success":
            self.confirmed[v] = self.pending[v][1]
            self.command_status[cid] = "succeeded"
            del self.pending[v]
            return True
        if result == "failure":
            self.command_status[cid] = "failed"
            del self.pending[v]
            return True
        return False  # unknown keeps it pending


def _assert_matches(yard: Yard, model: Model) -> None:
    state = yard.state()
    expected = model.totals()
    for key, value in expected.items():
        assert state[key] == value, f"state[{key!r}]: api={state[key]!r} model={value!r}"

    vehicles = {v["id"]: v for v in yard.client.get("/api/vehicles").json()["vehicles"]}
    assert set(vehicles) == set(model.target)
    for vid, view in vehicles.items():
        assert view["target_w"] == model.target[vid], f"vehicle {vid} target"
        assert view["confirmed_w"] == model.confirmed[vid], f"vehicle {vid} confirmed"
        assert view["occupation_w"] == model.occupation(vid), f"vehicle {vid} occupation"
        if vid in model.pending:
            assert view["pending_command_id"] == model.pending[vid][0]
            assert view["pending_target_w"] == model.pending[vid][1]
            assert view["pending_upper_w"] == model.occupation(vid)
        else:
            assert view["pending_command_id"] is None
            assert view["pending_upper_w"] is None
        assert view["can_dispatch"] == model.can_dispatch(vid), f"vehicle {vid} can_dispatch"


@pytest.mark.parametrize("seed", [20261127, 1, 99, 31337])
def test_randomised_operations_match_reference_model(yard: Yard, seed: int) -> None:
    rnd = random.Random(seed)
    model = Model()

    vehicle_ids: list[int] = []
    pile_of: dict[int, int] = {}
    for i in range(4):
        pile = yard.pile(f"P{i}")
        vid = yard.vehicle(pile, f"V{i}", 0, 400)
        vehicle_ids.append(vid)
        pile_of[vid] = pile
        model.target[vid] = 0
        model.confirmed[vid] = 0

    yard.set_cap(CAP_INITIAL)
    _assert_matches(yard, model)

    for step in range(220):
        op = rnd.choice(["submit", "submit", "set", "send", "send", "receipt", "receipt", "cap"])

        if op == "submit":
            targets = {v: rnd.choice([0, 0, 50, 100, 200, 300, 400]) for v in vehicle_ids}
            r = yard.submit(targets)
            expected_ok = model.submit(targets)
            assert (r.status_code == 200) == expected_ok, (step, "submit", targets, r.text)

        elif op == "set":
            vid = rnd.choice(vehicle_ids)
            t = rnd.choice([0, 0, 50, 100, 200, 300, 400])
            r = yard.set_target(vid, t)
            expected_ok = model.set_target(vid, t)
            assert (r.status_code == 200) == expected_ok, (step, "set", vid, t, r.text)

        elif op == "send":
            vid = rnd.choice(vehicle_ids)
            r = yard.send(pile_of[vid])
            expected_ok = model.send(vid)
            assert (r.status_code == 201) == expected_ok, (
                step,
                "send",
                vid,
                model.target[vid],
                model.confirmed[vid],
                r.text,
            )

        elif op == "receipt":
            commands = yard.commands(status="pending")
            if not commands:
                continue
            choice = rnd.choice(commands)
            result = rnd.choice(["success", "failure", "unknown"])
            r = yard.receipt(choice["id"], result)
            expected_ok = model.receipt(choice["id"], result)
            assert r.status_code == 200
            assert r.json()["applied"] == expected_ok, (step, "receipt", choice["id"], result)

        else:
            cap = rnd.choice([0, 100, 250, 500, 750, 1000, 1200])
            state = yard.set_cap(cap)
            model.cap = cap
            assert state["cap_w"] == cap

        _assert_matches(yard, model)

    # And the authoritative totals still agree at the end.
    _assert_matches(yard, model)
