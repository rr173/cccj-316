"""Pydantic schemas for pilot-fleet work-right handoff.

A *work right* is the authority to open a new prepaid charging session for one
pilot fleet (one ``customer``).  It is a local, epoch-numbered token: nothing is
migrated when it moves -- reservations, prepaid balances and session history
stay with the station that owns them.  A handoff is an idempotent two-phase
saga driven by the origin station over HTTP, exactly like a reservation move.

Saga vocabulary
---------------
``processing`` (origin) / ``acquired`` (destination)
    The origin has durably revoked its own right but the destination has not
    yet committed.  Neither station may open a new session for the fleet; the
    right is in the safe "with nobody" window.  Retrying the same
    ``handoff_id`` resumes the saga.
``succeeded`` (origin) / ``committed`` (destination)
    The destination holds the right at ``next_epoch``; the origin can never
    open for this fleet again until the right is handed back.
``failed`` (origin) / ``aborted`` (destination)
    A definite rejection before the durable acquire left the origin fully in
    charge.  An abort after acquire restores the right to the origin at the
    same epoch.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

from .prepaid_models import Customer, RequestId

HandoffStatus = Literal["processing", "succeeded", "failed", "aborted"]
InboundHandoffStatus = Literal["acquired", "committed", "aborted"]


# ---------------------------------------------------------------------------
# Pilot enablement and inspection
# ---------------------------------------------------------------------------


class WorkRightEnableRequest(BaseModel):
    customer: Customer = Field(
        description="Fleet customer name; the same name the fleet's reservations and "
        "prepaid account use at both stations."
    )
    initial_holder_station: str = Field(
        min_length=1,
        max_length=64,
        description="The station that holds the work right when the pilot is enabled. "
        "The enabling station must agree with its own station id.",
    )


class WorkRightView(BaseModel):
    customer: str
    holder_station: str = Field(
        description="The only station currently allowed to open a new prepaid session "
        "for this fleet; null while a handoff is mid-flight (nobody holds it)."
    )
    holder_station_is_self: bool = Field(
        description="Convenience flag: whether THIS station currently holds the right."
    )
    epoch: int = Field(
        description="Monotonic generation of the right; increments on every successful handoff."
    )
    open_session_count: int = Field(
        description="Unsettled prepaid sessions of this fleet at THIS station; a handoff "
        "is refused while it is non-zero."
    )
    created_at: str
    updated_at: str


class WorkRightListResponse(BaseModel):
    work_rights: list[WorkRightView]


# ---------------------------------------------------------------------------
# Handoff (origin side, used by the duty officer)
# ---------------------------------------------------------------------------


class WorkHandoffRequest(BaseModel):
    handoff_id: RequestId = Field(
        description="Duty-officer-chosen idempotency key. Re-sending the same id resumes "
        "the same handoff; the id can never be reused for different content."
    )
    customer: Customer
    destination_station: str = Field(min_length=1, max_length=64)


class WorkHandoffView(BaseModel):
    handoff_id: str
    customer: str
    origin_station: str
    destination_station: str
    next_epoch: int
    status: HandoffStatus
    detail: str
    failure_code: Optional[str]
    failure_message: Optional[str]
    created_at: str
    updated_at: str


class WorkHandoffResponse(BaseModel):
    status: HandoffStatus = Field(
        description="processing = right currently held by nobody and retry with the same "
        "handoff_id; succeeded/failed/aborted are terminal."
    )
    detail: str
    handoff: WorkHandoffView
    work_right: Optional[WorkRightView] = Field(
        default=None,
        description="The origin's current view of the right after this call.",
    )


class WorkHandoffListResponse(BaseModel):
    handoffs: list[WorkHandoffView]


# ---------------------------------------------------------------------------
# Peer-facing payloads (the HTTP protocol between the two stations)
# ---------------------------------------------------------------------------


class InboundHandoffAcquireRequest(BaseModel):
    origin_station: str = Field(min_length=1, max_length=64)
    handoff_id: RequestId
    customer: Customer
    next_epoch: int = Field(gt=1)


class InboundHandoffDecisionRequest(BaseModel):
    """Commit/abort body: the saga key is enough, the rest is held locally."""

    origin_station: str = Field(min_length=1, max_length=64)
    handoff_id: RequestId


class InboundHandoffView(BaseModel):
    inbound_handoff_id: str
    origin_station: str
    handoff_id: str
    customer: str
    next_epoch: int
    status: InboundHandoffStatus
    detail: str
    created_at: str
    updated_at: str


class InboundHandoffListResponse(BaseModel):
    inbound_handoffs: list[InboundHandoffView]


class InboundHandoffAck(BaseModel):
    status: Literal["ok"]
    detail: str
    inbound_handoff: InboundHandoffView
