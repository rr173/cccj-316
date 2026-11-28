"""HTTP coordination between two independently deployed yard instances.

Each yard has its own SQLite file and its own process; the *only* way the two
sides communicate is the small idempotent protocol in this module.  The origin
yard drives every call, so a network outage at either side simply leaves an
in-flight saga in ``processing`` -- both protected slots stay held -- and the
client's next retry with the same ``request_id`` resumes the saga.  No
background task and no manual database repair is involved.

Protocol (all destination handlers are idempotent on
``(origin_station, request_id)``):

==============================  ============================================
origin call                     destination effect
==============================  ============================================
``POST /api/inbound/reserve``   hold the destination slot (no reservation)
``POST /api/inbound/commit``    turn the hold into a real reservation
``POST /api/inbound/release``   release the hold (failure cleanup)
==============================  ============================================

Failure classification, deliberately conservative:

* a definite 4xx response (conflict, unknown pile, inconsistent redelivery) is
  a *rejection* and drives the saga to a definite ``failed``;
* a timeout, connection error, reset or 5xx means the outcome is **unknown**
  and is never treated as a rejection.  The saga stays ``processing`` and all
  reserved time stays protected until the same request is retried.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import httpx

from . import booking_service, workright_service
from .service import ApiError

# Short, explicit timeouts.  The work itself is a single local SQLite
# transaction; anything slower means the answer is unknown, not "no".
DEFAULT_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)


class RemoteOutcomeUnknown(Exception):
    """Raised when the remote result cannot be determined.

    This is explicitly NOT a rejection: callers keep the saga in
    ``processing`` and preserve every held slot until a retry.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Station:
    station_id: str
    base_url: str


class StationRegistry:
    """Maps the station names used by clients to HTTP base URLs."""

    def __init__(self, station_id: str, peers: Optional[dict[str, str]] = None) -> None:
        self.station_id = station_id
        self._peers: dict[str, Station] = {}
        for name, url in (peers or {}).items():
            self.register(name, url)

    def register(self, station_id: str, base_url: str) -> None:
        self._peers[station_id] = Station(station_id, base_url.rstrip("/"))

    def get(self, station_id: str) -> Station:
        if station_id == self.station_id:
            raise ApiError(
                422,
                "self_transfer",
                f"destination_station {station_id!r} is this station; "
                "a transfer must target the other yard",
            )
        station = self._peers.get(station_id)
        if station is None:
            raise ApiError(
                404,
                "unknown_station",
                f"station {station_id!r} is not configured on this yard",
                destination_station=station_id,
            )
        return station

    def known_station_ids(self) -> set[str]:
        """This station plus every configured peer, for local validation."""
        return {self.station_id, *self._peers.keys()}


def _post(client: httpx.Client, path: str, payload: dict[str, Any]) -> dict:
    try:
        response = client.post(path, json=payload)
    except httpx.TimeoutException as exc:
        raise RemoteOutcomeUnknown(f"timeout on {path}: {exc!r}") from exc
    except httpx.TransportError as exc:
        # Connection refused, reset, DNS failure, network unreachable: the
        # request may have been applied remotely -- never call this a rejection.
        raise RemoteOutcomeUnknown(f"transport error on {path}: {exc!r}") from exc
    if response.status_code >= 500:
        raise RemoteOutcomeUnknown(
            f"remote 5xx on {path}: {response.status_code} {response.text[:200]}"
        )
    if response.status_code >= 400:
        # Definite application-level rejection (404 unknown pile, 409 conflict,
        # 422 bad payload).  Safe to fail the saga.
        try:
            body = response.json()
        except ValueError:
            body = {}
        raise ApiError(
            response.status_code,
            str(body.get("error", "remote_rejected")),
            str(body.get("message", response.text[:200])),
            remote_status_code=response.status_code,
        )
    try:
        return response.json()
    except ValueError as exc:  # pragma: no cover - defensive
        raise RemoteOutcomeUnknown(f"non-JSON 2xx on {path}") from exc


def _client_for(station: Station) -> httpx.Client:
    # base_url lets test transports identify the destination for fault
    # injection; production simply gets a normal client.
    return httpx.Client(base_url=station.base_url, timeout=DEFAULT_TIMEOUT)


def run_transfer(database, registry: StationRegistry, body: Any) -> dict[str, Any]:
    """Drive one client transfer request to a definite state, or park it.

    Every local state change is its own ``BEGIN IMMEDIATE`` transaction; the
    HTTP calls happen *between* transactions so a process crash can only ever
    leave durable, consistent saga rows on each side.
    """
    station_id = registry.station_id
    # Replay path first: an existing saga must resume even if its destination
    # is momentarily unreachable, so look it up before any network call.
    with database.transaction() as conn:
        try:
            transfer, phase = booking_service.prepare_transfer(conn, body, station_id)
        except LookupError:
            transfer, phase = None, None

    if transfer is not None:
        if phase == "terminal":
            return _response(
                transfer,
                f"request_id {body.request_id!r} already {transfer['status']}; "
                "idempotent replay, nothing was applied twice",
            )
        # An in-flight saga: resolve its (already validated) destination.
        station = registry.get(body.destination_station)
    else:
        # Brand-new request id.  Resolve the destination *before* writing any
        # saga row so an invalid station cannot leave a stuck processing row.
        station = registry.get(body.destination_station)
        with database.transaction() as conn:
            transfer, phase = booking_service.open_transfer(conn, body, station_id)

    # ---- phase 1: reserve (idempotent) ----------------------------------
    with database.transaction() as conn:
        payload = booking_service.reserve_payload(conn, transfer, station_id)
    try:
        with _client_for(station) as http:
            reserve_outcome = _post(http, "/api/inbound/reserve", payload)
    except ApiError as exc:
        # Definite rejection at reserve: no remote hold can exist.
        with database.transaction() as conn:
            view = booking_service.apply_reserve_failure(
                conn, body.request_id, exc.code, exc.message
            )
        return _response(view, f"destination rejected the reservation: {exc.message}")
    except RemoteOutcomeUnknown as exc:
        # Unknown outcome: keep processing and keep BOTH slots protected.
        with database.transaction() as conn:
            view = booking_service.get_transfer(conn, body.request_id)
        return _response(
            view,
            f"reserve outcome unknown ({exc.reason}); the move stays processing "
            "and all held time remains protected; retry the same request_id",
            unknown=True,
        )

    with database.transaction() as conn:
        transfer, phase = booking_service.apply_reserve_outcome(
            conn, body.request_id, reserve_outcome
        )
    if phase == "terminal":
        # Remote had already committed on a previous attempt; local completion
        # happened inside apply_reserve_outcome.
        return _response(
            transfer,
            "destination had already committed an earlier attempt; local saga completed",
        )

    # ---- phase 2: commit (idempotent) -----------------------------------
    commit_payload = {
        "origin_station": station_id,
        "request_id": body.request_id,
    }
    try:
        with _client_for(station) as http:
            commit_outcome = _post(http, "/api/inbound/commit", commit_payload)
    except ApiError as exc:
        # A definite 4xx at commit is unusual (the hold existed a moment ago).
        # Fail locally and ask the destination to release what it still holds.
        with database.transaction() as conn:
            view = booking_service.apply_commit_failure(
                conn, body.request_id, exc.code, exc.message
            )
        _best_effort_release(database, registry, body.destination_station, commit_payload)
        return _response(view, f"destination rejected the commit: {exc.message}")
    except RemoteOutcomeUnknown as exc:
        with database.transaction() as conn:
            view = booking_service.get_transfer(conn, body.request_id)
        return _response(
            view,
            f"commit outcome unknown ({exc.reason}); the move stays processing "
            "with both slots protected; retry the same request_id",
            unknown=True,
        )

    with database.transaction() as conn:
        view = booking_service.apply_commit_outcome(
            conn, body.request_id, commit_outcome
        )
    return _response(
        view,
        "transfer committed: the destination holds the new reservation and the "
        "origin slot is immediately bookable",
    )


def _best_effort_release(
    database, registry: StationRegistry, destination_station: str, payload: dict[str, Any]
) -> None:
    """Ask the destination to release a hold after a definite commit rejection.

    A failure here is harmless: a ``reserved`` hold simply keeps protecting the
    destination slot until a retry of the original request re-runs the saga.
    """
    try:
        station = registry.get(destination_station)
        with _client_for(station) as http:
            _post(http, "/api/inbound/release", payload)
    except (ApiError, RemoteOutcomeUnknown):
        pass


def _response(transfer: dict[str, Any], detail: str, *, unknown: bool = False) -> dict[str, Any]:
    return {"status": transfer["status"], "detail": detail, "transfer": transfer}


# ---------------------------------------------------------------------------
# Pilot work-right handoff saga
# ---------------------------------------------------------------------------


def _handoff_response(
    database,
    station_id: str,
    handoff: dict[str, Any],
    detail: str,
) -> dict[str, Any]:
    with database.read() as conn:
        try:
            right = workright_service.get_work_right(conn, handoff["customer"], station_id)
        except ApiError as exc:
            if exc.code != "work_right_not_enabled":
                raise
            right = None
    return {
        "status": handoff["status"],
        "detail": detail,
        "handoff": handoff,
        "work_right": right,
    }


def run_work_handoff(database, registry: StationRegistry, body: Any) -> dict[str, Any]:
    """Drive one duty-officer work-right handoff to a definite state, or park it.

    Same crash-safe shape as :func:`run_transfer`: every local state change is
    its own ``BEGIN IMMEDIATE`` transaction and the HTTP calls happen *between*
    transactions, so a process crash can only leave durable, consistent rows.
    The origin revokes its right before the first remote call, which makes
    "both stations allowed to open" unreachable after any interruption.
    """
    station_id = registry.station_id

    # Replay path first: an existing saga resumes even if the destination is
    # momentarily unreachable, so look it up before any network call.
    with database.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM work_handoffs WHERE handoff_id = ?", (body.handoff_id,)
        ).fetchone()

    if existing is not None:
        content_matches = (
            existing["customer"] == body.customer.strip()
            and existing["destination_station"] == body.destination_station
            and existing["origin_station"] == station_id
        )
        if not content_matches:
            raise ApiError(
                409,
                "work_handoff_id_conflict",
                f"handoff_id {body.handoff_id!r} already carries a different handoff; "
                "retrying an idempotency key needs an identical payload",
                handoff_id=body.handoff_id,
            )
        if existing["status"] != workright_service.STATUS_PROCESSING:
            view = workright_service._handoff_view(existing)
            return _handoff_response(
                database,
                station_id,
                view,
                f"handoff_id {body.handoff_id!r} already {existing['status']}; "
                "idempotent replay, nothing was applied twice",
            )
        station = registry.get(body.destination_station)
        handoff = workright_service._handoff_view(existing)
    else:
        # Resolve the destination before writing any saga row so an unknown
        # station cannot leave a stuck processing record.
        station = registry.get(body.destination_station)
        with database.transaction() as conn:
            handoff = workright_service.begin_handoff(
                conn,
                body.handoff_id,
                body.customer.strip(),
                body.destination_station,
                station_id,
            )

    # ---- phase 1: acquire (idempotent) ----------------------------------
    with database.transaction() as conn:
        payload = workright_service.acquire_payload(conn, body.handoff_id)
    try:
        with _client_for(station) as http:
            _post(http, "/api/inbound/work-handoffs/acquire", payload)
    except ApiError as exc:
        # A definite rejection at acquire means the destination never recorded
        # the handoff.  The origin had already revoked its right, so restore it
        # and mark the saga aborted (not failed: the right moved out and back).
        with database.transaction() as conn:
            view = workright_service.abort_handoff(
                conn, body.handoff_id, f"acquire rejected: {exc.message}"
            )
        _best_effort_abort_handoff(database, registry, station, payload)
        return _handoff_response(
            database,
            station_id,
            view,
            f"destination rejected the handoff at acquire: {exc.message}; the right "
            "stays with this station",
        )
    except RemoteOutcomeUnknown as exc:
        # Unknown outcome: the right stays with nobody (revoked at the origin,
        # possibly acquired at the destination).  Neither station can open; the
        # same handoff_id must be retried once communication recovers.
        with database.transaction() as conn:
            view = workright_service.get_handoff(conn, body.handoff_id)
        return _handoff_response(
            database,
            station_id,
            view,
            f"acquire outcome unknown ({exc.reason}); neither station holds the work "
            "right until the same handoff_id is retried",
        )

    # ---- phase 2: commit (idempotent) -----------------------------------
    commit_payload = {
        "origin_station": station_id,
        "handoff_id": body.handoff_id,
    }
    try:
        with _client_for(station) as http:
            _post(http, "/api/inbound/work-handoffs/commit", commit_payload)
    except ApiError as exc:
        # Definite 4xx at commit: roll the saga back and restore the origin's
        # right, then ask the destination to discard its acquired row.
        with database.transaction() as conn:
            view = workright_service.abort_handoff(
                conn, body.handoff_id, f"commit rejected: {exc.message}"
            )
        _best_effort_abort_handoff(database, registry, station, commit_payload)
        return _handoff_response(
            database,
            station_id,
            view,
            f"destination rejected the handoff at commit: {exc.message}; the right "
            "stays with this station",
        )
    except RemoteOutcomeUnknown as exc:
        with database.transaction() as conn:
            view = workright_service.get_handoff(conn, body.handoff_id)
        return _handoff_response(
            database,
            station_id,
            view,
            f"commit outcome unknown ({exc.reason}); the handoff stays processing and "
            "neither station holds the right; retry the same handoff_id",
        )

    # The destination durably holds the right at next_epoch.  Record success
    # locally; the origin never grants itself the right again on its own.
    with database.transaction() as conn:
        view = workright_service.complete_handoff(conn, body.handoff_id)
    return _handoff_response(
        database,
        station_id,
        view,
        "handoff committed: the other station now holds the work right; this station can "
        "no longer open a prepaid session for this fleet until the right returns",
    )


def _best_effort_abort_handoff(
    database, registry: StationRegistry, station: Station, payload: dict[str, Any]
) -> None:
    """Ask the destination to discard an acquired inbound handoff after rollback.

    A failure here is harmless: the acquired row grants no opening authority
    (only a commit does), and retrying the original handoff id resumes the saga
    idempotently.
    """
    try:
        with _client_for(station) as http:
            _post(http, "/api/inbound/work-handoffs/abort", payload)
    except (ApiError, RemoteOutcomeUnknown):
        pass
