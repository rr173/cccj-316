"""End-to-end demonstration of fleet prepaid energy management.

Runs one real local server (uvicorn in a background thread, its own SQLite
file) and exercises the full prepaid lifecycle over HTTP, without touching any
real equipment:

  1. the duty officer enables prepaid management on an idle pile;
  2. the fleet tops a customer account up in watt-hours;
  3. a checked-in reservation opens a session, reserving an authorization;
  4. positive-power dispatches name the session and stop once the
     authorization is used up, while zero-power dispatches keep flowing;
  5. the session settles against the virtual meter (over-usage is not
     truncated);
  6. a wrong final reading is corrected as a new settlement version.

Run it with the project interpreter:

    python3 scripts/demo_prepaid.py
"""

from __future__ import annotations

import socket
import sys
import threading
from pathlib import Path

import httpx
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from yard.api import create_app  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    def __init__(self, db_path: str, port: int) -> None:
        app = create_app(db_path, default_cap_w=1000)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "_Server":
        self.thread.start()
        while not self.server.started:
            pass
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def _step(title: str) -> None:
    print(f"\n== {title} ==")


def main() -> int:
    port = _free_port()
    db_path = str(Path(__file__).resolve().parents[1] / "data" / "prepaid-demo.db")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    if Path(db_path).exists():
        Path(db_path).unlink()

    with _Server(db_path, port), httpx.Client(
        base_url=f"http://127.0.0.1:{port}", timeout=10.0
    ) as http:
        # -- infrastructure: pile, vehicle, checked-in reservation ---------
        pile = http.post("/api/piles", json={"label": "bay-7"}).json()["id"]
        vehicle = http.post(
            f"/api/piles/{pile}/vehicles",
            json={"label": "truck-12", "min_w": 0, "max_w": 500},
        ).json()["id"]
        reservation = http.post(
            "/api/reservations",
            json={"pile_id": pile, "customer": "fleet-north",
                  "start_min": 0, "end_min": 60},
        ).json()["id"]
        http.post(f"/api/reservations/{reservation}/check-in")

        _step("1. enable prepaid management on the idle pile")
        print(http.post(f"/api/piles/{pile}/prepaid", json={}).json())

        _step("2. fleet tops up 1000 Wh (idempotent request_id)")
        topup = http.post(
            "/api/prepaid/topups",
            json={"customer": "fleet-north", "amount_wh": 1000,
                  "request_id": "topup-1"},
        ).json()
        print("account:", topup["account"])
        # A verbatim redelivery credits nothing twice.
        replay = http.post(
            "/api/prepaid/topups",
            json={"customer": "fleet-north", "amount_wh": 1000,
                  "request_id": "topup-1"},
        ).json()
        print("replayed redelivery ->", replay["replayed"],
              "topup still", replay["account"]["topup_wh"], "Wh")

        _step("3. open a session authorizing 300 Wh from meter reading 100")
        opened = http.post(
            f"/api/piles/{pile}/prepaid/sessions",
            json={"reservation_id": reservation, "authorized_wh": 300,
                  "start_reading_wh": 100, "request_id": "open-1"},
        ).json()
        session = opened["session"]
        sid = session["id"]
        print("session:", {k: session[k] for k in
                           ("id", "authorized_wh", "remaining_wh", "status")})
        print("account now:", opened["account"])

        _step("4. dispatch 200 W (must name the session), then read the meter")
        http.put("/api/targets",
                 json={"targets": [{"vehicle_id": vehicle, "target_w": 200}]})
        without = http.post(f"/api/piles/{pile}/commands", json={})
        print("positive dispatch without session ->",
              without.status_code, without.json()["error"])
        command = http.post(
            f"/api/piles/{pile}/commands", json={"session_id": sid}
        ).json()["command"]
        http.post(f"/api/commands/{command['id']}/receipt",
                  json={"result": "success", "confirmed_w": 200})
        http.post(f"/api/prepaid/sessions/{sid}/readings",
                  json={"reading_wh": 400, "request_id": "read-1"})  # used 300
        exhausted = http.post(
            f"/api/piles/{pile}/commands", json={"session_id": sid}
        )
        print("positive dispatch at the limit ->",
              exhausted.status_code, exhausted.json()["error"])
        http.put("/api/targets",
                 json={"targets": [{"vehicle_id": vehicle, "target_w": 0}]})
        zero = http.post(f"/api/piles/{pile}/commands", json={})
        print("zero-power dispatch still allowed ->", zero.status_code)
        http.post(
            f"/api/commands/{zero.json()['command']['id']}/receipt",
            json={"result": "success", "confirmed_w": 0},
        )

        _step("5. settle at reading 450: 350 Wh used, over the 300 Wh hold")
        settled = http.post(
            f"/api/prepaid/sessions/{sid}/settle",
            json={"end_reading_wh": 450, "request_id": "settle-1"},
        ).json()
        print("settlement:", settled["settlement"])
        print("account (over-usage booked, not truncated):", settled["account"])

        _step("6. correct the final reading down to 430 Wh (new version)")
        corrected = http.post(
            f"/api/prepaid/sessions/{sid}/corrections",
            json={"version": 1, "end_reading_wh": 430,
                  "request_id": "correct-1"},
        ).json()
        print("correction:", corrected["settlement"])
        print("account after the 20 Wh return:", corrected["account"])
        versions = http.get(
            f"/api/prepaid/sessions/{sid}/settlements"
        ).json()["settlements"]
        print("retained versions:",
              [(v["version"], v["kind"], v["consumed_wh"]) for v in versions])

    print("\nDemo finished.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
