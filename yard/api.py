"""FastAPI application for the virtual charge-yard dispatch backend."""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator, Optional

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import booking_service, peering, prepaid_service, service, workright_service
from .booking_models import (
    CheckInResponse,
    InboundCommitRequest,
    InboundListResponse,
    InboundReserveRequest,
    MaintenanceCreateRequest,
    MaintenanceListView,
    MaintenanceView,
    ReservationCreateRequest,
    ReservationListView,
    ReservationView,
    SimpleAck,
    TransferListResponse,
    TransferRequest,
    TransferResponse,
)
from .prepaid_models import (
    AccountListView,
    AccountView,
    CorrectRequest,
    EnablePrepaidRequest,
    OpenSessionRequest,
    OpenSessionResponse,
    PrepaidPileView,
    ReadingListView,
    ReadingRequest,
    ReadingResponse,
    SettlementListView,
    SettlementResponse,
    SettleRequest,
    SessionListView,
    SessionView,
    TopupRequest,
    TopupResponse,
)
from .workright_models import (
    InboundHandoffAcquireRequest,
    InboundHandoffAck,
    InboundHandoffDecisionRequest,
    InboundHandoffListResponse,
    WorkHandoffListResponse,
    WorkHandoffRequest,
    WorkHandoffResponse,
    WorkRightEnableRequest,
    WorkRightListResponse,
    WorkRightView,
)
from .db import Database
from .models import (
    CapSetRequest,
    CommandListView,
    CommandView,
    CommitResponse,
    ConnectVehicleRequest,
    EventListView,
    HealthResponse,
    PileCreateRequest,
    PileListView,
    PileView,
    ReceiptListView,
    ReceiptOutcome,
    ReceiptRequest,
    SendCommandRequest,
    SendCommandResponse,
    SetTargetRequest,
    SubmitTargetsRequest,
    VehicleListView,
    VehicleRangeRequest,
    VehicleView,
    YardView,
)

# Pydantic's schema builder keeps process-global caches that are not safe to
# populate from several threads at once.  Building apps one at a time keeps
# those caches coherent; request handling itself stays fully concurrent.
_APP_FACTORY_LOCK = threading.Lock()


def create_app(
    db_path: str = "yard.db",
    *,
    default_cap_w: int = 1_000_000,
    station_id: str = "yard",
    peers: Optional[dict[str, str]] = None,
) -> FastAPI:
    """Build the application bound to ``db_path``.

    Kept as a factory so tests (and multiple yards) can each get an isolated
    database.  ``station_id`` names this independent yard instance and
    ``peers`` maps the other station's name to its HTTP base URL; the two
    yards never share a database and coordinate only over HTTP.
    """
    with _APP_FACTORY_LOCK:
        return _build_app(db_path, default_cap_w, station_id, peers)


def _build_app(
    db_path: str,
    default_cap_w: int,
    station_id: str,
    peers: Optional[dict[str, str]],
) -> FastAPI:
    database = Database(db_path, default_cap_w=default_cap_w)
    registry = peering.StationRegistry(station_id, peers)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        database.initialize()
        try:
            yield
        finally:
            database.close()

    app = FastAPI(
        title="Charge Yard Dispatch",
        version="1.0.0",
        summary="Quota-safe scheduling for virtual charging piles with manual receipts",
        lifespan=lifespan,
    )
    app.state.database = database

    # -- error handling --------------------------------------------------

    @app.exception_handler(service.ApiError)
    async def _api_error(_: Request, exc: service.ApiError) -> JSONResponse:
        payload = {"error": exc.code, "message": exc.message}
        payload.update(exc.extra)
        return JSONResponse(status_code=exc.status_code, content=payload)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # exc.errors() can hold non-JSON values (e.g. a ValueError raised by a
        # model validator), so reduce it to plain fields.
        detail = [
            {
                "loc": list(item.get("loc", ())),
                "msg": str(item.get("msg", "")),
                "type": str(item.get("type", "")),
            }
            for item in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": "invalid_request",
                "message": "request validation failed",
                "detail": detail,
            },
        )

    # -- health ----------------------------------------------------------

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> dict:
        return {"status": "ok"}

    # -- yard ------------------------------------------------------------

    @app.get("/api/yard", response_model=YardView, tags=["yard"])
    def get_yard() -> dict:
        with database.read() as conn:
            return service.get_state(conn)

    @app.put("/api/yard/cap", response_model=YardView, tags=["yard"])
    def set_cap(body: CapSetRequest) -> dict:
        """Set the whole-yard cap. Lowering below current occupation is accepted.

        Existing targets are preserved.  While the yard is over its new cap:
        dispatches that do not increase a pile's occupation are still allowed;
        increasing dispatches are refused until enough decreases are confirmed.
        """
        with database.transaction() as conn:
            return service.set_cap(conn, body.cap_w)

    # -- piles -----------------------------------------------------------

    @app.post("/api/piles", response_model=PileView, status_code=201, tags=["piles"])
    def create_pile(body: Optional[PileCreateRequest] = None) -> dict:
        with database.transaction() as conn:
            return service.create_pile(conn, body.label if body else None)

    @app.get("/api/piles", response_model=PileListView, tags=["piles"])
    def list_piles() -> dict:
        with database.read() as conn:
            return service.list_piles(conn)

    @app.get("/api/piles/{pile_id}", response_model=PileView, tags=["piles"])
    def get_pile(pile_id: int) -> dict:
        with database.read() as conn:
            return service.get_pile(conn, pile_id)

    @app.post(
        "/api/piles/{pile_id}/vehicles",
        response_model=VehicleView,
        status_code=201,
        tags=["vehicles"],
    )
    def connect_vehicle(pile_id: int, body: ConnectVehicleRequest) -> dict:
        """Connect a vehicle.  Its confirmed power and target both start at zero."""
        with database.transaction() as conn:
            return service.connect_vehicle(conn, pile_id, body.label, body.min_w, body.max_w)

    # -- vehicles --------------------------------------------------------

    @app.get("/api/vehicles", response_model=VehicleListView, tags=["vehicles"])
    def list_vehicles() -> dict:
        with database.read() as conn:
            return service.list_vehicles(conn)

    @app.get("/api/vehicles/{vehicle_id}", response_model=VehicleView, tags=["vehicles"])
    def get_vehicle(vehicle_id: int) -> dict:
        with database.read() as conn:
            return service.get_vehicle(conn, vehicle_id)

    @app.put(
        "/api/vehicles/{vehicle_id}/range", response_model=VehicleView, tags=["vehicles"]
    )
    def update_vehicle_range(vehicle_id: int, body: VehicleRangeRequest) -> dict:
        with database.transaction() as conn:
            return service.update_vehicle_range(conn, vehicle_id, body.min_w, body.max_w)

    # -- targets ---------------------------------------------------------

    @app.put("/api/targets", response_model=CommitResponse, tags=["targets"])
    def submit_targets(body: SubmitTargetsRequest) -> dict:
        """Submit the whole-yard target set.

        Every connected vehicle must appear exactly once.  Each target is 0 or
        inside its declared band, and the total must not exceed the cap in
        force at submission time.  Rejected submissions change nothing.
        """
        with database.transaction() as conn:
            return service.submit_targets(
                conn, [(item.vehicle_id, item.target_w) for item in body.targets]
            )

    @app.put(
        "/api/vehicles/{vehicle_id}/target", response_model=CommitResponse, tags=["targets"]
    )
    def set_target(vehicle_id: int, body: SetTargetRequest) -> dict:
        """Revise one target while it is still waiting to be dispatched."""
        with database.transaction() as conn:
            return service.set_target(conn, vehicle_id, body.target_w)

    # -- commands --------------------------------------------------------

    @app.post(
        "/api/piles/{pile_id}/commands",
        response_model=SendCommandResponse,
        status_code=201,
        tags=["commands"],
    )
    def send_command(pile_id: int, body: Optional[SendCommandRequest] = None) -> dict:
        """Dispatch the pile's current target.

        At most one outstanding command per pile.  A dispatch is a request, not
        a change: confirmed power moves only on a success receipt.  Increasing
        commands are refused while they would take expected occupation over the
        cap; non-increasing ones are allowed even over cap.  On a prepaid pile a
        positive-power command must also name its open session.
        """
        return _dispatch(
            database,
            pile_id,
            body.expected_target_w if body else None,
            body.session_id if body else None,
        )

    @app.post(
        "/api/vehicles/{vehicle_id}/commands",
        response_model=SendCommandResponse,
        status_code=201,
        tags=["commands"],
    )
    def send_command_for_vehicle(
        vehicle_id: int, body: Optional[SendCommandRequest] = None
    ) -> dict:
        with database.read() as conn:
            vehicle = service.get_vehicle(conn, vehicle_id)
        return _dispatch(
            database,
            vehicle["pile_id"],
            body.expected_target_w if body else None,
            body.session_id if body else None,
        )

    @app.get("/api/commands", response_model=CommandListView, tags=["commands"])
    def list_commands(
        status: Annotated[
            Optional[str], Query(pattern="^(pending|succeeded|failed)$")
        ] = None,
    ) -> dict:
        with database.read() as conn:
            return service.list_commands(conn, status)

    @app.get("/api/commands/{command_id}", response_model=CommandView, tags=["commands"])
    def get_command(command_id: int) -> dict:
        with database.read() as conn:
            return service.get_command(conn, command_id)

    # -- receipts --------------------------------------------------------

    @app.post(
        "/api/commands/{command_id}/receipt", response_model=ReceiptOutcome, tags=["receipts"]
    )
    def submit_receipt(command_id: int, body: ReceiptRequest) -> dict:
        """Submit a manual receipt for one specific command.

        ``success`` changes confirmed power; ``failure`` keeps the old value and
        closes the command; ``unknown`` changes nothing and the command keeps
        its quota.  A duplicate or late receipt is recorded but never applied
        to state, so it cannot land on a newer command.
        """
        with database.transaction() as conn:
            return service.submit_receipt(
                conn, command_id, body.result, body.confirmed_w, body.note
            )

    @app.get("/api/receipts", response_model=ReceiptListView, tags=["receipts"])
    def list_receipts(
        command_id: Annotated[Optional[int], Query(gt=0)] = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> dict:
        with database.read() as conn:
            return service.list_receipts(conn, command_id, limit)

    # -- audit -----------------------------------------------------------

    @app.get("/api/events", response_model=EventListView, tags=["audit"])
    def list_events(limit: Annotated[int, Query(ge=1, le=1000)] = 100) -> dict:
        with database.read() as conn:
            return service.list_events(conn, limit)

    # -- reservations ----------------------------------------------------

    @app.post(
        "/api/reservations",
        response_model=ReservationView,
        status_code=201,
        tags=["reservations"],
    )
    def create_reservation(body: ReservationCreateRequest) -> dict:
        """Book a virtual pile for an integer-minute half-open window.

        The window must not overlap an active reservation, a reserved inbound
        transfer hold or a maintenance block on the same pile.  That same rule
        applies to maintenance blocks registered later.
        """
        with database.transaction() as conn:
            return booking_service.create_reservation(
                conn, body.pile_id, body.customer, body.start_min, body.end_min
            )

    @app.get("/api/reservations", response_model=ReservationListView, tags=["reservations"])
    def list_reservations(
        pile_id: Annotated[Optional[int], Query(gt=0)] = None,
        status: Annotated[
            Optional[str], Query(pattern="^(booked|checked_in|moved_away)$")
        ] = None,
    ) -> dict:
        with database.read() as conn:
            return booking_service.list_reservations(conn, pile_id, status)

    @app.get(
        "/api/reservations/{reservation_id}",
        response_model=ReservationView,
        tags=["reservations"],
    )
    def get_reservation(reservation_id: int) -> dict:
        with database.read() as conn:
            return booking_service.get_reservation(conn, reservation_id)

    @app.post(
        "/api/reservations/{reservation_id}/check-in",
        response_model=CheckInResponse,
        tags=["reservations"],
    )
    def check_in(reservation_id: int) -> dict:
        """Redeem a local reservation once.

        Booking核销 only: it adds no dispatch/equipment behaviour.  A
        checked-in reservation keeps occupying its slot until the window ends,
        can never be transferred, and cannot be checked in twice.
        """
        with database.transaction() as conn:
            return booking_service.check_in(conn, reservation_id)

    # -- maintenance -----------------------------------------------------

    @app.post(
        "/api/maintenance",
        response_model=MaintenanceView,
        status_code=201,
        tags=["maintenance"],
    )
    def create_maintenance(body: MaintenanceCreateRequest) -> dict:
        """Seal a pile for a half-open window.

        Later-registered blocks obey the same overlap rule as bookings: they
        are refused against active reservations, transfer holds and earlier
        blocks.
        """
        with database.transaction() as conn:
            return booking_service.create_maintenance(
                conn, body.pile_id, body.start_min, body.end_min, body.reason
            )

    @app.get("/api/maintenance", response_model=MaintenanceListView, tags=["maintenance"])
    def list_maintenance(
        pile_id: Annotated[Optional[int], Query(gt=0)] = None,
    ) -> dict:
        with database.read() as conn:
            return booking_service.list_maintenance(conn, pile_id)

    # -- cross-yard transfers (origin side) ------------------------------

    @app.post(
        "/api/transfers", response_model=TransferResponse, tags=["transfers"]
    )
    def create_transfer(body: TransferRequest) -> dict:
        """Move a not-yet-checked-in reservation to the other station.

        Driven by the client's idempotency ``request_id``.  Repeating the same
        key with the same payload resumes the same saga (no double effects);
        the same key with a different payload is rejected.  ``processing``
        means the outcome is unknown -- both slots stay protected; only
        ``succeeded`` / ``failed`` are terminal.  A timeout is never a
        rejection.
        """
        return peering.run_transfer(database, registry, body)

    @app.get("/api/transfers", response_model=TransferListResponse, tags=["transfers"])
    def list_transfers(
        status: Annotated[
            Optional[str], Query(pattern="^(processing|succeeded|failed)$")
        ] = None,
    ) -> dict:
        with database.read() as conn:
            return booking_service.list_transfers(conn, status)

    @app.get(
        "/api/transfers/{request_id}", response_model=TransferResponse, tags=["transfers"]
    )
    def get_transfer(request_id: str) -> dict:
        with database.read() as conn:
            view = booking_service.get_transfer(conn, request_id)
        return {
            "status": view["status"],
            "detail": f"transfer {request_id} is {view['status']}",
            "transfer": view,
        }

    # -- cross-yard transfers (destination side, peer API) ---------------

    @app.post(
        "/api/inbound/reserve",
        response_model=SimpleAck,
        tags=["inbound-transfers"],
    )
    def inbound_reserve(body: InboundReserveRequest) -> dict:
        """Peer endpoint: idempotently hold the destination slot."""
        with database.transaction() as conn:
            inbound = booking_service.reserve_inbound(conn, body)
        return {
            "status": "ok",
            "detail": "destination slot held; no reservation created until commit",
            "inbound_transfer": inbound,
        }

    @app.post(
        "/api/inbound/commit",
        response_model=SimpleAck,
        tags=["inbound-transfers"],
    )
    def inbound_commit(body: InboundCommitRequest) -> dict:
        """Peer endpoint: idempotently turn the hold into a reservation."""
        with database.transaction() as conn:
            inbound = booking_service.commit_inbound(
                conn, body.origin_station, body.request_id
            )
        return {
            "status": "ok",
            "detail": "destination reservation created",
            "inbound_transfer": inbound,
        }

    @app.post(
        "/api/inbound/release",
        response_model=SimpleAck,
        tags=["inbound-transfers"],
    )
    def inbound_release(body: InboundCommitRequest) -> dict:
        """Peer endpoint: idempotently release a hold."""
        with database.transaction() as conn:
            inbound = booking_service.release_inbound(
                conn, body.origin_station, body.request_id
            )
        return {"status": "ok", "detail": "hold released (or already terminal)",
                "inbound_transfer": inbound}

    @app.get(
        "/api/inbound", response_model=InboundListResponse, tags=["inbound-transfers"]
    )
    def list_inbound(
        status: Annotated[
            Optional[str],
            Query(pattern="^(reserved|committed|released|rejected)$"),
        ] = None,
    ) -> dict:
        with database.read() as conn:
            return booking_service.list_inbound(conn, status)

    # -- pilot work-right handoff ----------------------------------------

    @app.post(
        "/api/work-rights",
        response_model=WorkRightView,
        status_code=201,
        tags=["work-rights"],
    )
    def enable_work_right(body: WorkRightEnableRequest) -> dict:
        """Enroll a pilot fleet and seed its initial work-right holder.

        Provisioning only: it creates no reservation, account or session (the
        pilot starts with no open charging session).  The initial holder must
        be this station; enable the pilot on both stations, first at the
        agreed holder, then the other side picks the fleet up as non-holder.
        Re-enabling an enrolled fleet is rejected.
        """
        with database.transaction() as conn:
            return workright_service.enable_pilot(
                conn,
                body.customer.strip(),
                body.initial_holder_station.strip(),
                station_id,
                known_stations=registry.known_station_ids(),
            )

    @app.get(
        "/api/work-rights", response_model=WorkRightListResponse, tags=["work-rights"]
    )
    def list_work_rights() -> dict:
        with database.read() as conn:
            return workright_service.list_work_rights(conn, station_id)

    @app.get(
        "/api/work-rights/by-customer/{customer:path}",
        response_model=WorkRightView,
        tags=["work-rights"],
    )
    def get_work_right(customer: str) -> dict:
        with database.read() as conn:
            return workright_service.get_work_right(conn, customer, station_id)

    @app.post(
        "/api/work-handoffs",
        response_model=WorkHandoffResponse,
        tags=["work-rights"],
    )
    def create_work_handoff(body: WorkHandoffRequest) -> dict:
        """Hand this fleet's work right to the other station with a handoff id.

        Driven by the duty officer's idempotency ``handoff_id``.  Re-sending an
        accepted id with the same payload resumes the same saga and never moves
        the right twice; a different payload on the same id is rejected.  A
        handoff is refused while the fleet has an unsettled prepaid session
        here, and while another handoff of this fleet is processing.  A timeout
        is never a rejection: the right stays with nobody until the same id is
        retried -- neither station can open meanwhile.
        """
        return peering.run_work_handoff(database, registry, body)

    @app.get(
        "/api/work-handoffs", response_model=WorkHandoffListResponse, tags=["work-rights"]
    )
    def list_work_handoffs(
        customer: Annotated[Optional[str], Query(min_length=1, max_length=128)] = None,
        status: Annotated[
            Optional[str],
            Query(pattern="^(processing|succeeded|failed|aborted)$"),
        ] = None,
    ) -> dict:
        with database.read() as conn:
            return workright_service.list_handoffs(conn, customer=customer, status=status)

    @app.get(
        "/api/work-handoffs/{handoff_id}",
        response_model=WorkHandoffResponse,
        tags=["work-rights"],
    )
    def get_work_handoff(handoff_id: str) -> dict:
        with database.read() as conn:
            handoff = workright_service.get_handoff(conn, handoff_id)
            try:
                right = workright_service.get_work_right(
                    conn, handoff["customer"], station_id
                )
            except service.ApiError as exc:
                if exc.code != "work_right_not_enabled":
                    raise
                right = None
        return {
            "status": handoff["status"],
            "detail": f"work handoff {handoff_id} is {handoff['status']}",
            "handoff": handoff,
            "work_right": right,
        }

    # -- work-right handoff (destination side, peer API) -----------------

    @app.post(
        "/api/inbound/work-handoffs/acquire",
        response_model=InboundHandoffAck,
        tags=["inbound-work-handoffs"],
    )
    def inbound_work_handoff_acquire(body: InboundHandoffAcquireRequest) -> dict:
        """Peer endpoint: idempotently record a pending work-right handoff."""
        with database.transaction() as conn:
            inbound = workright_service.acquire_inbound(
                conn,
                body.origin_station,
                body.handoff_id,
                body.customer.strip(),
                body.next_epoch,
                station_id,
            )
        return {
            "status": "ok",
            "detail": "handoff recorded; this station does not hold the right until commit",
            "inbound_handoff": inbound,
        }

    @app.post(
        "/api/inbound/work-handoffs/commit",
        response_model=InboundHandoffAck,
        tags=["inbound-work-handoffs"],
    )
    def inbound_work_handoff_commit(body: InboundHandoffDecisionRequest) -> dict:
        """Peer endpoint: idempotently take the work right at next_epoch."""
        with database.transaction() as conn:
            inbound = workright_service.commit_inbound(
                conn, body.origin_station, body.handoff_id, station_id
            )
        return {
            "status": "ok",
            "detail": "work right now held by this station at the new epoch",
            "inbound_handoff": inbound,
        }

    @app.post(
        "/api/inbound/work-handoffs/abort",
        response_model=InboundHandoffAck,
        tags=["inbound-work-handoffs"],
    )
    def inbound_work_handoff_abort(body: InboundHandoffDecisionRequest) -> dict:
        """Peer endpoint: idempotently discard a pending handoff without the right."""
        with database.transaction() as conn:
            inbound = workright_service.abort_inbound(
                conn, body.origin_station, body.handoff_id
            )
        return {
            "status": "ok",
            "detail": "inbound handoff aborted; the right was never granted here",
            "inbound_handoff": inbound,
        }

    @app.get(
        "/api/inbound/work-handoffs",
        response_model=InboundHandoffListResponse,
        tags=["inbound-work-handoffs"],
    )
    def list_inbound_work_handoffs(
        status: Annotated[
            Optional[str],
            Query(pattern="^(acquired|committed|aborted)$"),
        ] = None,
    ) -> dict:
        with database.read() as conn:
            return workright_service.list_inbound_handoffs(conn, status=status)

    # -- fleet prepaid energy --------------------------------------------

    @app.post(
        "/api/piles/{pile_id}/prepaid",
        response_model=PrepaidPileView,
        tags=["prepaid"],
    )
    def enable_prepaid(pile_id: int, body: Optional[EnablePrepaidRequest] = None) -> dict:
        """Enable fleet prepaid energy management on one pile.

        Allowed only while the pile's confirmed power is zero and it has no
        outstanding command.  Piles never enabled keep the original dispatch
        flow exactly as before; this is a one-way local flag with no effect on
        bookings, transfers or the yard cap.
        """
        with database.transaction() as conn:
            return prepaid_service.enable_prepaid(conn, pile_id)

    @app.post(
        "/api/prepaid/topups", response_model=TopupResponse, tags=["prepaid"]
    )
    def top_up(body: TopupRequest) -> dict:
        """Deposit a positive integer Wh amount onto a fleet customer account.

        A deposit first covers any outstanding debt.  ``request_id`` makes the
        deposit idempotent: the same key with the same content never credits
        twice; the same key with different content is rejected.
        """
        with database.transaction() as conn:
            return prepaid_service.top_up(
                conn, body.customer.strip(), body.amount_wh, body.request_id
            )

    @app.get("/api/prepaid/accounts", response_model=AccountListView, tags=["prepaid"])
    def list_prepaid_accounts() -> dict:
        with database.read() as conn:
            return prepaid_service.list_accounts(conn)

    @app.get(
        "/api/prepaid/accounts/by-customer/{customer:path}",
        response_model=AccountView,
        tags=["prepaid"],
    )
    def get_prepaid_account(customer: str) -> dict:
        with database.read() as conn:
            return prepaid_service.get_account_by_customer(conn, customer)

    @app.post(
        "/api/piles/{pile_id}/prepaid/sessions",
        response_model=OpenSessionResponse,
        status_code=201,
        tags=["prepaid"],
    )
    def open_prepaid_session(pile_id: int, body: OpenSessionRequest) -> dict:
        """Open one prepaid session for a checked-in reservation on this pile.

        The reservation's customer supplies the fleet account and the pile's
        connected vehicle is used.  The authorization is reserved from the
        account immediately and is only released at settlement, when the
        measured consumption is booked.  Opening fails unless the pile is
        electrically idle and the account covers the authorization.
        """
        with database.transaction() as conn:
            return prepaid_service.open_session(
                conn,
                pile_id,
                body.reservation_id,
                body.authorized_wh,
                body.start_reading_wh,
                body.request_id,
                self_station=station_id,
            )

    @app.get(
        "/api/prepaid/sessions", response_model=SessionListView, tags=["prepaid"]
    )
    def list_prepaid_sessions(
        pile_id: Annotated[Optional[int], Query(gt=0)] = None,
        status: Annotated[Optional[str], Query(pattern="^(open|settled)$")] = None,
    ) -> dict:
        with database.read() as conn:
            return prepaid_service.list_sessions(
                conn, pile_id=pile_id, status=status
            )

    @app.get(
        "/api/prepaid/sessions/{session_id}",
        response_model=SessionView,
        tags=["prepaid"],
    )
    def get_prepaid_session(session_id: int) -> dict:
        with database.read() as conn:
            return prepaid_service.get_session(conn, session_id)

    @app.post(
        "/api/prepaid/sessions/{session_id}/readings",
        response_model=ReadingResponse,
        tags=["prepaid"],
    )
    def report_prepaid_reading(session_id: int, body: ReadingRequest) -> dict:
        """Record a cumulative virtual meter reading for an open session.

        Readings cannot go backwards.  A reading at or beyond the authorization
        is still accepted: it records the actual usage, after which only
        zero-power commands are admitted until settlement.
        """
        with database.transaction() as conn:
            return prepaid_service.report_reading(
                conn, session_id, body.reading_wh, body.request_id
            )

    @app.get(
        "/api/prepaid/sessions/{session_id}/readings",
        response_model=ReadingListView,
        tags=["prepaid"],
    )
    def list_prepaid_readings(session_id: int) -> dict:
        with database.read() as conn:
            return prepaid_service.list_readings(conn, session_id)

    @app.post(
        "/api/prepaid/sessions/{session_id}/settle",
        response_model=SettlementResponse,
        tags=["prepaid"],
    )
    def settle_prepaid_session(session_id: int, body: SettleRequest) -> dict:
        """Close an open session against a final virtual meter reading.

        Requires the pile's confirmed power to be back at zero with no
        outstanding command, and the final reading to be no lower than the last
        accepted reading.  The reserved authorization is released and the full
        measured consumption (never truncated) is booked to the fleet account
        in one transaction.
        """
        with database.transaction() as conn:
            return prepaid_service.settle_session(
                conn, session_id, body.end_reading_wh, body.request_id
            )

    @app.post(
        "/api/prepaid/sessions/{session_id}/corrections",
        response_model=SettlementResponse,
        tags=["prepaid"],
    )
    def correct_prepaid_settlement(session_id: int, body: CorrectRequest) -> dict:
        """Add a correction version to a settled session.

        The corrected reading may not be below the settlement floor captured at
        the original close-out.  Only the consumption difference flows back to
        the fleet account; the original settlement and every reading remain on
        record, and later sessions or authorizations are not changed.
        """
        with database.transaction() as conn:
            return prepaid_service.correct_settlement(
                conn,
                session_id,
                body.version,
                body.end_reading_wh,
                body.request_id,
            )

    @app.get(
        "/api/prepaid/sessions/{session_id}/settlements",
        response_model=SettlementListView,
        tags=["prepaid"],
    )
    def list_prepaid_settlements(session_id: int) -> dict:
        with database.read() as conn:
            return prepaid_service.list_settlements(conn, session_id)

    # Build the OpenAPI document once, here, on the creating thread.  FastAPI
    # otherwise derives request/response schemas lazily on first use, and two
    # concurrent first requests can race inside pydantic's schema builder.
    app.openapi()

    return app


def _dispatch(
    database: Database,
    pile_id: int,
    expected_target_w: Optional[int],
    session_id: Optional[int] = None,
) -> dict:
    with database.transaction() as conn:
        return service.dispatch(conn, pile_id, expected_target_w, session_id)


app = create_app()
