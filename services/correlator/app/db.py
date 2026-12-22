"""The correlator's own state in one SQLite file (WAL mode) on its volume: tables from
infra specs/002-change-correlation/data-model.md. One replica writes it (strategy: Recreate).

The state is derived from Loki, Prometheus and Alertmanager; it holds no secrets and no PII
(FR-012): callers redact before they store.
"""

import asyncio
import contextlib
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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

# When a spike began (app/miner.py, _follow_rises). NULL: not known, as for a spike from before
# this version. The two rise_ columns are the miner's working state for rows that do not spike yet.
_SCHEMA_V2 = """
ALTER TABLE template_release_counts ADD COLUMN spike_began_at TEXT;
ALTER TABLE template_release_counts ADD COLUMN rise_low REAL;
ALTER TABLE template_release_counts ADD COLUMN rise_low_at TEXT;
"""

# Each one takes a file from the version before it to its own.
_MIGRATIONS = (_SCHEMA_V1, _SCHEMA_V2)
SCHEMA_VERSION = len(_MIGRATIONS)

# What a deploy event has as its version when the app runs no image (such as prod at 0 replicas):
# the gitops commit, cut to 7 characters like the revision.
_GITOPS_COMMIT = re.compile(r"[0-9a-f]{7}")


def utc_text(moment: datetime) -> str:
    """Always 6 decimals, so that text order is time order."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def from_ns(ts_ns: int) -> datetime:
    """A Loki timestamp as a datetime. Whole numbers only: a float would lose microseconds."""
    seconds, ns = divmod(ts_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, UTC) + timedelta(microseconds=ns // 1000)


@dataclass(frozen=True)
class ChangeEvent:
    """One deploy event from Argo CD: a sync succeeded and the app is Healthy."""

    env: str
    app_name: str
    service: str
    version: str
    revision: str
    deployed_at: datetime

    @property
    def event_id(self) -> str:
        parts = [self.env, self.service, self.version, self.revision, utc_text(self.deployed_at)]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    @property
    def has_image(self) -> bool:
        return not (self.version == self.revision and _GITOPS_COMMIT.fullmatch(self.version))


def classify(event: ChangeEvent, earlier: Sequence[ChangeEvent]) -> str | None:
    """The change type (research R4), given the same service's earlier events, oldest first.

    None means a re-sync: nothing changed. An Argo CD self-heal is only recognised as one if no
    commit was merged anywhere in gitops since the last sync; otherwise it carries the newer
    commit and looks like a config_sync (infra sprints/sprint-6/spikes.md, T213).
    """
    if not earlier:
        return "initial_baseline"
    if (event.version, event.revision) == (earlier[-1].version, earlier[-1].revision):
        return None
    versions = [e.version for e in earlier if e.has_image]
    if not event.has_image or (versions and event.version == versions[-1]):
        return "config_sync"
    return "rollback" if event.version in versions else "image_deploy"


# VerdictSummary in the API contract, and the other columns of correlation_verdicts.
SUMMARY = (
    "verdict_id",
    "incident_id",
    "alert_name",
    "env",
    "journey",
    "severity",
    "status",
    "verdict",
    "onset_at",
    "onset_source",
    "topology_source",
    "abstention_threshold",
    "ranker_config_hash",
    "top_suspect_service",
    "top_suspect_version",
    "top_score",
    "latency_ms",
    "created_at",
)
_VERDICT = (*SUMMARY, "alert_fingerprint", "starts_at", "ends_at")
_CANDIDATE = (
    "rank",
    "event_id",
    "service",
    "version",
    "revision",
    "change_type",
    "deployed_at",
    "post_onset",
    "total_score",
    "score_time",
    "score_graph",
    "score_logs",
    "new_error_templates",
    "spiking_templates",
)
# Alerts of one env and journey that start this close together are one incident.
INCIDENT_WINDOW = timedelta(minutes=60)


class Database:
    def __init__(self, path: str, *, read_only: bool = False):
        self.path = path
        self._read_only = read_only

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """One transaction: commits when the block ends, rolls back if it raises."""
        if self._read_only:
            uri = f"{Path(self.path).absolute().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, timeout=5, uri=True)
        else:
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
        """Creates the tables in a new file and brings an older one up to date, data included.
        Refuses a file written by a newer correlator."""
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            found = self._version(conn)
            if found > SCHEMA_VERSION:
                raise RuntimeError(
                    f"State file has schema version {found}; this build knows {SCHEMA_VERSION}."
                )
            for version, script in enumerate(_MIGRATIONS[found:], start=found + 1):
                # One transaction each, so a crash half way never leaves half a schema.
                conn.executescript(f"BEGIN; {script} PRAGMA user_version = {version}; COMMIT;")

    def checkpoint(self, stream_key: str) -> int | None:
        """The Loki timestamp, in nanoseconds, that this stream was read up to."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT last_ts_ns FROM miner_checkpoints WHERE stream_key = ?", (stream_key,)
            ).fetchone()
        return int(row["last_ts_ns"]) if row else None

    def record_changes(
        self, events: Iterable[ChangeEvent], stream_key: str, last_ts_ns: int, now: datetime
    ) -> int:
        """Classifies and stores new events and moves the checkpoint, in one transaction.

        Returns how many were stored: re-syncs and events already stored are not.
        """
        stored = 0
        with self.connection() as conn:
            for event in sorted(events, key=lambda e: e.deployed_at):
                stored += self._record_change(conn, event, now)
            self.move_checkpoint(conn, stream_key, last_ts_ns, now)
        return stored

    @staticmethod
    def move_checkpoint(
        conn: sqlite3.Connection, stream_key: str, last_ts_ns: int, now: datetime
    ) -> None:
        """In the caller's transaction, so it moves only together with what was read."""
        conn.execute(
            "INSERT INTO miner_checkpoints VALUES (?, ?, ?) ON CONFLICT (stream_key)"
            " DO UPDATE SET last_ts_ns = excluded.last_ts_ns, updated_at = excluded.updated_at",
            (stream_key, str(last_ts_ns), utc_text(now)),
        )

    @staticmethod
    def _record_change(conn: sqlite3.Connection, event: ChangeEvent, now: datetime) -> bool:
        if conn.execute(
            "SELECT 1 FROM change_events WHERE event_id = ?", (event.event_id,)
        ).fetchone():
            return False
        deployed_at = utc_text(event.deployed_at)
        rows = conn.execute(
            "SELECT env, app_name, service, version, revision, deployed_at FROM change_events"
            " WHERE env = ? AND service = ? AND deployed_at <= ? ORDER BY deployed_at",
            (event.env, event.service, deployed_at),
        ).fetchall()
        earlier = [
            ChangeEvent(**{**row, "deployed_at": datetime.fromisoformat(row["deployed_at"])})
            for row in map(dict, rows)
        ]
        change_type = classify(event, earlier)
        if change_type is None:
            return False
        conn.execute(
            "INSERT INTO change_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.event_id,
                event.env,
                event.app_name,
                event.service,
                event.version,
                event.revision,
                earlier[-1].version if earlier else None,
                change_type,
                deployed_at,
                utc_text(now),
            ),
        )
        return True

    def new_templates(
        self, env: str | None, service: str | None, status: str | None, limit: int
    ) -> list[dict]:
        """New and spiking templates by release, the most recently first seen ones first."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT template_id, env, service, level, template_text, version, status,"
                " line_count, rate_per_hour, first_seen_at, last_seen_at"
                " FROM template_release_counts JOIN log_templates USING (template_id)"
                " WHERE status IN ('new', 'spiking') AND env = coalesce(?, env)"
                " AND service = coalesce(?, service) AND status = coalesce(?, status)"
                " ORDER BY first_seen_at DESC, template_id, version LIMIT ?",
                (env, service, status, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- What a verdict is made from ---

    def changes(self, env: str, since: datetime, until: datetime) -> list[dict[str, Any]]:
        """The change events in [since, until], oldest first."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT event_id, env, app_name, service, version, revision, change_type,"
                " deployed_at, prior_version FROM change_events"
                " WHERE env = ? AND deployed_at BETWEEN ? AND ? ORDER BY deployed_at, event_id",
                (env, utc_text(since), utc_text(until)),
            ).fetchall()
        return [dict(row) for row in rows]

    def signals(self, env: str, since: datetime, until: datetime) -> list[dict[str, Any]]:
        """The new and spiking templates that began in [since, until), oldest first. A spike with no
        known beginning is left out: no deploy can be held to have caused it."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT template_id, service, level, template_text, version, status, line_count,"
                " rate_per_hour, first_seen_at, spike_began_at,"
                " iif(status = 'new', first_seen_at, spike_began_at) AS began_at"
                " FROM template_release_counts JOIN log_templates USING (template_id)"
                " WHERE env = ? AND status IN ('new', 'spiking')"
                " AND began_at >= ? AND began_at < ? ORDER BY began_at, template_id, version",
                (env, utc_text(since), utc_text(until)),
            ).fetchall()
        return [{key: row[key] for key in row.keys() if key != "began_at"} for row in rows]  # noqa: SIM118

    # --- Verdicts ---

    def incident(self, env: str, journey: str, starts_at: datetime) -> dict[str, Any] | None:
        """The stored verdict of the incident that an alert with this start belongs to."""
        first, last = starts_at - INCIDENT_WINDOW, starts_at + INCIDENT_WINDOW
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM correlation_verdicts WHERE env = ? AND journey = ?"
                " AND starts_at BETWEEN ? AND ? ORDER BY starts_at",
                (env, journey, utc_text(first), utc_text(last)),
            ).fetchall()
        return min(
            map(dict, rows),
            key=lambda row: abs(datetime.fromisoformat(row["starts_at"]) - starts_at),
            default=None,
        )

    def save_verdict(self, record: dict[str, Any]) -> None:
        """Stores a verdict with its candidates. One with the same id is replaced whole."""
        verdict_id = record["verdict_id"]
        with self.connection() as conn:
            conn.execute("DELETE FROM correlation_candidates WHERE verdict_id = ?", (verdict_id,))
            conn.execute("DELETE FROM correlation_verdicts WHERE verdict_id = ?", (verdict_id,))
            _insert(conn, "correlation_verdicts", {name: record[name] for name in _VERDICT})
            for candidate in record["candidates"]:
                row = {name: candidate[name] for name in _CANDIDATE}
                row |= {"verdict_id": verdict_id, "reasons_json": json.dumps(candidate["reasons"])}
                _insert(conn, "correlation_candidates", row)

    def resolve(self, verdict_id: str, ends_at: datetime) -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE correlation_verdicts SET status = 'resolved', ends_at = ?"
                " WHERE verdict_id = ?",
                (utc_text(ends_at), verdict_id),
            )

    def verdicts(self, env: str | None, verdict: str | None, limit: int) -> list[dict[str, Any]]:
        """Summaries, the most recent first."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM correlation_verdicts WHERE env = coalesce(?, env)"
                " AND verdict = coalesce(?, verdict) ORDER BY created_at DESC, verdict_id LIMIT ?",
                (env, verdict, limit),
            ).fetchall()
        return [summary(row) for row in rows]

    def verdict(self, verdict_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM correlation_verdicts WHERE verdict_id = ?", (verdict_id,)
            ).fetchone()
            candidates = conn.execute(
                "SELECT * FROM correlation_candidates WHERE verdict_id = ? ORDER BY rank",
                (verdict_id,),
            ).fetchall()
        if row is None:
            return None
        return summary(row) | {
            "candidates": [
                {name: c[name] for name in _CANDIDATE}
                | {"post_onset": bool(c["post_onset"]), "reasons": json.loads(c["reasons_json"])}
                for c in candidates
            ]
        }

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


def summary(record: Mapping[str, Any] | sqlite3.Row) -> dict[str, Any]:
    return {name: record[name] for name in SUMMARY}


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    """The table and column names are this module's own, never input."""
    names, marks = ", ".join(row), ", ".join("?" * len(row))
    conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", list(row.values()))  # noqa: S608
