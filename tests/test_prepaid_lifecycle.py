"""Fleet prepaid energy: enablement, top-ups, sessions, readings, settlement.

Covers the happy path and the single-request rule conflicts.  Cross-request
idempotency, concurrency, restart and original-business regression live in
their own modules.
"""

from __future__ import annotations

import pytest

from tests.conftest import Yard


def _prepaid_pile(yard: Yard, customer: str = "fleet-1") -> tuple[int, int, int]:
    """A prepaid-enabled pile with a connected vehicle and a checked-in booking."""
    pile = yard.pile()
    vehicle = yard.vehicle(pile, "car", 0, 500)
    reservation = yard.book_checkin(pile, customer)
    assert yard.enable_prepaid(pile).status_code == 200
    return pile, vehicle, reservation["id"]


def test_pile_view_exposes_prepaid_flag(yard: Yard) -> None:
    pile = yard.pile()
    assert yard.pile_view(pile)["prepaid_enabled"] is False
    assert yard.enable_prepaid(pile).status_code == 200
    assert yard.pile_view(pile)["prepaid_enabled"] is True


def test_enable_requires_zero_confirmed_power_and_no_pending_command(yard: Yard) -> None:
    pile, vehicle = yard.pile(), None
    vid = yard.vehicle(pile, "car", 0, 500)
    yard.submit({vid: 300})
    command_id = yard.send_ok(pile)["command"]["id"]
    # An outstanding command blocks enablement.
    busy = yard.enable_prepaid(pile)
    assert busy.status_code == 409
    assert busy.json()["error"] == "pile_busy"
    yard.receipt_ok(command_id, "success")  # confirmed power now 300 W
    # Confirmed power above zero blocks enablement even with no pending command.
    hot = yard.enable_prepaid(pile)
    assert hot.status_code == 409
    assert hot.json()["error"] == "pile_not_idle"
    assert hot.json()["confirmed_w"] == 300
    # Bring the pile back to zero and it enables.
    yard.confirm_zero(pile)
    assert yard.enable_prepaid(pile).status_code == 200


def test_enable_on_unknown_pile_is_404(yard: Yard) -> None:
    assert yard.enable_prepaid(9999).status_code == 404


def test_topup_creates_account_and_credits_positive_integer_wh(yard: Yard) -> None:
    r = yard.topup("fleet-1", 500)
    assert r.status_code == 200, r.text
    account = r.json()["account"]
    assert account["topup_wh"] == 500
    assert account["available_wh"] == 500
    assert account["reserved_wh"] == 0
    assert account["consumed_wh"] == 0
    assert account["debt_wh"] == 0

    second = yard.topup("fleet-1", 250)
    assert second.json()["account"]["topup_wh"] == 750
    assert second.json()["account"]["available_wh"] == 750


@pytest.mark.parametrize("bad", [0, -10, 12.5, "100", True])
def test_topup_rejects_non_positive_or_non_integer_wh(yard: Yard, bad) -> None:
    r = yard.client.post("/api/prepaid/topups", json={"customer": "fleet-1", "amount_wh": bad})
    assert r.status_code == 422
    assert yard.client.get("/api/prepaid/accounts").json()["accounts"] == []


def test_open_session_reserves_authorization_and_releases_nothing_until_settled(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)

    opened = yard.open_session(pile, reservation, 300, 100)
    assert opened.status_code == 201, opened.text
    body = opened.json()
    assert body["replayed"] is False
    session = body["session"]
    assert session["status"] == "open"
    assert session["authorized_wh"] == 300
    assert session["start_reading_wh"] == 100
    assert session["last_reading_wh"] == 100
    assert session["used_wh"] == 0
    assert session["remaining_wh"] == 300
    account = body["account"]
    assert account["reserved_wh"] == 300
    assert account["available_wh"] == 700

    # The same fleet opening on a second pile cannot double-spend the reserve.
    pile2 = yard.pile()
    yard.vehicle(pile2, "car2", 0, 500)
    reservation2 = yard.book_checkin(pile2, "fleet-1", start=60, end=120)
    assert yard.enable_prepaid(pile2).status_code == 200
    too_big = yard.open_session(pile2, reservation2["id"], 800, 0)
    assert too_big.status_code == 409
    assert too_big.json()["error"] == "insufficient_available_wh"
    # Exactly the remaining balance fits.
    ok = yard.open_session(pile2, reservation2["id"], 700, 0)
    assert ok.status_code == 201
    assert ok.json()["account"]["available_wh"] == 0
    assert ok.json()["account"]["reserved_wh"] == 1000


def test_open_session_requires_checked_in_reservation_on_this_pile(yard: Yard) -> None:
    pile = yard.pile()
    yard.vehicle(pile, "car", 0, 500)
    yard.enable_prepaid(pile)
    yard.topup("fleet-1", 1000)
    # A booked-but-not-checked-in reservation cannot open a session.
    booked = yard.client.post(
        "/api/reservations",
        json={"pile_id": pile, "customer": "fleet-1", "start_min": 0, "end_min": 60},
    ).json()
    r = yard.open_session(pile, booked["id"], 100, 0)
    assert r.status_code == 409
    assert r.json()["error"] == "reservation_not_checked_in"
    # A reservation belonging to another pile is rejected.
    other = yard.pile()
    other_res = yard.book_checkin(other, "fleet-1")
    wrong = yard.open_session(pile, other_res["id"], 100, 0)
    assert wrong.status_code == 409
    assert wrong.json()["error"] == "reservation_wrong_pile"


def test_open_session_requires_an_existing_fleet_account(yard: Yard) -> None:
    pile, _vehicle, reservation = _prepaid_pile(yard, customer="ghost-fleet")
    r = yard.open_session(pile, reservation, 100, 0)
    assert r.status_code == 404
    assert r.json()["error"] == "not_found"


def test_open_session_requires_idle_pile(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    # Open a session so a positive command is legal, then leave it outstanding.
    sid = yard.open_session(pile, reservation, 100, 0).json()["session"]["id"]
    yard.submit({vehicle: 200})
    yard.send_with_session(pile, sid)  # pending command, no receipt
    # A second reservation cannot open while the pile is busy.
    second = yard.book_checkin(pile, "fleet-1", start=60, end=120)
    r = yard.open_session(pile, second["id"], 50, 0)
    assert r.status_code == 409
    assert r.json()["error"] == "pile_busy"


def test_one_session_per_reservation_and_one_open_session_per_pile(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    assert yard.open_session(pile, reservation, 100, 0).status_code == 201
    # Same reservation cannot open twice.
    dup = yard.open_session(pile, reservation, 50, 0)
    assert dup.status_code == 409
    assert dup.json()["error"] == "reservation_session_exists"
    # Another checked-in reservation on the same pile is blocked while open.
    second = yard.book_checkin(pile, "fleet-1", start=60, end=120)
    busy = yard.open_session(pile, second["id"], 50, 0)
    assert busy.status_code == 409


def test_open_session_on_non_enabled_pile_is_refused(yard: Yard) -> None:
    pile = yard.pile()
    yard.vehicle(pile, "car", 0, 500)
    reservation = yard.book_checkin(pile)
    yard.topup("fleet-1", 1000)
    r = yard.open_session(pile, reservation["id"], 100, 0)
    assert r.status_code == 409
    assert r.json()["error"] == "prepaid_not_enabled"


def test_readings_are_monotonic_and_accepted_past_the_authorization(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 100).json()["session"]["id"]

    ok = yard.reading(sid, 250)
    assert ok.status_code == 200
    assert ok.json()["session"]["last_reading_wh"] == 250
    assert ok.json()["session"]["used_wh"] == 150
    # An equal reading is allowed (no movement), a lower one is not.
    assert yard.reading(sid, 250).status_code == 200
    back = yard.reading(sid, 249)
    assert back.status_code == 409
    assert back.json()["error"] == "reading_went_backwards"
    # Readings at and beyond the authorization are still recorded.
    at = yard.reading(sid, 400)  # used 300 == authorized
    assert at.status_code == 200
    over = yard.reading(sid, 460)  # used 360 > authorized 300
    assert over.status_code == 200
    assert over.json()["session"]["remaining_wh"] == -60


def test_reading_on_settled_session_is_refused(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    assert yard.settle(sid, 120).status_code == 200
    r = yard.reading(sid, 130)
    assert r.status_code == 409
    assert r.json()["error"] == "session_not_open"


def test_positive_dispatch_requires_the_open_session_and_respects_authorization(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    yard.submit({vehicle: 200})

    # No session reference on a prepaid pile: refused even though target fits.
    no_session = yard.send(pile)
    assert no_session.status_code == 409
    assert no_session.json()["error"] == "prepaid_session_required"
    # A wrong/foreign/settled session id is refused too.
    foreign = yard.client.post(
        f"/api/piles/{pile}/commands", json={"session_id": 9999}
    )
    assert foreign.status_code == 404
    # Naming the real open session dispatches normally (cap rules still apply).
    assert yard.send_with_session(pile, sid).status_code == 201
    yard.receipt_ok(yard.pile_view(pile)["pending_command_id"], "success")
    yard.reading(sid, 300)  # used reaches the authorization
    blocked = yard.send_with_session(pile, sid)
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "prepaid_authorization_exhausted"
    # Zero power still flows so the pile can be shut down.
    yard.set_target(vehicle, 0)
    assert yard.send(pile).status_code == 201


def test_settlement_releases_reservation_and_books_full_usage_without_truncation(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 100).json()["session"]["id"]
    yard.submit({vehicle: 200})
    yard.receipt_ok(yard.send_with_session(pile, sid).json()["command"]["id"], "success")
    yard.reading(sid, 400)  # used 300, at the limit
    yard.confirm_zero(pile)

    before = yard.state()["version"]
    settled = yard.settle(sid, 450)  # consumed 350 > authorized 300
    assert settled.status_code == 200, settled.text
    payload = settled.json()
    assert payload["settlement"]["version"] == 1
    assert payload["settlement"]["kind"] == "settlement"
    assert payload["settlement"]["consumed_wh"] == 350  # not clipped to 300
    account = payload["account"]
    assert account["reserved_wh"] == 0
    assert account["consumed_wh"] == 350
    assert account["available_wh"] == 650
    assert account["debt_wh"] == 0
    assert payload["session"]["status"] == "settled"
    assert payload["session"]["current_consumed_wh"] == 350
    assert yard.state()["version"] > before


def test_settlement_requires_idle_pile_and_a_final_reading_not_below_floor(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 100).json()["session"]["id"]
    yard.submit({vehicle: 200})
    yard.receipt_ok(yard.send_with_session(pile, sid).json()["command"]["id"], "success")
    yard.reading(sid, 300)  # floor becomes 300

    # Still confirming 200 W: settlement is refused and nothing is settled.
    busy = yard.settle(sid, 320)
    assert busy.status_code == 409
    assert busy.json()["error"] == "pile_not_idle"
    yard.confirm_zero(pile)
    # A final reading below the last accepted process reading is refused.
    low = yard.settle(sid, 299)
    assert low.status_code == 409
    assert low.json()["error"] == "end_reading_below_floor"
    assert low.json()["floor_wh"] == 300
    # Equal to the floor is acceptable.
    assert yard.settle(sid, 300).status_code == 200


def test_settlement_floor_defaults_to_start_reading_without_process_readings(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 100).json()["session"]["id"]
    bad = yard.settle(sid, 99)
    assert bad.status_code == 409
    assert bad.json()["floor_wh"] == 100
    assert yard.settle(sid, 100).status_code == 200  # zero Wh used is legal


def test_over_usage_creates_debt_that_top_ups_clear_before_new_sessions(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 100)
    sid = yard.open_session(pile, reservation, 100, 0).json()["session"]["id"]
    yard.submit({vehicle: 100})
    yard.receipt_ok(yard.send_with_session(pile, sid).json()["command"]["id"], "success")
    yard.reading(sid, 150)
    yard.confirm_zero(pile)
    settled = yard.settle(sid, 150)
    assert settled.json()["account"]["available_wh"] == -50
    assert settled.json()["account"]["debt_wh"] == 50

    next_res = yard.book_checkin(pile, "fleet-1", start=60, end=120)
    blocked = yard.open_session(pile, next_res["id"], 10, 150)
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "insufficient_available_wh"

    # A top-up first clears the 50 Wh debt; 60 deposited leaves 10 available.
    topped = yard.topup("fleet-1", 60)
    assert topped.json()["account"]["debt_wh"] == 0
    assert topped.json()["account"]["available_wh"] == 10
    assert yard.open_session(pile, next_res["id"], 10, 150).status_code == 201


def test_correction_adds_a_version_and_returns_only_the_delta_to_the_account(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 100).json()["session"]["id"]
    yard.reading(sid, 400)  # floor 400
    settled = yard.settle(sid, 450)  # consumed 350
    assert settled.json()["account"]["available_wh"] == 650

    # Correct down to 430 (consumed 330): 20 Wh return to the fleet.
    corrected = yard.correct(sid, version=1, end_reading_wh=430)
    assert corrected.status_code == 200, corrected.text
    out = corrected.json()
    assert out["settlement"]["version"] == 2
    assert out["settlement"]["kind"] == "correction"
    assert out["settlement"]["consumed_wh"] == 330
    assert out["account"]["consumed_wh"] == 330  # latest version supersedes, not stacks
    assert out["account"]["available_wh"] == 670
    assert out["session"]["current_consumed_wh"] == 330

    # Original row and reading trail are retained.
    versions = yard.settlements(sid)
    assert [v["version"] for v in versions] == [1, 2]
    assert versions[0]["consumed_wh"] == 350 and versions[1]["consumed_wh"] == 330


def test_correction_cannot_target_a_superseded_or_missing_version(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    yard.settle(sid, 300)
    assert yard.correct(sid, 1, 320).status_code == 200  # now latest is version 2
    stale = yard.correct(sid, 1, 310)
    assert stale.status_code == 409
    assert stale.json()["error"] == "settlement_version_superseded"
    missing = yard.correct(sid, 9, 310)
    assert missing.status_code == 404


def test_correction_cannot_go_below_the_settlement_floor(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 100).json()["session"]["id"]
    yard.reading(sid, 400)  # floor fixed at 400
    yard.settle(sid, 450)
    bad = yard.correct(sid, 1, 399)
    assert bad.status_code == 409
    assert bad.json()["error"] == "end_reading_below_floor"
    assert bad.json()["floor_wh"] == 400


def test_correction_on_an_open_session_is_refused(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    r = yard.correct(sid, 1, 100)
    assert r.status_code == 409
    assert r.json()["error"] == "session_not_settled"


def test_correction_can_raise_consumption_into_debt(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 320)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    yard.settle(sid, 300)  # 20 Wh left
    corrected = yard.correct(sid, 1, 330)  # now 10 Wh over the deposit
    assert corrected.status_code == 200
    assert corrected.json()["account"]["available_wh"] == -10
    assert corrected.json()["account"]["debt_wh"] == 10


def test_existing_command_receipts_still_process_after_authorization_exhausted(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    yard.submit({vehicle: 200})
    command_id = yard.send_with_session(pile, sid).json()["command"]["id"]
    # The meter reaches the authorization while the 200 W command is in flight.
    yard.reading(sid, 300)
    # No second command can be issued while one is outstanding anyway.
    assert yard.send_with_session(pile, sid).status_code == 409
    # The already-issued command's receipt is still accepted normally even
    # though the energy authorization is now used up.
    outcome = yard.receipt_ok(command_id, "success", 200)
    assert outcome["status"] == "confirmed"
    assert yard.vehicle_view(vehicle)["confirmed_w"] == 200
    # Now that the command closed, a fresh positive dispatch is refused on the
    # energy gate specifically (not pile_busy).
    energy_refused = yard.send_with_session(pile, sid)
    assert energy_refused.status_code == 409
    assert energy_refused.json()["error"] == "prepaid_authorization_exhausted"
    # But bringing the pile down with zero power still works and can be
    # confirmed, after which the session can settle.
    yard.set_target(vehicle, 0)
    zero_id = yard.send(pile).json()["command"]["id"]
    assert yard.receipt_ok(zero_id, "success", 0)["status"] == "confirmed"
    assert yard.settle(sid, 300).status_code == 200


def test_a_pending_zero_command_does_not_count_as_zero_at_settlement(
    yard: Yard,
) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    # The idle pile already confirms zero power.  Dispatch a zero command and
    # deliberately leave it outstanding.
    yard.set_target(vehicle, 0)
    zero_command = yard.send(pile).json()["command"]["id"]
    view = yard.pile_view(pile)
    assert view["pending_command_id"] == zero_command
    assert view["confirmed_w"] == 0
    # Confirmed power reads zero, but the outstanding command still blocks
    # settlement: sending zero is not the same as having been confirmed zero.
    refused = yard.settle(sid, 0)
    assert refused.status_code == 409
    assert refused.json()["error"] == "pile_busy"
    yard.receipt_ok(zero_command, "success", 0)
    assert yard.pile_view(pile)["pending_command_id"] is None
    assert yard.settle(sid, 0).status_code == 200  # zero Wh consumed is legal


def test_later_sessions_and_authorizations_are_unchanged_by_a_correction(
    yard: Yard,
) -> None:
    # Session 1 settles, then session 2 opens.  Correcting session 1 must not
    # rewrite session 2's authorization or its readings.
    p1 = yard.pile()
    yard.vehicle(p1, "car", 0, 500)
    r1 = yard.book_checkin(p1, "fleet-1")
    yard.enable_prepaid(p1)
    yard.topup("fleet-1", 1000)
    s1 = yard.open_session(p1, r1["id"], 300, 0).json()["session"]["id"]
    yard.settle(s1, 300)  # consumed 300, available 700

    r2 = yard.book_checkin(p1, "fleet-1", start=60, end=120)
    opened2 = yard.open_session(p1, r2["id"], 400, 300)
    assert opened2.status_code == 201
    s2 = opened2.json()["session"]
    assert s2["authorized_wh"] == 400
    yard.reading(s2["id"], 350)

    corrected = yard.correct(s1, 1, 250)  # 50 Wh flows back to the account
    account = corrected.json()["account"]
    # Session 2 still holds its full 400 Wh authorization.
    assert account["reserved_wh"] == 400
    assert account["available_wh"] == 1000 - 250 - 400
    session2 = yard.session(s2["id"])
    assert session2["authorized_wh"] == 400
    assert session2["last_reading_wh"] == 350


def test_account_listing_and_customer_lookup(yard: Yard) -> None:
    yard.topup("alpha", 100)
    yard.topup("beta", 200)
    accounts = yard.client.get("/api/prepaid/accounts").json()["accounts"]
    customers = {a["customer"] for a in accounts}
    assert customers == {"alpha", "beta"}
    assert yard.account("beta")["topup_wh"] == 200
    assert yard.client.get("/api/prepaid/accounts/by-customer/nobody").status_code == 404


def test_session_filters_and_reading_audit_trail(yard: Yard) -> None:
    pile, vehicle, reservation = _prepaid_pile(yard)
    yard.topup("fleet-1", 1000)
    sid = yard.open_session(pile, reservation, 300, 0).json()["session"]["id"]
    yard.reading(sid, 50)
    yard.reading(sid, 80)
    readings = yard.client.get(
        f"/api/prepaid/sessions/{sid}/readings"
    ).json()["readings"]
    assert [r["reading_wh"] for r in readings] == [50, 80]
    assert yard.client.get(
        "/api/prepaid/sessions", params={"pile_id": pile, "status": "open"}
    ).json()["sessions"][0]["id"] == sid
    yard.settle(sid, 80)
    assert (
        yard.client.get("/api/prepaid/sessions", params={"status": "settled"}).json()[
            "sessions"
        ][0]["id"]
        == sid
    )
