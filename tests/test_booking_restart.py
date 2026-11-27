"""Crash/restart recovery: an interrupted saga resumes from durable rows only.

A yard process is killed (its server stopped) after some local step has
committed.  Restarting the *same* SQLite file with a fresh process and then
retrying the identical request id must reach a definite outcome with no manual
database repair and no background job.
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from booking_harness import ServerThread, YardInstance  # noqa: E402
from yard.api import create_app  # noqa: E402


def _restart(yard: YardInstance, monkeypatch, other_url: str, station_id: str) -> None:
    """Stop the server and start a brand-new process over the same DB file."""
    yard.server.stop()
    app = create_app(
        str(yard.db_path),
        default_cap_w=1000,
        station_id=station_id,
        peers={_other(station_id): other_url},
    )
    server = ServerThread(app, int(yard.base_url.rsplit(":", 1)[1]))
    server.start()
    yard.server = server
    # A fresh plain client; the fault injector is re-installed by the test.
    yard.http.close()
    yard.http = httpx.Client(base_url=yard.base_url, timeout=10.0)


def _other(name: str) -> str:
    return "yard-b" if name == "yard-a" else "yard-a"


def test_origin_restart_mid_saga_resumes_on_retry(two_yards, monkeypatch) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    # Destination commits its hold; the response is lost and the origin is
    # restarted before any retry.
    yard_a.flaky.lose_response_once_paths.add("/api/inbound/reserve")
    stuck = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert stuck.json()["status"] == "processing"
    assert len(yard_b.inbound()) == 1 and yard_b.inbound()[0]["status"] == "reserved"

    _restart(yard_a, monkeypatch, yard_b.base_url, "yard-a")
    # Re-install fault injection for the new origin process (no failure now).
    import booking_harness

    booking_harness._TRANSPORTS[yard_b.base_url] = yard_a.flaky
    monkeypatch.setattr(
        __import__("yard.peering", fromlist=["httpx"]).httpx,
        "Client",
        booking_harness._flaky_client_factory,
    )

    retry = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert retry.json()["status"] == "succeeded", retry.text
    assert yard_a.reservation(rid)["status"] == "moved_away"
    assert len(yard_b.reservations()) == 1
    assert yard_b.inbound()[0]["status"] == "committed"


def test_destination_restart_between_reserve_and_commit(two_yards, monkeypatch) -> None:
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    # The reserve lands and the origin parks in processing; then the
    # destination process restarts.  Its hold must survive the restart.
    yard_a.flaky.lose_response_once_paths.add("/api/inbound/reserve")
    stuck = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert stuck.json()["status"] == "processing"

    _restart(yard_b, monkeypatch, yard_a.base_url, "yard-b")
    # The hold is still protecting the slot after a cold restart.
    assert yard_b.book_raw(pb, 45, 55, "intruder").status_code == 409

    import booking_harness

    booking_harness._TRANSPORTS[yard_b.base_url] = yard_a.flaky
    monkeypatch.setattr(
        __import__("yard.peering", fromlist=["httpx"]).httpx,
        "Client",
        booking_harness._flaky_client_factory,
    )
    retry = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert retry.json()["status"] == "succeeded", retry.text
    assert len(yard_b.reservations()) == 1


def test_origin_restart_after_unknown_outcome_with_no_remote_hold(two_yards, monkeypatch) -> None:
    """A pre-send failure created no remote hold; restart + retry still works."""
    yard_a, yard_b = two_yards
    pa, pb = yard_a.pile("a1"), yard_b.pile("b1")
    rid = yard_a.book(pa, 10, 30)["id"]

    yard_a.flaky.fail_once_paths.add("/api/inbound/reserve")
    stuck = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert stuck.json()["status"] == "processing"
    assert yard_b.inbound() == []  # nothing ever reached the destination

    _restart(yard_a, monkeypatch, yard_b.base_url, "yard-a")
    import booking_harness

    booking_harness._TRANSPORTS[yard_b.base_url] = yard_a.flaky
    monkeypatch.setattr(
        __import__("yard.peering", fromlist=["httpx"]).httpx,
        "Client",
        booking_harness._flaky_client_factory,
    )
    done = yard_a.transfer("req-1", rid, "yard-b", pb, 40, 60)
    assert done.json()["status"] == "succeeded"
    assert len(yard_b.inbound()) == 1
