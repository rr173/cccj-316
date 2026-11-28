"""Fixtures for two independent yard instances cooperating over real HTTP.

Each yard gets its own SQLite file and its own uvicorn server on a loopback
port; the only channel between them is the peer HTTP API, exactly as in a
two-station deployment (the two servers simply share this test process instead
of two machines).  A failure-injection transport keyed by destination URL
simulates "local commit durable, HTTP response lost on the wire" at any saga
step, without touching either database.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
import uvicorn

from yard import peering
from yard.api import create_app


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ServerThread:
    """A uvicorn server running in a background thread."""

    def __init__(self, app, port: int) -> None:
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.base_url = f"http://127.0.0.1:{port}"

    def start(self) -> None:
        self.thread.start()
        while not self.server.started:
            pass

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


class FlakyTransport(httpx.BaseTransport):
    """Wraps the real transport and can swallow selected outgoing requests.

    A swallowed request raises a transport error *after* the server may already
    have committed its local transaction -- the precise "response lost on the
    wire" condition the saga must survive.
    """

    def __init__(self, underlying: httpx.BaseTransport) -> None:
        self._underlying = underlying
        # Fail before the request leaves: the server never sees it.
        self.blackout_paths: set[str] = set()
        self.fail_once_paths: set[str] = set()
        # Let the server process and commit, then lose the response on the way
        # back: the origin can no longer tell what happened.
        self.lose_response_once_paths: set[str] = set()
        self.calls: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.url.netloc}{path}")
        if path in self.blackout_paths:
            raise httpx.ConnectError(f"simulated network blackout for {path}")
        if path in self.fail_once_paths:
            self.fail_once_paths.discard(path)
            raise httpx.ConnectError(f"simulated one-shot failure for {path}")
        if path in self.lose_response_once_paths:
            # Server side has fully run (and committed its SQLite transaction)
            # by the time handle_request returns; discard the answer.
            self._underlying.handle_request(request)
            self.lose_response_once_paths.discard(path)
            raise httpx.ConnectError(f"simulated response loss for {path}")
        return self._underlying.handle_request(request)


# One flaky transport per origin->destination direction; the global client
# factory (installed below) picks it by target base URL so the two origins keep
# independent fault injection even though they share this process.
_TRANSPORTS: dict[str, FlakyTransport] = {}
_DEFAULT_FACTORY = httpx.Client


def _flaky_client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
    base_url = str(kwargs.get("base_url") or (args[0] if args else "")).rstrip("/")
    transport = _TRANSPORTS.get(base_url)
    if transport is None:
        return _DEFAULT_FACTORY(*args, **kwargs)
    kwargs["transport"] = transport
    return _DEFAULT_FACTORY(*args, **kwargs)


@pytest.fixture()
def two_yards(tmp_path: Path, monkeypatch) -> Iterator[tuple["YardInstance", "YardInstance"]]:
    port_a, port_b = free_port(), free_port()
    url_a, url_b = f"http://127.0.0.1:{port_a}", f"http://127.0.0.1:{port_b}"

    app_a = create_app(
        str(tmp_path / "a.db"), default_cap_w=1000,
        station_id="yard-a", peers={"yard-b": url_b},
    )
    app_b = create_app(
        str(tmp_path / "b.db"), default_cap_w=1000,
        station_id="yard-b", peers={"yard-a": url_a},
    )
    server_a, server_b = ServerThread(app_a, port_a), ServerThread(app_b, port_b)
    server_a.start()
    server_b.start()

    # Outbound calls from A target B (and vice versa); give each direction its
    # own fault-injecting transport over a normal network transport.
    flaky_a = FlakyTransport(httpx.HTTPTransport())
    flaky_b = FlakyTransport(httpx.HTTPTransport())
    _TRANSPORTS.clear()
    _TRANSPORTS[url_b] = flaky_a  # A -> B
    _TRANSPORTS[url_a] = flaky_b  # B -> A
    monkeypatch.setattr(peering.httpx, "Client", _flaky_client_factory)

    yard_a = YardInstance("yard-a", url_a, flaky_a, server_a, tmp_path / "a.db")
    yard_b = YardInstance("yard-b", url_b, flaky_b, server_b, tmp_path / "b.db")
    try:
        yield yard_a, yard_b
    finally:
        server_a.stop()
        server_b.stop()
        _TRANSPORTS.clear()


class YardInstance:
    """One station: base URL, fault injector and a plain HTTP client."""

    def __init__(
        self,
        name: str,
        base_url: str,
        flaky: FlakyTransport,
        server: ServerThread,
        db_path: Path,
    ) -> None:
        self.name = name
        self.base_url = base_url
        self.flaky = flaky
        self.server = server
        self.db_path = db_path
        self.http = httpx.Client(base_url=base_url, timeout=10.0)

    def close(self) -> None:
        self.http.close()

    def raw_db(self):
        """Open the station's own SQLite file directly (test cleanup only)."""
        import sqlite3

        return sqlite3.connect(str(self.db_path))

    # -- setup helpers ---------------------------------------------------

    def pile(self, label: str) -> int:
        r = self.http.post("/api/piles", json={"label": label})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def book(
        self, pile_id: int, start: int, end: int, customer: str = "fleet-1"
    ) -> dict[str, Any]:
        r = self.book_raw(pile_id, start, end, customer)
        assert r.status_code == 201, r.text
        return r.json()

    def book_raw(
        self, pile_id: int, start: int, end: int, customer: str = "fleet-1"
    ) -> httpx.Response:
        return self.http.post(
            "/api/reservations",
            json={
                "pile_id": pile_id,
                "customer": customer,
                "start_min": start,
                "end_min": end,
            },
        )

    def reservation(self, reservation_id: int) -> dict[str, Any]:
        r = self.http.get(f"/api/reservations/{reservation_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def reservations(self, **params: Any) -> list[dict[str, Any]]:
        r = self.http.get("/api/reservations", params=params)
        assert r.status_code == 200, r.text
        return r.json()["reservations"]

    def maintenance(self, pile_id: int, start: int, end: int, reason: str = "svc") -> httpx.Response:
        return self.http.post(
            "/api/maintenance",
            json={"pile_id": pile_id, "start_min": start, "end_min": end, "reason": reason},
        )

    def check_in(self, reservation_id: int) -> httpx.Response:
        return self.http.post(f"/api/reservations/{reservation_id}/check-in")

    def transfer(
        self,
        request_id: str,
        reservation_id: int,
        destination: str,
        dest_pile_id: int,
        start: int,
        end: int,
    ) -> httpx.Response:
        return self.http.post(
            "/api/transfers",
            json={
                "request_id": request_id,
                "reservation_id": reservation_id,
                "destination_station": destination,
                "dest_pile_id": dest_pile_id,
                "start_min": start,
                "end_min": end,
            },
        )

    def get_transfer(self, request_id: str) -> dict[str, Any]:
        r = self.http.get(f"/api/transfers/{request_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def inbound(self) -> list[dict[str, Any]]:
        r = self.http.get("/api/inbound")
        assert r.status_code == 200, r.text
        return r.json()["inbound_transfers"]

    # -- pilot work-rights -----------------------------------------------

    def enable_work_right(self, customer: str, holder: str) -> httpx.Response:
        return self.http.post(
            "/api/work-rights",
            json={"customer": customer, "initial_holder_station": holder},
        )

    def work_right(self, customer: str) -> dict[str, Any]:
        r = self.http.get(f"/api/work-rights/by-customer/{customer}")
        assert r.status_code == 200, r.text
        return r.json()

    def work_rights(self) -> list[dict[str, Any]]:
        r = self.http.get("/api/work-rights")
        assert r.status_code == 200, r.text
        return r.json()["work_rights"]

    def work_handoff(
        self, handoff_id: str, customer: str, destination: str
    ) -> httpx.Response:
        return self.http.post(
            "/api/work-handoffs",
            json={
                "handoff_id": handoff_id,
                "customer": customer,
                "destination_station": destination,
            },
        )

    def get_work_handoff(self, handoff_id: str) -> dict[str, Any]:
        r = self.http.get(f"/api/work-handoffs/{handoff_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def inbound_work_handoffs(self) -> list[dict[str, Any]]:
        r = self.http.get("/api/inbound/work-handoffs")
        assert r.status_code == 200, r.text
        return r.json()["inbound_handoffs"]

    def topup(self, customer: str, amount_wh: int) -> httpx.Response:
        return self.http.post(
            "/api/prepaid/topups",
            json={"customer": customer, "amount_wh": amount_wh},
        )

    def prepaid_pile(self, label: str, customer: str) -> tuple[int, int]:
        """Create an enabled prepaid pile with a checked-in reservation."""
        pile_id = self.pile(label)
        r = self.http.post(
            f"/api/piles/{pile_id}/vehicles",
            json={"label": f"{label}-v", "min_w": 0, "max_w": 500},
        )
        assert r.status_code == 201, r.text
        reservation = self.book(pile_id, 0, 60, customer)
        ci = self.check_in(reservation["id"])
        assert ci.status_code == 200, ci.text
        en = self.http.post(f"/api/piles/{pile_id}/prepaid", json={})
        assert en.status_code == 200, en.text
        return pile_id, reservation["id"]

    def open_session_raw(
        self, pile_id: int, reservation_id: int, authorized_wh: int = 100
    ) -> httpx.Response:
        return self.http.post(
            f"/api/piles/{pile_id}/prepaid/sessions",
            json={
                "reservation_id": reservation_id,
                "authorized_wh": authorized_wh,
                "start_reading_wh": 0,
            },
        )

    def open_sessions(self, status: str = "open") -> list[dict[str, Any]]:
        r = self.http.get("/api/prepaid/sessions", params={"status": status})
        assert r.status_code == 200, r.text
        return r.json()["sessions"]

    def settle_session(self, session_id: int, end_reading_wh: int) -> httpx.Response:
        return self.http.post(
            f"/api/prepaid/sessions/{session_id}/settle",
            json={"end_reading_wh": end_reading_wh},
        )
