"""Domain rules for fleet prepaid energy management.

A fleet tops a customer account up in whole watt-hours (Wh).  Opening a prepaid
session on an enabled pile *authorizes* (reserves) part of that balance for one
checked-in reservation; closing the session settles the actual consumption read
from the pile's virtual meter.  All of this is local bookkeeping -- no real
meter, charger or payment channel is involved.

Why the tables and the rules look like this
-------------------------------------------
* Money and energy are kept as separate, explicit ledger rows
  (``prepaid_topups``, ``prepaid_sessions``, ``prepaid_settlements``).  The
  account view is *derived*, so the same SQL gives the same figures before and
  after a restart and there is no mutable balance cell that can drift.
* An authorization is only ever held by an **open** session row; the partial
  unique index guarantees one open session per pile, and a unique constraint on
  ``reservation_id`` guarantees one session per reservation.  Opening sessions
  on several piles for one fleet therefore cannot double-spend a balance: each
  open session's authorization is summed out of the same account inside the
  serialised transaction.
* Settlement never truncates over-usage.  Consumption may exceed the
  authorization; the account simply goes negative (a debt) and must be topped
  up before another session can open.
* Corrections are *new versions*, never edits.  The original settlement row and
  every reading stay auditable; only the latest version of a session counts
  against the account, and a correction can never go below the reading floor
  captured at the original close-out.
* Every mutation accepts a client ``request_id`` and pins its exact content in
  ``prepaid_requests``.  A verbatim redelivery replays the stored response and
  applies nothing twice; a key reused with different content is rejected.

Concurrency is inherited from the rest of the backend: every mutation runs in a
single ``BEGIN IMMEDIATE`` transaction, so balance read-check-write cycles are
serialised across threads and processes.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from .booking_service import content_hash
from .service import ApiError, _bump, _log, now_iso
from . import workright_service

# Operations recorded in the idempotency ledger.
OP_TOPUP = "topup"
OP_OPEN = "open_session"
OP_READING = "report_reading"
OP_SETTLE = "settle"
OP_CORRECT = "correction"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _not_found(what: str, ident: Any) -> ApiError:
    return ApiError(404, "not_found", f"{what} {ident} does not exist")


def _pile_row(conn, pile_id: int):
    return conn.execute("SELECT * FROM piles WHERE id = ?", (pile_id,)).fetchone()


def _require_pile(conn, pile_id: int):
    row = _pile_row(conn, pile_id)
    if row is None:
        raise _not_found("pile", pile_id)
    return row


def _confirmed_and_pending(conn, pile_id: int) -> tuple[int, Optional[int]]:
    """Confirmed power and the outstanding command id (if any) for a pile."""
    row = conn.execute(
        """
        SELECT v.confirmed_w,
               (SELECT c.id FROM commands c
                 WHERE c.pile_id = ? AND c.status = 'pending' LIMIT 1) AS pending_id
          FROM vehicles v WHERE v.pile_id = ?
        """,
        (pile_id, pile_id),
    ).fetchone()
    if row is None:
        return 0, None
    return row["confirmed_w"], row["pending_id"]


def _assert_pile_idle(conn, pile_id: int, *, action: str) -> None:
    """Shared gate for enablement and opening: zero confirmed, no pending command."""
    confirmed_w, pending_id = _confirmed_and_pending(conn, pile_id)
    if confirmed_w != 0:
        raise ApiError(
            409,
            "pile_not_idle",
            f"pile {pile_id} confirms {confirmed_w} W; {action} requires confirmed "
            "power of zero (dispatch zero and submit its success receipt first)",
            confirmed_w=confirmed_w,
            pending_command_id=pending_id,
        )
    if pending_id is not None:
        raise ApiError(
            409,
            "pile_busy",
            f"pile {pile_id} has pending command {pending_id}; {action} requires no "
            "outstanding command",
            confirmed_w=confirmed_w,
            pending_command_id=pending_id,
        )


# ---------------------------------------------------------------------------
# Idempotency ledger
# ---------------------------------------------------------------------------


def _hash(payload: dict[str, Any]) -> str:
    return content_hash(payload)


def _replay(conn, request_id: Optional[str], operation: str, payload: dict[str, Any]):
    """Return a stored response for a verbatim redelivery, else None.

    Raises when the key already carries a different operation or content.
    """
    if request_id is None:
        return None
    row = conn.execute(
        "SELECT * FROM prepaid_requests WHERE request_id = ?", (request_id,)
    ).fetchone()
    if row is None:
        return None
    digest = _hash(payload)
    if row["operation"] != operation or row["content_hash"] != digest:
        raise ApiError(
            409,
            "prepaid_request_conflict",
            f"request_id {request_id!r} already carries different prepaid content "
            f"({row['operation']}); retrying an idempotency key needs an identical payload",
            request_id=request_id,
            existing_operation=row["operation"],
        )
    return _stored_response(conn, row)


def _record_request(
    conn, request_id: Optional[str], operation: str, payload: dict[str, Any], response_ref: str
) -> None:
    if request_id is None:
        return
    try:
        conn.execute(
            """
            INSERT INTO prepaid_requests
                (request_id, operation, content_hash, response_ref, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (request_id, operation, _hash(payload), response_ref, now_iso()),
        )
    except sqlite3.IntegrityError as exc:  # pragma: no cover - backstop to _replay()
        if "UNIQUE" in str(exc).upper():
            raise ApiError(
                409,
                "prepaid_request_conflict",
                f"request_id {request_id!r} is already in use with different content",
                request_id=request_id,
            )
        raise


def _stored_response(conn, row) -> dict[str, Any]:
    """Rebuild the full response object captured by an idempotency key."""
    op, ident = row["response_ref"].split(":", 1)
    ident = int(ident)
    if op == OP_TOPUP:
        return {
            "request_id": row["request_id"],
            "replayed": True,
            "topup": _topup_view(conn, ident),
            "account": get_account(conn, _topup_view(conn, ident)["account_id"]),
        }
    if op == OP_OPEN:
        session = _session_view(conn, _session_row(conn, ident))
        return {
            "request_id": row["request_id"],
            "replayed": True,
            "session": session,
            "account": get_account(conn, session["account_id"]),
        }
    if op == OP_READING:
        reading = _reading_view(
            conn,
            conn.execute("SELECT * FROM prepaid_readings WHERE id = ?", (ident,)).fetchone(),
        )
        return {
            "request_id": row["request_id"],
            "replayed": True,
            "reading": reading,
            "session": _session_view(conn, _session_row(conn, reading["session_id"])),
        }
    # settle / correction both reconstruct from a settlement row.
    settlement = _settlement_view(
        conn,
        conn.execute("SELECT * FROM prepaid_settlements WHERE id = ?", (ident,)).fetchone(),
    )
    return {
        "request_id": row["request_id"],
        "replayed": True,
        "settlement": settlement,
        "session": _session_view(conn, _session_row(conn, settlement["session_id"])),
        "account": get_account(
            conn, _session_row(conn, settlement["session_id"])["account_id"]
        ),
    }


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def _account_row(conn, account_id: int):
    row = conn.execute(
        "SELECT * FROM prepaid_accounts WHERE id = ?", (account_id,)
    ).fetchone()
    if row is None:
        raise _not_found("prepaid_account", account_id)
    return row


def _account_by_customer(conn, customer: str):
    return conn.execute(
        "SELECT * FROM prepaid_accounts WHERE customer = ?", (customer,)
    ).fetchone()


def _account_totals(conn, account_id: int) -> dict[str, int]:
    topup_wh = conn.execute(
        "SELECT COALESCE(SUM(amount_wh), 0) AS n FROM prepaid_topups WHERE account_id = ?",
        (account_id,),
    ).fetchone()["n"]
    # Consumption counts the LATEST settlement version of each session only.
    consumed_wh = conn.execute(
        """
        SELECT COALESCE(SUM(s.consumed_wh), 0) AS n
          FROM prepaid_settlements s
          JOIN (SELECT session_id, MAX(version) AS max_version
                  FROM prepaid_settlements GROUP BY session_id) m
            ON m.session_id = s.session_id AND m.max_version = s.version
          JOIN prepaid_sessions ps ON ps.id = s.session_id
         WHERE ps.account_id = ?
        """,
        (account_id,),
    ).fetchone()["n"]
    reserved_wh = conn.execute(
        "SELECT COALESCE(SUM(authorized_wh), 0) AS n FROM prepaid_sessions "
        "WHERE account_id = ? AND status = 'open'",
        (account_id,),
    ).fetchone()["n"]
    open_count = conn.execute(
        "SELECT COUNT(*) AS n FROM prepaid_sessions WHERE account_id = ? AND status = 'open'",
        (account_id,),
    ).fetchone()["n"]
    # Debt is the consumption shortfall against deposits alone; reservations
    # reduce available_wh but are not themselves a debt.
    debt_wh = max(0, consumed_wh - topup_wh)
    available_wh = topup_wh - consumed_wh - reserved_wh
    return {
        "topup_wh": topup_wh,
        "consumed_wh": consumed_wh,
        "reserved_wh": reserved_wh,
        "available_wh": available_wh,
        "debt_wh": debt_wh,
        "open_session_count": open_count,
    }


def _account_view(conn, row) -> dict[str, Any]:
    view = {
        "id": row["id"],
        "customer": row["customer"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    view.update(_account_totals(conn, row["id"]))
    return view


def get_account(conn, account_id: int) -> dict[str, Any]:
    return _account_view(conn, _account_row(conn, account_id))


def get_account_by_customer(conn, customer: str) -> dict[str, Any]:
    row = _account_by_customer(conn, customer)
    if row is None:
        raise _not_found("prepaid_account", customer)
    return _account_view(conn, row)


def list_accounts(conn) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM prepaid_accounts ORDER BY id").fetchall()
    return {"accounts": [_account_view(conn, row) for row in rows]}


def top_up(
    conn, customer: str, amount_wh: int, request_id: Optional[str]
) -> dict[str, Any]:
    payload = {"customer": customer, "amount_wh": amount_wh}
    replayed = _replay(conn, request_id, OP_TOPUP, payload)
    if replayed is not None:
        return replayed

    stamp = now_iso()
    account = _account_by_customer(conn, customer)
    if account is None:
        cur = conn.execute(
            "INSERT INTO prepaid_accounts (customer, created_at, updated_at) VALUES (?, ?, ?)",
            (customer, stamp, stamp),
        )
        account_id = int(cur.lastrowid)
    else:
        account_id = account["id"]
        conn.execute(
            "UPDATE prepaid_accounts SET updated_at = ? WHERE id = ?", (stamp, account_id)
        )
    cur = conn.execute(
        """
        INSERT INTO prepaid_topups (account_id, amount_wh, request_id, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (account_id, amount_wh, request_id, stamp),
    )
    topup_id = int(cur.lastrowid)
    _record_request(conn, request_id, OP_TOPUP, payload, f"{OP_TOPUP}:{topup_id}")
    _bump(conn)
    _log(
        conn,
        "prepaid_topup",
        f"topup_id={topup_id} account_id={account_id} amount_wh={amount_wh} "
        f"request_id={request_id!r}",
    )
    return {
        "request_id": request_id,
        "replayed": False,
        "topup": _topup_view(conn, topup_id),
        "account": get_account(conn, account_id),
    }


def _topup_view(conn, topup_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM prepaid_topups WHERE id = ?", (topup_id,)
    ).fetchone()
    if row is None:  # pragma: no cover - internal lookups only
        raise _not_found("prepaid_topup", topup_id)
    return {
        "id": row["id"],
        "account_id": row["account_id"],
        "amount_wh": row["amount_wh"],
        "request_id": row["request_id"],
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# Pile enablement
# ---------------------------------------------------------------------------


def enable_prepaid(conn, pile_id: int) -> dict[str, Any]:
    pile = _require_pile(conn, pile_id)
    _assert_pile_idle(conn, pile_id, action="enabling prepaid management")
    if not pile["prepaid_enabled"]:
        conn.execute("UPDATE piles SET prepaid_enabled = 1 WHERE id = ?", (pile_id,))
        _bump(conn)
        _log(conn, "prepaid_enabled", f"pile_id={pile_id}")
    confirmed_w, pending_id = _confirmed_and_pending(conn, pile_id)
    return {
        "id": pile_id,
        "prepaid_enabled": True,
        "confirmed_w": confirmed_w,
        "pending_command_id": pending_id,
    }


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


def _session_row(conn, session_id: int):
    row = conn.execute(
        "SELECT * FROM prepaid_sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise _not_found("prepaid_session", session_id)
    return row


def _latest_settlement(conn, session_id: int):
    return conn.execute(
        "SELECT * FROM prepaid_settlements WHERE session_id = ? ORDER BY version DESC LIMIT 1",
        (session_id,),
    ).fetchone()


def _session_view(conn, row) -> dict[str, Any]:
    latest = _latest_settlement(conn, row["id"])
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM prepaid_settlements WHERE session_id = ?", (row["id"],)
    ).fetchone()["n"]
    customer = conn.execute(
        "SELECT customer FROM prepaid_accounts WHERE id = ?", (row["account_id"],)
    ).fetchone()["customer"]
    used_wh = row["last_reading_wh"] - row["start_reading_wh"]
    return {
        "id": row["id"],
        "pile_id": row["pile_id"],
        "vehicle_id": row["vehicle_id"],
        "reservation_id": row["reservation_id"],
        "customer": customer,
        "account_id": row["account_id"],
        "status": row["status"],
        "authorized_wh": row["authorized_wh"],
        "start_reading_wh": row["start_reading_wh"],
        "last_reading_wh": row["last_reading_wh"],
        "used_wh": used_wh,
        "remaining_wh": row["authorized_wh"] - used_wh,
        "current_end_reading_wh": latest["end_reading_wh"] if latest else None,
        "current_consumed_wh": latest["consumed_wh"] if latest else None,
        "settlement_count": count,
        "created_at": row["created_at"],
        "settled_at": row["settled_at"],
    }


def get_session(conn, session_id: int) -> dict[str, Any]:
    return _session_view(conn, _session_row(conn, session_id))


def list_sessions(
    conn, *, pile_id: Optional[int] = None, status: Optional[str] = None
) -> dict[str, Any]:
    sql = "SELECT * FROM prepaid_sessions WHERE 1 = 1"
    params: list[Any] = []
    if pile_id is not None:
        sql += " AND pile_id = ?"
        params.append(pile_id)
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    return {"sessions": [_session_view(conn, row) for row in rows]}


def open_session(
    conn,
    pile_id: int,
    reservation_id: int,
    authorized_wh: int,
    start_reading_wh: int,
    request_id: Optional[str],
    self_station: Optional[str] = None,
) -> dict[str, Any]:
    payload = {
        "pile_id": pile_id,
        "reservation_id": reservation_id,
        "authorized_wh": authorized_wh,
        "start_reading_wh": start_reading_wh,
    }
    replayed = _replay(conn, request_id, OP_OPEN, payload)
    if replayed is not None:
        return replayed

    pile = _require_pile(conn, pile_id)
    if not pile["prepaid_enabled"]:
        raise ApiError(
            409,
            "prepaid_not_enabled",
            f"pile {pile_id} is not under prepaid management; enable it first",
            pile_id=pile_id,
        )
    # Opening also requires the pile to be electrically idle.
    _assert_pile_idle(conn, pile_id, action="opening a prepaid session")

    reservation = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
    ).fetchone()
    if reservation is None:
        raise _not_found("reservation", reservation_id)
    if reservation["pile_id"] != pile_id:
        raise ApiError(
            409,
            "reservation_wrong_pile",
            f"reservation {reservation_id} belongs to pile {reservation['pile_id']}, "
            f"not pile {pile_id}",
            reservation_id=reservation_id,
            reservation_pile_id=reservation["pile_id"],
            pile_id=pile_id,
        )
    if reservation["status"] != "checked_in":
        raise ApiError(
            409,
            "reservation_not_checked_in",
            f"reservation {reservation_id} is {reservation['status']}; only a checked-in "
            "reservation can open a prepaid session",
            reservation_id=reservation_id,
            status=reservation["status"],
        )
    already = conn.execute(
        "SELECT id FROM prepaid_sessions WHERE reservation_id = ?", (reservation_id,)
    ).fetchone()
    if already is not None:
        raise ApiError(
            409,
            "reservation_session_exists",
            f"reservation {reservation_id} already has prepaid session {already['id']}; "
            "each reservation can open at most one session",
            reservation_id=reservation_id,
            session_id=already["id"],
        )

    vehicle = conn.execute(
        "SELECT id FROM vehicles WHERE pile_id = ?", (pile_id,)
    ).fetchone()
    if vehicle is None:
        raise ApiError(
            409,
            "pile_empty",
            f"pile {pile_id} has no connected vehicle; a session uses the vehicle "
            "already attached to the pile",
            pile_id=pile_id,
        )

    # Pilot work-right gate.  Fleets without a work_rights row are not in the
    # pilot and keep the original flow untouched.  For a pilot fleet, only the
    # station recorded as the holder may open; while a handoff is in flight the
    # holder is the nobody-marker, so both stations are refused -- which is
    # exactly what makes an open-vs-handoff race have a single winner.
    if self_station is not None:
        workright_service.assert_can_open_session(
            conn, reservation["customer"], self_station
        )

    account = _account_by_customer(conn, reservation["customer"])
    if account is None:
        raise ApiError(
            404,
            "not_found",
            f"fleet account for customer {reservation['customer']!r} does not exist; "
            "the fleet must top up before a session can open",
        )
    totals = _account_totals(conn, account["id"])
    if totals["available_wh"] < authorized_wh:
        raise ApiError(
            409,
            "insufficient_available_wh",
            f"account {account['id']} ({reservation['customer']}) has "
            f"{totals['available_wh']} Wh available but the session authorizes "
            f"{authorized_wh} Wh; top up or reduce the authorization",
            account_id=account["id"],
            available_wh=totals["available_wh"],
            reserved_wh=totals["reserved_wh"],
            debt_wh=totals["debt_wh"],
            authorized_wh=authorized_wh,
        )

    stamp = now_iso()
    try:
        cur = conn.execute(
            """
            INSERT INTO prepaid_sessions
                (pile_id, vehicle_id, reservation_id, account_id, status,
                 authorized_wh, start_reading_wh, last_reading_wh, created_at, settled_at)
            VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, NULL)
            """,
            (
                pile_id,
                vehicle["id"],
                reservation_id,
                account["id"],
                authorized_wh,
                start_reading_wh,
                start_reading_wh,
                stamp,
            ),
        )
    except sqlite3.IntegrityError as exc:
        # Storage backstop: one open session per pile / one session per reservation.
        if "UNIQUE" in str(exc).upper():
            raise ApiError(
                409,
                "session_conflict",
                f"pile {pile_id} already has an open session, or reservation "
                f"{reservation_id} was already used",
            )
        raise
    session_id = int(cur.lastrowid)
    _record_request(conn, request_id, OP_OPEN, payload, f"{OP_OPEN}:{session_id}")
    _bump(conn)
    _log(
        conn,
        "prepaid_session_opened",
        f"session_id={session_id} pile_id={pile_id} reservation_id={reservation_id} "
        f"account_id={account['id']} authorized_wh={authorized_wh} "
        f"start_reading_wh={start_reading_wh} request_id={request_id!r}",
    )
    return {
        "request_id": request_id,
        "replayed": False,
        "session": get_session(conn, session_id),
        "account": get_account(conn, account["id"]),
    }


# ---------------------------------------------------------------------------
# Readings
# ---------------------------------------------------------------------------


def _reading_view(conn, row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "reading_wh": row["reading_wh"],
        "request_id": row["request_id"],
        "created_at": row["created_at"],
    }


def report_reading(
    conn, session_id: int, reading_wh: int, request_id: Optional[str]
) -> dict[str, Any]:
    payload = {"session_id": session_id, "reading_wh": reading_wh}
    replayed = _replay(conn, request_id, OP_READING, payload)
    if replayed is not None:
        return replayed

    session = _session_row(conn, session_id)
    if session["status"] != "open":
        raise ApiError(
            409,
            "session_not_open",
            f"session {session_id} is {session['status']}; readings are only accepted "
            "while it is open",
            session_id=session_id,
            status=session["status"],
        )
    if reading_wh < session["last_reading_wh"]:
        raise ApiError(
            409,
            "reading_went_backwards",
            f"reading {reading_wh} Wh is below the last accepted reading "
            f"{session['last_reading_wh']} Wh; a virtual meter cannot run backwards",
            session_id=session_id,
            reading_wh=reading_wh,
            last_reading_wh=session["last_reading_wh"],
        )
    stamp = now_iso()
    cur = conn.execute(
        """
        INSERT INTO prepaid_readings (session_id, reading_wh, request_id, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (session_id, reading_wh, request_id, stamp),
    )
    reading_id = int(cur.lastrowid)
    conn.execute(
        "UPDATE prepaid_sessions SET last_reading_wh = ? WHERE id = ?",
        (reading_wh, session_id),
    )
    _record_request(conn, request_id, OP_READING, payload, f"{OP_READING}:{reading_id}")
    _bump(conn)
    _log(
        conn,
        "prepaid_reading",
        f"reading_id={reading_id} session_id={session_id} reading_wh={reading_wh} "
        f"request_id={request_id!r}",
    )
    return {
        "request_id": request_id,
        "replayed": False,
        "reading": _reading_view(
            conn,
            conn.execute("SELECT * FROM prepaid_readings WHERE id = ?", (reading_id,)).fetchone(),
        ),
        "session": get_session(conn, session_id),
    }


def list_readings(conn, session_id: int) -> dict[str, Any]:
    # 404 on unknown session keeps the path meaningful.
    _session_row(conn, session_id)
    rows = conn.execute(
        "SELECT * FROM prepaid_readings WHERE session_id = ? ORDER BY id", (session_id,)
    ).fetchall()
    return {"readings": [_reading_view(conn, row) for row in rows]}


# ---------------------------------------------------------------------------
# Settlement and correction
# ---------------------------------------------------------------------------


def _settlement_view(conn, row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "version": row["version"],
        "kind": row["kind"],
        "end_reading_wh": row["end_reading_wh"],
        "consumed_wh": row["consumed_wh"],
        "request_id": row["request_id"],
        "created_at": row["created_at"],
    }


def list_settlements(conn, session_id: int) -> dict[str, Any]:
    _session_row(conn, session_id)
    rows = conn.execute(
        "SELECT * FROM prepaid_settlements WHERE session_id = ? ORDER BY version",
        (session_id,),
    ).fetchall()
    return {"settlements": [_settlement_view(conn, row) for row in rows]}


def _reading_floor(conn, session) -> int:
    """The lowest legal closing reading: last accepted process reading, else start."""
    return session["last_reading_wh"]


def settle_session(
    conn, session_id: int, end_reading_wh: int, request_id: Optional[str]
) -> dict[str, Any]:
    payload = {"session_id": session_id, "end_reading_wh": end_reading_wh}
    replayed = _replay(conn, request_id, OP_SETTLE, payload)
    if replayed is not None:
        return replayed

    session = _session_row(conn, session_id)
    if session["status"] != "open":
        raise ApiError(
            409,
            "session_not_open",
            f"session {session_id} is already settled; use a correction to amend a "
            "settled reading",
            session_id=session_id,
            status=session["status"],
        )
    # Close-out needs the pile electrically idle: confirmed power back to zero
    # and every command resolved.  Issuing a zero command is not itself zero --
    # only its success receipt proves the confirmed power came down.
    _assert_pile_idle(conn, session["pile_id"], action="settling a prepaid session")

    floor = _reading_floor(conn, session)
    if end_reading_wh < floor:
        raise ApiError(
            409,
            "end_reading_below_floor",
            f"end reading {end_reading_wh} Wh is below the last accepted reading "
            f"{floor} Wh",
            session_id=session_id,
            end_reading_wh=end_reading_wh,
            floor_wh=floor,
        )
    consumed_wh = end_reading_wh - session["start_reading_wh"]
    stamp = now_iso()
    cur = conn.execute(
        """
        INSERT INTO prepaid_settlements
            (session_id, version, end_reading_wh, consumed_wh, kind, request_id, created_at)
        VALUES (?, 1, ?, ?, 'settlement', ?, ?)
        """,
        (session_id, end_reading_wh, consumed_wh, request_id, stamp),
    )
    settlement_id = int(cur.lastrowid)
    conn.execute(
        "UPDATE prepaid_sessions SET status = 'settled', settled_at = ? WHERE id = ?",
        (stamp, session_id),
    )
    _record_request(conn, request_id, OP_SETTLE, payload, f"{OP_SETTLE}:{settlement_id}")
    _bump(conn)
    _log(
        conn,
        "prepaid_session_settled",
        f"settlement_id={settlement_id} session_id={session_id} "
        f"end_reading_wh={end_reading_wh} consumed_wh={consumed_wh} "
        f"authorized_wh={session['authorized_wh']} request_id={request_id!r}",
    )
    return {
        "request_id": request_id,
        "replayed": False,
        "settlement": _settlement_view(
            conn,
            conn.execute(
                "SELECT * FROM prepaid_settlements WHERE id = ?", (settlement_id,)
            ).fetchone(),
        ),
        "session": get_session(conn, session_id),
        "account": get_account(conn, session["account_id"]),
    }


def correct_settlement(
    conn, session_id: int, version: int, end_reading_wh: int, request_id: Optional[str]
) -> dict[str, Any]:
    payload = {
        "session_id": session_id,
        "version": version,
        "end_reading_wh": end_reading_wh,
    }
    replayed = _replay(conn, request_id, OP_CORRECT, payload)
    if replayed is not None:
        return replayed

    session = _session_row(conn, session_id)
    if session["status"] != "settled":
        raise ApiError(
            409,
            "session_not_settled",
            f"session {session_id} is still open; settle it before correcting anything",
            session_id=session_id,
        )
    target = conn.execute(
        "SELECT * FROM prepaid_settlements WHERE session_id = ? AND version = ?",
        (session_id, version),
    ).fetchone()
    if target is None:
        raise _not_found(f"settlement version {version} of session", session_id)
    latest = _latest_settlement(conn, session_id)
    if latest["version"] != version:
        # Re-correcting an old version is rejected rather than silently editing
        # history: the chain of versions must stay linear.
        raise ApiError(
            409,
            "settlement_version_superseded",
            f"version {version} of session {session_id} is no longer the latest "
            f"(latest is {latest['version']}); correct the latest version instead",
            session_id=session_id,
            requested_version=version,
            latest_version=latest["version"],
        )
    # The floor is fixed at close-out: the last accepted process reading (or the
    # start reading when none was reported).  A correction can never undercut it.
    floor = _reading_floor(conn, session)
    if end_reading_wh < floor:
        raise ApiError(
            409,
            "end_reading_below_floor",
            f"corrected reading {end_reading_wh} Wh is below the settlement floor "
            f"{floor} Wh (last accepted process reading, else the start reading)",
            session_id=session_id,
            end_reading_wh=end_reading_wh,
            floor_wh=floor,
        )
    new_version = version + 1
    consumed_wh = end_reading_wh - session["start_reading_wh"]
    stamp = now_iso()
    try:
        cur = conn.execute(
            """
            INSERT INTO prepaid_settlements
                (session_id, version, end_reading_wh, consumed_wh, kind, request_id, created_at)
            VALUES (?, ?, ?, ?, 'correction', ?, ?)
            """,
            (session_id, new_version, end_reading_wh, consumed_wh, request_id, stamp),
        )
    except sqlite3.IntegrityError as exc:  # pragma: no cover - backstop
        if "UNIQUE" in str(exc).upper():
            raise ApiError(
                409,
                "settlement_version_exists",
                f"version {new_version} of session {session_id} already exists",
            )
        raise
    settlement_id = int(cur.lastrowid)
    # Only the account's derived totals move; the session row, its original
    # settlement, later sessions and already-given authorizations are untouched.
    _record_request(conn, request_id, OP_CORRECT, payload, f"{OP_CORRECT}:{settlement_id}")
    _bump(conn)
    _log(
        conn,
        "prepaid_settlement_corrected",
        f"settlement_id={settlement_id} session_id={session_id} version={new_version} "
        f"end_reading_wh={end_reading_wh} consumed_wh={consumed_wh} "
        f"request_id={request_id!r}",
    )
    return {
        "request_id": request_id,
        "replayed": False,
        "settlement": _settlement_view(
            conn,
            conn.execute(
                "SELECT * FROM prepaid_settlements WHERE id = ?", (settlement_id,)
            ).fetchone(),
        ),
        "session": get_session(conn, session_id),
        "account": get_account(conn, session["account_id"]),
    }


# ---------------------------------------------------------------------------
# Dispatch gate
# ---------------------------------------------------------------------------


def enforce_dispatch_gate(conn, pile_id: int, target_w: int, session_id: Optional[int]) -> None:
    """Prepaid rule applied to every dispatch on an enabled pile.

    * Zero-power commands are always allowed (they are how the operator brings
      the pile down, including after the authorization is used up) and need no
      session reference.
    * A positive-power command must name the pile's currently open session, and
      is refused once ``reading - start`` has reached or passed the authorized
      amount.  Readings may still be recorded and zero commands still flow.
    * Piles without prepaid management keep the original dispatch flow untouched.
    """
    pile = _pile_row(conn, pile_id)
    if pile is None or not pile["prepaid_enabled"]:
        return
    if target_w == 0:
        return
    if session_id is None:
        raise ApiError(
            409,
            "prepaid_session_required",
            f"pile {pile_id} is prepaid-managed: a positive-power command must name its "
            "current open session (zero-power commands need none)",
            pile_id=pile_id,
        )
    session = conn.execute(
        "SELECT * FROM prepaid_sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if session is None:
        raise _not_found("prepaid_session", session_id)
    if session["pile_id"] != pile_id or session["status"] != "open":
        raise ApiError(
            409,
            "prepaid_session_not_active",
            f"session {session_id} is not the open session of pile {pile_id}",
            pile_id=pile_id,
            session_id=session_id,
            session_pile_id=session["pile_id"],
            status=session["status"],
        )
    used_wh = session["last_reading_wh"] - session["start_reading_wh"]
    if used_wh >= session["authorized_wh"]:
        raise ApiError(
            409,
            "prepaid_authorization_exhausted",
            f"session {session_id} has used {used_wh} Wh of its "
            f"{session['authorized_wh']} Wh authorization; positive power is refused. "
            "Record the actual reading and dispatch zero to bring the pile down",
            session_id=session_id,
            used_wh=used_wh,
            authorized_wh=session["authorized_wh"],
            last_reading_wh=session["last_reading_wh"],
        )
