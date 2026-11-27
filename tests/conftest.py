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

    # -- prepaid ---------------------------------------------------------

    def enable_prepaid(self, pile_id: int):
        return self.client.post(f"/api/piles/{pile_id}/prepaid", json={})

    def topup(self, customer: str, amount_wh: int, request_id: str | None = None):
        body: dict = {"customer": customer, "amount_wh": amount_wh}
        if request_id is not None:
            body["request_id"] = request_id
        return self.client.post("/api/prepaid/topups", json=body)

    def account(self, customer: str) -> dict:
        r = self.client.get(f"/api/prepaid/accounts/by-customer/{customer}")
        assert r.status_code == 200, r.text
        return r.json()

    def book_checkin(self, pile_id: int, customer: str = "fleet-1",
                     start: int = 0, end: int = 60) -> dict:
        r = self.client.post(
            "/api/reservations",
            json={"pile_id": pile_id, "customer": customer,
                  "start_min": start, "end_min": end},
        )
        assert r.status_code == 201, r.text
        reservation = r.json()
        ci = self.client.post(f"/api/reservations/{reservation['id']}/check-in")
        assert ci.status_code == 200, ci.text
        return reservation

    def open_session(self, pile_id: int, reservation_id: int, authorized_wh: int,
                     start_reading_wh: int, request_id: str | None = None):
        body: dict = {
            "reservation_id": reservation_id,
            "authorized_wh": authorized_wh,
            "start_reading_wh": start_reading_wh,
        }
        if request_id is not None:
            body["request_id"] = request_id
        return self.client.post(
            f"/api/piles/{pile_id}/prepaid/sessions", json=body
        )

    def reading(self, session_id: int, reading_wh: int, request_id: str | None = None):
        body: dict = {"reading_wh": reading_wh}
        if request_id is not None:
            body["request_id"] = request_id
        return self.client.post(
            f"/api/prepaid/sessions/{session_id}/readings", json=body
        )

    def settle(self, session_id: int, end_reading_wh: int, request_id: str | None = None):
        body: dict = {"end_reading_wh": end_reading_wh}
        if request_id is not None:
            body["request_id"] = request_id
        return self.client.post(
            f"/api/prepaid/sessions/{session_id}/settle", json=body
        )

    def correct(self, session_id: int, version: int, end_reading_wh: int,
                request_id: str | None = None):
        body: dict = {"version": version, "end_reading_wh": end_reading_wh}
        if request_id is not None:
            body["request_id"] = request_id
        return self.client.post(
            f"/api/prepaid/sessions/{session_id}/corrections", json=body
        )

    def session(self, session_id: int) -> dict:
        r = self.client.get(f"/api/prepaid/sessions/{session_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def settlements(self, session_id: int) -> list[dict]:
        r = self.client.get(f"/api/prepaid/sessions/{session_id}/settlements")
        assert r.status_code == 200, r.text
        return r.json()["settlements"]

    def send_with_session(self, pile_id: int, session_id: int):
        return self.client.post(
            f"/api/piles/{pile_id}/commands", json={"session_id": session_id}
        )

    def confirm_zero(self, pile_id: int) -> None:
        """Bring a prepaid pile electrically to zero: target 0, dispatch, confirm."""
        vehicle_id = self.pile_view(pile_id)["vehicle_id"]
        assert self.set_target(vehicle_id, 0).status_code == 200
        sent = self.client.post(f"/api/piles/{pile_id}/commands", json={})
        assert sent.status_code == 201, sent.text
        ok = self.receipt(sent.json()["command"]["id"], "success", 0)
        assert ok.status_code == 200, ok.text


@pytest.fixture()
def yard(client) -> Yard:
    return Yard(client)


# Cross-yard transfer fixtures live in booking_harness (they start two real
# loopback servers); register the fixture here so the transfer/restart tests
# can request it by name without importing pytest machinery themselves.
from booking_harness import two_yards  # noqa: E402

