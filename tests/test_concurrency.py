"""Concurrency: no quota reuse under races.

These tests use *separate app instances over the same database file* so the
racing requests really are independent SQLite connections, exactly as they
would be with several worker processes.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from fastapi.testclient import TestClient

from yard.api import create_app


class Race:
    """Issues concurrent requests, one fresh app/connection pool per worker."""

    def __init__(self, db_path: str, cap: int) -> None:
        self.db_path = db_path
        self.cap = cap

    def run(self, calls: list[Callable[[TestClient], dict]]) -> list[dict]:
        # Warm the schema before the threads start.
        create_app(self.db_path, default_cap_w=self.cap)
        with TestClient(create_app(self.db_path, default_cap_w=self.cap)):
            pass

        def one(call: Callable[[TestClient], dict]) -> dict:
            app = create_app(self.db_path, default_cap_w=self.cap)
            with TestClient(app) as client:
                return call(client)

        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            futures = [pool.submit(one, c) for c in calls]
            return [f.result() for f in futures]


def status(r) -> int:
    return r.status_code


def test_parallel_increasing_dispatches_cannot_double_spend_the_cap(
    db_path: str,
) -> None:
    """Four 600 W goals were committed under a 2400 W cap; the cap then drops to
    1000 W.  Racing dispatches must not get more than one on air."""
    race = Race(db_path, cap=2400)

    def setup(client: TestClient) -> dict:
        out = {}
        for label in ("A", "B", "C", "D"):
            pile = client.post("/api/piles", json={"label": label}).json()["id"]
            vehicle = client.post(
                f"/api/piles/{pile}/vehicles",
                json={"label": label, "min_w": 0, "max_w": 600},
            ).json()["id"]
            out[label] = (pile, vehicle)
        client.put("/api/yard/cap", json={"cap_w": 2400})
        submitted = client.put(
            "/api/targets",
            json={
                "targets": [
                    {"vehicle_id": v, "target_w": 600} for _, v in out.values()
                ]
            },
        )
        assert submitted.status_code == 200, submitted.text
        # Derating is accepted and keeps the committed goals.
        dropped = client.put("/api/yard/cap", json={"cap_w": 1000})
        assert dropped.status_code == 200
        assert dropped.json()["target_sum_w"] == 2400
        assert dropped.json()["over_cap_w"] == 0
        return out

    with TestClient(create_app(db_path, default_cap_w=2400)) as client:
        layout = setup(client)

    piles = [p for p, _ in layout.values()]

    def send(client: TestClient, pile: int):
        return client.post(f"/api/piles/{pile}/commands", json={})

    responses = race.run([lambda c, p=p: _wrap(send(c, p)) for p in piles])
    codes = sorted(r["status"] for r in responses)
    # Each 600 W increase reserves quota immediately; only one fits in 1000 W.
    assert codes.count(201) == 1, responses
    assert codes.count(409) == 3

    with TestClient(create_app(db_path, default_cap_w=2400)) as client:
        state = client.get("/api/yard").json()
        assert state["occupation_w"] == 600
        assert state["over_cap_w"] == 0
        assert state["pending_command_count"] == 1
        # The other three piles still have their committed targets; nothing was
        # silently rewritten by the derate or by the failed dispatches.
        for _, vehicle in layout.values():
            assert client.get(f"/api/vehicles/{vehicle}").json()["target_w"] == 600


def test_parallel_dispatch_and_cap_drop_never_overbook(db_path: str) -> None:
    race = Race(db_path, cap=1000)

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        pile_a = client.post("/api/piles", json={"label": "A"}).json()["id"]
        pile_b = client.post("/api/piles", json={"label": "B"}).json()["id"]
        va = client.post(
            f"/api/piles/{pile_a}/vehicles", json={"label": "A", "min_w": 0, "max_w": 600}
        ).json()["id"]
        vb = client.post(
            f"/api/piles/{pile_b}/vehicles", json={"label": "B", "min_w": 0, "max_w": 600}
        ).json()["id"]
        client.put("/api/yard/cap", json={"cap_w": 1000})
        client.put(
            "/api/targets",
            json={
                "targets": [
                    {"vehicle_id": va, "target_w": 600},
                    {"vehicle_id": vb, "target_w": 400},
                ]
            },
        )

    def dispatch_b(client: TestClient):
        return client.post(f"/api/piles/{pile_b}/commands", json={})

    def drop_cap(client: TestClient):
        return client.put("/api/yard/cap", json={"cap_w": 300})

    out = race.run([_wrap_body(dispatch_b), _wrap_body(drop_cap)])
    assert out[0]["status"] in (201, 409)
    assert out[1]["status"] == 200

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        state = client.get("/api/yard").json()
        # Either B was dispatched and the yard then went over cap, or B was
        # refused; in no case did the cap change make room appear from nowhere.
        if out[0]["status"] == 201:
            assert state["occupation_w"] == 400
            assert state["over_cap_w"] == 100
        else:
            assert state["occupation_w"] == 0
            assert state["pending_command_count"] == 0


def test_parallel_duplicate_receipt_confirms_only_once(db_path: str) -> None:
    race = Race(db_path, cap=1000)

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        pile = client.post("/api/piles", json={"label": "A"}).json()["id"]
        vehicle = client.post(
            f"/api/piles/{pile}/vehicles", json={"label": "A", "min_w": 0, "max_w": 500}
        ).json()["id"]
        client.put("/api/yard/cap", json={"cap_w": 1000})
        client.put(
            "/api/targets", json={"targets": [{"vehicle_id": vehicle, "target_w": 500}]}
        )
        command_id = client.post(f"/api/piles/{pile}/commands", json={}).json()["command"][
            "id"
        ]

    def receipt(client: TestClient):
        return client.post(
            f"/api/commands/{command_id}/receipt", json={"result": "success"}
        )

    out = race.run([_wrap_body(receipt) for _ in range(4)])
    applied = [r for r in out if r["status"] == 200 and r["body"]["applied"]]
    assert len(applied) == 1, out

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        state = client.get("/api/yard").json()
        assert state["confirmed_w"] == 500
        assert state["occupation_w"] == 500
        assert state["pending_command_count"] == 0
        assert len(client.get("/api/commands").json()["commands"]) == 1
        assert len(client.get("/api/receipts").json()["receipts"]) == 4


def test_parallel_dispatches_on_one_pile_yield_one_command(db_path: str) -> None:
    race = Race(db_path, cap=1000)

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        pile = client.post("/api/piles", json={"label": "A"}).json()["id"]
        vehicle = client.post(
            f"/api/piles/{pile}/vehicles", json={"label": "A", "min_w": 0, "max_w": 500}
        ).json()["id"]
        client.put("/api/yard/cap", json={"cap_w": 1000})
        client.put(
            "/api/targets", json={"targets": [{"vehicle_id": vehicle, "target_w": 500}]}
        )

    def send(client: TestClient):
        return client.post(f"/api/piles/{pile}/commands", json={})

    out = race.run([_wrap_body(send) for _ in range(6)])
    assert sorted(r["status"] for r in out).count(201) == 1, out

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        commands = client.get("/api/commands").json()["commands"]
        assert len(commands) == 1
        assert commands[0]["seq"] == 1


def test_parallel_decrease_and_increase_respect_upper_bounds(db_path: str) -> None:
    """A decrease in flight plus an increase elsewhere must not overbook."""
    race = Race(db_path, cap=1000)

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        pa = client.post("/api/piles", json={"label": "A"}).json()["id"]
        pb = client.post("/api/piles", json={"label": "B"}).json()["id"]
        va = client.post(
            f"/api/piles/{pa}/vehicles", json={"label": "A", "min_w": 0, "max_w": 600}
        ).json()["id"]
        vb = client.post(
            f"/api/piles/{pb}/vehicles", json={"label": "B", "min_w": 0, "max_w": 600}
        ).json()["id"]
        client.put("/api/yard/cap", json={"cap_w": 1000})
        client.put(
            "/api/targets",
            json={
                "targets": [
                    {"vehicle_id": va, "target_w": 600},
                    {"vehicle_id": vb, "target_w": 400},
                ]
            },
        )
        # A is confirmed at 600, then asked to drop to zero.
        ca = client.post(f"/api/piles/{pa}/commands", json={}).json()["command"]["id"]
        client.post(f"/api/commands/{ca}/receipt", json={"result": "success"})
        client.put(f"/api/vehicles/{va}/target", json={"target_w": 0})
        # B's target is raised to 600 as well (sum 600, cap 1000, okay).
        client.put(f"/api/vehicles/{vb}/target", json={"target_w": 600})

    def drop_a(client: TestClient):
        return client.post(f"/api/piles/{pa}/commands", json={})

    def raise_b(client: TestClient):
        return client.post(f"/api/piles/{pb}/commands", json={})

    out = race.run([_wrap_body(drop_a), _wrap_body(raise_b)])
    assert out[0]["status"] == 201  # decreases are always admissible

    # A still occupies 600 W (its decrease is in flight, not confirmed), so
    # B's 600 W cannot fit in a 1000 W yard no matter which request won.
    assert out[1]["status"] == 409, out

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        state = client.get("/api/yard").json()
        assert state["occupation_w"] == 600
        assert state["pending_command_count"] == 1
        assert state["available_w"] == 400


# -- helpers -------------------------------------------------------------


def _wrap(response) -> dict:
    return {"status": response.status_code, "body": _safe_json(response)}


def _wrap_body(fn: Callable[[TestClient], object]) -> Callable[[TestClient], dict]:
    def call(client: TestClient) -> dict:
        return _wrap(fn(client))

    return call


def _safe_json(response):
    try:
        return response.json()
    except Exception:
        return None
