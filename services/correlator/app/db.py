"""The correlator's own state in one SQLite file (WAL mode) on its volume: tables from
infra specs/002-change-correlation/data-model.md. One replica writes it (strategy: Recreate).

The state is derived from Loki, Prometheus and Alertmanager; it holds no secrets and no PII
(FR-012): callers redact before they store.
"""

import asyncio
import contextlib
import sqlite3
from collections.abc import Iterator

SCHEMA_VERSION = 1

# Timestamps are UTC ISO-8601 text ("Z"). STRICT makes SQLite enforce the column types.
_SCHEMA_V1 = """
CREATE TABLE change_events (
    event_id      TEXT PRIMARY KEY,
    env           TEXT NOT NULL,
    app_name      TEXT NOT NULL,
    service       TEXT NOT NULL,
    version       TEXT NOT NULL,
    revision      TEXT NOT NULL,
    prior_version TEXT,
    change_type   TEXT NOT NULL
        CHECK (change_type IN ('initial_baseline', 'image_deploy', 'config_sync', 'rollback')),
    deployed_at   TEXT NOT NULL,
    ingested_at   TEXT NOT NULL
) STRICT;
CREATE INDEX change_events_by_service ON change_events (env, service, deployed_at DESC);

CREATE TABLE log_templates (
    template_id        TEXT PRIMARY KEY,
    env                TEXT NOT NULL,
    service            TEXT NOT NULL,
    level              TEXT NOT NULL CHECK (level IN ('error', 'warning', 'info', 'unknown')),
    template_text      TEXT NOT NULL,
    first_seen_release TEXT NOT NULL,
    first_seen_at      TEXT NOT NULL,
    last_seen_at       TEXT NOT NULL,
    total_count        INTEGER NOT NULL
) STRICT;

CREATE TABLE template_release_counts (
    template_id   TEXT NOT NULL REFERENCES log_templates (template_id),
    version       TEXT NOT NULL,
    line_count    INTEGER NOT NULL,
    rate_per_hour REAL NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('known', 'new', 'spiking')),
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (template_id, version)
) STRICT;

CREATE TABLE miner_checkpoints (
    stream_key TEXT PRIMARY KEY,
    last_ts_ns TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE correlation_verdicts (
    verdict_id           TEXT PRIMARY KEY,
    incident_id          TEXT NOT NULL,
    alert_fingerprint    TEXT NOT NULL,
    alert_name           TEXT NOT NULL,
    env                  TEXT NOT NULL,
    journey              TEXT,
    severity             TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('firing', 'resolved')),
    verdict              TEXT NOT NULL
        CHECK (verdict IN ('correlated', 'no_correlated_change', 'degraded')),
    abstention_threshold REAL NOT NULL,
    ranker_config_hash   TEXT NOT NULL,
    starts_at            TEXT NOT NULL,
    ends_at              TEXT,
    onset_at             TEXT NOT NULL,
    onset_source         TEXT NOT NULL
        CHECK (onset_source IN ('sli_rate5m', 'service_red', 'alert_starts_at')),
    topology_source      TEXT NOT NULL
        CHECK (topology_source IN ('runtime_graph', 'merged', 'static_fallback')),
    top_suspect_service  TEXT,
    top_suspect_version  TEXT,
    top_score            REAL,
    latency_ms           INTEGER NOT NULL,
    created_at           TEXT NOT NULL
) STRICT;
CREATE INDEX correlation_verdicts_by_env ON correlation_verdicts (env, created_at DESC);
CREATE INDEX correlation_verdicts_by_incident ON correlation_verdicts (incident_id);

CREATE TABLE correlation_candidates (
    verdict_id          TEXT NOT NULL REFERENCES correlation_verdicts (verdict_id),
    rank                INTEGER NOT NULL CHECK (rank >= 1),
    event_id            TEXT NOT NULL REFERENCES change_events (event_id),
    service             TEXT NOT NULL,
    version             TEXT NOT NULL,
    revision            TEXT NOT NULL,
    change_type         TEXT NOT NULL
        CHECK (change_type IN ('image_deploy', 'config_sync', 'rollback')),
    deployed_at         TEXT NOT NULL,
    post_onset          INTEGER NOT NULL CHECK (post_onset IN (0, 1)),
    total_score         REAL NOT NULL,
    score_time          REAL NOT NULL,
    score_graph         REAL NOT NULL,
    score_logs          REAL NOT NULL,
    new_error_templates INTEGER NOT NULL,
    spiking_templates   INTEGER NOT NULL,
    reasons_json        TEXT NOT NULL,
    PRIMARY KEY (verdict_id, rank)
) STRICT;
"""


class Database:
    def __init__(self, path: str):
        self.path = path

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """One transaction: commits when the block ends, rolls back if it raises."""
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = NORMAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def migrate(self) -> None:
        """Creates the tables in a new file. Refuses a file written by a newer correlator."""
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            found = self._version(conn)
            if found > SCHEMA_VERSION:
                raise RuntimeError(
                    f"State file has schema version {found}; this build knows {SCHEMA_VERSION}."
                )
            if found < 1:
                # One transaction, so a crash half way leaves an empty file, not half a schema.
                conn.executescript(f"BEGIN; {_SCHEMA_V1} PRAGMA user_version = 1; COMMIT;")

    async def check(self) -> None:
        """For /healthz: raises unless the state file opens and has this build's schema."""
        await asyncio.to_thread(self._check)

    def _check(self) -> None:
        with self.connection() as conn:
            found = self._version(conn)
        if found != SCHEMA_VERSION:
            raise RuntimeError(f"State file has schema version {found}, not {SCHEMA_VERSION}.")

    @staticmethod
    def _version(conn: sqlite3.Connection) -> int:
        return conn.execute("PRAGMA user_version").fetchone()[0]
