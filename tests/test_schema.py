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
                "inbound_transfers"} <= names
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
