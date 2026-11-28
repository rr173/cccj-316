"""Pilot work-right handoff across two independent stations over real HTTP.

Each station keeps its own SQLite file and the only channel between them is the
idempotent peer API.  These tests cover:

* the enable/holder model and the open-session gate at both stations;
* a full handoff, handing the right back, and the no-migration guarantees;
* open-vs-handoff and handoff-vs-handoff races having exactly one winner;
* lost requests/responses, blackouts and cold restarts never leaving both
  stations able to open, and the same handoff id always resuming the saga.
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from booking_harness import ServerThread, YardInstance  # noqa: E402

CUSTOMER = "fleet-pilot"


def _enable_on_both(yard_a: YardInstance, yard_b: YardInstance, customer: str = CUSTOMER) -> None:
    """Seed the pilot: A is the agreed initial holder, B enrolls as non-holder."""
    r = yard_a.enable_work_right(customer, "yard-a")
    assert r.status_code == 201, r.text
    r = yard_b.enable_work_right(customer, "yard-a")
    assert r.status_code == 201, r.text
    assert yard_a.work_right(customer)["holder_station_is_self"] is True
    assert yard_b.work_right(customer)["holder_station_is_self"] is False


# ---------------------------------------------------------------------------
# Enablement and the opening gate
# ---------------------------------------------------------------------------


def test_pilot_enablement_and_holder_view(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    ra = yard_a.work_right(CUSTOMER)
    rb = yard_b.work_right(CUSTOMER)
    assert ra["holder_station"] == "yard-a"
    assert ra["epoch"] == rb["epoch"] == 1
    assert ra["holder_station_is_self"] is True
    assert rb["holder_station_is_self"] is False

    # Re-enrolling an enrolled fleet is rejected, not silently re-seeded.
    dup = yard_a.enable_work_right(CUSTOMER, "yard-a")
    assert dup.status_code == 409
    assert dup.json()["error"] == "work_right_already_enabled"

    # The initial holder must be this station or a configured peer; an unknown
    # station is rejected rather than silently seeding authority.
    bad = yard_b.enable_work_right("other-fleet", "yard-zzz")
    assert bad.status_code == 422
    assert bad.json()["error"] == "initial_holder_unknown_station"


def test_only_holder_can_open_and_non_pilot_is_ungated(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    pa, ra = yard_a.prepaid_pile("a-pile", CUSTOMER)
    pb, rb = yard_b.prepaid_pile("b-pile", CUSTOMER)
    assert yard_a.topup(CUSTOMER, 1000).status_code == 200
    assert yard_b.topup(CUSTOMER, 1000).status_code == 200

    # Holder A can open against its own reservation and balance.
    opened_a = yard_a.open_session_raw(pa, ra)
    assert opened_a.status_code == 201, opened_a.text

    # Non-holder B has a reservation and enough balance but is refused.
    refused_b = yard_b.open_session_raw(pb, rb)
    assert refused_b.status_code == 409
    assert refused_b.json()["error"] == "work_right_not_held_here"

    # A fleet not in the pilot keeps the original flow at B untouched.
    pc, rc = yard_b.prepaid_pile("b-plain", "fleet-plain")
    assert yard_b.topup("fleet-plain", 500).status_code == 200
    plain = yard_b.open_session_raw(pc, rc, authorized_wh=200)
    assert plain.status_code == 201, plain.text


def test_unknown_fleet_handoff_is_rejected(two_yards) -> None:
    yard_a, yard_b = two_yards
    r = yard_a.work_handoff("h-1", "ghost-fleet", "yard-b")
    assert r.status_code == 404
    assert r.json()["error"] == "work_right_not_enabled"


# ---------------------------------------------------------------------------
# Full handoff lifecycle and no-migration guarantees
# ---------------------------------------------------------------------------


def test_full_handoff_then_hand_back(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    # A uses its right, then settles so no session is left open.
    pa, ra = yard_a.prepaid_pile("a-pile", CUSTOMER)
    assert yard_a.topup(CUSTOMER, 1000).status_code == 200
    sid = yard_a.open_session_raw(pa, ra).json()["session"]["id"]
    assert yard_a.settle_session(sid, 80).status_code == 200

    handoff = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert handoff.status_code == 200, handoff.text
    body = handoff.json()
    assert body["status"] == "succeeded"
    assert body["handoff"]["next_epoch"] == 2

    # The right moved; the old holder can no longer open, the new one can.
    # Each station's local row reflects its own authority: A now records the
    # nobody-marker while B records itself as holder.
    assert yard_a.work_right(CUSTOMER)["holder_station_is_self"] is False
    assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"
    assert yard_b.work_right(CUSTOMER)["holder_station_is_self"] is True
    assert yard_b.work_right(CUSTOMER)["epoch"] == 2

    pa2, ra2 = yard_a.prepaid_pile("a-pile-2", CUSTOMER)
    pb, rb = yard_b.prepaid_pile("b-pile", CUSTOMER)
    assert yard_b.topup(CUSTOMER, 2000).status_code == 200
    assert yard_a.open_session_raw(pa2, ra2).status_code == 409
    opened_b = yard_b.open_session_raw(pb, rb, authorized_wh=300)
    assert opened_b.status_code == 201, opened_b.text
    sid_b = opened_b.json()["session"]["id"]
    assert yard_b.settle_session(sid_b, 50).status_code == 200

    # Nothing migrated: A's history/balance stay at A; B's stay at B.
    a_sessions = yard_a.open_sessions(status="settled")
    b_sessions = yard_b.open_sessions(status="settled")
    assert len(a_sessions) == 1 and a_sessions[0]["id"] == sid
    assert len(b_sessions) == 1 and b_sessions[0]["id"] == sid_b
    a_acct = yard_a.http.get(
        f"/api/prepaid/accounts/by-customer/{CUSTOMER}"
    ).json()
    b_acct = yard_b.http.get(
        f"/api/prepaid/accounts/by-customer/{CUSTOMER}"
    ).json()
    assert a_acct["topup_wh"] == 1000 and a_acct["consumed_wh"] == 80
    assert b_acct["topup_wh"] == 2000 and b_acct["consumed_wh"] == 50

    # Hand the right back to A with a fresh id; epoch advances again.
    back = yard_b.work_handoff("h-2", CUSTOMER, "yard-a")
    assert back.status_code == 200, back.text
    assert back.json()["status"] == "succeeded"
    assert yard_a.work_right(CUSTOMER)["holder_station"] == "yard-a"
    assert yard_a.work_right(CUSTOMER)["epoch"] == 3
    assert yard_b.work_right(CUSTOMER)["holder_station_is_self"] is False

    # A can open again; B cannot.
    pa3, ra3 = yard_a.prepaid_pile("a-pile-3", CUSTOMER)
    assert yard_a.open_session_raw(pa3, ra3, authorized_wh=100).status_code == 201
    pb2, rb2 = yard_b.prepaid_pile("b-pile-2", CUSTOMER)
    assert yard_b.open_session_raw(pb2, rb2).status_code == 409


def test_handoff_refused_while_session_open(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    pa, ra = yard_a.prepaid_pile("a-pile", CUSTOMER)
    assert yard_a.topup(CUSTOMER, 1000).status_code == 200
    assert yard_a.open_session_raw(pa, ra).status_code == 201

    r = yard_a.work_handoff("h-blocked", CUSTOMER, "yard-b")
    assert r.status_code == 409
    assert r.json()["error"] == "open_session_blocks_handoff"
    # The right never moved and no inbound row was created.
    assert yard_a.work_right(CUSTOMER)["holder_station_is_self"] is True
    assert yard_b.inbound_work_handoffs() == []


def test_cannot_hand_off_a_right_you_do_not_hold(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    assert yard_a.work_handoff("h-1", CUSTOMER, "yard-b").json()["status"] == "succeeded"

    # B now holds it; A trying to hand it out again is refused.
    r = yard_a.work_handoff("h-2", CUSTOMER, "yard-b")
    assert r.status_code == 409
    assert r.json()["error"] == "work_right_not_held_here"


def test_handoff_id_cannot_change_content(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    assert yard_a.work_handoff("h-1", CUSTOMER, "yard-b").json()["status"] == "succeeded"

    # Reusing a terminal id with a different customer is a content conflict.
    r = yard_a.http.post(
        "/api/work-handoffs",
        json={"handoff_id": "h-1", "customer": "fleet-other", "destination_station": "yard-b"},
    )
    assert r.status_code == 409
    assert r.json()["error"] == "work_handoff_id_conflict"

    # An unconfigured destination is rejected before any saga row is written.
    r2 = yard_a.http.post(
        "/api/work-handoffs",
        json={"handoff_id": "h-9", "customer": CUSTOMER, "destination_station": "yard-c"},
    )
    assert r2.status_code == 404
    assert r2.json()["error"] == "unknown_station"


# ---------------------------------------------------------------------------
# Races: open vs handoff, and two concurrent handoffs
# ---------------------------------------------------------------------------


def test_open_vs_handoff_race_has_single_winner(two_yards) -> None:
    """A session open and a handoff started together cannot both establish.

    Both run in serialised BEGIN IMMEDIATE transactions on separate
    connections.  Whichever commits first wins; the loser sees the revoked
    right (holder == nobody) and is refused.  At the end exactly one side holds
    the right and there is at most one new open session.
    """
    from concurrent.futures import ThreadPoolExecutor

    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    pa, ra = yard_a.prepaid_pile("a-pile", CUSTOMER)
    assert yard_a.topup(CUSTOMER, 1000).status_code == 200

    def do_open() -> int:
        return yard_a.open_session_raw(pa, ra).status_code

    def do_handoff() -> int:
        return yard_a.work_handoff("h-race", CUSTOMER, "yard-b").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        open_fut = pool.submit(do_open)
        handoff_fut = pool.submit(do_handoff)
        open_status = open_fut.result()
        handoff_status = handoff_fut.result()

    # The open either wins before the revoke (201) or loses to it (409).
    assert open_status in (201, 409)
    # If the open won first, the handoff is then refused because a session is
    # open; otherwise it runs and reports 200.  They can never both fail.
    assert handoff_status in (200, 409)
    assert not (open_status == 409 and handoff_status == 409)

    if open_status == 201:
        # Open won first: the handoff was blocked before any saga row by the
        # open session, so no handoff record exists and A keeps the right.
        listing = yard_a.http.get(
            "/api/work-handoffs", params={"customer": CUSTOMER}
        ).json()["handoffs"]
        assert listing == []
        assert yard_a.work_right(CUSTOMER)["holder_station"] == "yard-a"
        assert len(yard_a.open_sessions()) == 1
    else:
        # Handoff won: the right is at B and A holds no open session.
        final = yard_a.get_work_handoff("h-race")
        assert final["status"] == "succeeded"
        assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"
        assert yard_a.open_sessions() == []

    # The fundamental invariant: never both holders.
    a_holder = yard_a.work_right(CUSTOMER)["holder_station_is_self"]
    b_holder = yard_b.work_right(CUSTOMER)["holder_station_is_self"]
    assert (a_holder, b_holder) in {(True, False), (False, True)}


def test_two_concurrent_handoffs_only_one_establishes(two_yards) -> None:
    from concurrent.futures import ThreadPoolExecutor

    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    def handoff(hid: str) -> int:
        return yard_a.work_handoff(hid, CUSTOMER, "yard-b").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(handoff, ["h-a", "h-b"]))

    # One saga establishes; the other is rejected as an in-flight conflict
    # before it can write any saga row.
    assert sorted(results) == [200, 409]
    handoffs = yard_a.http.get(
        "/api/work-handoffs", params={"customer": CUSTOMER}
    ).json()["handoffs"]
    assert len(handoffs) == 1
    assert handoffs[0]["status"] == "succeeded"
    assert handoffs[0]["handoff_id"] in ("h-a", "h-b")
    assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"


# ---------------------------------------------------------------------------
# Lost messages, blackouts and idempotent recovery
# ---------------------------------------------------------------------------


def test_response_lost_after_acquire_resumes_with_same_id(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    # Destination records the acquire and commits it, then the response is lost.
    yard_a.flaky.lose_response_once_paths.add("/api/inbound/work-handoffs/acquire")
    stuck = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert stuck.json()["status"] == "processing"

    # While processing, neither station may open.
    pa, ra = yard_a.prepaid_pile("a-now", CUSTOMER)
    pb, rb = yard_b.prepaid_pile("b-now", CUSTOMER)
    yard_a.topup(CUSTOMER, 1000)
    yard_b.topup(CUSTOMER, 1000)
    assert yard_a.open_session_raw(pa, ra).status_code == 409
    assert yard_b.open_session_raw(pb, rb).status_code == 409
    # A's holder row is the nobody-marker.
    assert yard_a.work_right(CUSTOMER)["holder_station"] == ""

    # The destination kept its durable acquired row across the lost response.
    inbound = yard_b.inbound_work_handoffs()
    assert len(inbound) == 1 and inbound[0]["status"] == "acquired"

    # Re-driving the SAME id resumes and finishes; the id is not replaced.
    resumed = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "succeeded"
    assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"
    assert yard_b.inbound_work_handoffs()[0]["status"] == "committed"

    # Now B can open; A still cannot.
    assert yard_b.open_session_raw(pb, rb).status_code == 201
    assert yard_a.open_session_raw(pa, ra).status_code == 409


def test_blackout_before_acquire_keeps_right_with_nobody_then_recovers(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    # The acquire never reaches B (blackout).  A has already revoked its right.
    yard_a.flaky.blackout_paths.add("/api/inbound/work-handoffs/acquire")
    stuck = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert stuck.status_code == 200
    assert stuck.json()["status"] == "processing"
    assert yard_b.inbound_work_handoffs() == []
    # Crucially A must NOT silently take the right back.
    assert yard_a.work_right(CUSTOMER)["holder_station"] == ""

    yard_a.flaky.blackout_paths.discard("/api/inbound/work-handoffs/acquire")
    resumed = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert resumed.json()["status"] == "succeeded"
    assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"


def test_response_lost_after_commit_resumes_idempotently(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    # The commit lands (B becomes holder) but the response is lost.
    yard_a.flaky.lose_response_once_paths.add("/api/inbound/work-handoffs/commit")
    stuck = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert stuck.json()["status"] == "processing"
    assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"

    # Re-driving the same id replays the commit and completes the origin saga.
    resumed = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert resumed.json()["status"] == "succeeded"
    assert yard_a.get_work_handoff("h-1")["status"] == "succeeded"
    # Only one inbound row, committed once.
    inbound = yard_b.inbound_work_handoffs()
    assert len(inbound) == 1 and inbound[0]["status"] == "committed"


def test_stale_redelivery_cannot_undo_a_completed_handoff(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    # h-1 moves the right A -> B (epoch 2); h-2 hands it back B -> A (epoch 3).
    assert yard_a.work_handoff("h-1", CUSTOMER, "yard-b").json()["status"] == "succeeded"
    assert yard_b.work_handoff("h-2", CUSTOMER, "yard-a").json()["status"] == "succeeded"
    assert yard_a.work_right(CUSTOMER)["epoch"] == 3

    # A handoff message that targets an epoch the fleet has already advanced
    # past is stale and must be rejected, even under a fresh handoff id: a
    # redelivered/forged old-generation packet can never create competing state.
    stale = yard_b.http.post(
        "/api/inbound/work-handoffs/acquire",
        json={
            "origin_station": "yard-a",
            "handoff_id": "h-stale",
            "customer": CUSTOMER,
            "next_epoch": 2,
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"] == "stale_handoff_epoch"
    # No inbound row was created and the current right is untouched.
    assert all(
        h["handoff_id"] != "h-stale" for h in yard_b.inbound_work_handoffs()
    )
    assert yard_a.work_right(CUSTOMER)["holder_station"] == "yard-a"


def test_duplicate_acquire_with_different_content_is_conflict(two_yards) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    yard_a.flaky.lose_response_once_paths.add("/api/inbound/work-handoffs/acquire")
    stuck = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert stuck.json()["status"] == "processing"

    # Re-send the same saga key but lie about the epoch.
    bad = yard_b.http.post(
        "/api/inbound/work-handoffs/acquire",
        json={
            "origin_station": "yard-a",
            "handoff_id": "h-1",
            "customer": CUSTOMER,
            "next_epoch": 99,
        },
    )
    assert bad.status_code == 409
    assert bad.json()["error"] == "inbound_handoff_conflict"
    # The legitimate retry still completes.
    assert yard_a.work_handoff("h-1", CUSTOMER, "yard-b").json()["status"] == "succeeded"


def test_definite_acquire_rejection_aborts_and_restores_right(two_yards) -> None:
    """A 4xx at acquire (fleet not enrolled on the destination) rolls back:
    the origin's revoked right is restored at the same epoch and the saga ends
    aborted, with nobody left holding a dangling right."""
    yard_a, yard_b = two_yards
    # Enroll only on A; B has never heard of this fleet.
    assert yard_a.enable_work_right(CUSTOMER, "yard-a").status_code == 201

    r = yard_a.work_handoff("h-reject", CUSTOMER, "yard-b")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "aborted"
    assert body["handoff"]["failure_code"] == "work_handoff_aborted"

    # The right came back to A at the original epoch and A can open again.
    right = yard_a.work_right(CUSTOMER)
    assert right["holder_station"] == "yard-a" and right["epoch"] == 1
    pa, ra = yard_a.prepaid_pile("a-pile", CUSTOMER)
    assert yard_a.topup(CUSTOMER, 500).status_code == 200
    assert yard_a.open_session_raw(pa, ra).status_code == 201
    # The destination never created an inbound row.
    assert yard_b.inbound_work_handoffs() == []


def test_both_stations_refuse_to_open_while_handoff_in_flight(two_yards) -> None:
    """The cross-station invariant: a mid-flight handoff never has two holders.

    Even if both stations race to open a session the instant the saga is
    processing, the origin (revoked) and the destination (only an acquired,
    not-yet-committed inbound row) must both be refused.
    """
    from concurrent.futures import ThreadPoolExecutor

    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    pa, ra = yard_a.prepaid_pile("a-pile", CUSTOMER)
    pb, rb = yard_b.prepaid_pile("b-pile", CUSTOMER)
    yard_a.topup(CUSTOMER, 1000)
    yard_b.topup(CUSTOMER, 1000)

    yard_a.flaky.lose_response_once_paths.add("/api/inbound/work-handoffs/acquire")
    stuck = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert stuck.json()["status"] == "processing"

    with ThreadPoolExecutor(max_workers=2) as pool:
        a_fut = pool.submit(lambda: yard_a.open_session_raw(pa, ra).status_code)
        b_fut = pool.submit(lambda: yard_b.open_session_raw(pb, rb).status_code)
        assert a_fut.result() == 409
        assert b_fut.result() == 409

    # Recovery still hands the right to exactly one station.
    assert yard_a.work_handoff("h-1", CUSTOMER, "yard-b").json()["status"] == "succeeded"
    assert (
        yard_a.work_right(CUSTOMER)["holder_station_is_self"],
        yard_b.work_right(CUSTOMER)["holder_station_is_self"],
    ) == (False, True)


def test_other_business_continues_during_blackout(two_yards) -> None:
    """A link outage with no handoff in flight must not stop local work."""
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)
    yard_a.flaky.blackout_paths.add("/api/inbound/work-handoffs/acquire")

    # Non-pilot fleet at A keeps booking and opening sessions with the peer down.
    pa, ra = yard_a.prepaid_pile("a-plain", "fleet-plain")
    assert yard_a.topup("fleet-plain", 500).status_code == 200
    assert yard_a.open_session_raw(pa, ra, authorized_wh=100).status_code == 201

    # The pilot holder A can also keep opening/settling locally with no peer.
    pp, rp = yard_a.prepaid_pile("a-pilot", CUSTOMER)
    assert yard_a.topup(CUSTOMER, 500).status_code == 200
    sid = yard_a.open_session_raw(pp, rp, authorized_wh=100).json()["session"]["id"]
    assert yard_a.settle_session(sid, 40).status_code == 200
    # And can open again after settling (one crew, sequential sessions).
    pp2, rp2 = yard_a.prepaid_pile("a-pilot-2", CUSTOMER)
    assert yard_a.open_session_raw(pp2, rp2, authorized_wh=50).status_code == 201


# ---------------------------------------------------------------------------
# Cold restarts
# ---------------------------------------------------------------------------


def _restart(yard: YardInstance, monkeypatch, other_url: str, station_id: str) -> None:
    yard.server.stop()
    other = "yard-b" if station_id == "yard-a" else "yard-a"
    app = create_app_workright(
        str(yard.db_path), station_id=station_id, peers={other: other_url}
    )
    server = ServerThread(app, int(yard.base_url.rsplit(":", 1)[1]))
    server.start()
    yard.server = server
    yard.http.close()
    yard.http = httpx.Client(base_url=yard.base_url, timeout=10.0)


def create_app_workright(db_path: str, *, station_id: str, peers: dict[str, str]):
    from yard.api import create_app

    return create_app(db_path, default_cap_w=1000, station_id=station_id, peers=peers)


def _reinstall_flaky(yard: YardInstance, other_url: str, monkeypatch) -> None:
    import booking_harness
    from yard import peering

    booking_harness._TRANSPORTS[other_url] = yard.flaky
    monkeypatch.setattr(
        peering.httpx, "Client", booking_harness._flaky_client_factory
    )


def test_origin_restart_mid_handoff_resumes(two_yards, monkeypatch) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    yard_a.flaky.lose_response_once_paths.add("/api/inbound/work-handoffs/acquire")
    stuck = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert stuck.json()["status"] == "processing"

    _restart(yard_a, monkeypatch, yard_b.base_url, "yard-a")
    _reinstall_flaky(yard_a, yard_b.base_url, monkeypatch)

    # The revoked right survived the cold restart (still nobody-held).
    assert yard_a.work_right(CUSTOMER)["holder_station"] == ""
    resumed = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert resumed.json()["status"] == "succeeded"
    assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"


def test_destination_restart_between_acquire_and_commit(two_yards, monkeypatch) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    yard_a.flaky.lose_response_once_paths.add("/api/inbound/work-handoffs/acquire")
    stuck = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert stuck.json()["status"] == "processing"
    assert yard_b.inbound_work_handoffs()[0]["status"] == "acquired"

    _restart(yard_b, monkeypatch, yard_a.base_url, "yard-b")
    _reinstall_flaky(yard_a, yard_b.base_url, monkeypatch)

    # The acquired inbound row survives the destination restart.
    assert yard_b.inbound_work_handoffs()[0]["status"] == "acquired"
    resumed = yard_a.work_handoff("h-1", CUSTOMER, "yard-b")
    assert resumed.json()["status"] == "succeeded"
    assert yard_b.work_right(CUSTOMER)["holder_station"] == "yard-b"


def test_restart_with_no_handoff_holder_keeps_working_locally(two_yards, monkeypatch) -> None:
    yard_a, yard_b = two_yards
    _enable_on_both(yard_a, yard_b)

    # Restart the holder while nothing is in flight.
    _restart(yard_a, monkeypatch, yard_b.base_url, "yard-a")
    assert yard_a.work_right(CUSTOMER)["holder_station"] == "yard-a"

    pa, ra = yard_a.prepaid_pile("a-pile", CUSTOMER)
    assert yard_a.topup(CUSTOMER, 1000).status_code == 200
    assert yard_a.open_session_raw(pa, ra).status_code == 201
    # B still cannot open after its own restart.
    _restart(yard_b, monkeypatch, yard_a.base_url, "yard-b")
    pb, rb = yard_b.prepaid_pile("b-pile", CUSTOMER)
    assert yard_b.topup(CUSTOMER, 1000).status_code == 200
    assert yard_b.open_session_raw(pb, rb).status_code == 409
