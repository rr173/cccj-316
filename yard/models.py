"""Pydantic schemas for the virtual charge-yard dispatch API.

The API is operator-facing only.  Every power value is an integer number of
watts.  Nothing here talks to a real charger: piles are virtual rows, and
receipts are posted by a duty officer from the management console.

Vocabulary used throughout:

``target``
    The desired power for a vehicle (the whole-yard plan).  May be revised
    freely while it is still only a target.
``confirmed``
    Power that a success receipt has explicitly confirmed.  Bubble changes
    only when such a receipt arrives.
``pending target``
    The immutable target carried by the one outstanding command on a pile.
``in-flight upper bound``
    ``max(confirmed, pending target)`` while a command is outstanding: what
    the pile occupies against the cap.  An expected decrease is *not* counted
    as released capacity for anyone else.
``occupation``
    The per-pile figure that counts against the cap; sums to the yard total.
"""

from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

# Strict integers: booleans and numeric strings must not slip through.  The
# upper bound keeps values comfortably inside SQLite's signed 64-bit integers.
MAX_WATTS = 1_000_000_000_000
Watts = Annotated[int, Field(strict=True, ge=0, le=MAX_WATTS)]
PositiveId = Annotated[int, Field(strict=True, gt=0)]

BlockReason = Literal["pile_busy", "would_exceed_cap", "no_vehicle"]

LeadReason = Literal[
    "in_sync",  # nothing outstanding and target == confirmed power
    "ready_to_dispatch",  # nothing outstanding; a dispatch would be accepted
    "blocked_by_cap",  # nothing outstanding; increasing would breach the cap
    "awaiting_receipt",  # the outstanding command carries exactly this target
    "awaiting_receipt_then_dispatch",  # a command is out but the target changed since
]


# ---------------------------------------------------------------------------
# Yard
# ---------------------------------------------------------------------------


class CapSetRequest(BaseModel):
    cap_w: Watts = Field(
        description="Whole-yard power cap in watts.  Lowering is always accepted, "
        "even below current occupation; the yard then reports over_cap_w > 0."
    )


class YardView(BaseModel):
    cap_w: int
    target_sum_w: int = Field(description="Sum of desired targets across connected vehicles")
    target_sum_over_cap_w: int = Field(
        description="max(0, target_sum - cap); non-zero after a cap reduction until "
        "targets are revised"
    )
    confirmed_w: int = Field(description="Sum of power confirmed by success receipts")
    in_flight_w: int = Field(
        description="Extra quota reserved by outstanding commands: sum over piles of "
        "max(0, pending target - confirmed).  A pending decrease reserves no extra "
        "quota but frees none either."
    )
    occupation_w: int = Field(
        description="What counts against the cap, per pile: max(confirmed, pending "
        "target) while a command is outstanding, otherwise confirmed.  Equals "
        "confirmed_w + in_flight_w."
    )
    available_w: int = Field(
        description="max(0, cap - occupation).  Never includes an expected in-flight "
        "decrease, which is only released when its success receipt arrives."
    )
    over_cap_w: int = Field(
        description="max(0, occupation - cap); non-zero after a cap reduction until "
        "dispatched decreases are confirmed"
    )
    vehicle_count: int
    pending_command_count: int
    version: int = Field(description="Increments on every accepted mutation")


# ---------------------------------------------------------------------------
# Piles
# ---------------------------------------------------------------------------


class PileCreateRequest(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=64)


class PileView(BaseModel):
    id: int
    label: str
    prepaid_enabled: bool = Field(
        description="Whether the operator has enabled fleet prepaid energy management on this pile"
    )
    vehicle_id: Optional[int]
    vehicle_label: Optional[str]
    target_w: Optional[int] = Field(description="Desired target of the connected vehicle")
    confirmed_w: Optional[int] = Field(description="Power last confirmed by a receipt")
    pending_command_id: Optional[int] = Field(description="The pile's one outstanding command")
    pending_target_w: Optional[int] = Field(description="Target of that command")
    pending_upper_w: Optional[int] = Field(
        description="In-flight upper bound max(confirmed, pending target) that occupies quota"
    )
    occupation_w: int = Field(description="Quota this pile occupies right now")
    can_dispatch: bool = Field(description="Whether a dispatch would be accepted right now")
    block_reason: Optional[BlockReason] = Field(
        description="Why a dispatch would be refused; null when it would be accepted"
    )
    lead_reason: Optional[LeadReason] = Field(
        description="Why the current target is not yet (or no longer) in flight"
    )
    max_dispatchable_target_w: Optional[int] = Field(
        description="Largest target a dispatch could carry now given the rest of the yard"
    )
    created_at: str


class PileListView(BaseModel):
    piles: list[PileView]
    state: YardView


# ---------------------------------------------------------------------------
# Vehicles
# ---------------------------------------------------------------------------


class ConnectVehicleRequest(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    min_w: Watts
    max_w: Watts

    @field_validator("label")
    @classmethod
    def _strip_label(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("label must not be blank")
        return value

    @model_validator(mode="after")
    def _check_range(self) -> "ConnectVehicleRequest":
        if self.min_w > self.max_w:
            raise ValueError("min_w must be <= max_w")
        return self


class VehicleRangeRequest(BaseModel):
    min_w: Watts
    max_w: Watts

    @model_validator(mode="after")
    def _check_range(self) -> "VehicleRangeRequest":
        if self.min_w > self.max_w:
            raise ValueError("min_w must be <= max_w")
        return self


class VehicleView(BaseModel):
    id: int
    pile_id: int
    pile_label: str
    label: str
    min_w: int
    max_w: int
    target_w: int = Field(description="Desired (planned) target")
    confirmed_w: int = Field(description="Explicitly confirmed power; 0 for a new arrival")
    pending_command_id: Optional[int]
    pending_target_w: Optional[int] = Field(description="Target of the outstanding command")
    pending_upper_w: Optional[int] = Field(
        description="In-flight upper bound occupying quota; null when nothing is outstanding"
    )
    occupation_w: int = Field(description="Quota occupied by this vehicle now")
    can_dispatch: bool
    block_reason: Optional[BlockReason]
    lead_reason: Optional[LeadReason] = Field(
        description="Why the current target is not in flight yet: awaiting_receipt, "
        "awaiting_receipt_then_dispatch, ready_to_dispatch, blocked_by_cap or in_sync"
    )
    max_dispatchable_target_w: Optional[int]
    created_at: str
    updated_at: str


class VehicleListView(BaseModel):
    vehicles: list[VehicleView]
    state: YardView


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------


class TargetItem(BaseModel):
    vehicle_id: PositiveId
    target_w: Watts = Field(description="0, or between the vehicle's declared min_w and max_w")


class SubmitTargetsRequest(BaseModel):
    targets: list[TargetItem] = Field(
        min_length=1,
        description="Whole-yard target set: exactly one entry per connected vehicle.  "
        "Unknown or omitted vehicles are rejected.",
    )


class SetTargetRequest(BaseModel):
    target_w: Watts


class CommitResponse(BaseModel):
    status: Literal["committed"]
    detail: str
    target_sum_w: int
    cap_w: int
    vehicles: list[VehicleView]
    state: YardView


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


CommandStatus = Literal["pending", "succeeded", "failed"]


class CommandView(BaseModel):
    id: int
    pile_id: int
    pile_label: str
    vehicle_id: int
    vehicle_label: str
    seq: int = Field(description="Monotonic sequence per pile; immutable once sent")
    status: CommandStatus
    target_w: int = Field(description="Immutable instruction content, captured at send time")
    confirmed_at_send_w: int
    in_flight_upper_w: int = Field(
        description="max(confirmed_at_send, target) while pending; kept afterwards for audit"
    )
    receipt_count: int
    created_at: str
    resolved_at: Optional[str]
    note: Optional[str]


class SendCommandRequest(BaseModel):
    expected_target_w: Optional[Watts] = Field(
        default=None,
        description="Optional optimistic check: reject with 409 if the desired target "
        "has changed since the operator looked at it.",
    )
    session_id: Optional[PositiveId] = Field(
        default=None,
        description="Required for a positive-power command on a prepaid-managed pile: the "
        "pile's currently open prepaid session.  Ignored on piles without prepaid management; "
        "zero-power commands never need it.",
    )


class SendCommandResponse(BaseModel):
    status: Literal["sent"]
    command: CommandView
    cap_w: int
    occupation_before_w: int
    occupation_after_w: int
    available_before_w: int
    available_after_w: int
    reserved_extra_w: int = Field(
        description="Extra quota reserved by this command = max(0, target - confirmed)"
    )


class CommandListView(BaseModel):
    commands: list[CommandView]


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------


class ReceiptRequest(BaseModel):
    result: Literal["success", "failure", "unknown"] = Field(
        description="success = power explicitly confirmed; failure = explicit rejection; "
        "unknown = outcome not known, the command stays pending and keeps its quota"
    )
    confirmed_w: Optional[Watts] = Field(
        default=None,
        description="Observed power.  Optional: defaults to the instructed target.  "
        "May be below the instruction (the pile delivered less) but never above it.  "
        "Ignored on failure; stored for audit on unknown.",
    )
    note: Optional[str] = Field(default=None, max_length=500)


class ReceiptOutcome(BaseModel):
    applied: bool = Field(description="Whether confirmed power or command status changed")
    status: Literal["confirmed", "failed", "still_pending", "stale"]
    detail: str
    command: CommandView
    vehicle: VehicleView
    state: YardView


class ReceiptView(BaseModel):
    id: int
    command_id: int
    result: str
    confirmed_w: Optional[int]
    applied: int
    detail: str
    note: Optional[str]
    created_at: str


class ReceiptListView(BaseModel):
    receipts: list[ReceiptView]


class EventView(BaseModel):
    id: int
    at: str
    kind: str
    detail: str


class EventListView(BaseModel):
    events: list[EventView]


class HealthResponse(BaseModel):
    status: Literal["ok"]
