"""Schema upgrade and version-guard behaviour."""

from __future__ import annotations

import sqlite3

import pytest

from yard.db import SCHEMA_VERSION, Database


def test_brand_new_database_is_current_version(db_path: str) -> None:
    db = Database(db_path)
    db.initialize()
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"reservations", "maintenance_blocks", "transfers",
                "inbound_transfers", "work_rights", "work_handoffs",
                "inbound_work_handoffs"} <= names
    finally:
        conn.close()
        db.close()


def test_reinitialize_is_idempotent(db_path: str) -> None:
    db = Database(db_path)
    db.initialize()
    db.initialize()  # IF NOT EXISTS must not raise or duplicate anything
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        conn.close()
        db.close()


def test_a_newer_database_is_rejected(db_path: str) -> None:
    db = Database(db_path)
    db.initialize()
    db.close()
    conn = sqlite3.connect(db_path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    db2 = Database(db_path)
    with pytest.raises(RuntimeError, match="schema version"):
        db2.initialize()


def test_v3_database_upgrades_additively_to_v4(db_path: str) -> None:
    """A pre-work-right database gains the new tables without losing old ones."""
    db = Database(db_path)
    db.initialize()
    db.close()
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA user_version = 3")  # simulate the previous release
    conn.commit()
    conn.close()

    db2 = Database(db_path)
    db2.initialize()
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        # New work-right tables are present...
        assert {"work_rights", "work_handoffs",
                "inbound_work_handoffs"} <= names
        # ...and every pre-existing table survives.
        assert {"reservations", "transfers", "inbound_transfers",
                "prepaid_sessions", "prepaid_accounts"} <= names
        # The uniqueness backstop for one in-flight handoff per fleet exists.
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "ux_work_handoffs_active_customer" in indexes
    finally:
        conn.close()
        db2.close()
