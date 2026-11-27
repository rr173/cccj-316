"""Domain rules and quota accounting for the virtual charge yard.

Rules implemented here
----------------------
* Targets are submitted as a whole-yard set.  Each target is 0 (off) or inside
  the vehicle's declared ``[min_w, max_w]`` band.  The submitted sum must not
  exceed the cap **in force at submission time**.  Lowering the cap later
  keeps every target as it was; the yard simply reports itself over cap.
* A newly connected vehicle starts at confirmed power 0 and target 0.
* A dispatch copies the pile's current target into a new immutable command.
  One pile has at most one outstanding command.  Dispatching does not change
  confirmed power.
* While a command is outstanding, the pile occupies ``max(confirmed, target)``
  of the cap.  A pending decrease therefore frees nothing until its success
  receipt arrives; an expected in-flight decrease is never handed to another
  pile as extra headroom.
* A success receipt sets confirmed power to the value it reports and closes
  the command.  The reported value may not exceed the command's target -- that
  power was never reserved against the cap -- but it may be lower, which just
  frees quota.  An explicit failure keeps the old confirmed power and closes
  the command.  An "unknown" result leaves the command pending at the same
  occupancy, waiting for an explicit receipt for that same command.
* A receipt is addressed to a specific command id.  A duplicate or late
  receipt for an already resolved command is recorded and never applied, so
  it cannot land on a newer command.
* Increasing commands are admitted only when the resulting expected
  occupation stays within the cap.  Non-increasing commands are admitted even
  while the yard is over its cap, which is how a derated yard sheds load.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Optional


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ApiError(Exception):
    """An error that maps onto one JSON response."""

    def __init__(self, status_code: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra


def _not_found(what: str, ident: Any) -> ApiError:
    return ApiError(404, "not_found", f"{what} {ident} does not exist")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def target_is_valid(target_w: int, min_w: int, max_w: int) -> bool:
    """A target is either exactly zero (off) or inside the declared band."""
    return target_w == 0 or (min_w <= target_w <= max_w)


# ---------------------------------------------------------------------------
# Snapshot of the whole yard
# ---------------------------------------------------------------------------


def build_snapshot(conn) -> dict[str, Any]:
    """Read a consistent picture of the yard and derive all quota figures.

    Invariants, per pile and in aggregate:
      * ``occupation = confirmed`` when no command is outstanding;
      * ``occupation = max(confirmed, pending target)`` while one is;
      * ``state.occupation_w == state.confirmed_w + state.in_flight_w``;
      * ``available_w == max(0, cap - occupation)`` and never includes an
        expected in-flight decrease.
    """
    settings = conn.execute("SELECT cap_w, version FROM yard_settings WHERE id = 1").fetchone()
    if settings is None:  # pragma: no cover - initialize() seeds this row
        raise RuntimeError("yard_settings row is missing")
    cap_w: int = settings["cap_w"]
    version: int = settings["version"]

    vehicle_rows = conn.execute(
        """
        SELECT v.id, v.pile_id, v.label, v.min_w, v.max_w, v.target_w,
               v.confirmed_w, v.created_at, v.updated_at,
               p.label AS pile_label
          FROM vehicles v
          JOIN piles p ON p.id = v.pile_id
         ORDER BY v.id
        """
    ).fetchall()

    pending_rows = conn.execute(
        "SELECT id, pile_id, vehicle_id, seq, target_w, confirmed_at_send_w, created_at "
        "FROM commands WHERE status = 'pending'"
    ).fetchall()
    pending_by_vehicle = {row["vehicle_id"]: row for row in pending_rows}
    pending_by_pile = {row["pile_id"]: row for row in pending_rows}

    target_sum_w = 0
    confirmed_sum_w = 0
    in_flight_sum_w = 0
    occupation_sum_w = 0
    vehicles: list[dict[str, Any]] = []

    for row in vehicle_rows:
        pending = pending_by_vehicle.get(row["id"])
        confirmed_w = row["confirmed_w"]
        target_w = row["target_w"]

        if pending is not None:
            pending_target_w = pending["target_w"]
            pending_upper_w: Optional[int] = max(confirmed_w, pending_target_w)
            in_flight_w = max(0, pending_target_w - confirmed_w)
            occupation_w = pending_upper_w
            pending_command_id: Optional[int] = pending["id"]
        else:
            pending_target_w = None
            pending_upper_w = None
            in_flight_w = 0
            occupation_w = confirmed_w
            pending_command_id = None

        target_sum_w += target_w
        confirmed_sum_w += confirmed_w
        in_flight_sum_w += in_flight_w
        occupation_sum_w += occupation_w

        vehicles.append(
            {
                "id": row["id"],
                "pile_id": row["pile_id"],
                "pile_label": row["pile_label"],
                "label": row["label"],
                "min_w": row["min_w"],
                "max_w": row["max_w"],
                "target_w": target_w,
                "confirmed_w": confirmed_w,
                "pending_command_id": pending_command_id,
                "pending_target_w": pending_target_w,
                "pending_upper_w": pending_upper_w,
                "occupation_w": occupation_w,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )

    # Admissibility and reasons are derived *after* the whole-yard totals are
    # known, so a pile's verdict always accounts for every other pile.
    slack_w = max(0, cap_w - occupation_sum_w)
    for vehicle in vehicles:
        if vehicle["pending_command_id"] is not None:
            vehicle["can_dispatch"] = False
            vehicle["block_reason"] = "pile_busy"
            vehicle["lead_reason"] = (
                "awaiting_receipt"
                if vehicle["target_w"] == vehicle["pending_target_w"]
                else "awaiting_receipt_then_dispatch"
            )
            vehicle["max_dispatchable_target_w"] = None
            continue

        delta = vehicle["target_w"] - vehicle["confirmed_w"]
        # A non-increasing command is always admissible (that is how a derated
        # yard sheds load).  An increasing one must keep the expected
        # occupation within the cap, i.e. the delta must fit in the slack.
        fits = delta <= 0 or delta <= slack_w
        vehicle["can_dispatch"] = fits
        vehicle["block_reason"] = None if fits else "would_exceed_cap"
        if delta == 0:
            vehicle["lead_reason"] = "in_sync"
        else:
            vehicle["lead_reason"] = "ready_to_dispatch" if fits else "blocked_by_cap"
        # Largest target a dispatch could carry now: an admissible target is
        # within confirmed + slack, clipped to the vehicle's declared band.
        vehicle["max_dispatchable_target_w"] = min(
            vehicle["max_w"], vehicle["confirmed_w"] + slack_w
        )

    state = {
        "cap_w": cap_w,
        "target_sum_w": target_sum_w,
        "target_sum_over_cap_w": max(0, target_sum_w - cap_w),
        "confirmed_w": confirmed_sum_w,
        "in_flight_w": in_flight_sum_w,
        "occupation_w": occupation_sum_w,
        "available_w": max(0, cap_w - occupation_sum_w),
        "over_cap_w": max(0, occupation_sum_w - cap_w),
        "vehicle_count": len(vehicles),
        "pending_command_count": len(pending_rows),
        "version": version,
    }

    vehicles_by_pile = {v["pile_id"]: v for v in vehicles}
    pile_rows = conn.execute(
        "SELECT id, label, prepaid_enabled, created_at FROM piles ORDER BY id"
    ).fetchall()
    piles: list[dict[str, Any]] = []
    for pile in pile_rows:
        vehicle = vehicles_by_pile.get(pile["id"])
        if vehicle is None:
            piles.append(
                {
                    "id": pile["id"],
                    "label": pile["label"],
                    "prepaid_enabled": bool(pile["prepaid_enabled"]),
                    "vehicle_id": None,
                    "vehicle_label": None,
                    "target_w": None,
                    "confirmed_w": None,
                    "pending_command_id": None,
                    "pending_target_w": None,
                    "pending_upper_w": None,
                    "occupation_w": 0,
                    "can_dispatch": False,
                    "block_reason": "no_vehicle",
                    "lead_reason": None,
                    "max_dispatchable_target_w": None,
                    "created_at": pile["created_at"],
                }
            )
        else:
            piles.append(
                {
                    "id": pile["id"],
                    "label": pile["label"],
                    "prepaid_enabled": bool(pile["prepaid_enabled"]),
                    "vehicle_id": vehicle["id"],
                    "vehicle_label": vehicle["label"],
                    "target_w": vehicle["target_w"],
                    "confirmed_w": vehicle["confirmed_w"],
                    "pending_command_id": vehicle["pending_command_id"],
                    "pending_target_w": vehicle["pending_target_w"],
                    "pending_upper_w": vehicle["pending_upper_w"],
                    "occupation_w": vehicle["occupation_w"],
                    "can_dispatch": vehicle["can_dispatch"],
                    "block_reason": vehicle["block_reason"],
                    "lead_reason": vehicle["lead_reason"],
                    "max_dispatchable_target_w": vehicle["max_dispatchable_target_w"],
                    "created_at": pile["created_at"],
                }
            )

    return {
        "state": state,
        "vehicles": vehicles,
        "piles": piles,
        "vehicles_by_id": {v["id"]: v for v in vehicles},
        "vehicles_by_pile": vehicles_by_pile,
        "pending_by_vehicle": pending_by_vehicle,
        "pending_by_pile": pending_by_pile,
    }


# ---------------------------------------------------------------------------
# Yard settings
# ---------------------------------------------------------------------------


def get_state(conn) -> dict[str, Any]:
    return build_snapshot(conn)["state"]


def set_cap(conn, cap_w: int) -> dict[str, Any]:
    """Accept any cap, including a reduction that leaves the yard over cap."""
    conn.execute(
        "UPDATE yard_settings SET cap_w = ?, version = version + 1 WHERE id = 1", (cap_w,)
    )
    _log(conn, "cap_set", f"cap_w={cap_w}")
    return build_snapshot(conn)["state"]


# ---------------------------------------------------------------------------
# Piles
# ---------------------------------------------------------------------------


def create_pile(conn, label: Optional[str]) -> dict[str, Any]:
    created_at = now_iso()
    try:
        cur = conn.execute(
            "INSERT INTO piles (label, created_at) VALUES (?, ?)", (label or "", created_at)
        )
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            raise ApiError(409, "duplicate_pile_label", f"pile label {label!r} already exists")
        raise
    pile_id = int(cur.lastrowid)
    if not label:
        conn.execute("UPDATE piles SET label = ? WHERE id = ?", (f"pile-{pile_id}", pile_id))
    _bump(conn)
    _log(conn, "pile_created", f"pile_id={pile_id}")
    return get_pile(conn, pile_id)


def get_pile(conn, pile_id: int) -> dict[str, Any]:
    for pile in build_snapshot(conn)["piles"]:
        if pile["id"] == pile_id:
            return pile
    raise _not_found("pile", pile_id)


def list_piles(conn) -> dict[str, Any]:
    snapshot = build_snapshot(conn)
    return {"piles": snapshot["piles"], "state": snapshot["state"]}


# ---------------------------------------------------------------------------
# Vehicles
# ---------------------------------------------------------------------------


def connect_vehicle(conn, pile_id: int, label: str, min_w: int, max_w: int) -> dict[str, Any]:
    snapshot = build_snapshot(conn)
    pile = None
    for candidate in snapshot["piles"]:
        if candidate["id"] == pile_id:
            pile = candidate
            break
    if pile is None:
        raise _not_found("pile", pile_id)
    if pile["vehicle_id"] is not None:
        raise ApiError(
            409,
            "pile_occupied",
            f"pile {pile_id} already has vehicle {pile['vehicle_id']} connected",
        )
    if min_w > max_w:
        raise ApiError(422, "invalid_range", "min_w must be <= max_w")

    stamp = now_iso()
    cur = conn.execute(
        """
        INSERT INTO vehicles
            (pile_id, label, min_w, max_w, target_w, confirmed_w, created_at, updated_at)
        VALUES (?, ?, ?, ?, 0, 0, ?, ?)
        """,
        (pile_id, label, min_w, max_w, stamp, stamp),
    )
    vehicle_id = int(cur.lastrowid)
    _bump(conn)
    _log(
        conn,
        "vehicle_connected",
        f"vehicle_id={vehicle_id} pile_id={pile_id} range=[{min_w},{max_w}]",
    )
    return build_snapshot(conn)["vehicles_by_id"][vehicle_id]


def get_vehicle(conn, vehicle_id: int) -> dict[str, Any]:
    vehicle = build_snapshot(conn)["vehicles_by_id"].get(vehicle_id)
    if vehicle is None:
        raise _not_found("vehicle", vehicle_id)
    return vehicle


def list_vehicles(conn) -> dict[str, Any]:
    snapshot = build_snapshot(conn)
    return {"vehicles": snapshot["vehicles"], "state": snapshot["state"]}


def update_vehicle_range(conn, vehicle_id: int, min_w: int, max_w: int) -> dict[str, Any]:
    """Change a vehicle's declared band.

    Refused while the current target, the confirmed power or an outstanding
    command's target would fall outside the new band.  The command content is
    immutable, so the operator has to settle it (or revise the target and
    dispatch) before narrowing.
    """
    vehicle = get_vehicle(conn, vehicle_id)
    if min_w > max_w:
        raise ApiError(422, "invalid_range", "min_w must be <= max_w")

    offenders: list[str] = []
    if not target_is_valid(vehicle["target_w"], min_w, max_w):
        offenders.append(f"target {vehicle['target_w']} W")
    if not target_is_valid(vehicle["confirmed_w"], min_w, max_w):
        offenders.append(f"confirmed power {vehicle['confirmed_w']} W")
    if vehicle["pending_target_w"] is not None and not target_is_valid(
        vehicle["pending_target_w"], min_w, max_w
    ):
        offenders.append(f"pending command target {vehicle['pending_target_w']} W")

    if offenders:
        raise ApiError(
            409,
            "target_outside_new_range",
            f"vehicle {vehicle_id}: {', '.join(offenders)} would be invalid under the "
            f"new range [{min_w}, {max_w}] W; settle them first",
            target_w=vehicle["target_w"],
            confirmed_w=vehicle["confirmed_w"],
            pending_target_w=vehicle["pending_target_w"],
        )

    conn.execute(
        "UPDATE vehicles SET min_w = ?, max_w = ?, updated_at = ? WHERE id = ?",
        (min_w, max_w, now_iso(), vehicle_id),
    )
    _bump(conn)
    _log(conn, "vehicle_range_updated", f"vehicle_id={vehicle_id} range=[{min_w},{max_w}]")
    return get_vehicle(conn, vehicle_id)


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------


def _validate_target(vehicle: dict[str, Any], target_w: int) -> None:
    if not target_is_valid(target_w, vehicle["min_w"], vehicle["max_w"]):
        raise ApiError(
            422,
            "target_out_of_range",
            f"vehicle {vehicle['id']}: target {target_w} W must be 0 or within "
            f"[{vehicle['min_w']}, {vehicle['max_w']}] W",
        )


def _check_submitted_sum(
    new_sum_w: int, current_sum_w: int, cap_w: int
) -> None:
    """Enforce "the submitted sum may not exceed the cap at submission time".

    This is checked strictly, even when an earlier derate left the existing
    plan above the current cap: a new submission must come in at or under the
    cap.  That is compatible with stepwise load shedding -- the operator
    submits an under-cap plan, then dispatches decreases one pile at a time
    and waits for each confirmation.
    """
    if new_sum_w <= cap_w:
        return
    raise ApiError(
        422,
        "target_sum_exceeds_cap",
        f"target sum {new_sum_w} W exceeds the cap {cap_w} W in force at "
        f"submission time",
        target_sum_w=new_sum_w,
        cap_w=cap_w,
        over_w=new_sum_w - cap_w,
        current_target_sum_w=current_sum_w,
    )


def submit_targets(conn, targets: Iterable[tuple[int, int]]) -> dict[str, Any]:
    """Commit a whole-yard target set.

    The submission must name every connected vehicle exactly once.  All
    targets are validated, then the sum is checked against the cap *as it
    stands right now*.  Nothing is written unless everything passes; targets
    already dispatched in outstanding commands are untouched.
    """
    snapshot = build_snapshot(conn)
    cap_w = snapshot["state"]["cap_w"]
    current_sum_w = snapshot["state"]["target_sum_w"]
    by_id = snapshot["vehicles_by_id"]

    wanted: dict[int, int] = {}
    for vehicle_id, target_w in targets:
        if vehicle_id in wanted:
            raise ApiError(422, "duplicate_vehicle", f"vehicle {vehicle_id} appears twice")
        wanted[vehicle_id] = target_w

    unknown = sorted(set(wanted) - set(by_id))
    if unknown:
        raise ApiError(422, "unknown_vehicle", f"unknown vehicle ids: {unknown}")
    missing = sorted(set(by_id) - set(wanted))
    if missing:
        raise ApiError(
            422,
            "incomplete_target_set",
            f"a whole-yard submission must include every connected vehicle; "
            f"missing ids: {missing}",
        )

    for vehicle_id, target_w in wanted.items():
        _validate_target(by_id[vehicle_id], target_w)

    target_sum_w = sum(wanted.values())
    _check_submitted_sum(target_sum_w, current_sum_w, cap_w)

    stamp = now_iso()
    for vehicle_id, target_w in wanted.items():
        conn.execute(
            "UPDATE vehicles SET target_w = ?, updated_at = ? WHERE id = ?",
            (target_w, stamp, vehicle_id),
        )
    _bump(conn)
    _log(conn, "targets_submitted", f"target_sum_w={target_sum_w} cap_w={cap_w}")
    return _commit_response(conn, target_sum_w, cap_w, "committed", "target set committed")


def set_target(conn, vehicle_id: int, target_w: int) -> dict[str, Any]:
    """Revise one vehicle's pending target.

    Only the goal changes; an outstanding command keeps its immutable content.
    """
    snapshot = build_snapshot(conn)
    vehicle = snapshot["vehicles_by_id"].get(vehicle_id)
    if vehicle is None:
        raise _not_found("vehicle", vehicle_id)
    _validate_target(vehicle, target_w)

    cap_w = snapshot["state"]["cap_w"]
    current_sum_w = snapshot["state"]["target_sum_w"]
    target_sum_w = current_sum_w - vehicle["target_w"] + target_w
    _check_submitted_sum(target_sum_w, current_sum_w, cap_w)

    conn.execute(
        "UPDATE vehicles SET target_w = ?, updated_at = ? WHERE id = ?",
        (target_w, now_iso(), vehicle_id),
    )
    _bump(conn)
    _log(conn, "target_set", f"vehicle_id={vehicle_id} target_w={target_w}")
    return _commit_response(conn, target_sum_w, cap_w, "committed", "target committed")


def _commit_response(
    conn, target_sum_w: int, cap_w: int, status: str, detail: str
) -> dict[str, Any]:
    snapshot = build_snapshot(conn)
    return {
        "status": status,
        "detail": detail,
        "target_sum_w": target_sum_w,
        "cap_w": cap_w,
        "vehicles": snapshot["vehicles"],
        "state": snapshot["state"],
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _command_view(conn, row) -> dict[str, Any]:
    pile_label = conn.execute("SELECT label FROM piles WHERE id = ?", (row["pile_id"],)).fetchone()
    vehicle_label = conn.execute(
        "SELECT label FROM vehicles WHERE id = ?", (row["vehicle_id"],)
    ).fetchone()
    receipt_count = conn.execute(
        "SELECT COUNT(*) AS n FROM receipts WHERE command_id = ?", (row["id"],)
    ).fetchone()["n"]
    return {
        "id": row["id"],
        "pile_id": row["pile_id"],
        "pile_label": pile_label["label"],
        "vehicle_id": row["vehicle_id"],
        "vehicle_label": vehicle_label["label"],
        "seq": row["seq"],
        "status": row["status"],
        "target_w": row["target_w"],
        "confirmed_at_send_w": row["confirmed_at_send_w"],
        "in_flight_upper_w": row["in_flight_upper_w"],
        "receipt_count": receipt_count,
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
        "note": row["note"],
    }


def get_command(conn, command_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM commands WHERE id = ?", (command_id,)).fetchone()
    if row is None:
        raise _not_found("command", command_id)
    return _command_view(conn, row)


def list_commands(conn, status: Optional[str] = None) -> dict[str, Any]:
    if status is None:
        rows = conn.execute("SELECT * FROM commands ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM commands WHERE status = ? ORDER BY id", (status,)
        ).fetchall()
    return {"commands": [_command_view(conn, row) for row in rows]}


def dispatch(
    conn,
    pile_id: int,
    expected_target_w: Optional[int],
    session_id: Optional[int] = None,
) -> dict[str, Any]:
    """Send this pile's current target as a new immutable command.

    This never changes confirmed power.  An increasing command is refused
    unless the expected occupation, computed with in-flight upper bounds,
    still fits under the cap.  A non-increasing command is always admissible
    so a derated yard can shed load.

    On a prepaid-managed pile an additional energy gate applies (see
    :mod:`yard.prepaid_service`): a positive-power command must name the
    pile's open session and stay inside its remaining authorization; a
    zero-power command is always admitted so the pile can be brought down.
    """
    snapshot = build_snapshot(conn)
    state = snapshot["state"]
    vehicle = snapshot["vehicles_by_pile"].get(pile_id)
    if vehicle is None:
        if conn.execute("SELECT 1 FROM piles WHERE id = ?", (pile_id,)).fetchone() is None:
            raise _not_found("pile", pile_id)
        raise ApiError(409, "pile_empty", f"pile {pile_id} has no vehicle connected")

    if vehicle["pending_command_id"] is not None:
        raise ApiError(
            409,
            "pile_busy",
            f"pile {pile_id} already has pending command {vehicle['pending_command_id']}; "
            f"no second command may be issued until its explicit receipt arrives",
            pending_command_id=vehicle["pending_command_id"],
        )

    target_w = vehicle["target_w"]
    if expected_target_w is not None and expected_target_w != target_w:
        raise ApiError(
            409,
            "target_changed",
            f"vehicle {vehicle['id']} target is now {target_w} W, not the expected "
            f"{expected_target_w} W",
            target_w=target_w,
        )

    # Prepaid energy gate.  Imported lazily to keep the dispatch module free of
    # a hard dependency direction; the gate itself is pure read-only checking.
    from .prepaid_service import enforce_dispatch_gate

    enforce_dispatch_gate(conn, pile_id, target_w, session_id)

    confirmed_w = vehicle["confirmed_w"]
    occupation_before_w = state["occupation_w"]
    expected_occupation_w = occupation_before_w - confirmed_w + max(confirmed_w, target_w)
    # The snapshot already applied the same rule to this pile, so this is the
    # single source of truth for admissibility -- the advisory fields the
    # management view shows and the enforcement here cannot disagree.
    if not vehicle["can_dispatch"]:
        raise ApiError(
            409,
            "would_exceed_cap",
            f"dispatching target {target_w} W would take the expected occupation to "
            f"{expected_occupation_w} W, above the cap {state['cap_w']} W",
            cap_w=state["cap_w"],
            occupation_w=occupation_before_w,
            expected_occupation_w=expected_occupation_w,
            confirmed_w=confirmed_w,
            target_w=target_w,
            max_dispatchable_target_w=vehicle["max_dispatchable_target_w"],
        )

    stamp = now_iso()
    seq = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM commands WHERE pile_id = ?",
        (pile_id,),
    ).fetchone()["next_seq"]
    try:
        cur = conn.execute(
            """
            INSERT INTO commands
                (pile_id, vehicle_id, seq, status, target_w, confirmed_at_send_w,
                 in_flight_upper_w, created_at, resolved_at, note)
            VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, NULL, NULL)
            """,
            (
                pile_id,
                vehicle["id"],
                seq,
                target_w,
                confirmed_w,
                max(confirmed_w, target_w),
                stamp,
            ),
        )
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():  # storage-level backstop
            raise ApiError(409, "pile_busy", f"pile {pile_id} already has a pending command")
        raise
    command_id = int(cur.lastrowid)
    _bump(conn)
    _log(
        conn,
        "command_sent",
        f"command_id={command_id} pile_id={pile_id} target_w={target_w} "
        f"confirmed_w={confirmed_w}",
    )

    after = build_snapshot(conn)["state"]
    return {
        "status": "sent",
        "command": get_command(conn, command_id),
        "cap_w": state["cap_w"],
        "occupation_before_w": occupation_before_w,
        "occupation_after_w": after["occupation_w"],
        "available_before_w": state["available_w"],
        "available_after_w": after["available_w"],
        "reserved_extra_w": max(0, target_w - confirmed_w),
    }


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------


def submit_receipt(
    conn,
    command_id: int,
    result: str,
    confirmed_w: Optional[int],
    note: Optional[str],
) -> dict[str, Any]:
    """Apply a manually submitted receipt to one specific command.

    * ``success`` -- confirmed power becomes the reported value (never above
      the instructed target; lower is allowed and only frees quota);
    * ``failure`` -- old confirmed power is kept; the command closes;
    * ``unknown`` -- nothing changes; the command stays pending and keeps
      occupying quota until an explicit receipt for it arrives.

    A receipt for an already resolved command is recorded with ``applied = 0``
    and never touches current state, so duplicates and late arrivals cannot
    land on a newer command.
    """
    row = conn.execute("SELECT * FROM commands WHERE id = ?", (command_id,)).fetchone()
    if row is None:
        raise _not_found("command", command_id)
    stamp = now_iso()

    if row["status"] != "pending":
        detail = (
            f"command {command_id} was already resolved as {row['status']}; "
            f"receipt recorded but not applied (duplicate or late)"
        )
        _record_receipt(conn, command_id, result, confirmed_w, 0, detail, note, stamp)
        _log(conn, "receipt_stale", f"command_id={command_id} result={result}")
        return _receipt_outcome(conn, "stale", row["vehicle_id"], command_id, detail)

    if result == "success":
        # A success receipt is authoritative for confirmed power, but it may
        # never confirm *more* than the command instructed: the extra power was
        # never reserved against the cap, so accepting it would bypass the
        # dispatch-time quota check.  Confirming less is fine (a pile may
        # deliver below the instruction) and only frees quota.
        effective = row["target_w"] if confirmed_w is None else confirmed_w
        if effective > row["target_w"]:
            raise ApiError(
                409,
                "confirm_exceeds_instruction",
                f"command {command_id} instructed {row['target_w']} W but the receipt "
                f"confirms {effective} W; a success receipt may confirm the "
                f"instruction or less, never more (dispatch a higher target first)",
                command_id=command_id,
                target_w=row["target_w"],
                confirmed_w=effective,
            )
        conn.execute(
            "UPDATE vehicles SET confirmed_w = ?, updated_at = ? WHERE id = ?",
            (effective, stamp, row["vehicle_id"]),
        )
        conn.execute(
            "UPDATE commands SET status = 'succeeded', resolved_at = ?, "
            "note = COALESCE(?, note) WHERE id = ?",
            (stamp, note, command_id),
        )
        _record_receipt(
            conn,
            command_id,
            "success",
            effective,
            1,
            f"power confirmed at {effective} W",
            note,
            stamp,
        )
        _bump(conn)
        _log(conn, "receipt_success", f"command_id={command_id} confirmed_w={effective}")
        return _receipt_outcome(
            conn,
            "confirmed",
            row["vehicle_id"],
            command_id,
            f"confirmed power set to {effective} W",
        )

    if result == "failure":
        conn.execute(
            "UPDATE commands SET status = 'failed', resolved_at = ?, "
            "note = COALESCE(?, note) WHERE id = ?",
            (stamp, note, command_id),
        )
        _record_receipt(
            conn,
            command_id,
            "failure",
            None,
            1,
            "explicit failure; confirmed power kept",
            note,
            stamp,
        )
        _bump(conn)
        _log(conn, "receipt_failure", f"command_id={command_id}")
        return _receipt_outcome(
            conn,
            "failed",
            row["vehicle_id"],
            command_id,
            "explicit failure: old confirmed power kept, command closed",
        )

    # result == "unknown"
    _record_receipt(
        conn,
        command_id,
        "unknown",
        confirmed_w,
        0,
        "outcome unknown; command stays pending and keeps its quota",
        note,
        stamp,
    )
    _log(conn, "receipt_unknown", f"command_id={command_id}")
    return _receipt_outcome(
        conn,
        "still_pending",
        row["vehicle_id"],
        command_id,
        "outcome unknown: quota stays occupied until an explicit receipt for this command",
    )


def _record_receipt(
    conn,
    command_id: int,
    result: str,
    confirmed_w: Optional[int],
    applied: int,
    detail: str,
    note: Optional[str],
    stamp: str,
) -> None:
    conn.execute(
        """
        INSERT INTO receipts
            (command_id, result, confirmed_w, applied, detail, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (command_id, result, confirmed_w, applied, detail, note, stamp),
    )


def _receipt_outcome(
    conn, status: str, vehicle_id: int, command_id: int, detail: str
) -> dict[str, Any]:
    snapshot = build_snapshot(conn)
    return {
        "applied": status in ("confirmed", "failed"),
        "status": status,
        "detail": detail,
        "command": get_command(conn, command_id),
        "vehicle": snapshot["vehicles_by_id"][vehicle_id],
        "state": snapshot["state"],
    }


def list_receipts(conn, command_id: Optional[int] = None, limit: int = 100) -> dict[str, Any]:
    if command_id is None:
        rows = conn.execute(
            "SELECT * FROM receipts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM receipts WHERE command_id = ? ORDER BY id DESC LIMIT ?",
            (command_id, limit),
        ).fetchall()
    return {"receipts": [dict(row) for row in rows]}


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


def list_events(conn, limit: int = 100) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT id, at, kind, detail FROM events ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return {"events": [dict(row) for row in rows]}


def _bump(conn) -> None:
    conn.execute("UPDATE yard_settings SET version = version + 1 WHERE id = 1")


def _log(conn, kind: str, detail: str) -> None:
    conn.execute(
        "INSERT INTO events (at, kind, detail) VALUES (?, ?, ?)", (now_iso(), kind, detail)
    )
