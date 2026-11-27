"""FastAPI application for the virtual charge-yard dispatch backend."""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator, Optional

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import booking_service, peering, service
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
        cap; non-increasing ones are allowed even over cap.
        """
        return _dispatch(database, pile_id, body.expected_target_w if body else None)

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
        return _dispatch(database, vehicle["pile_id"], body.expected_target_w if body else None)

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

    # Build the OpenAPI document once, here, on the creating thread.  FastAPI
    # otherwise derives request/response schemas lazily on first use, and two
    # concurrent first requests can race inside pydantic's schema builder.
    app.openapi()

    return app


def _dispatch(database: Database, pile_id: int, expected_target_w: Optional[int]) -> dict:
    with database.transaction() as conn:
        return service.dispatch(conn, pile_id, expected_target_w)


app = create_app()
