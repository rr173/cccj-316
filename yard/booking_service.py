"""Domain rules for reservations, maintenance blocks and cross-yard transfers.

Two yard instances run this same code against **separate SQLite files** and
coordinate only through the small, idempotent HTTP protocol implemented in
:mod:`yard.peering`.  Every local mutation runs inside a ``BEGIN IMMEDIATE``
transaction, so all read-check-write cycles below are serialised across threads
and processes.

Time model
----------
All windows are integer-minute half-open intervals ``[start_min, end_min)``.
Two windows on one pile overlap iff ``a.start < b.end AND b.start < a.end``;
back-to-back windows (``a.end == b.start``) do not overlap.

Three kinds of rows can occupy a pile's time, and the *same* overlap rule
applies to every new occupant -- including maintenance blocks registered
afterwards:

1. active reservations (``booked`` or ``checked_in``);
2. ``reserved`` inbound transfer holds;
3. maintenance blocks.

A ``moved_away`` reservation keeps its audit row but occupies nothing, so the
origin slot is immediately rebookable once a move succeeds.

Transfer saga
-------------
The origin drives the saga with the client's idempotency key (``request_id``):

    origin ``processing``
        -- reserve --> destination ``reserved`` (slot protected, no booking yet)
        -- commit --> destination creates the reservation, row ``committed``
    origin marks ``succeeded`` and retires its own reservation (``moved_away``)

Definite rejections (HTTP 4xx) fail the move and leave the origin reservation
and slot fully usable.  Lost responses / timeouts / 5xx are *never* rejections:
the move stays ``processing`` and every protected slot stays protected until
the same ``request_id`` is retried, which resumes the saga idempotently.  No
background job and no manual database edit is required.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Optional

from .service import ApiError, _bump, _log, now_iso

# Statuses that actually occupy a pile's time.
_ACTIVE_RESERVATION_STATUSES = ("booked", "checked_in")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _not_found(what: str, ident: Any) -> ApiError:
    return ApiError(404, "not_found", f"{what} {ident} does not exist")


def content_hash(payload: dict[str, Any]) -> str:
    """Stable hash pinning the exact content of an idempotency key."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def inbound_key(origin_station: str, request_id: str) -> str:
    return f"{origin_station}:{request_id}"


def _pile_exists(conn, pile_id: int) -> bool:
    return conn.execute("SELECT 1 FROM piles WHERE id = ?", (pile_id,)).fetchone() is not None


def _has_overlap(
    conn, pile_id: int, start_min: int, end_min: int, *, exclude: Optional[str] = None
) -> bool:
    """Whether any active occupant of ``pile_id`` overlaps the window.

    ``exclude`` is an inbound key whose own hold is skipped (used when a hold
    is re-validated at commit time).
    """
    rows = conn.execute(
        """
        SELECT start_min AS s, end_min AS e FROM reservations
         WHERE pile_id = ? AND status IN ('booked', 'checked_in')
        UNION ALL
        SELECT start_min AS s, end_min AS e FROM inbound_transfers
         WHERE dest_pile_id = ? AND status = 'reserved'
           AND (? IS NULL OR inbound_transfer_id <> ?)
        UNION ALL
        SELECT start_min AS s, end_min AS e FROM maintenance_blocks
         WHERE pile_id = ?
        """,
        (pile_id, pile_id, exclude, exclude, pile_id),
    ).fetchall()
    return any(row["s"] < end_min and start_min < row["e"] for row in rows)


# ---------------------------------------------------------------------------
# Reservations
# ---------------------------------------------------------------------------


def create_reservation(
    conn, pile_id: int, customer: str, start_min: int, end_min: int
) -> dict[str, Any]:
    if not _pile_exists(conn, pile_id):
        raise _not_found("pile", pile_id)
    if _has_overlap(conn, pile_id, start_min, end_min):
        raise ApiError(
            409,
            "slot_conflict",
            f"pile {pile_id} is already occupied for [{start_min}, {end_min})",
            pile_id=pile_id,
            start_min=start_min,
            end_min=end_min,
        )
    stamp = now_iso()
    cur = conn.execute(
        """
        INSERT INTO reservations
            (pile_id, customer, start_min, end_min, status, created_at)
        VALUES (?, ?, ?, ?, 'booked', ?)
        """,
        (pile_id, customer.strip(), start_min, end_min, stamp),
    )
    reservation_id = int(cur.lastrowid)
    _bump(conn)
    _log(
        conn,
        "reservation_created",
        f"reservation_id={reservation_id} pile_id={pile_id} [{start_min},{end_min})",
    )
    return get_reservation(conn, reservation_id)


def _reservation_view(conn, row) -> dict[str, Any]:
    frozen = conn.execute(
        "SELECT 1 FROM transfers WHERE reservation_id = ? AND status = 'processing' LIMIT 1",
        (row["id"],),
    ).fetchone()
    return {
        "id": row["id"],
        "pile_id": row["pile_id"],
        "customer": row["customer"],
        "start_min": row["start_min"],
        "end_min": row["end_min"],
        "status": row["status"],
        "checked_in_at": row["checked_in_at"],
        "moved_request_id": row["moved_request_id"],
        "created_at": row["created_at"],
        "can_check_in": row["status"] == "booked" and frozen is None,
    }


def get_reservation(conn, reservation_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
    ).fetchone()
    if row is None:
        raise _not_found("reservation", reservation_id)
    return _reservation_view(conn, row)


def list_reservations(
    conn, pile_id: Optional[int] = None, status: Optional[str] = None
) -> dict[str, Any]:
    sql = "SELECT * FROM reservations WHERE 1 = 1"
    params: list[Any] = []
    if pile_id is not None:
        sql += " AND pile_id = ?"
        params.append(pile_id)
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY start_min, id"
    rows = conn.execute(sql, params).fetchall()
    return {"reservations": [_reservation_view(conn, row) for row in rows]}


def check_in(conn, reservation_id: int) -> dict[str, Any]:
    """Redeem a local reservation once.  Purely a booking核销 operation."""
    row = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
    ).fetchone()
    if row is None:
        raise _not_found("reservation", reservation_id)
    if row["status"] == "checked_in":
        raise ApiError(
            409, "already_checked_in", f"reservation {reservation_id} is already checked in"
        )
    if row["status"] == "moved_away":
        raise ApiError(
            409,
            "reservation_moved",
            f"reservation {reservation_id} has been moved to another station",
        )
    frozen = conn.execute(
        "SELECT 1 FROM transfers WHERE reservation_id = ? AND status = 'processing' LIMIT 1",
        (reservation_id,),
    ).fetchone()
    if frozen is not None:
        raise ApiError(
            409,
            "transfer_processing",
            f"reservation {reservation_id} is frozen while transfer is processing",
        )
    stamp = now_iso()
    conn.execute(
        "UPDATE reservations SET status = 'checked_in', checked_in_at = ? WHERE id = ?",
        (stamp, reservation_id),
    )
    _bump(conn)
    _log(conn, "reservation_checked_in", f"reservation_id={reservation_id}")
    return {"status": "checked_in", "reservation": get_reservation(conn, reservation_id)}


# ---------------------------------------------------------------------------
# Maintenance blocks
# ---------------------------------------------------------------------------


def create_maintenance(
    conn, pile_id: int, start_min: int, end_min: int, reason: str
) -> dict[str, Any]:
    if not _pile_exists(conn, pile_id):
        raise _not_found("pile", pile_id)
    # Later-registered blocks obey the exact same overlap rule, against active
    # reservations, transfer holds and earlier blocks.
    if _has_overlap(conn, pile_id, start_min, end_min):
        raise ApiError(
            409,
            "slot_conflict",
            f"pile {pile_id} is already occupied for [{start_min}, {end_min})",
            pile_id=pile_id,
            start_min=start_min,
            end_min=end_min,
        )
    stamp = now_iso()
    cur = conn.execute(
        """
        INSERT INTO maintenance_blocks
            (pile_id, start_min, end_min, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (pile_id, start_min, end_min, reason.strip(), stamp),
    )
    block_id = int(cur.lastrowid)
    _bump(conn)
    _log(
        conn,
        "maintenance_created",
        f"maintenance_id={block_id} pile_id={pile_id} [{start_min},{end_min})",
    )
    return get_maintenance(conn, block_id)


def get_maintenance(conn, block_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM maintenance_blocks WHERE id = ?", (block_id,)
    ).fetchone()
    if row is None:
        raise _not_found("maintenance_block", block_id)
    return dict(row)


def list_maintenance(conn, pile_id: Optional[int] = None) -> dict[str, Any]:
    if pile_id is None:
        rows = conn.execute(
            "SELECT * FROM maintenance_blocks ORDER BY start_min, id"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM maintenance_blocks WHERE pile_id = ? ORDER BY start_min, id",
            (pile_id,),
        ).fetchall()
    return {"blocks": [dict(row) for row in rows]}


# ---------------------------------------------------------------------------
# Origin side: transfer saga
# ---------------------------------------------------------------------------


def _transfer_view(row) -> dict[str, Any]:
    return {
        "request_id": row["request_id"],
        "reservation_id": row["reservation_id"],
        "destination_station": row["destination_station"],
        "dest_pile_id": row["dest_pile_id"],
        "start_min": row["start_min"],
        "end_min": row["end_min"],
        "status": row["status"],
        "inbound_transfer_id": row["inbound_transfer_id"],
        "new_reservation_id": row["new_reservation_id"],
        "failure_code": row["failure_code"],
        "failure_message": row["failure_message"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_transfer(conn, request_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM transfers WHERE request_id = ?", (request_id,)
    ).fetchone()
    if row is None:
        raise _not_found("transfer", request_id)
    return _transfer_view(row)


def list_transfers(conn, status: Optional[str] = None) -> dict[str, Any]:
    if status is None:
        rows = conn.execute("SELECT * FROM transfers ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM transfers WHERE status = ? ORDER BY id", (status,)
        ).fetchall()
    return {"transfers": [_transfer_view(row) for row in rows]}


def prepare_transfer(conn, body: Any, station_id: str) -> tuple[dict[str, Any], str]:
    """Look up an existing saga inside one local serialised transaction.

    Returns ``(transfer_view, next_phase)`` where ``next_phase`` is one of
    ``reserve``, ``commit`` or ``terminal``.  Raises ``LookupError`` when the
    request id is new; the caller resolves the destination station *before*
    opening a saga, so an invalid destination never leaves a stuck
    ``processing`` row behind.  No HTTP happens here.
    """
    request_id = body.request_id
    digest = content_hash(
        {
            "reservation_id": body.reservation_id,
            "destination_station": body.destination_station,
            "dest_pile_id": body.dest_pile_id,
            "start_min": body.start_min,
            "end_min": body.end_min,
        }
    )
    existing = conn.execute(
        "SELECT * FROM transfers WHERE request_id = ?", (request_id,)
    ).fetchone()
    if existing is not None:
        if existing["content_hash"] != digest:
            raise ApiError(
                409,
                "transfer_request_conflict",
                f"request_id {request_id!r} already carries different transfer content; "
                "retrying an idempotency key requires an identical payload",
                request_id=request_id,
            )
        view = _transfer_view(existing)
        if existing["status"] != "processing":
            return view, "terminal"
        # The destination may already have committed during an earlier attempt;
        # re-running the idempotent reserve tells us.
        return view, "reserve"
    raise LookupError(request_id)


def open_transfer(conn, body: Any, station_id: str) -> tuple[dict[str, Any], str]:
    """Create the origin saga row for a brand-new request id.

    The destination station has already been resolved by the caller.
    """
    request_id = body.request_id
    digest = content_hash(
        {
            "reservation_id": body.reservation_id,
            "destination_station": body.destination_station,
            "dest_pile_id": body.dest_pile_id,
            "start_min": body.start_min,
            "end_min": body.end_min,
        }
    )
    stamp = now_iso()
    reservation = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (body.reservation_id,)
    ).fetchone()
    if reservation is None:
        raise _not_found("reservation", body.reservation_id)
    if reservation["status"] == "checked_in":
        raise ApiError(
            409,
            "reservation_checked_in",
            "a checked-in reservation can no longer be transferred",
        )
    if reservation["status"] == "moved_away":
        raise ApiError(
            409,
            "reservation_moved",
            "this reservation has already been moved away",
        )
    try:
        conn.execute(
            """
            INSERT INTO transfers
                (request_id, content_hash, reservation_id, destination_station,
                 dest_pile_id, start_min, end_min, status, inbound_transfer_id,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'processing', ?, ?, ?)
            """,
            (
                request_id,
                digest,
                body.reservation_id,
                body.destination_station,
                body.dest_pile_id,
                body.start_min,
                body.end_min,
                inbound_key(station_id, request_id),
                stamp,
                stamp,
            ),
        )
    except sqlite3.IntegrityError as exc:
        # The partial unique index ux_transfers_active_reservation: another
        # in-flight transfer already owns this reservation.
        if "UNIQUE" in str(exc).upper():
            raise ApiError(
                409,
                "transfer_in_progress",
                f"reservation {body.reservation_id} already has a processing transfer",
            )
        raise
    _bump(conn)
    _log(
        conn,
        "transfer_created",
        f"request_id={request_id} reservation_id={body.reservation_id} "
        f"-> {body.destination_station} pile {body.dest_pile_id} "
        f"[{body.start_min},{body.end_min})",
    )
    return get_transfer(conn, request_id), "reserve"


def reserve_payload(conn, transfer: dict[str, Any], station_id: str) -> dict[str, Any]:
    """Build the idempotent body for the destination reserve call."""
    customer = conn.execute(
        "SELECT customer FROM reservations WHERE id = ?", (transfer["reservation_id"],)
    ).fetchone()["customer"]
    return {
        "origin_station": station_id,
        "request_id": transfer["request_id"],
        "origin_reservation_id": transfer["reservation_id"],
        "dest_pile_id": transfer["dest_pile_id"],
        "start_min": transfer["start_min"],
        "end_min": transfer["end_min"],
        "customer": customer,
    }


def apply_reserve_outcome(
    conn, request_id: str, outcome: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Record a *definite* reserve response and decide the next saga phase.

    ``outcome`` is the decoded JSON body of a 2xx response.  Network failures
    never reach this function: the caller leaves the saga in ``processing``.
    """
    transfer = conn.execute(
        "SELECT * FROM transfers WHERE request_id = ?", (request_id,)
    ).fetchone()
    if transfer is None:  # pragma: no cover - prepare() always creates the row
        raise _not_found("transfer", request_id)
    if transfer["status"] != "processing":
        return _transfer_view(transfer), "terminal"
    remote_status = outcome["inbound_transfer"]["status"]
    conn.execute(
        "UPDATE transfers SET updated_at = ? WHERE request_id = ?",
        (now_iso(), request_id),
    )
    if remote_status == "committed":
        # A previous attempt already completed the destination side but its
        # response was lost: finish locally instead of committing twice.
        return _apply_remote_commit(conn, transfer, outcome["inbound_transfer"])
    # remote_status == 'reserved'
    return _transfer_view(
        conn.execute("SELECT * FROM transfers WHERE request_id = ?", (request_id,)).fetchone()
    ), "commit"


def apply_reserve_failure(
    conn, request_id: str, code: str, message: str
) -> dict[str, Any]:
    """A definite 4xx rejection of the reserve: fail the saga locally.

    No remote hold exists on this path, so the origin reservation and slot are
    simply restored to normal availability.
    """
    transfer = conn.execute(
        "SELECT * FROM transfers WHERE request_id = ?", (request_id,)
    ).fetchone()
    if transfer is None:
        raise _not_found("transfer", request_id)
    if transfer["status"] != "processing":
        return _transfer_view(transfer)
    conn.execute(
        "UPDATE transfers SET status = 'failed', failure_code = ?, failure_message = ?, "
        "updated_at = ? WHERE request_id = ?",
        (code, message, now_iso(), request_id),
    )
    _bump(conn)
    _log(conn, "transfer_failed", f"request_id={request_id} code={code}")
    return get_transfer(conn, request_id)


def apply_commit_outcome(
    conn, request_id: str, outcome: dict[str, Any]
) -> dict[str, Any]:
    """Destination confirmed the new reservation: retire the origin one."""
    transfer = conn.execute(
        "SELECT * FROM transfers WHERE request_id = ?", (request_id,)
    ).fetchone()
    if transfer is None:
        raise _not_found("transfer", request_id)
    if transfer["status"] != "processing":
        return _transfer_view(transfer)
    view, _phase = _apply_remote_commit(conn, transfer, outcome["inbound_transfer"])
    return view


def _apply_remote_commit(conn, transfer_row, inbound: dict[str, Any]) -> tuple[dict[str, Any], str]:
    new_reservation_id = inbound["new_reservation_id"]
    request_id = transfer_row["request_id"]
    stamp = now_iso()
    # All three changes are one atomic local transaction: either the origin
    # retires its booking exactly when the saga succeeds, or nothing moves.
    conn.execute(
        "UPDATE transfers SET status = 'succeeded', new_reservation_id = ?, "
        "updated_at = ? WHERE request_id = ?",
        (new_reservation_id, stamp, request_id),
    )
    conn.execute(
        "UPDATE reservations SET status = 'moved_away', moved_request_id = ? WHERE id = ?",
        (request_id, transfer_row["reservation_id"]),
    )
    _bump(conn)
    _log(
        conn,
        "transfer_succeeded",
        f"request_id={request_id} new_reservation_id={new_reservation_id}",
    )
    return get_transfer(conn, request_id), "terminal"


def apply_commit_failure(conn, request_id: str, code: str, message: str) -> dict[str, Any]:
    transfer = conn.execute(
        "SELECT * FROM transfers WHERE request_id = ?", (request_id,)
    ).fetchone()
    if transfer is None:
        raise _not_found("transfer", request_id)
    if transfer["status"] != "processing":
        return _transfer_view(transfer)
    conn.execute(
        "UPDATE transfers SET status = 'failed', failure_code = ?, failure_message = ?, "
        "updated_at = ? WHERE request_id = ?",
        (code, message, now_iso(), request_id),
    )
    _bump(conn)
    _log(conn, "transfer_failed", f"request_id={request_id} code={code}")
    return get_transfer(conn, request_id)


# ---------------------------------------------------------------------------
# Destination side: inbound saga records
# ---------------------------------------------------------------------------


def _inbound_view(row) -> dict[str, Any]:
    return {
        "inbound_transfer_id": row["inbound_transfer_id"],
        "origin_station": row["origin_station"],
        "request_id": row["request_id"],
        "origin_reservation_id": row["origin_reservation_id"],
        "dest_pile_id": row["dest_pile_id"],
        "start_min": row["start_min"],
        "end_min": row["end_min"],
        "customer": row["customer"],
        "status": row["status"],
        "new_reservation_id": row["new_reservation_id"],
        "detail": row["detail"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def reserve_inbound(conn, body: Any) -> dict[str, Any]:
    """Idempotent slot hold.  Creates no reservation yet."""
    key = inbound_key(body.origin_station, body.request_id)
    digest = content_hash(
        {
            "origin_reservation_id": body.origin_reservation_id,
            "dest_pile_id": body.dest_pile_id,
            "start_min": body.start_min,
            "end_min": body.end_min,
            "customer": body.customer,
        }
    )
    stamp = now_iso()
    existing = conn.execute(
        "SELECT * FROM inbound_transfers WHERE inbound_transfer_id = ?", (key,)
    ).fetchone()
    if existing is not None:
        if existing["content_hash"] != digest:
            raise ApiError(
                409,
                "inbound_request_conflict",
                f"inbound key {key!r} already carries different content",
                inbound_transfer_id=key,
            )
        # Idempotent redelivery: never take the slot twice.
        return _inbound_view(existing)

    if not _pile_exists(conn, body.dest_pile_id):
        raise _not_found("pile", body.dest_pile_id)
    if _has_overlap(
        conn, body.dest_pile_id, body.start_min, body.end_min, exclude=key
    ):
        raise ApiError(
            409,
            "slot_conflict",
            f"destination pile {body.dest_pile_id} is occupied for "
            f"[{body.start_min}, {body.end_min})",
            pile_id=body.dest_pile_id,
            start_min=body.start_min,
            end_min=body.end_min,
        )
    conn.execute(
        """
        INSERT INTO inbound_transfers
            (inbound_transfer_id, origin_station, request_id, content_hash,
             origin_reservation_id, dest_pile_id, start_min, end_min, customer,
             status, detail, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)
        """,
        (
            key,
            body.origin_station,
            body.request_id,
            digest,
            body.origin_reservation_id,
            body.dest_pile_id,
            body.start_min,
            body.end_min,
            body.customer.strip(),
            "slot held pending origin commit",
            stamp,
            stamp,
        ),
    )
    _bump(conn)
    _log(conn, "inbound_reserved", f"inbound_transfer_id={key}")
    row = conn.execute(
        "SELECT * FROM inbound_transfers WHERE inbound_transfer_id = ?", (key,)
    ).fetchone()
    return _inbound_view(row)


def commit_inbound(conn, origin_station: str, request_id: str) -> dict[str, Any]:
    """Turn a hold into a real reservation.  Idempotent."""
    key = inbound_key(origin_station, request_id)
    row = conn.execute(
        "SELECT * FROM inbound_transfers WHERE inbound_transfer_id = ?", (key,)
    ).fetchone()
    if row is None:
        raise _not_found("inbound_transfer", key)
    if row["status"] == "committed":
        return _inbound_view(row)
    if row["status"] in ("released", "rejected"):
        raise ApiError(
            409,
            "inbound_terminated",
            f"inbound transfer {key} is {row['status']} and cannot be committed",
            inbound_transfer_id=key,
        )
    # Re-validate under the current write lock.  The hold itself blocked all
    # overlapping occupants, so this only fails if the hold was bypassed.
    if _has_overlap(
        conn, row["dest_pile_id"], row["start_min"], row["end_min"], exclude=key
    ):
        conn.execute(
            "UPDATE inbound_transfers SET status = 'rejected', detail = ?, "
            "updated_at = ? WHERE inbound_transfer_id = ?",
            ("slot no longer free at commit", now_iso(), key),
        )
        _bump(conn)
        _log(conn, "inbound_rejected", f"inbound_transfer_id={key}")
        raise ApiError(409, "slot_conflict", f"destination slot for {key} is no longer free")

    stamp = now_iso()
    # The customer name travelled in the idempotent reserve payload and is
    # stored on the hold; the origin reservation id refers to another station's
    # database and is deliberately not a local foreign key.
    cur = conn.execute(
        """
        INSERT INTO reservations
            (pile_id, customer, start_min, end_min, status, created_at)
        VALUES (?, ?, ?, ?, 'booked', ?)
        """,
        (row["dest_pile_id"], row["customer"], row["start_min"], row["end_min"], stamp),
    )
    new_reservation_id = int(cur.lastrowid)
    conn.execute(
        "UPDATE inbound_transfers SET status = 'committed', new_reservation_id = ?, "
        "detail = ?, updated_at = ? WHERE inbound_transfer_id = ?",
        (new_reservation_id, "reservation created", stamp, key),
    )
    _bump(conn)
    _log(
        conn,
        "inbound_committed",
        f"inbound_transfer_id={key} new_reservation_id={new_reservation_id}",
    )
    return _inbound_view(
        conn.execute(
            "SELECT * FROM inbound_transfers WHERE inbound_transfer_id = ?", (key,)
        ).fetchone()
    )


def release_inbound(conn, origin_station: str, request_id: str) -> dict[str, Any]:
    """Release a hold.  Idempotent; a committed hold cannot be un-committed.

    An unknown key is answered as an empty, already-terminal record shape via
    404 at the API; callers treat release as best-effort, so that is harmless.
    """
    key = inbound_key(origin_station, request_id)
    row = conn.execute(
        "SELECT * FROM inbound_transfers WHERE inbound_transfer_id = ?", (key,)
    ).fetchone()
    if row is None:
        raise _not_found("inbound_transfer", key)
    if row["status"] == "reserved":
        conn.execute(
            "UPDATE inbound_transfers SET status = 'released', detail = ?, "
            "updated_at = ? WHERE inbound_transfer_id = ?",
            ("released by origin", now_iso(), key),
        )
        _bump(conn)
        _log(conn, "inbound_released", f"inbound_transfer_id={key}")
    return _inbound_view(
        conn.execute(
            "SELECT * FROM inbound_transfers WHERE inbound_transfer_id = ?", (key,)
        ).fetchone()
    )


def list_inbound(conn, status: Optional[str] = None) -> dict[str, Any]:
    if status is None:
        rows = conn.execute(
            "SELECT * FROM inbound_transfers ORDER BY id"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM inbound_transfers WHERE status = ? ORDER BY id", (status,)
        ).fetchall()
    return {"inbound_transfers": [_inbound_view(row) for row in rows]}
