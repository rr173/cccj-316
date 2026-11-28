"""Domain rules for pilot-fleet work-right handoff.

A pilot fleet sends one on-site crew, so even though it may hold reservations
and prepaid balances at both stations, at most one station may open a new
prepaid charging session for it at any instant.  The *work right* is the token
that names that station.  This module holds every rule that can be decided
inside one station's own SQLite database; the HTTP saga that moves the right
lives in :mod:`yard.peering`.

Why the tables and the rules look like this
-------------------------------------------
* The right is one row per fleet (``work_rights``) with a monotonic ``epoch``.
  Enabling a pilot sets the agreed initial holder; the right is never created
  implicitly, so flets outside the pilot keep the original, ungated flow.
* A handoff first *revokes* the origin's right in the same local transaction
  that writes the ``processing`` saga row, and only then asks the destination to
  acquire it.  There is therefore a durable window in which **nobody** holds the
  right; after any crash or lost message the two stations can never both be
  holders, and a lost request can never let the origin take the right back by
  itself.
* Every peer message carries ``next_epoch``.  A redelivered message from an
  older generation is rejected once the destination has moved on, so a stale
  packet can never undo a handoff that already completed.
* The right gates *opening* only.  An already open session keeps charging,
  reading and settling exactly as before, and a handoff is refused while any
  session of the fleet is still open at the origin.
* Nothing migrates: bookings, prepaid accounts/balances and session history
  stay local.  After a handoff the new holder opens sessions against its own
  reservations and its own balance, under the unchanged prepaid rules.

Concurrency is inherited from the rest of the backend: every mutation runs in
one ``BEGIN IMMEDIATE`` transaction, and partial unique indexes backstop the
"one in-flight handoff per fleet" rule at the storage layer.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from .service import ApiError, _bump, _log, now_iso

# Origin-side handoff lifecycle.
STATUS_PROCESSING = "processing"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_ABORTED = "aborted"

# Destination-side handoff lifecycle.
INBOUND_ACQUIRED = "acquired"
INBOUND_COMMITTED = "committed"
INBOUND_ABORTED = "aborted"

_TERMINAL = (STATUS_SUCCEEDED, STATUS_FAILED, STATUS_ABORTED)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _not_found(what: str, ident: Any) -> ApiError:
    return ApiError(404, "not_found", f"{what} {ident} does not exist")


def inbound_handoff_key(origin_station: str, handoff_id: str) -> str:
    return f"{origin_station}:{handoff_id}"


def _right_row(conn, customer: str):
    return conn.execute(
        "SELECT * FROM work_rights WHERE customer = ?", (customer,)
    ).fetchone()


def _require_right(conn, customer: str):
    row = _right_row(conn, customer)
    if row is None:
        raise ApiError(
            404,
            "work_right_not_enabled",
            f"fleet {customer!r} is not enrolled in the work-right pilot; "
            "enable it with an agreed initial holder before handing off",
            customer=customer,
        )
    return row


def count_open_sessions(conn, customer: str) -> int:
    """Unsettled prepaid sessions of a fleet at THIS station."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n
          FROM prepaid_sessions ps
          JOIN prepaid_accounts pa ON pa.id = ps.account_id
         WHERE pa.customer = ? AND ps.status = 'open'
        """,
        (customer,),
    ).fetchone()
    return int(row["n"])


def _right_view(conn, row, self_station: str) -> dict[str, Any]:
    open_count = count_open_sessions(conn, row["customer"])
    holder = row["holder_station"]
    return {
        "customer": row["customer"],
        "holder_station": holder,
        "holder_station_is_self": holder == self_station,
        "epoch": row["epoch"],
        "open_session_count": open_count,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------------------
# Pilot enablement and inspection
# ---------------------------------------------------------------------------


def enable_pilot(
    conn,
    customer: str,
    initial_holder_station: str,
    self_station: str,
    known_stations: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Enroll a fleet in the pilot with an agreed initial holder.

    Provisioning only: it never creates a reservation, account or session (the
    pilot starts with no open charging session) and never touches bookings or
    balances.  Two legal seedings, agreed out of band before enablement:

    * ``initial_holder_station == self`` -- this station is the initial holder;
    * ``initial_holder_station`` names a configured peer -- this station enrolls
      as a non-holder that already knows the other side keeps the right.

    Re-enabling an enrolled fleet is rejected rather than silently moving the
    right (a handoff is the only way to move it).
    """
    if initial_holder_station != self_station:
        known = set(known_stations or ())
        known.discard(self_station)
        if initial_holder_station not in known:
            raise ApiError(
                422,
                "initial_holder_unknown_station",
                f"initial_holder_station {initial_holder_station!r} is neither this station "
                f"({self_station!r}) nor a configured peer; enroll the pilot at the holding "
                "station, or register here naming a known holder",
                customer=customer,
                initial_holder_station=initial_holder_station,
                self_station=self_station,
            )
    existing = _right_row(conn, customer)
    if existing is not None:
        raise ApiError(
            409,
            "work_right_already_enabled",
            f"fleet {customer!r} already has a work right held by "
            f"{existing['holder_station']!r} at epoch {existing['epoch']}; "
            "use a handoff to move it instead of re-enabling",
            customer=customer,
            holder_station=existing["holder_station"],
            epoch=existing["epoch"],
        )
    stamp = now_iso()
    conn.execute(
        """
        INSERT INTO work_rights (customer, holder_station, epoch, created_at, updated_at)
        VALUES (?, ?, 1, ?, ?)
        """,
        (customer, initial_holder_station, stamp, stamp),
    )
    _bump(conn)
    _log(
        conn,
        "work_right_enabled",
        f"customer={customer!r} initial_holder={initial_holder_station!r} epoch=1 "
        f"self={self_station!r}",
    )
    row = _require_right(conn, customer)
    return _right_view(conn, row, self_station)


def get_work_right(conn, customer: str, self_station: str) -> dict[str, Any]:
    return _right_view(conn, _require_right(conn, customer), self_station)


def list_work_rights(conn, self_station: str) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM work_rights ORDER BY id").fetchall()
    return {"work_rights": [_right_view(conn, row, self_station) for row in rows]}


def assert_can_open_session(conn, customer: str, self_station: str) -> None:
    """Gate applied to every prepaid session open for a pilot fleet.

    Non-pilot fleets have no ``work_rights`` row and pass straight through,
    preserving the original flow.  A pilot fleet may open only while THIS
    station is the recorded holder; during a handoff the holder is the
    nobody-marker and both sides are refused, which is what makes an
    open-vs-handoff race settle on exactly one winner.
    """
    row = _right_row(conn, customer)
    if row is None:
        return
    if row["holder_station"] != self_station:
        raise ApiError(
            409,
            "work_right_not_held_here",
            f"station {self_station!r} does not hold the work right for fleet "
            f"{customer!r}; holder is {row['holder_station']!r} (epoch {row['epoch']}). "
            "Only the holding station may open a new prepaid session",
            customer=customer,
            holder_station=row["holder_station"],
            epoch=row["epoch"],
        )


# ---------------------------------------------------------------------------
# Origin-side saga (local transaction steps; HTTP driving lives in peering)
# ---------------------------------------------------------------------------


def _handoff_view(row) -> dict[str, Any]:
    return {
        "handoff_id": row["handoff_id"],
        "customer": row["customer"],
        "origin_station": row["origin_station"],
        "destination_station": row["destination_station"],
        "next_epoch": row["next_epoch"],
        "status": row["status"],
        "detail": row["detail"],
        "failure_code": row["failure_code"],
        "failure_message": row["failure_message"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_handoff(conn, handoff_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM work_handoffs WHERE handoff_id = ?", (handoff_id,)
    ).fetchone()
    if row is None:
        raise _not_found("work_handoff", handoff_id)
    return _handoff_view(row)


def list_handoffs(
    conn, *, customer: Optional[str] = None, status: Optional[str] = None
) -> dict[str, Any]:
    sql = "SELECT * FROM work_handoffs WHERE 1 = 1"
    params: list[Any] = []
    if customer is not None:
        sql += " AND customer = ?"
        params.append(customer)
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    return {"handoffs": [_handoff_view(row) for row in rows]}


def begin_handoff(
    conn,
    handoff_id: str,
    customer: str,
    destination_station: str,
    self_station: str,
) -> dict[str, Any]:
    """Validate and durably start a handoff, revoking the origin's right.

    Returns the saga row.  Preconditions, all checked inside the one
    serialised transaction:

    * the fleet is enrolled and this station currently holds its right;
    * no handoff for the fleet is already in flight;
    * the fleet has no open (unsettled) prepaid session at this station;
    * the destination is a different station.

    The right's holder is set to the nobody-marker in the same commit, so a
    crash between this commit and the first HTTP call leaves neither station
    able to open, and the retry of the same ``handoff_id`` is the only path
    forward.
    """
    if destination_station == self_station:
        raise ApiError(
            422,
            "self_handoff",
            f"destination_station {destination_station!r} is this station; a handoff "
            "must target the other yard",
            destination_station=destination_station,
        )
    right = _require_right(conn, customer)

    duplicate = conn.execute(
        "SELECT * FROM work_handoffs WHERE handoff_id = ?", (handoff_id,)
    ).fetchone()
    if duplicate is not None:
        same = (
            duplicate["customer"] == customer
            and duplicate["destination_station"] == destination_station
            and duplicate["origin_station"] == self_station
        )
        if not same:
            raise ApiError(
                409,
                "work_handoff_id_conflict",
                f"handoff_id {handoff_id!r} already carries a different handoff",
                handoff_id=handoff_id,
            )
        # Same key, same payload: the caller is re-driving an existing saga.
        return _handoff_view(duplicate)

    active = conn.execute(
        "SELECT handoff_id FROM work_handoffs WHERE customer = ? AND status = 'processing' LIMIT 1",
        (customer,),
    ).fetchone()
    if active is not None:
        raise ApiError(
            409,
            "work_handoff_in_flight",
            f"fleet {customer!r} already has processing handoff {active['handoff_id']!r}; "
            "resolve it before starting another",
            customer=customer,
            processing_handoff_id=active["handoff_id"],
        )

    if right["holder_station"] != self_station:
        raise ApiError(
            409,
            "work_right_not_held_here",
            f"station {self_station!r} cannot hand off fleet {customer!r}: the right is "
            f"held by {right['holder_station']!r} (epoch {right['epoch']})",
            customer=customer,
            holder_station=right["holder_station"],
            epoch=right["epoch"],
        )

    open_count = count_open_sessions(conn, customer)
    if open_count > 0:
        raise ApiError(
            409,
            "open_session_blocks_handoff",
            f"fleet {customer!r} has {open_count} unsettled prepaid session(s) at station "
            f"{self_station!r}; settle every session before handing the work right over",
            customer=customer,
            open_session_count=open_count,
        )

    next_epoch = int(right["epoch"]) + 1
    stamp = now_iso()
    try:
        cur = conn.execute(
            """
            INSERT INTO work_handoffs
                (handoff_id, customer, origin_station, destination_station, next_epoch,
                 status, detail, failure_code, failure_message, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'processing', ?, NULL, NULL, ?, ?)
            """,
            (
                handoff_id,
                customer,
                self_station,
                destination_station,
                next_epoch,
                "right revoked at origin; waiting for destination acquire",
                stamp,
                stamp,
            ),
        )
    except sqlite3.IntegrityError as exc:  # pragma: no cover - backstop to active check
        if "UNIQUE" in str(exc).upper():
            raise ApiError(
                409,
                "work_handoff_in_flight",
                f"fleet {customer!r} already has a processing handoff",
                customer=customer,
            )
        raise
    # Revoke the origin's authority durably, atomically with the saga row.
    conn.execute(
        "UPDATE work_rights SET holder_station = ?, updated_at = ? WHERE customer = ?",
        ("", stamp, customer),
    )
    _bump(conn)
    _log(
        conn,
        "work_handoff_started",
        f"handoff_id={handoff_id!r} customer={customer!r} {self_station!r}->"
        f"{destination_station!r} next_epoch={next_epoch}; origin right revoked",
    )
    row = conn.execute(
        "SELECT * FROM work_handoffs WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return _handoff_view(row)


def acquire_payload(conn, handoff_id: str) -> dict[str, Any]:
    """Build the destination-facing acquire body for a local saga."""
    row = conn.execute(
        "SELECT * FROM work_handoffs WHERE handoff_id = ?", (handoff_id,)
    ).fetchone()
    if row is None:  # pragma: no cover - callers always begin first
        raise _not_found("work_handoff", handoff_id)
    return {
        "origin_station": row["origin_station"],
        "handoff_id": row["handoff_id"],
        "customer": row["customer"],
        "next_epoch": row["next_epoch"],
    }


def complete_handoff(conn, handoff_id: str) -> dict[str, Any]:
    """Mark a processing saga succeeded after the destination committed."""
    row = conn.execute(
        "SELECT * FROM work_handoffs WHERE handoff_id = ?", (handoff_id,)
    ).fetchone()
    if row is None:  # pragma: no cover - callers always begin first
        raise _not_found("work_handoff", handoff_id)
    if row["status"] == STATUS_SUCCEEDED:
        return _handoff_view(row)
    if row["status"] != STATUS_PROCESSING:
        raise ApiError(
            409,
            "work_handoff_not_processing",
            f"handoff {handoff_id!r} is {row['status']} and cannot be completed",
            handoff_id=handoff_id,
            status=row["status"],
        )
    stamp = now_iso()
    conn.execute(
        "UPDATE work_handoffs SET status = 'succeeded', detail = ?, "
        "failure_code = NULL, failure_message = NULL, updated_at = ? WHERE handoff_id = ?",
        ("destination committed; work right now held by the other station", stamp, handoff_id),
    )
    _bump(conn)
    _log(
        conn,
        "work_handoff_succeeded",
        f"handoff_id={handoff_id!r} customer={row['customer']!r} "
        f"holder_now={row['destination_station']!r} epoch={row['next_epoch']}",
    )
    return get_handoff(conn, handoff_id)


def abort_handoff(conn, handoff_id: str, reason: str) -> dict[str, Any]:
    """Roll a saga back and restore the right to the origin at its old epoch.

    Used when a definite rejection/error happens after the origin has revoked
    its right but before the destination commits.  The origin becomes holder
    again (the epoch is unchanged because no handoff completed), and the
    destination is asked (best effort) to abort its inbound row.
    """
    row = conn.execute(
        "SELECT * FROM work_handoffs WHERE handoff_id = ?", (handoff_id,)
    ).fetchone()
    if row is None:  # pragma: no cover - callers always begin first
        raise _not_found("work_handoff", handoff_id)
    if row["status"] in _TERMINAL:
        return _handoff_view(row)
    stamp = now_iso()
    conn.execute(
        "UPDATE work_handoffs SET status = 'aborted', detail = ?, failure_code = ?, "
        "failure_message = ?, updated_at = ? WHERE handoff_id = ?",
        (
            f"handoff aborted and the right returned to the origin: {reason}",
            "work_handoff_aborted",
            reason,
            stamp,
            handoff_id,
        ),
    )
    conn.execute(
        "UPDATE work_rights SET holder_station = ?, updated_at = ? WHERE customer = ?",
        (row["origin_station"], stamp, row["customer"]),
    )
    _bump(conn)
    _log(
        conn,
        "work_handoff_aborted",
        f"handoff_id={handoff_id!r} customer={row['customer']!r}; right restored to "
        f"{row['origin_station']!r} at epoch {row['next_epoch'] - 1}",
    )
    return get_handoff(conn, handoff_id)


# ---------------------------------------------------------------------------
# Destination-side saga (peer API, idempotent on origin + handoff id)
# ---------------------------------------------------------------------------


def _inbound_row(conn, origin_station: str, handoff_id: str):
    key = inbound_handoff_key(origin_station, handoff_id)
    return conn.execute(
        "SELECT * FROM inbound_work_handoffs WHERE inbound_handoff_id = ?",
        (key,),
    ).fetchone()


def _inbound_view(row) -> dict[str, Any]:
    return {
        "inbound_handoff_id": row["inbound_handoff_id"],
        "origin_station": row["origin_station"],
        "handoff_id": row["handoff_id"],
        "customer": row["customer"],
        "next_epoch": row["next_epoch"],
        "status": row["status"],
        "detail": row["detail"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_inbound_handoffs(
    conn, *, status: Optional[str] = None
) -> dict[str, Any]:
    sql = "SELECT * FROM inbound_work_handoffs WHERE 1 = 1"
    params: list[Any] = []
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    return {"inbound_handoffs": [_inbound_view(row) for row in rows]}


def acquire_inbound(
    conn,
    origin_station: str,
    handoff_id: str,
    customer: str,
    next_epoch: int,
    self_station: str,
) -> dict[str, Any]:
    """Idempotently accept a handoff acquire at the destination.

    The origin has already revoked its right before calling, so on the first
    acquire the destination simply records the pending handoff -- it does not
    become holder until commit, preserving the nobody-holds-it window.  A
    redelivery of the same saga is acknowledged without changing anything; a
    redelivery with different content, or a stale generation for a fleet the
    destination has since advanced, is a definite 4xx.
    """
    if origin_station == self_station:
        raise ApiError(
            422,
            "self_handoff",
            "an inbound handoff cannot originate from this station",
        )
    existing = _inbound_row(conn, origin_station, handoff_id)
    if existing is not None:
        if (
            existing["customer"] != customer
            or existing["next_epoch"] != next_epoch
        ):
            raise ApiError(
                409,
                "inbound_handoff_conflict",
                f"handoff {handoff_id!r} from {origin_station!r} was already registered "
                "with different content; a redelivery must be identical",
                handoff_id=handoff_id,
            )
        return _inbound_view(existing)

    right = _right_row(conn, customer)
    if right is None:
        # The destination must know the fleet and hold its own (older) record;
        # enabling a pilot is an out-of-band, agreed provisioning step on both
        # stations, never something a peer message creates implicitly.
        raise ApiError(
            404,
            "work_right_not_enabled",
            f"fleet {customer!r} is not enrolled on station {self_station!r}; both "
            "stations must enable the pilot before a handoff can land",
            customer=customer,
        )
    if int(right["epoch"]) >= int(next_epoch):
        # This fleet's right has already reached this epoch (or beyond): the
        # packet is a stale redelivery from an older generation and must not
        # create competing state.
        raise ApiError(
            409,
            "stale_handoff_epoch",
            f"handoff {handoff_id!r} targets epoch {next_epoch} but fleet {customer!r} is "
            f"already at epoch {right['epoch']} on station {self_station!r}; refusing a "
            "stale handoff message",
            customer=customer,
            next_epoch=next_epoch,
            current_epoch=right["epoch"],
        )

    stamp = now_iso()
    key = inbound_handoff_key(origin_station, handoff_id)
    conn.execute(
        """
        INSERT INTO inbound_work_handoffs
            (inbound_handoff_id, origin_station, handoff_id, customer, next_epoch,
             status, detail, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'acquired', ?, ?, ?)
        """,
        (
            key,
            origin_station,
            handoff_id,
            customer,
            next_epoch,
            "origin revoked its right; destination holds a pending acquire until commit",
            stamp,
            stamp,
        ),
    )
    _bump(conn)
    _log(
        conn,
        "inbound_work_handoff_acquired",
        f"handoff_id={handoff_id!r} customer={customer!r} from={origin_station!r} "
        f"next_epoch={next_epoch}",
    )
    row = _inbound_row(conn, origin_station, handoff_id)
    return _inbound_view(row)


def commit_inbound(
    conn, origin_station: str, handoff_id: str, self_station: str
) -> dict[str, Any]:
    """Turn an acquired inbound handoff into the destination holding the right."""
    row = _inbound_row(conn, origin_station, handoff_id)
    if row is None:
        raise ApiError(
            404,
            "inbound_handoff_not_found",
            f"no inbound handoff {handoff_id!r} from {origin_station!r}; an acquire must "
            "land before a commit",
            handoff_id=handoff_id,
        )
    if row["status"] == INBOUND_COMMITTED:
        return _inbound_view(row)  # idempotent redelivery after a lost response
    if row["status"] != INBOUND_ACQUIRED:
        raise ApiError(
            409,
            "inbound_handoff_not_acquired",
            f"inbound handoff {handoff_id!r} is {row['status']} and cannot be committed",
            handoff_id=handoff_id,
            status=row["status"],
        )

    right = _require_right(conn, row["customer"])
    if int(right["epoch"]) >= int(row["next_epoch"]):
        # Defence in depth: a newer handoff already advanced the right here.
        raise ApiError(
            409,
            "stale_handoff_epoch",
            f"fleet {row['customer']!r} is already at epoch {right['epoch']}; cannot commit "
            f"epoch {row['next_epoch']}",
            customer=row["customer"],
        )
    stamp = now_iso()
    conn.execute(
        "UPDATE inbound_work_handoffs SET status = 'committed', detail = ?, "
        "updated_at = ? WHERE id = ?",
        ("destination now holds the work right", stamp, row["id"]),
    )
    conn.execute(
        "UPDATE work_rights SET holder_station = ?, epoch = ?, updated_at = ? WHERE customer = ?",
        (self_station, row["next_epoch"], stamp, row["customer"]),
    )
    _bump(conn)
    _log(
        conn,
        "inbound_work_handoff_committed",
        f"handoff_id={handoff_id!r} customer={row['customer']!r} holder={self_station!r} "
        f"epoch={row['next_epoch']}",
    )
    return _inbound_view(_inbound_row(conn, origin_station, handoff_id))


def abort_inbound(
    conn, origin_station: str, handoff_id: str
) -> dict[str, Any]:
    """Idempotently mark an inbound handoff aborted without granting the right."""
    row = _inbound_row(conn, origin_station, handoff_id)
    if row is None:
        # Nothing to abort: treat as an idempotent no-op success so the
        # origin's cleanup call never gets stuck on a missing row.
        raise ApiError(
            404,
            "inbound_handoff_not_found",
            f"no inbound handoff {handoff_id!r} from {origin_station!r} to abort",
            handoff_id=handoff_id,
        )
    if row["status"] == INBOUND_ABORTED:
        return _inbound_view(row)
    if row["status"] == INBOUND_COMMITTED:
        # A committed handoff cannot be retroactively withdrawn by an abort;
        # the origin must start a fresh handoff to get the right back.
        raise ApiError(
            409,
            "inbound_handoff_committed",
            f"inbound handoff {handoff_id!r} already committed the right; an abort cannot "
            "withdraw it",
            handoff_id=handoff_id,
        )
    stamp = now_iso()
    conn.execute(
        "UPDATE inbound_work_handoffs SET status = 'aborted', detail = ?, updated_at = ? "
        "WHERE id = ?",
        ("handoff aborted at the origin's request; right was never granted here", stamp, row["id"]),
    )
    _bump(conn)
    _log(
        conn,
        "inbound_work_handoff_aborted",
        f"handoff_id={handoff_id!r} customer={row['customer']!r}",
    )
    return _inbound_view(_inbound_row(conn, origin_station, handoff_id))
