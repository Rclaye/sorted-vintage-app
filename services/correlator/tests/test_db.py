"""The SQLite state file: schema, durability across restarts, and the /healthz check."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.db import _SCHEMA_V1, SCHEMA_VERSION, Database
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


VERSION_1_ROWS = """
INSERT INTO log_templates VALUES ('t1', 'sv-dev', 'payments', 'error', 'boom <*>', 'abc1234',
    '2026-12-22T18:00:00.000000Z', '2026-12-22T18:09:00.000000Z', 40);
INSERT INTO template_release_counts VALUES ('t1', 'abc1234', 40, 12.5, 'spiking',
    '2026-12-22T18:09:30.000000Z');
INSERT INTO miner_checkpoints VALUES ('app_logs:sv-dev', '123', '2026-12-22T18:09:30.000000Z');
INSERT INTO correlation_verdicts VALUES ('v1', 'i1', 'f1', 'A', 'sv-dev', 'checkout', 'critical',
    'firing', 'correlated', 0.4, 'h', '2026-12-22T18:10:00.000000Z', NULL,
    '2026-12-22T18:01:00.000000Z', 'sli_rate5m', 'merged', 'payments', 'abc1234', 0.9, 12,
    '2026-12-22T18:10:10.000000Z');
INSERT INTO correlation_candidates VALUES ('v1', 1, 'e1', 'payments', 'abc1234', 'def5678',
    'image_deploy', '2026-12-22T18:00:00.000000Z', 0, 0.9, 0.9, 1.0, 1.0, 1, 0, '[]');
"""


@pytest.fixture
def version_1(tmp_path) -> Database:
    """A state file as the first release of this service left it, with a row in every table."""
    path = str(tmp_path / "v1.db")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(f"{_SCHEMA_V1} PRAGMA user_version = 1;")
    _add_event(conn)
    conn.commit()
    conn.executescript(VERSION_1_ROWS)
    conn.close()
    return Database(path)


def _rows(db: Database) -> dict[str, list[dict]]:
    with db.connection() as conn:
        return {
            table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]  # noqa: S608
            for table in sorted(TABLES)
        }


def test_a_version_1_file_is_brought_up_to_date_with_its_data(version_1):
    before = _rows(version_1)
    assert all(before.values())
    version_1.migrate()
    after = _rows(version_1)
    [count] = after["template_release_counts"]
    # When this old spike began was never stored, and is not made up.
    assert [count.pop(c) for c in ("spike_began_at", "rise_low", "rise_low_at")] == [None] * 3
    assert after == before
    with version_1.connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    version_1.migrate()  # once more changes nothing


def test_a_migration_that_fails_leaves_the_file_as_it_was(version_1, monkeypatch):
    before = _rows(version_1)
    broken = "ALTER TABLE miner_checkpoints ADD COLUMN x TEXT; SELECT nothing;"
    monkeypatch.setattr("app.db._MIGRATIONS", (_SCHEMA_V1, broken))
    with pytest.raises(sqlite3.OperationalError):
        version_1.migrate()
    assert _rows(version_1) == before
    with version_1.connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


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
            "INSERT INTO template_release_counts"
            " (template_id, version, line_count, rate_per_hour, status, updated_at) VALUES"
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
