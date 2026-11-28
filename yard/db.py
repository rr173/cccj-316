"""SQLite storage and transaction management for the virtual charge yard.

Why this shape
--------------
* Every mutating operation runs in ``BEGIN IMMEDIATE``.  SQLite grants the
  write lock to one connection at a time -- across threads *and* across
  processes -- so the read-check-write cycles inside a cap change, a dispatch
  and a receipt cannot interleave.  A dispatch therefore always sees the quota
  freed (or not freed) by receipts that committed before it, and never the
  quota still held by a pending command.
* WAL mode lets readers take a consistent snapshot while a writer is active.
* Partial unique indexes enforce "at most one outstanding command per pile"
  and per vehicle at the storage layer, as a backstop to service checks.
* ``yard_settings.version`` increments on every accepted mutation.  Management
  consoles can poll it, and tests can prove that a rejected/duplicate request
  did not move the yard.
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 4


def _is_memory(path: str) -> bool:
    return path in (":memory:", "") or path.startswith("file::memory:")


SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS yard_settings (
        id       INTEGER PRIMARY KEY CHECK (id = 1),
        cap_w    INTEGER NOT NULL CHECK (cap_w >= 0),
        version  INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS piles (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        label       TEXT NOT NULL UNIQUE,
        created_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vehicles (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        pile_id      INTEGER NOT NULL UNIQUE REFERENCES piles(id) ON DELETE RESTRICT,
        label        TEXT NOT NULL,
        min_w        INTEGER NOT NULL CHECK (min_w >= 0),
        max_w        INTEGER NOT NULL CHECK (max_w >= min_w),
        -- Desired goal from the whole-yard dispatch submission.  Zero means
        -- "off" and is valid even when min_w > 0.
        target_w     INTEGER NOT NULL DEFAULT 0 CHECK (target_w >= 0),
        -- Power explicitly confirmed by a success receipt.  Starts at zero.
        confirmed_w  INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_w >= 0),
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS commands (
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        pile_id               INTEGER NOT NULL REFERENCES piles(id) ON DELETE RESTRICT,
        vehicle_id            INTEGER NOT NULL REFERENCES vehicles(id) ON DELETE RESTRICT,
        seq                   INTEGER NOT NULL CHECK (seq > 0),
        status                TEXT NOT NULL
                              CHECK (status IN ('pending', 'succeeded', 'failed')),
        -- Immutable instruction content, copied from the goal at send time.
        target_w              INTEGER NOT NULL CHECK (target_w >= 0),
        confirmed_at_send_w   INTEGER NOT NULL CHECK (confirmed_at_send_w >= 0),
        in_flight_upper_w     INTEGER NOT NULL CHECK (in_flight_upper_w >= 0),
        created_at            TEXT NOT NULL,
        resolved_at           TEXT,
        note                  TEXT,
        UNIQUE (pile_id, seq),
        CHECK (status = 'pending' OR resolved_at IS NOT NULL)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_commands_pending_pile
        ON commands(pile_id) WHERE status = 'pending'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_commands_pending_vehicle
        ON commands(vehicle_id) WHERE status = 'pending'
    """,
    """
    CREATE TABLE IF NOT EXISTS receipts (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        command_id   INTEGER NOT NULL REFERENCES commands(id) ON DELETE RESTRICT,
        result       TEXT NOT NULL
                     CHECK (result IN ('success', 'failure', 'unknown')),
        confirmed_w  INTEGER CHECK (confirmed_w IS NULL OR confirmed_w >= 0),
        applied      INTEGER NOT NULL CHECK (applied IN (0, 1)),
        detail       TEXT NOT NULL,
        note         TEXT,
        created_at   TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_receipts_command ON receipts(command_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        at      TEXT NOT NULL,
        kind    TEXT NOT NULL,
        detail  TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_events_at ON events(at)
    """,
    # ------------------------------------------------------------------
    # Bookings, maintenance blocks and cross-yard transfers (v2)
    #
    # Time windows are integer-minute half-open intervals [start_min, end_min).
    # A reservation/block only occupies its pile while it is "active".
    # Moved-away reservations keep their audit row but become inactive, so the
    # origin slot is free immediately.  The overlap rule is enforced in the
    # service layer against the three active occupants of a pile: live
    # reservations, inbound transfer holds and maintenance blocks; the partial
    # indexes below are the storage backstop.
    # ------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS reservations (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        pile_id      INTEGER NOT NULL REFERENCES piles(id) ON DELETE RESTRICT,
        customer     TEXT NOT NULL,
        start_min    INTEGER NOT NULL,
        end_min      INTEGER NOT NULL,
        status       TEXT NOT NULL
                     CHECK (status IN ('booked', 'checked_in', 'moved_away')),
        checked_in_at TEXT,
        -- Set when the reservation has been handed away by a transfer.
        moved_request_id TEXT,
        created_at   TEXT NOT NULL,
        CHECK (end_min > start_min),
        CHECK (status = 'checked_in' OR checked_in_at IS NULL),
        CHECK (status = 'moved_away' OR moved_request_id IS NULL)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_reservations_pile_window
        ON reservations(pile_id, start_min, end_min)
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_blocks (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        pile_id      INTEGER NOT NULL REFERENCES piles(id) ON DELETE RESTRICT,
        start_min    INTEGER NOT NULL,
        end_min      INTEGER NOT NULL,
        reason       TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        CHECK (end_min > start_min)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_maintenance_pile_window
        ON maintenance_blocks(pile_id, start_min, end_min)
    """,
    # Origin-side saga record.  request_id is the client's idempotency key and
    # content_hash pins the exact payload that key belongs to.
    """
    CREATE TABLE IF NOT EXISTS transfers (
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id            TEXT NOT NULL UNIQUE,
        content_hash          TEXT NOT NULL,
        reservation_id        INTEGER NOT NULL REFERENCES reservations(id) ON DELETE RESTRICT,
        destination_station   TEXT NOT NULL,
        dest_pile_id          INTEGER NOT NULL,
        start_min             INTEGER NOT NULL,
        end_min               INTEGER NOT NULL,
        status                TEXT NOT NULL
                              CHECK (status IN ('processing', 'succeeded', 'failed')),
        inbound_transfer_id   TEXT,
        -- The new reservation lives in the *destination* station's database,
        -- so this is deliberately NOT a local foreign key.
        new_reservation_id    INTEGER,
        failure_code          TEXT,
        failure_message       TEXT,
        created_at            TEXT NOT NULL,
        updated_at            TEXT NOT NULL,
        CHECK (end_min > start_min),
        CHECK ((status = 'failed') = (failure_code IS NOT NULL)),
        CHECK (status <> 'succeeded' OR new_reservation_id IS NOT NULL)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_transfers_reservation ON transfers(reservation_id)
    """,
    # At most one in-flight transfer per reservation, so two transfers cannot
    # double-redeem one booking and transfer-vs-checkin races serialize.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_transfers_active_reservation
        ON transfers(reservation_id) WHERE status = 'processing'
    """,
    # Destination-side saga record.  Keyed by (origin_station, request_id),
    # the origin's globally unique idempotency key namespaced by station.
    """
    CREATE TABLE IF NOT EXISTS inbound_transfers (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        inbound_transfer_id TEXT NOT NULL UNIQUE,
        origin_station     TEXT NOT NULL,
        request_id         TEXT NOT NULL,
        content_hash       TEXT NOT NULL,
        origin_reservation_id INTEGER NOT NULL,
        dest_pile_id       INTEGER NOT NULL REFERENCES piles(id) ON DELETE RESTRICT,
        start_min          INTEGER NOT NULL,
        end_min            INTEGER NOT NULL,
        customer           TEXT NOT NULL,
        status             TEXT NOT NULL
                           CHECK (status IN ('reserved', 'committed', 'released', 'rejected')),
        new_reservation_id INTEGER REFERENCES reservations(id) ON DELETE RESTRICT,
        detail             TEXT NOT NULL,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL,
        UNIQUE (origin_station, request_id),
        CHECK (end_min > start_min),
        CHECK ((status = 'committed') = (new_reservation_id IS NOT NULL))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_inbound_pile_window
        ON inbound_transfers(dest_pile_id, start_min, end_min)
    """,
    # Only a 'reserved' hold occupies the destination pile; committed rows have
    # become real reservations and released/rejected rows hold nothing.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_inbound_active
        ON inbound_transfers(origin_station, request_id) WHERE status = 'reserved'
    """,
    # ------------------------------------------------------------------
    # Fleet prepaid energy management (v3)
    #
    # Energy is measured in whole watt-hours (Wh).  A fleet tops up a customer
    # account; an open prepaid session *authorizes* (reserves) a Wh amount
    # against the account and a later settlement *consumes* the virtual meter's
    # measured usage.  Everything below is local bookkeeping -- no real meter or
    # charger is involved.
    #
    # Ledger identity for one account at any instant:
    #   topup_wh = consumed_wh (latest settlement version per session)
    #            + available_wh + reserved_wh - debt_wh
    # Over-usage and corrections may make available_wh negative; that debt must
    # be topped up before the account can open another session.
    # ------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS prepaid_accounts (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        customer    TEXT NOT NULL UNIQUE,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS prepaid_topups (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id   INTEGER NOT NULL REFERENCES prepaid_accounts(id) ON DELETE RESTRICT,
        amount_wh    INTEGER NOT NULL CHECK (amount_wh > 0),
        request_id   TEXT UNIQUE,
        created_at   TEXT NOT NULL
    )
    """,
    # One prepaid session per reservation, and at most one unsettled session per
    # pile.  The partial indexes below are the storage backstop to those rules.
    """
    CREATE TABLE IF NOT EXISTS prepaid_sessions (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        pile_id          INTEGER NOT NULL REFERENCES piles(id) ON DELETE RESTRICT,
        vehicle_id       INTEGER NOT NULL REFERENCES vehicles(id) ON DELETE RESTRICT,
        reservation_id   INTEGER NOT NULL UNIQUE REFERENCES reservations(id) ON DELETE RESTRICT,
        account_id       INTEGER NOT NULL REFERENCES prepaid_accounts(id) ON DELETE RESTRICT,
        status           TEXT NOT NULL CHECK (status IN ('open', 'settled')),
        authorized_wh    INTEGER NOT NULL CHECK (authorized_wh > 0),
        start_reading_wh INTEGER NOT NULL CHECK (start_reading_wh >= 0),
        last_reading_wh  INTEGER NOT NULL CHECK (last_reading_wh >= start_reading_wh),
        created_at       TEXT NOT NULL,
        settled_at       TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_prepaid_open_session_per_pile
        ON prepaid_sessions(pile_id) WHERE status = 'open'
    """,
    # Virtual meter readings reported while a session is open.  Readings are
    # monotonic; the table is the audit trail the settlement floor is derived
    # from (the last accepted reading, or the start reading if none).
    """
    CREATE TABLE IF NOT EXISTS prepaid_readings (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id   INTEGER NOT NULL REFERENCES prepaid_sessions(id) ON DELETE RESTRICT,
        reading_wh   INTEGER NOT NULL CHECK (reading_wh >= 0),
        request_id   TEXT,
        created_at   TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_prepaid_readings_session
        ON prepaid_readings(session_id, id)
    """,
    # Settlement versions.  Version 1 is the original close-out; every
    # correction adds another immutable row with a strictly higher version.
    # The session row itself is never rewritten by a correction, so the
    # original settlement stays auditable and later sessions/authorizations are
    # untouched.  consumed_wh on every row is that version's full consumption,
    # never an incremental delta; account consumption sums the *latest* version
    # per session.
    """
    CREATE TABLE IF NOT EXISTS prepaid_settlements (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id       INTEGER NOT NULL REFERENCES prepaid_sessions(id) ON DELETE RESTRICT,
        version          INTEGER NOT NULL CHECK (version >= 1),
        end_reading_wh   INTEGER NOT NULL CHECK (end_reading_wh >= 0),
        consumed_wh      INTEGER NOT NULL CHECK (consumed_wh >= 0),
        kind             TEXT NOT NULL CHECK (kind IN ('settlement', 'correction')),
        request_id       TEXT,
        created_at       TEXT NOT NULL,
        UNIQUE (session_id, version)
    )
    """,
    # Client idempotency ledger shared by every prepaid mutation that accepts a
    # request_id.  A key pins both the operation kind and its exact content; the
    # same key replayed verbatim returns the stored response without applying
    # anything twice, and a key reused with different content is rejected.
    """
    CREATE TABLE IF NOT EXISTS prepaid_requests (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id   TEXT NOT NULL UNIQUE,
        operation    TEXT NOT NULL
                     CHECK (operation IN
                            ('topup', 'open_session', 'report_reading',
                             'settle', 'correction')),
        content_hash TEXT NOT NULL,
        response_ref TEXT NOT NULL,
        created_at   TEXT NOT NULL
    )
    """,
    # ------------------------------------------------------------------
    # Pilot fleet work-right handoff (v4)
    #
    # A pilot fleet has at most one on-site crew, so at most one station may
    # OPEN a new prepaid charging session for it at any instant.  The right is
    # a per-customer, monotonically epoch-numbered token that lives only in the
    # local station's database; bookings, balances, accounts and session
    # history are never migrated.  A handoff is the same crash-safe, idempotent
    # two-phase saga shape as a reservation transfer, carried over HTTP.
    #
    # ``work_rights`` is the local authority record.  ``holder`` is the station
    # currently allowed to open; during a handoff the origin flips itself to a
    # non-holder *before* the destination becomes holder, and every row is
    # durable, so after any crash at most one side can hold the right.  Epoch
    # starts at 1 and increments on every successful handoff; stale peer
    # messages carry an older epoch and are refused instead of reviving a right.
    # ------------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS work_rights (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        customer     TEXT NOT NULL UNIQUE,
        holder_station TEXT NOT NULL,
        epoch        INTEGER NOT NULL CHECK (epoch >= 1),
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    )
    """,
    # One handoff saga per customer may be in flight.  The partial unique index
    # is the storage backstop to the service-level "no second handoff while one
    # is processing" rule and also serializes handoff-vs-handoff attempts.
    """
    CREATE TABLE IF NOT EXISTS work_handoffs (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        handoff_id          TEXT NOT NULL UNIQUE,
        customer            TEXT NOT NULL,
        origin_station      TEXT NOT NULL,
        destination_station TEXT NOT NULL,
        -- Epoch the right will have AFTER a successful handoff; created as
        -- holder_epoch + 1 and carried in every peer message to reject stale,
        -- redelivered requests from an older generation.
        next_epoch          INTEGER NOT NULL CHECK (next_epoch >= 2),
        status              TEXT NOT NULL
                            CHECK (status IN ('processing', 'succeeded', 'failed', 'aborted')),
        detail              TEXT NOT NULL,
        failure_code        TEXT,
        failure_message     TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_work_handoffs_customer
        ON work_handoffs(customer, id)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_work_handoffs_active_customer
        ON work_handoffs(customer) WHERE status = 'processing'
    """,
    # Destination-side saga record, keyed by (origin_station, handoff_id) just
    # like inbound_transfers.  A row exists only between the durable acquire
    # (right already revoked at the origin) and the commit/abort.
    """
    CREATE TABLE IF NOT EXISTS inbound_work_handoffs (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        inbound_handoff_id  TEXT NOT NULL UNIQUE,
        origin_station      TEXT NOT NULL,
        handoff_id          TEXT NOT NULL,
        customer            TEXT NOT NULL,
        next_epoch          INTEGER NOT NULL CHECK (next_epoch >= 2),
        status              TEXT NOT NULL
                            CHECK (status IN ('acquired', 'committed', 'aborted')),
        detail              TEXT NOT NULL,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        UNIQUE (origin_station, handoff_id)
    )
    """,
)

# Additive, strictly ordered migrations applied to already-created databases.
# SQLite cannot guard ALTER TABLE with IF NOT EXISTS, so column additions live
# here as version-gated statements rather than in SCHEMA_STATEMENTS.  A
# brand-new file builds the v2 table shape from the CREATE statements and then
# runs every migration in order, ending on exactly the same shape as a database
# upgraded in place; both reach user_version == SCHEMA_VERSION.
MIGRATIONS: dict[int, tuple[str, ...]] = {
    3: (
        "ALTER TABLE piles ADD COLUMN prepaid_enabled INTEGER NOT NULL DEFAULT 0",
    ),
}


class Database:
    """Creates short-lived, properly configured SQLite connections."""

    def __init__(self, path: str | Path, *, default_cap_w: int = 1_000_000) -> None:
        if isinstance(default_cap_w, bool) or not isinstance(default_cap_w, int):
            raise TypeError("default_cap_w must be an int")
        if default_cap_w < 0:
            raise ValueError("default_cap_w must be >= 0")
        self.default_cap_w = default_cap_w
        self._anchor: sqlite3.Connection | None = None

        raw = str(path)
        if _is_memory(raw):
            # Several short-lived connections must share one in-memory database,
            # so use SQLite's shared-cache URI and keep an anchor connection open.
            self.path = f"file:yard-mem-{uuid.uuid4().hex}?mode=memory&cache=shared"
            self._uri = True
            self._memory = True
        else:
            self.path = str(Path(raw).expanduser().resolve())
            self._uri = False
            self._memory = False

    # -- connections -----------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,  # explicit BEGIN/COMMIT only
            uri=self._uri,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def _prepare_parent(self) -> None:
        if not self._memory:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    # -- transactions ----------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """A serialised read-modify-write transaction.

        ``BEGIN IMMEDIATE`` takes the write lock before the first read, so
        quota checks and the writes that depend on them are atomic even when
        several requests arrive at once.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """A consistent multi-statement read snapshot."""
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                conn.execute("COMMIT")
        finally:
            conn.close()

    # -- schema ----------------------------------------------------------

    def initialize(self) -> None:
        self._prepare_parent()
        if self._memory and self._anchor is None:
            self._anchor = self.connect()

        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                prior = conn.execute("PRAGMA user_version").fetchone()[0]
                if prior > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"database {self.path!r} has schema version {prior}; "
                        f"this build only supports up to {SCHEMA_VERSION}"
                    )
                # CREATE TABLE/INDEX IF NOT EXISTS makes this a safe additive
                # upgrade from any older supported version (0 = brand-new file).
                for statement in SCHEMA_STATEMENTS:
                    conn.execute(statement)
                # Column additions cannot use IF NOT EXISTS on SQLite, so they
                # run as ordered, version-gated migrations.  A brand-new file
                # (prior == 0) builds the v2 shape above and then receives every
                # migration in order, ending on the same shape as an upgraded
                # database.
                for version in range(prior + 1, SCHEMA_VERSION + 1):
                    for statement in MIGRATIONS.get(version, ()):
                        conn.execute(statement)
                seeded = conn.execute(
                    "SELECT 1 FROM yard_settings WHERE id = 1"
                ).fetchone()
                if seeded is None:
                    conn.execute(
                        "INSERT INTO yard_settings (id, cap_w, version) VALUES (1, ?, 0)",
                        (self.default_cap_w,),
                    )
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()
        self._verify_schema()

    def _verify_schema(self) -> None:
        conn = self.connect()
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        if version != SCHEMA_VERSION:
            raise RuntimeError(
                f"database {self.path!r} has schema version {version}; "
                f"this build expects {SCHEMA_VERSION}"
            )

    def close(self) -> None:
        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None
