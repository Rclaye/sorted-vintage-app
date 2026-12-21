"""The SQLite state file: schema, durability across restarts, and the /healthz check."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.db import SCHEMA_VERSION, Database
from app.main import create_app

TABLES = {
    "change_events",
    "log_templates",
    "template_release_counts",
    "miner_checkpoints",
    "correlation_verdicts",
    "correlation_candidates",
}


@pytest.fixture
def db(tmp_path) -> Database:
    database = Database(str(tmp_path / "state.db"))
    database.migrate()
    return database


def _add_event(conn, event_id="e1", change_type="image_deploy") -> None:
    conn.execute(
        "INSERT INTO change_events VALUES (?, 'sv-dev', 'payments-dev', 'payments', 'abc1234',"
        " 'def5678', NULL, ?, '2026-12-22T18:00:00Z', '2026-12-22T18:00:05Z')",
        (event_id, change_type),
    )


def test_migrate_creates_every_table_in_wal_mode(db):
    with db.connection() as conn:
        names = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert names == TABLES
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_a_restart_keeps_the_data(db):
    with db.connection() as conn:
        _add_event(conn)
    again = Database(db.path)
    again.migrate()
    with again.connection() as conn:
        assert conn.execute("SELECT count(*) FROM change_events").fetchone()[0] == 1


def test_a_failed_block_rolls_back(db):
    with pytest.raises(ValueError, match="stop"), db.connection() as conn:
        _add_event(conn)
        raise ValueError("stop")
    with db.connection() as conn:
        assert conn.execute("SELECT count(*) FROM change_events").fetchone()[0] == 0


def test_an_unknown_change_type_is_refused(db):
    with pytest.raises(sqlite3.IntegrityError), db.connection() as conn:
        _add_event(conn, change_type="guess")


def test_a_count_needs_its_template(db):
    with pytest.raises(sqlite3.IntegrityError), db.connection() as conn:
        conn.execute(
            "INSERT INTO template_release_counts VALUES"
            " ('missing', 'abc1234', 1, 1.0, 'new', '2026-12-22T18:00:00Z')"
        )


def test_a_newer_state_file_is_refused(db):
    with db.connection() as conn:
        conn.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError, match="schema version 99"):
        db.migrate()


def test_healthz_follows_the_state_file(settings):
    app = create_app(settings, keys=object())
    client = TestClient(app)
    assert client.get("/healthz").json() == {"status": "ok"}

    with app.state.db.connection() as conn:
        conn.execute("PRAGMA user_version = 99")
    response = client.get("/healthz")
    assert response.status_code == 503
    assert "state" in response.json()["message"]
