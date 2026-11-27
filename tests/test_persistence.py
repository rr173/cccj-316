"""Restart behaviour: an outstanding command survives, receipts still match it."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import Yard
from yard.api import create_app


def test_pending_command_survives_restart_and_receipt_still_applies(db_path: str) -> None:
    app = create_app(db_path, default_cap_w=1000)
    with TestClient(app) as client:
        yard = Yard(client)
        pile = yard.pile()
        vehicle = yard.vehicle(pile, "A", 0, 500)
        yard.submit({vehicle: 400})
        command_id = yard.send_ok(pile)["command"]["id"]
        yard.receipt_ok(command_id, "unknown")
        assert yard.state()["pending_command_count"] == 1

    # -- restart -----------------------------------------------------------
    app2 = create_app(db_path, default_cap_w=1000)
    with TestClient(app2) as client:
        yard = Yard(client)
        state = yard.state()
        assert state["pending_command_count"] == 1
        assert state["occupation_w"] == 400  # quota still held by the command
        assert state["in_flight_w"] == 400

        view = yard.vehicle_view(vehicle)
        assert view["pending_command_id"] == command_id
        assert view["confirmed_w"] == 0
        assert view["target_w"] == 400
        assert view["lead_reason"] == "awaiting_receipt"

        # No automatic retry and no second command on that pile.
        assert yard.send(pile).status_code == 409

        # The explicit receipt for the original command is still honoured.
        outcome = yard.receipt_ok(command_id, "success")
        assert outcome["status"] == "confirmed"
        assert yard.vehicle_view(vehicle)["confirmed_w"] == 400
        assert yard.state()["occupation_w"] == 400

        # And a duplicate of it is stale.
        assert yard.receipt_ok(command_id, "success")["status"] == "stale"


def test_confirmed_power_and_targets_survive_restart(db_path: str) -> None:
    app = create_app(db_path, default_cap_w=1000)
    with TestClient(app) as client:
        yard = Yard(client)
        pile = yard.pile()
        vehicle = yard.vehicle(pile, "A", 100, 500)
        yard.submit({vehicle: 300})
        command_id = yard.send_ok(pile)["command"]["id"]
        yard.receipt_ok(command_id, "success")
        yard.set_target(vehicle, 450)
        yard.set_cap(800)

    app2 = create_app(db_path, default_cap_w=5)
    with TestClient(app2) as client:
        yard = Yard(client)
        state = yard.state()
        # The restart does not reseed the cap from the constructor default.
        assert state["cap_w"] == 800
        assert state["confirmed_w"] == 300
        assert state["target_sum_w"] == 450
        view = yard.vehicle_view(vehicle)
        assert (view["target_w"], view["confirmed_w"]) == (450, 300)
        assert view["lead_reason"] == "ready_to_dispatch"


def test_failed_command_stays_closed_after_restart(db_path: str) -> None:
    app = create_app(db_path, default_cap_w=1000)
    with TestClient(app) as client:
        yard = Yard(client)
        pile = yard.pile()
        vehicle = yard.vehicle(pile, "A", 0, 500)
        yard.submit({vehicle: 400})
        command_id = yard.send_ok(pile)["command"]["id"]
        yard.receipt_ok(command_id, "failure")

    app2 = create_app(db_path, default_cap_w=1000)
    with TestClient(app2) as client:
        yard = Yard(client)
        assert yard.state()["pending_command_count"] == 0
        view = yard.vehicle_view(vehicle)
        assert view["confirmed_w"] == 0
        assert view["target_w"] == 400
        # A late success for the closed command must not resurrect it.
        assert yard.receipt_ok(command_id, "success")["status"] == "stale"
        assert yard.vehicle_view(vehicle)["confirmed_w"] == 0
