"""Pydantic schemas for reservations, maintenance blocks and cross-yard moves.

Time is expressed in integer *minute* coordinates and every window is a
half-open interval ``[start_min, end_min)``.  Nothing here talks to real
equipment: a reservation is a database row that may be checked in once, and a
"transfer" is an idempotent saga carried over HTTP between two independently
deployed yard instances, each with its own SQLite file.

Saga vocabulary
---------------
``processing`` (origin) / ``reserved`` (destination)
    The move is undecided.  Both the origin slot and the destination slot stay
    protected; neither reservation can be checked in.
``succeeded`` (origin) / ``committed`` (destination)
    The destination holds a brand-new reservation and the origin reservation is
    ``moved_away``; its old slot is immediately bookable by others.
``failed`` (origin) / ``rejected`` or ``released`` (destination)
    A definite rejection happened (or the origin explicitly released the hold).
    The origin reservation and its slot are fully usable again.

An undelivered response is never a rejection.  A POST whose outcome is unknown
leaves the move in the processing state and the same request id drives an
automatic, idempotent retry until a definite state is reached.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

# Integer minute coordinates.  Bounded to keep values inside SQLite integers
# and to reject absurd input; ~1900 years of minutes is plenty.
MAX_MINUTE = 1_000_000_000
Minute = int

BookingStatus = Literal["booked", "checked_in", "moved_away"]
TransferStatus = Literal["processing", "succeeded", "failed"]
InboundStatus = Literal["reserved", "committed", "released", "rejected"]


class _Window(BaseModel):
    start_min: Minute = Field(ge=0, le=MAX_MINUTE)
    end_min: Minute = Field(ge=0, le=MAX_MINUTE)

    @model_validator(mode="after")
    def _half_open(self) -> "_Window":
        if self.end_min <= self.start_min:
            raise ValueError("end_min must be greater than start_min (half-open [start, end))")
        return self


# ---------------------------------------------------------------------------
# Reservations and maintenance
# ---------------------------------------------------------------------------


class ReservationCreateRequest(_Window):
    pile_id: int = Field(gt=0)
    customer: str = Field(min_length=1, max_length=128)


class MaintenanceCreateRequest(_Window):
    pile_id: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=256)


class ReservationView(BaseModel):
    id: int
    pile_id: int
    customer: str
    start_min: int
    end_min: int
    status: BookingStatus
    checked_in_at: Optional[str]
    moved_request_id: Optional[str] = Field(
        description="Idempotency key of the transfer that moved this reservation away"
    )
    created_at: str
    can_check_in: bool = Field(
        description="True for a local booked reservation not frozen by an in-flight transfer"
    )


class ReservationListView(BaseModel):
    reservations: list[ReservationView]


class MaintenanceView(BaseModel):
    id: int
    pile_id: int
    start_min: int
    end_min: int
    reason: str
    created_at: str


class MaintenanceListView(BaseModel):
    blocks: list[MaintenanceView]


class CheckInResponse(BaseModel):
    status: Literal["checked_in"]
    reservation: ReservationView


# ---------------------------------------------------------------------------
# Cross-yard transfers
# ---------------------------------------------------------------------------


class TransferRequest(_Window):
    request_id: str = Field(
        min_length=1,
        max_length=128,
        description="Client idempotency key. Same key + same payload resumes the same move; "
        "same key + different payload is rejected.",
    )
    reservation_id: int = Field(gt=0, description="The local reservation to move")
    destination_station: str = Field(min_length=1, max_length=64)
    dest_pile_id: int = Field(gt=0)


class TransferView(BaseModel):
    request_id: str
    reservation_id: int
    destination_station: str
    dest_pile_id: int
    start_min: int
    end_min: int
    status: TransferStatus
    inbound_transfer_id: Optional[str] = Field(
        description="Destination-side saga id ('origin_station:request_id') once a hold exists"
    )
    new_reservation_id: Optional[int] = Field(
        description="Destination reservation id after success"
    )
    failure_code: Optional[str]
    failure_message: Optional[str]
    created_at: str
    updated_at: str


class TransferResponse(BaseModel):
    status: TransferStatus = Field(
        description="processing = outcome still unknown and both slots stay protected; "
        "succeeded/failed are terminal"
    )
    detail: str
    transfer: TransferView


class TransferListResponse(BaseModel):
    transfers: list[TransferView]


# Destination-facing payloads.  These are the JSON bodies exchanged over HTTP
# between the two yard services; clients normally only call the origin API.


class InboundReserveRequest(_Window):
    origin_station: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=128)
    origin_reservation_id: int = Field(gt=0)
    dest_pile_id: int = Field(gt=0)
    customer: str = Field(min_length=1, max_length=128)


class InboundCommitRequest(BaseModel):
    """Commit/release body: the saga key is enough, the rest is held locally."""

    origin_station: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=128)


class InboundTransferView(BaseModel):
    inbound_transfer_id: str
    origin_station: str
    request_id: str
    origin_reservation_id: int
    dest_pile_id: int
    start_min: int
    end_min: int
    customer: str
    status: InboundStatus
    new_reservation_id: Optional[int]
    detail: str
    created_at: str
    updated_at: str


class InboundListResponse(BaseModel):
    inbound_transfers: list[InboundTransferView]


class SimpleAck(BaseModel):
    status: Literal["ok"]
    detail: str
    inbound_transfer: InboundTransferView
