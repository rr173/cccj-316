"""End-to-end demonstration on two independently started yard processes.

The script launches (and cleans up) its own two uvicorn processes, each with a
separate SQLite file; the two servers coordinate only over HTTP.  It never
opens or edits a database directly.

    .venv/bin/python scripts/demo_two_yards.py             # happy path + idempotency
    .venv/bin/python scripts/demo_two_yards.py --blackout  # response-lost + retry

In ``--blackout`` mode a tiny TCP proxy sits in front of yard-b.  It forwards
the first reserve request (so yard-b durably commits its hold) and then severs
the response, reproducing "local commit durable, HTTP response lost".  The
origin must park the move in ``processing`` while protecting both slots, and a
retry of the identical request id must reach a definite success with no
duplicate reservation and no manual database repair.
"""

from __future__ import annotations

import argparse
import json
import os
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
PY = str(ROOT / ".venv" / "bin" / "python")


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


def start_server(station: str, db: Path, port: int, peer: tuple[str, str] | None) -> subprocess.Popen:
    cmd = [
        PY, "-m", "yard", "serve",
        "--station-id", station,
        "--db", str(db),
        "--host", "127.0.0.1",
        "--port", str(port),
    ]
    if peer:
        cmd += ["--peer", f"{peer[0]}={peer[1]}"]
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
    print(f"  {method} {short} -> {status}" + (f"  (expected {expect})" if expect and status != expect else ""))
    if expect is not None:
        assert status == expect, (status, payload)
    return payload


# ---------------------------------------------------------------------------
# Failure-injecting proxy in front of yard-b
# ---------------------------------------------------------------------------


class BlackoutHandler(BaseHTTPRequestHandler):
    target = ""
    drop_path = "/api/inbound/reserve"
    dropped = threading.Event()

    def _proxy(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        forward = Request(
            self.target + self.path, data=raw, method=self.command,
            headers={"Content-Type": "application/json"},
        )
        if self.path == self.drop_path and not self.dropped.is_set():
            # Let the destination process and durably commit, then drop answer.
            with urlopen(forward, timeout=10) as up:
                up.read()
            self.dropped.set()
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

    def handle_one_request(self):  # noise-free forced disconnect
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

    work = ROOT / "data" / "demo"
    work.mkdir(parents=True, exist_ok=True)
    for old in work.glob("*.db*"):
        old.unlink()

    port_b = free_port()
    url_b = f"http://127.0.0.1:{port_b}"

    if args.blackout:
        # yard-a points at the proxy, which forwards to yard-b.
        proxy_url, proxy = start_proxy(url_b)
        port_a = free_port()
        url_a = f"http://127.0.0.1:{port_a}"
        proc_a = start_server("yard-a", work / "a.db", port_a, ("yard-b", proxy_url))
    else:
        port_a = free_port()
        url_a = f"http://127.0.0.1:{port_a}"
        proc_a = None
        proxy = None

    proc_b = start_server("yard-b", work / "b.db", port_b, ("yard-a", url_a))
    if proc_a is None:
        proc_a = start_server("yard-a", work / "a.db", port_a, ("yard-b", url_b))

    try:
        print("== health ==")
        call("GET", f"{url_a}/health", expect=200)
        call("GET", f"{url_b}/health", expect=200)

        print("== create piles ==")
        pa = call("POST", f"{url_a}/api/piles", {"label": "demo-a"}, 201)["id"]
        pb = call("POST", f"{url_b}/api/piles", {"label": "demo-b"}, 201)["id"]

        print("== book on yard A [10,30) ==")
        rid = call("POST", f"{url_a}/api/reservations",
                   {"pile_id": pa, "customer": "fleet-demo",
                    "start_min": 10, "end_min": 30}, 201)["id"]

        body = {
            "request_id": "req-7", "reservation_id": rid,
            "destination_station": "yard-b", "dest_pile_id": pb,
            "start_min": 40, "end_min": 60,
        }
        print("== transfer req-7 -> yard-b [40,60) ==")
        if args.blackout:
            first = call("POST", f"{url_a}/api/transfers", body, 200)
            assert first["status"] == "processing", first
            print("  parked in processing; both slots protected")
            print("  origin can_check_in:",
                  call("GET", f"{url_a}/api/reservations/{rid}")["can_check_in"])
            intruder = call("POST", f"{url_b}/api/reservations",
                            {"pile_id": pb, "customer": "intruder",
                             "start_min": 45, "end_min": 55}, 409)
            print("  destination hold rejected intruder:", intruder["error"])
            print("== retry the SAME request id ==")
            result = call("POST", f"{url_a}/api/transfers", body, 200)
        else:
            result = call("POST", f"{url_a}/api/transfers", body, 200)

        assert result["status"] == "succeeded", result
        print("  succeeded; new reservation id:", result["transfer"]["new_reservation_id"])

        print("== verify protection and slot release ==")
        origin = call("GET", f"{url_a}/api/reservations/{rid}")
        assert origin["status"] == "moved_away" and origin["can_check_in"] is False
        print("  origin:", origin["status"], "can_check_in:", origin["can_check_in"])
        call("POST", f"{url_a}/api/reservations",
             {"pile_id": pa, "customer": "next", "start_min": 10, "end_min": 30}, 201)
        dest = call("GET", f"{url_b}/api/reservations")["reservations"]
        assert len(dest) == 1 and dest[0]["customer"] == "fleet-demo"
        print("  destination holds exactly one reservation:",
              (dest[0]["id"], dest[0]["customer"], dest[0]["start_min"], dest[0]["end_min"]))

        print("== idempotent replay creates no duplicate ==")
        replay = call("POST", f"{url_a}/api/transfers", body, 200)
        assert replay["transfer"]["new_reservation_id"] == \
            result["transfer"]["new_reservation_id"]
        assert len(call("GET", f"{url_b}/api/reservations")["reservations"]) == 1
        print("  no duplicate; same new_reservation_id")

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
