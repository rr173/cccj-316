"""Pydantic schemas for fleet prepaid energy management.

All energy amounts are whole **watt-hours (Wh)** and all virtual meter readings
are cumulative, non-negative integer Wh.  Nothing here talks to real equipment:
a "meter" is a row the duty officer types readings into, and every rule is
enforced locally inside one station's SQLite database.

Money vocabulary
----------------
``topup``
    A fleet deposits Wh onto a customer account.
``authorized``
    Wh reserved from the account while one prepaid session is open; released
    again at settlement and replaced by the measured consumption.
``available``
    Cumulative top-ups minus settled consumption (including corrections) and
    minus the authorizations held by open sessions.  May be negative, which is
    a debt that must be topped up before another session can open.
``consumed``
    Consumption already booked by settlement versions: per session the *latest*
    version's full ``consumed_wh`` counts (corrections supersede, never stack).
``reserved``
    Sum of authorizations held by open sessions of the account.
"""

from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import BaseModel, Field

# Strict integers, same bounds philosophy as the watt types in models.py.
MAX_WH = 1_000_000_000_000
Wh = Annotated[int, Field(strict=True, ge=0, le=MAX_WH)]
PositiveWh = Annotated[int, Field(strict=True, ge=1, le=MAX_WH)]
RequestId = Annotated[str, Field(min_length=1, max_length=128)]
Customer = Annotated[str, Field(min_length=1, max_length=128)]

SessionStatus = Literal["open", "settled"]
SettlementKind = Literal["settlement", "correction"]


# ---------------------------------------------------------------------------
# Pile enablement
# ---------------------------------------------------------------------------


class EnablePrepaidRequest(BaseModel):
    # The body is intentionally empty: enablement is a guarded state flip whose
    # preconditions (confirmed power zero, no outstanding command) are server
    # facts, not client-supplied data.
    pass


class PrepaidPileView(BaseModel):
    id: int
    prepaid_enabled: bool
    confirmed_w: int = Field(description="Must read zero for prepaid management to enable")
    pending_command_id: Optional[int] = Field(
        description="Must be null for prepaid management to enable"
    )


# ---------------------------------------------------------------------------
# Accounts and top-ups
# ---------------------------------------------------------------------------


class TopupRequest(BaseModel):
    customer: Customer
    amount_wh: PositiveWh = Field(description="Positive integer Wh added to the fleet account")
    request_id: Optional[RequestId] = Field(
        default=None,
        description="Idempotency key: the same key with the same content never credits twice; "
        "the same key with different content is rejected.",
    )


class AccountView(BaseModel):
    id: int
    customer: str
    topup_wh: int = Field(description="Cumulative Wh ever deposited")
    consumed_wh: int = Field(
        description="Wh booked by the latest settlement version of each settled session"
    )
    reserved_wh: int = Field(description="Wh authorized (held) by the account's open sessions")
    available_wh: int = Field(
        description="topup_wh - consumed_wh - reserved_wh; negative means an outstanding debt"
    )
    debt_wh: int = Field(description="max(0, -available_wh before reservations): the shortfall")
    open_session_count: int
    created_at: str
    updated_at: str


class TopupView(BaseModel):
    id: int
    account_id: int
    amount_wh: int
    request_id: Optional[str]
    created_at: str


class TopupResponse(BaseModel):
    request_id: Optional[str]
    replayed: bool = Field(description="True when this response was served from the idempotency ledger")
    topup: TopupView
    account: AccountView


class AccountListView(BaseModel):
    accounts: list[AccountView]


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


class OpenSessionRequest(BaseModel):
    reservation_id: Annotated[int, Field(strict=True, gt=0)] = Field(
        description="A local reservation already checked in at this station"
    )
    authorized_wh: PositiveWh = Field(description="Wh reserved from the fleet account for this visit")
    start_reading_wh: Wh = Field(description="Virtual meter's cumulative reading at session start")
    request_id: Optional[RequestId] = None


class SessionView(BaseModel):
    id: int
    pile_id: int
    vehicle_id: int
    reservation_id: int
    customer: str
    account_id: int
    status: SessionStatus
    authorized_wh: int
    start_reading_wh: int
    last_reading_wh: int = Field(
        description="Highest accepted reading so far; equals the start reading before the first report"
    )
    used_wh: int = Field(description="last_reading_wh - start_reading_wh")
    remaining_wh: int = Field(
        description="authorized_wh - used_wh; zero or negative means no further positive-power command"
    )
    current_end_reading_wh: Optional[int] = Field(
        description="End reading of the latest settlement version, once settled"
    )
    current_consumed_wh: Optional[int] = Field(
        description="Consumption booked by the latest settlement version, once settled"
    )
    settlement_count: int = Field(description="Settlement versions kept (1 plus every correction)")
    created_at: str
    settled_at: Optional[str]


class OpenSessionResponse(BaseModel):
    request_id: Optional[str]
    replayed: bool
    session: SessionView
    account: AccountView


class SessionListView(BaseModel):
    sessions: list[SessionView]


# ---------------------------------------------------------------------------
# Meter readings
# ---------------------------------------------------------------------------


class ReadingRequest(BaseModel):
    reading_wh: Wh = Field(
        description="Cumulative virtual meter reading; must not be below the last accepted reading"
    )
    request_id: Optional[RequestId] = None


class ReadingView(BaseModel):
    id: int
    session_id: int
    reading_wh: int
    request_id: Optional[str]
    created_at: str


class ReadingResponse(BaseModel):
    request_id: Optional[str]
    replayed: bool
    reading: ReadingView
    session: SessionView


class ReadingListView(BaseModel):
    readings: list[ReadingView]


# ---------------------------------------------------------------------------
# Settlement and correction
# ---------------------------------------------------------------------------


class SettleRequest(BaseModel):
    end_reading_wh: Wh = Field(
        description="Final cumulative meter reading; must be >= the last accepted reading "
        "(or the start reading when no process reading was reported)"
    )
    request_id: Optional[RequestId] = None


class SettlementView(BaseModel):
    id: int
    session_id: int
    version: int
    kind: SettlementKind
    end_reading_wh: int
    consumed_wh: int = Field(
        description="This version's full consumption; the account counts only the latest version"
    )
    request_id: Optional[str]
    created_at: str


class SettlementResponse(BaseModel):
    request_id: Optional[str]
    replayed: bool
    settlement: SettlementView
    session: SessionView
    account: AccountView


class CorrectRequest(BaseModel):
    version: Annotated[int, Field(strict=True, ge=1)] = Field(
        description="The settlement version being corrected; must be the session's latest version"
    )
    end_reading_wh: Wh = Field(
        description="Corrected cumulative reading; must not be below the reading floor captured "
        "at settlement (last accepted process reading, else the start reading)"
    )
    request_id: Optional[RequestId] = None


class SettlementListView(BaseModel):
    settlements: list[SettlementView]
