"""Shared fixtures: an isolated app + a small yard builder."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from yard.api import create_app  # noqa: E402


@pytest.fixture()
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "yard-test.db")


@pytest.fixture()
def app(db_path: str):
    return create_app(db_path, default_cap_w=1000)


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class Yard:
    """Thin, assertion-friendly wrapper over the HTTP API."""

    def __init__(self, client: TestClient) -> None:
        self.client = client

    # -- setup -----------------------------------------------------------

    def pile(self, label: str | None = None) -> int:
        r = self.client.post("/api/piles", json={"label": label} if label else {})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def vehicle(self, pile_id: int, label: str, min_w: int, max_w: int) -> int:
        r = self.client.post(
            f"/api/piles/{pile_id}/vehicles",
            json={"label": label, "min_w": min_w, "max_w": max_w},
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def add(self, label: str, min_w: int, max_w: int) -> int:
        return self.vehicle(self.pile(), label, min_w, max_w)

    # -- operations ------------------------------------------------------

    def state(self) -> dict:
        r = self.client.get("/api/yard")
        assert r.status_code == 200, r.text
        return r.json()

    def vehicle_view(self, vehicle_id: int) -> dict:
        r = self.client.get(f"/api/vehicles/{vehicle_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def pile_view(self, pile_id: int) -> dict:
        r = self.client.get(f"/api/piles/{pile_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def set_cap(self, cap_w: int) -> dict:
        r = self.client.put("/api/yard/cap", json={"cap_w": cap_w})
        assert r.status_code == 200, r.text
        return r.json()

    def submit(self, targets: dict[int, int]):
        return self.client.put(
            "/api/targets",
            json={"targets": [{"vehicle_id": k, "target_w": v} for k, v in targets.items()]},
        )

    def set_target(self, vehicle_id: int, target_w: int):
        return self.client.put(
            f"/api/vehicles/{vehicle_id}/target", json={"target_w": target_w}
        )

    def send(self, pile_id: int, expected: int | None = None):
        body = {} if expected is None else {"expected_target_w": expected}
        return self.client.post(f"/api/piles/{pile_id}/commands", json=body)

    def send_ok(self, pile_id: int) -> dict:
        r = self.send(pile_id)
        assert r.status_code == 201, r.text
        return r.json()

    def receipt(self, command_id: int, result: str, confirmed_w: int | None = None):
        body: dict = {"result": result}
        if confirmed_w is not None:
            body["confirmed_w"] = confirmed_w
        return self.client.post(f"/api/commands/{command_id}/receipt", json=body)

    def receipt_ok(self, command_id: int, result: str, confirmed_w: int | None = None) -> dict:
        r = self.receipt(command_id, result, confirmed_w)
        assert r.status_code == 200, r.text
        return r.json()

    def commands(self, status: str | None = None) -> list[dict]:
        params = {"status": status} if status else {}
        r = self.client.get("/api/commands", params=params)
        assert r.status_code == 200, r.text
        return r.json()["commands"]


@pytest.fixture()
def yard(client) -> Yard:
    return Yard(client)


# Cross-yard transfer fixtures live in booking_harness (they start two real
# loopback servers); register the fixture here so the transfer/restart tests
# can request it by name without importing pytest machinery themselves.
from booking_harness import two_yards  # noqa: E402

