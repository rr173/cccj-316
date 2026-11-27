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

SCHEMA_VERSION = 1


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
)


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
                for statement in SCHEMA_STATEMENTS:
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
        if version not in (0, SCHEMA_VERSION):
            raise RuntimeError(
                f"database {self.path!r} has schema version {version}; "
                f"this build expects {SCHEMA_VERSION}"
            )

    def close(self) -> None:
        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None
