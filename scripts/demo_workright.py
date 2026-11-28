"""End-to-end demonstration of pilot work-right handoff on two real stations.

Two uvicorn processes are launched (and cleaned up) by this script, each with
its own SQLite file; the work right moves only over the idempotent peer HTTP
API.  Nothing is migrated: each station keeps its own reservations, prepaid
balances and session history.

    python scripts/demo_workright.py             # enable, open, handoff, hand back
    python scripts/demo_workright.py --blackout  # response lost mid-handoff + retry

In ``--blackout`` mode a small TCP proxy in front of yard-b forwards the first
acquire request so yard-b durably records it, then severs the response.  The
origin has already revoked its own right, so neither station may open a session
while the saga is parked in ``processing``; retrying the SAME handoff id after
the link recovers completes the original handoff with no duplicate effects.
"""

from __future__ import annotations

import argparse
import json
import socket
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
# Prefer the project virtualenv; fall back to the interpreter running us.
VENV_PY = ROOT / ".venv" / "bin" / "python"
PY = str(VENV_PY) if VENV_PY.exists() else sys.executable

CUSTOMER = "fleet-pilot"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_health(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urlopen(f"{url}/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    raise RuntimeError(f"server at {url} never became healthy")


def start_server(station: str, db: Path, port: int, peer: tuple[str, str]) -> subprocess.Popen:
    cmd = [
        PY, "-m", "yard", "serve",
        "--station-id", station,
        "--db", str(db),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--peer", f"{peer[0]}={peer[1]}",
    ]
    proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_health(f"http://127.0.0.1:{port}")
    return proc


def call(method: str, url: str, body: dict | None = None, expect: int | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode())
            status = resp.status
    except HTTPError as exc:
        payload = json.loads(exc.read().decode())
        status = exc.code
    short = url.replace("http://127.0.0.1:", "P:")
    note = f"  (expected {expect})" if expect and status != expect else ""
    print(f"  {method} {short} -> {status}{note}")
    if expect is not None:
        assert status == expect, (status, payload)
    return payload


def right(url: str) -> dict:
    return call("GET", f"{url}/api/work-rights/by-customer/{CUSTOMER}")


def prepaid_pile(url: str, label: str) -> tuple[int, int]:
    pile = call("POST", f"{url}/api/piles", {"label": label}, 201)["id"]
    call(
        "POST", f"{url}/api/piles/{pile}/vehicles",
        {"label": f"{label}-v", "min_w": 0, "max_w": 500}, 201,
    )
    reservation = call(
        "POST", f"{url}/api/reservations",
        {"pile_id": pile, "customer": CUSTOMER, "start_min": 0, "end_min": 60}, 201,
    )
    call("POST", f"{url}/api/reservations/{reservation['id']}/check-in", expect=200)
    call("POST", f"{url}/api/piles/{pile}/prepaid", {}, expect=200)
    return pile, reservation["id"]


def open_session(url: str, pile: int, reservation: int, auth: int = 100) -> dict:
    return call(
        "POST", f"{url}/api/piles/{pile}/prepaid/sessions",
        {"reservation_id": reservation, "authorized_wh": auth, "start_reading_wh": 0},
    )


# ---------------------------------------------------------------------------
# Failure-injecting proxy in front of yard-b
# ---------------------------------------------------------------------------


class BlackoutHandler(BaseHTTPRequestHandler):
    target = ""
    drop_path = "/api/inbound/work-handoffs/acquire"
    dropped = threading.Event()

    def _proxy(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        forward = Request(
            self.target + self.path, data=raw, method=self.command,
            headers={"Content-Type": "application/json"},
        )
        if self.path == self.drop_path and not self.dropped.is_set():
            with urlopen(forward, timeout=10) as up:  # destination commits...
                up.read()
            self.dropped.set()  # ...then the answer is lost on the way back.
            self.close_connection = True
            self.wfile.close()
            return
        with urlopen(forward, timeout=10) as up:
            content = up.read()
        self.send_response(up.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_POST = _proxy
    do_GET = _proxy

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, ValueError):
            self.close_connection = True

    def log_message(self, *args):  # silence
        pass


def start_proxy(target: str) -> tuple[str, socketserver.ThreadingTCPServer]:
    BlackoutHandler.target = target
    BlackoutHandler.dropped = threading.Event()
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), BlackoutHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}", server


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--blackout", action="store_true")
    args = parser.parse_args()

    work = ROOT / "data" / "demo-workright"
    work.mkdir(parents=True, exist_ok=True)
    for old in work.glob("*.db*"):
        old.unlink()

    port_b = free_port()
    url_b = f"http://127.0.0.1:{port_b}"
    port_a = free_port()
    url_a = f"http://127.0.0.1:{port_a}"

    proxy = None
    if args.blackout:
        proxy_url, proxy = start_proxy(url_b)
        proc_a = start_server("yard-a", work / "a.db", port_a, ("yard-b", proxy_url))
    else:
        proc_a = start_server("yard-a", work / "a.db", port_a, ("yard-b", url_b))
    proc_b = start_server("yard-b", work / "b.db", port_b, ("yard-a", url_a))

    try:
        print("== enroll the pilot: A is the agreed initial holder ==")
        call("POST", f"{url_a}/api/work-rights",
             {"customer": CUSTOMER, "initial_holder_station": "yard-a"}, 201)
        call("POST", f"{url_b}/api/work-rights",
             {"customer": CUSTOMER, "initial_holder_station": "yard-a"}, 201)
        ra, rb = right(url_a), right(url_b)
        assert ra["holder_station_is_self"] is True and rb["holder_station_is_self"] is False
        print(f"  A holder={ra['holder_station_is_self']} epoch={ra['epoch']}; "
              f"B holder={rb['holder_station_is_self']}")

        print("== each station tops up its OWN local balance ==")
        call("POST", f"{url_a}/api/prepaid/topups",
             {"customer": CUSTOMER, "amount_wh": 1000}, 200)
        call("POST", f"{url_b}/api/prepaid/topups",
             {"customer": CUSTOMER, "amount_wh": 2000}, 200)

        print("== holder A opens a session; non-holder B is refused ==")
        pa, res_a = prepaid_pile(url_a, "a-pile")
        pb, res_b = prepaid_pile(url_b, "b-pile")
        sid = open_session(url_a, pa, res_a)["session"]["id"]
        refused = open_session(url_b, pb, res_b)
        assert refused["error"] == "work_right_not_held_here"
        print(f"  B refused: {refused['error']}")
        call("POST", f"{url_a}/api/prepaid/sessions/{sid}/settle",
             {"end_reading_wh": 80}, 200)
        print("  A settled its session so a handoff is allowed")

        print("== hand off the work right A -> B (handoff h-1) ==")
        handoff_body = {
            "handoff_id": "h-1", "customer": CUSTOMER, "destination_station": "yard-b",
        }
        if args.blackout:
            first = call("POST", f"{url_a}/api/work-handoffs", handoff_body, 200)
            assert first["status"] == "processing", first
            print("  parked in processing: A revoked its right, B's acquire answer was lost")
            print("  A holder marker:", right(url_a)["holder_station"] or "(nobody)")
            pa_x, res_x = prepaid_pile(url_a, "a-pile-x")
            neither_open = open_session(url_a, pa_x, res_x)
            assert neither_open["error"] == "work_right_not_held_here"
            pb_x, res_bx = prepaid_pile(url_b, "b-pile-x")
            neither_b = open_session(url_b, pb_x, res_bx)
            assert neither_b["error"] == "work_right_not_held_here"
            print("  neither station can open while the right is with nobody")
            print("== retry the SAME handoff id after the link recovers ==")
            result = call("POST", f"{url_a}/api/work-handoffs", handoff_body, 200)
        else:
            result = call("POST", f"{url_a}/api/work-handoffs", handoff_body, 200)
        assert result["status"] == "succeeded", result
        print(f"  succeeded at epoch {result['handoff']['next_epoch']}")

        print("== B now opens against its OWN reservation and balance ==")
        opened = open_session(url_b, pb, res_b, auth=300)
        assert opened["session"]["id"]
        sid_b = opened["session"]["id"]
        call("POST", f"{url_b}/api/prepaid/sessions/{sid_b}/settle",
             {"end_reading_wh": 50}, 200)
        # A gets a brand-new checked-in pile/reservation; it still cannot open
        # because the work right now lives at B.
        pa2, res_a2 = prepaid_pile(url_a, "a-pile-2")
        old = open_session(url_a, pa2, res_a2)
        assert old["error"] == "work_right_not_held_here"
        print("  A can no longer open; B opened and settled locally")

        print("== balances and history were NOT migrated ==")
        acct_a = call("GET", f"{url_a}/api/prepaid/accounts/by-customer/{CUSTOMER}")
        acct_b = call("GET", f"{url_b}/api/prepaid/accounts/by-customer/{CUSTOMER}")
        assert acct_a["topup_wh"] == 1000 and acct_a["consumed_wh"] == 80
        assert acct_b["topup_wh"] == 2000 and acct_b["consumed_wh"] == 50
        print(f"  A topup={acct_a['topup_wh']} consumed={acct_a['consumed_wh']}; "
              f"B topup={acct_b['topup_wh']} consumed={acct_b['consumed_wh']}")

        print("== hand the right back B -> A with a new handoff id ==")
        back = call("POST", f"{url_b}/api/work-handoffs",
                    {"handoff_id": "h-2", "customer": CUSTOMER,
                     "destination_station": "yard-a"}, 200)
        assert back["status"] == "succeeded" and back["handoff"]["next_epoch"] == 3
        print("  A is holder again at epoch 3:", right(url_a)["holder_station_is_self"])

        print("== progress query ==")
        view = call("GET", f"{url_a}/api/work-handoffs/h-1", 200)
        print("  h-1:", view["status"], "|", view["handoff"]["detail"])

        print("\nALL CHECKS PASSED")
        return 0
    finally:
        for proc in (proc_a, proc_b):
            proc.terminate()
            proc.wait(timeout=10)
        if proxy is not None:
            proxy.shutdown()


if __name__ == "__main__":
    sys.exit(main())
