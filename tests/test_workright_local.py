"""Local, single-database rules for the pilot work right (no HTTP involved).

These cover the parts that are decidable inside one station's own SQLite
transaction: pilot enablement, the open-session gate, epoch bookkeeping on
inbound handoff rows, stale-epoch rejection and the storage-level uniqueness
backstops.  The cross-station saga lives in test_workright_handoff.py.
"""

from __future__ import annotations

import pytest

from yard.service import ApiError
from yard import workright_service as wr

CUSTOMER = "fleet-pilot"
SELF = "yard-a"
PEER = "yard-b"
KNOWN = {SELF, PEER}


def _enable(client_like_db, customer: str = CUSTOMER, holder: str = SELF) -> None:
    with client_like_db.transaction() as conn:
        wr.enable_pilot(conn, customer, holder, SELF, known_stations=KNOWN)


def test_enable_requires_known_station(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    with db.transaction() as conn:
        with pytest.raises(ApiError) as exc:
            wr.enable_pilot(conn, CUSTOMER, "yard-zzz", SELF, known_stations=KNOWN)
    assert exc.value.code == "initial_holder_unknown_station"


def test_duplicate_enable_is_rejected(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    _enable(db)
    with db.transaction() as conn:
        with pytest.raises(ApiError) as exc:
            wr.enable_pilot(conn, CUSTOMER, SELF, SELF, known_stations=KNOWN)
    assert exc.value.code == "work_right_already_enabled"


def test_gate_passes_for_non_pilot_and_blocks_non_holder(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    # No work_rights row: a non-pilot fleet is never gated.
    with db.transaction() as conn:
        wr.assert_can_open_session(conn, "fleet-plain", SELF)  # no raise

    _enable(db, holder=PEER)  # this station enrolls but does not hold
    with db.transaction() as conn:
        with pytest.raises(ApiError) as exc:
            wr.assert_can_open_session(conn, CUSTOMER, SELF)
    assert exc.value.code == "work_right_not_held_here"
    assert exc.value.extra["holder_station"] == PEER

    # The holder itself passes; the nobody-marker blocks everyone.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE work_rights SET holder_station = ? WHERE customer = ?",
            (SELF, CUSTOMER),
        )
        wr.assert_can_open_session(conn, CUSTOMER, SELF)  # no raise
        conn.execute(
            "UPDATE work_rights SET holder_station = '' WHERE customer = ?",
            (CUSTOMER,),
        )
        with pytest.raises(ApiError) as exc2:
            wr.assert_can_open_session(conn, CUSTOMER, SELF)
    assert exc2.value.code == "work_right_not_held_here"


def test_begin_handoff_revokes_right_and_blocks_a_second_one(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    _enable(db)
    with db.transaction() as conn:
        view = wr.begin_handoff(conn, "h-1", CUSTOMER, PEER, SELF)
    assert view["status"] == "processing"
    assert view["next_epoch"] == 2

    with db.transaction() as conn:
        # The origin's authority is revoked in the same commit.
        assert wr.get_work_right(conn, CUSTOMER, SELF)["holder_station"] == ""
        # A second, different handoff is refused while one is processing.
        with pytest.raises(ApiError) as exc:
            wr.begin_handoff(conn, "h-2", CUSTOMER, PEER, SELF)
    assert exc.value.code == "work_handoff_in_flight"

    # Re-driving the SAME id returns the existing saga instead of failing.
    with db.transaction() as conn:
        again = wr.begin_handoff(conn, "h-1", CUSTOMER, PEER, SELF)
    assert again["handoff_id"] == "h-1" and again["status"] == "processing"


def test_self_handoff_and_unknown_fleet_are_rejected(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    _enable(db)
    with db.transaction() as conn:
        with pytest.raises(ApiError) as exc:
            wr.begin_handoff(conn, "h-self", CUSTOMER, SELF, SELF)
    assert exc.value.code == "self_handoff"

    with db.transaction() as conn:
        with pytest.raises(ApiError) as exc2:
            wr.begin_handoff(conn, "h-x", "ghost", PEER, SELF)
    assert exc2.value.code == "work_right_not_enabled"


def test_inbound_acquire_commit_advances_epoch_and_rejects_stale(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    _enable(db, holder=SELF)  # destination-side station starts as non-holder? make self holder

    # First handoff: acquire then commit moves epoch 1 -> 2 and holder to self.
    with db.transaction() as conn:
        acq = wr.acquire_inbound(conn, PEER, "h-1", CUSTOMER, 2, SELF)
    assert acq["status"] == "acquired"
    with db.transaction() as conn:
        committed = wr.commit_inbound(conn, PEER, "h-1", SELF)
    assert committed["status"] == "committed"
    with db.read() as conn:
        right = wr.get_work_right(conn, CUSTOMER, SELF)
    assert right["epoch"] == 2 and right["holder_station_is_self"] is True

    # Idempotent redelivery of commit does not double-apply.
    with db.transaction() as conn:
        again = wr.commit_inbound(conn, PEER, "h-1", SELF)
    assert again["status"] == "committed"
    with db.read() as conn:
        assert wr.get_work_right(conn, CUSTOMER, SELF)["epoch"] == 2

    # A different saga targeting an already-reached epoch is stale.
    with db.transaction() as conn:
        with pytest.raises(ApiError) as exc:
            wr.acquire_inbound(conn, PEER, "h-old", CUSTOMER, 2, SELF)
    assert exc.value.code == "stale_handoff_epoch"

    # A redelivery of h-1 with altered content is a conflict.
    with db.transaction() as conn:
        with pytest.raises(ApiError) as exc2:
            wr.acquire_inbound(conn, PEER, "h-1", CUSTOMER, 5, SELF)
    assert exc2.value.code == "inbound_handoff_conflict"


def test_abort_restores_origin_right_without_advancing_epoch(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    _enable(db)
    with db.transaction() as conn:
        wr.begin_handoff(conn, "h-1", CUSTOMER, PEER, SELF)
        assert wr.get_work_right(conn, CUSTOMER, SELF)["holder_station"] == ""
        wr.abort_handoff(conn, "h-1", "simulated rollback")
    with db.read() as conn:
        right = wr.get_work_right(conn, CUSTOMER, SELF)
        handoff = wr.get_handoff(conn, "h-1")
    assert right["holder_station"] == SELF
    assert right["epoch"] == 1  # no successful handoff -> epoch unchanged
    assert handoff["status"] == "aborted"


def test_inbound_abort_cannot_withdraw_a_committed_right(db_path) -> None:
    from yard.db import Database

    db = Database(db_path)
    db.initialize()
    _enable(db)
    with db.transaction() as conn:
        wr.acquire_inbound(conn, PEER, "h-1", CUSTOMER, 2, SELF)
        wr.commit_inbound(conn, PEER, "h-1", SELF)
        with pytest.raises(ApiError) as exc:
            wr.abort_inbound(conn, PEER, "h-1")
    assert exc.value.code == "inbound_handoff_committed"
