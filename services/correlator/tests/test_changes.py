"""T213 (FR-001, research R4): deploy events from Loki become classified change events."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.db import Database
from app.sources import CHECKPOINT, DEPLOY_EVENTS, LogLine, Loki, ingest_changes, parse_deploy

NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
A, B, C = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"  # image tags


@pytest.fixture
def db(tmp_path) -> Database:
    database = Database(str(tmp_path / "state.db"))
    database.migrate()
    return database


def event(minute: float, version: str, revision: str, service="payments", env="sv-dev") -> tuple:
    """A line as argocd-notifications writes it."""
    suffix = env.removeprefix("sv-")
    line = {
        "message": "deployed",
        "app": f"{service}-{suffix}",
        "service": service,
        "version": version,
        "revision": revision,
        "env": env,
    }
    at = NOON + timedelta(minutes=minute)
    return int(at.timestamp() * 1000) * 1_000_000, json.dumps(line)


def loki_with(lines: list[tuple]) -> Loki:
    def handler(request):
        params = request.url.params
        assert params["query"] == DEPLOY_EVENTS
        start, end = int(params["start"]), int(params["end"])
        found = [[str(ts), raw] for ts, raw in sorted(lines) if start <= ts < end]
        result = [{"stream": {"event": "deployed"}, "values": found[: int(params["limit"])]}]
        return httpx.Response(200, json={"data": {"resultType": "streams", "result": result}})

    return Loki("http://loki:3100", transport=httpx.MockTransport(handler))


def stored(db: Database) -> list[dict]:
    with db.connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM change_events ORDER BY deployed_at")]


async def types(db: Database, *lines: tuple) -> list[str]:
    await ingest_changes(loki_with(list(lines)), db, NOON + timedelta(hours=2))
    return [row["change_type"] for row in stored(db)]


async def test_each_change_type(db):
    assert await types(
        db,
        event(0, A, "1111111"),
        event(1, B, "2222222"),
        event(2, B, "3333333"),
        event(3, A, "4444444"),
        event(4, C, "5555555"),
    ) == ["initial_baseline", "image_deploy", "config_sync", "rollback", "image_deploy"]


async def test_a_stored_event_has_every_field(db):
    await types(db, event(0, A, "1111111"), event(1.5, B, "2222222"))
    row = stored(db)[1]
    assert len(row.pop("event_id")) == 64
    assert row == {
        "env": "sv-dev",
        "app_name": "payments-dev",
        "service": "payments",
        "version": B,
        "revision": "2222222",
        "prior_version": A,
        "change_type": "image_deploy",
        "deployed_at": "2026-12-22T12:01:30.000000Z",
        "ingested_at": "2026-12-22T14:00:00.000000Z",
    }


async def test_a_resync_is_not_stored(db):
    assert await types(
        db, event(0, A, "1111111"), event(1, A, "1111111"), event(2, B, "2222222")
    ) == ["initial_baseline", "image_deploy"]


async def test_going_back_to_an_old_revision_is_still_a_change(db):
    assert (
        await types(db, event(0, A, "1111111"), event(1, B, "2222222"), event(2, A, "1111111"))
    )[-1] == "rollback"


async def test_services_and_environments_are_separate(db):
    assert (
        await types(
            db,
            event(0, A, "1111111"),
            event(1, A, "1111111", env="sv-prod"),
            event(2, A, "1111111", service="orders"),
        )
        == ["initial_baseline"] * 3
    )


async def test_a_self_heal_after_another_services_merge_looks_like_a_config_sync(db):
    """The known limit in spikes.md (T213). On 2026-12-01 Payments was at c9c8b39, a merge changed
    only BFF (2cc51e4), and the self-heal of a stopped Payments then carried that commit."""
    tag = "22a3ac46b1e0"
    assert await types(db, event(0, tag, "c9c8b39"), event(60, tag, "2cc51e4")) == [
        "initial_baseline",
        "config_sync",
    ]


async def test_an_app_without_an_image_only_has_config_syncs(db):
    """Prod at 0 replicas and app-of-apps have no image, so the version is the gitops commit."""
    assert await types(
        db,
        event(0, "5e2f7a1", "5e2f7a1"),
        event(1, "c2562f1", "c2562f1"),
        event(2, A, "1111111"),  # scaled up
        event(3, "2222222", "2222222"),  # scaled to 0
        event(4, A, "3333333"),  # and up again with the same image: not a rollback
    ) == ["initial_baseline", "config_sync", "image_deploy", "config_sync", "config_sync"]


async def test_a_chart_version_that_equals_its_image_tag_is_a_version(db):
    assert await types(db, event(0, "v1.19.0", "v1.19.0"), event(1, "v1.19.1", "v1.19.1")) == [
        "initial_baseline",
        "image_deploy",
    ]


async def test_reading_again_stores_nothing_twice(db):
    lines = [event(0, A, "1111111"), event(1, B, "2222222"), event(2, B, "2222222")]
    now = NOON + timedelta(minutes=5)
    assert await ingest_changes(loki_with(lines), db, now) == 2
    assert await ingest_changes(loki_with(lines), db, now) == 0
    lines.append(event(6, C, "3333333"))
    assert await ingest_changes(loki_with(lines), db, now + timedelta(minutes=5)) == 1
    assert [r["version"] for r in stored(db)] == [A, B, C]
    assert db.checkpoint(CHECKPOINT) == lines[-1][0]


async def test_an_event_that_reaches_loki_late_is_still_stored(db):
    lines = [event(0, A, "1111111", service="orders"), event(3, A, "1111111")]
    await ingest_changes(loki_with(lines), db, NOON + timedelta(minutes=4))
    lines.append(event(2, B, "2222222", service="orders"))
    assert await ingest_changes(loki_with(lines), db, NOON + timedelta(minutes=5)) == 1
    assert db.checkpoint(CHECKPOINT) == lines[1][0]  # never moves back


async def test_the_lab_being_off_for_a_month_reads_only_what_loki_keeps(db):
    await ingest_changes(loki_with([event(0, A, "1111111")]), db, NOON + timedelta(minutes=1))
    starts = []

    def handler(request):
        starts.append(int(request.url.params["start"]))
        return httpx.Response(200, json={"data": {"resultType": "streams", "result": []}})

    later = NOON + timedelta(days=30)
    loki = Loki("http://loki:3100", transport=httpx.MockTransport(handler))
    assert await ingest_changes(loki, db, later) == 0
    assert starts == [int((later - timedelta(days=7)).timestamp()) * 1_000_000_000]
    assert db.checkpoint(CHECKPOINT) == event(0, A, "1111111")[0]


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        "null",
        '{"message": "deployed"}',
        json.dumps({**json.loads(event(0, A, "1111111")[1]), "version": None}),
        json.dumps({**json.loads(event(0, A, "1111111")[1]), "version": "a b"}),
        json.dumps({**json.loads(event(0, A, "1111111")[1]), "service": "buyer@example.test"}),
        json.dumps({**json.loads(event(0, A, "1111111")[1]), "app": "x" * 200}),
    ],
)
async def test_a_line_that_is_not_a_deploy_event_is_skipped(db, raw):
    good = event(1, A, "1111111")
    assert parse_deploy(LogLine(1, {}, raw)) is None
    assert await types(db, (good[0] - 1, raw), good) == ["initial_baseline"]


async def test_a_failure_part_way_stores_nothing_and_keeps_the_checkpoint(db, monkeypatch):
    calls = 0
    real = Database._record_change

    def fail_second(conn, change, now):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("disk full")
        return real(conn, change, now)

    monkeypatch.setattr(Database, "_record_change", staticmethod(fail_second))
    with pytest.raises(RuntimeError, match="disk full"):
        await types(db, event(0, A, "1111111"), event(1, B, "2222222"))
    assert stored(db) == []
    assert db.checkpoint(CHECKPOINT) is None
