"""Restart durability for prepaid state.

Every prepaid fact lives in SQLite, so an open session (with its authorization
hold), reported readings, settlements, corrections and idempotency keys all
survive a full process restart; the derived account figures recompute to the
same values and the same rules keep being enforced.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import Yard
from yard.api import create_app


def test_open_session_authorization_hold_survives_restart(db_path: str) -> None:
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        pile = yard.pile()
        yard.vehicle(pile, "car", 0, 500)
        reservation = yard.book_checkin(pile)
        yard.enable_prepaid(pile)
        yard.topup("fleet-1", 1000)
        sid = yard.open_session(pile, reservation["id"], 300, 100).json()[
            "session"
        ]["id"]
        yard.reading(sid, 250)
        # Give the vehicle a positive goal so the prepaid gate has work to do.
        vehicle = yard.pile_view(pile)["vehicle_id"]
        yard.submit({vehicle: 200})

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        account = yard.account("fleet-1")
        assert account["topup_wh"] == 1000
        assert account["reserved_wh"] == 300
        assert account["available_wh"] == 700
        session = yard.session(sid)
        assert session["status"] == "open"
        assert session["last_reading_wh"] == 250
        assert session["used_wh"] == 150
        # A backwards reading is still rejected after the restart.
        assert yard.reading(sid, 249).status_code == 409
        # And the dispatch gate still enforces the session reference.
        assert yard.send(pile).status_code == 409
        assert yard.send_with_session(pile, sid).status_code == 201


def test_full_settlement_and_correction_survive_restart(db_path: str) -> None:
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        pile = yard.pile()
        vehicle = yard.vehicle(pile, "car", 0, 500)
        reservation = yard.book_checkin(pile)
        yard.enable_prepaid(pile)
        yard.topup("fleet-1", 1000)
        sid = yard.open_session(pile, reservation["id"], 300, 0).json()[
            "session"
        ]["id"]
        yard.submit({vehicle: 200})
        yard.receipt_ok(
            yard.send_with_session(pile, sid).json()["command"]["id"], "success"
        )
        yard.reading(sid, 350)
        yard.confirm_zero(pile)
        yard.settle(sid, 350)
        # A valid correction stays at or above the 350 Wh settlement floor.
        yard.correct(sid, 1, 360)

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        versions = yard.settlements(sid)
        assert [v["version"] for v in versions] == [1, 2]
        assert [v["kind"] for v in versions] == ["settlement", "correction"]
        session = yard.session(sid)
        assert session["status"] == "settled"
        assert session["current_consumed_wh"] == 360
        account = yard.account("fleet-1")
        assert account["consumed_wh"] == 360
        assert account["reserved_wh"] == 0
        assert account["available_wh"] == 640
        # The superseded version cannot be re-corrected after the restart.
        stale = yard.correct(sid, 1, 355)
        assert stale.status_code == 409
        assert stale.json()["error"] == "settlement_version_superseded"


def test_prepaid_flag_survives_restart_and_blocks_dispatch_without_session(
    db_path: str,
) -> None:
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        pile = yard.pile()
        yard.vehicle(pile, "car", 0, 500)
        yard.enable_prepaid(pile)
        assert yard.pile_view(pile)["prepaid_enabled"] is True

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        assert yard.pile_view(pile)["prepaid_enabled"] is True
        vehicle = yard.pile_view(pile)["vehicle_id"]
        yard.submit({vehicle: 100})
        refused = yard.send(pile)
        assert refused.status_code == 409
        assert refused.json()["error"] == "prepaid_session_required"


def test_debt_blocks_new_sessions_after_restart_until_topped_up(
    db_path: str,
) -> None:
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        pile = yard.pile()
        vehicle = yard.vehicle(pile, "car", 0, 500)
        reservation = yard.book_checkin(pile)
        yard.enable_prepaid(pile)
        yard.topup("fleet-1", 100)
        sid = yard.open_session(pile, reservation["id"], 100, 0).json()[
            "session"
        ]["id"]
        yard.submit({vehicle: 100})
        yard.receipt_ok(
            yard.send_with_session(pile, sid).json()["command"]["id"], "success"
        )
        yard.reading(sid, 150)
        yard.confirm_zero(pile)
        yard.settle(sid, 150)  # 50 Wh debt
        next_res = yard.book_checkin(pile, "fleet-1", start=60, end=120)

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        yard = Yard(client)
        assert yard.account("fleet-1")["debt_wh"] == 50
        blocked = yard.open_session(pile, next_res["id"], 10, 150)
        assert blocked.status_code == 409
        yard.topup("fleet-1", 50)  # clear exactly the debt; nothing usable left
        assert yard.account("fleet-1")["available_wh"] == 0
        assert yard.open_session(pile, next_res["id"], 10, 150).status_code == 409
        # Authorization must be a positive integer.
        assert yard.open_session(pile, next_res["id"], 0, 150).status_code == 422
        yard.topup("fleet-1", 10)
        assert yard.open_session(pile, next_res["id"], 10, 150).status_code == 201
