"""T214 (FR-010, FR-012): log lines become release-tagged templates, new and spiking ones marked."""

import json
import logging
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

import app.miner as miner_module
from app.db import ChangeEvent, Database, utc_text
from app.miner import Mined, Miner, _Page, checkpoint_key, mine_namespace, read_line, to_ns
from app.sources import LogLine, Loki, Prometheus
from tests.test_redact import PLANTED, PW, VALUE

ENV = "sv-dev"
NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
A, B, C = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"  # image tags
MINUTE = timedelta(minutes=1)


@pytest.fixture
def db(tmp_path) -> Database:
    database = Database(str(tmp_path / "state.db"))
    database.migrate()
    return database


@pytest.fixture
def miner(db) -> Miner:
    return Miner(db)


def ns(minute: float) -> int:
    return to_ns(NOON + timedelta(minutes=minute))


def line(minute: float, message: str, level="ERROR", service="payments", **extra) -> LogLine:
    """A line as the live services write it, at this many minutes after noon."""
    body = {"timestamp": "2026-12-22T12:00:00.000+00:00", "level": level, "service": service}
    body |= {"env": ENV, "trace_id": "", "span_id": "", "message": message, **extra}
    return LogLine(ns(minute), {"namespace": ENV, "service": service}, json.dumps(body))


def beat(start: float, end: float, service="payments") -> list[LogLine]:
    """One ordinary line a minute, so that the time counts as observed."""
    return [line(m, "request", "INFO", service) for m in range(int(start), int(end))]


def deploy(db: Database, minute: float, version: str, service="payments", revision=None) -> None:
    at = NOON + timedelta(minutes=minute)
    event = ChangeEvent(ENV, f"{service}-dev", service, version, revision or version[:7], at)
    db.record_changes([event], "argocd_events", to_ns(at), at)


def mine(miner: Miner, lines: list[LogLine], to: float | None = None, windows=()) -> Mined:
    lines = sorted(lines, key=lambda x: x.ts_ns)
    return miner.mine_page(
        ENV, lines, lines[-1].ts_ns if to is None else ns(to), NOON, windows=windows
    )


def query(db: Database, sql: str, *args) -> list[dict]:
    with db.connection() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def templates(db: Database, level="error") -> list[dict]:
    return query(db, "SELECT * FROM log_templates WHERE level = ? ORDER BY rowid", level)


def releases(db: Database, text: str) -> dict[str, tuple[int, str]]:
    """version -> (line count, status) of the one template that starts with this text."""
    rows = query(
        db,
        "SELECT version, line_count, status FROM template_release_counts"
        " JOIN log_templates USING (template_id) WHERE template_text LIKE ?",
        text + "%",
    )
    assert len(rows) == len({r["version"] for r in rows}), "more than one template"
    return {r["version"]: (r["line_count"], r["status"]) for r in rows}


def everything(db: Database) -> dict[str, list]:
    tables = query(db, "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
    return {
        t["name"]: query(db, f"SELECT * FROM {t['name']} ORDER BY rowid")  # noqa: S608
        for t in tables
    }


# --- From raw line to text ---


@pytest.mark.parametrize(
    ("raw", "labels", "expected"),
    [
        ('{"level": "ERROR", "message": "boom"}', {}, ("error", "boom")),
        ('{"level": "critical", "message": "boom"}', {"level": "info"}, ("error", "boom")),
        ('{"level": "FATAL", "message": "boom"}', {}, ("error", "boom")),
        ('{"level": "WARN", "message": "hm"}', {}, ("warning", "hm")),
        ('{"level": "DEBUG", "message": "x"}', {}, ("info", "x")),
        ('{"level": "trace", "message": "x"}', {}, ("info", "x")),
        ('{"message": "x"}', {"level": "warning"}, ("warning", "x")),
        ('{"level": "odd", "message": "x"}', {"level": "error"}, ("error", "x")),
        ('{"level": 30, "message": "x"}', {}, ("unknown", "x")),
        ("plain text", {}, ("unknown", "plain text")),
        ("plain text", {"level": "error"}, ("error", "plain text")),
        ('["a", "b"]', {}, ("unknown", '["a", "b"]')),
        ("[" * 100_000, {}, ("unknown", "[" * 2000)),  # too deep for the JSON parser
        ('{"message": "a\\u0000b \\ud800"}', {}, ("unknown", "a b ?")),  # SQLite takes neither
        ('{"message": null, "n": 1}', {}, ("unknown", '{"message": null, "n": 1}')),
        (
            json.dumps({"message": "failed", "exception": "Traceback\n  x\nKeyError: 'id'\n"}),
            {},
            ("unknown", "failed KeyError: 'id'"),
        ),
        (json.dumps({"message": "failed", "error": "a\nb"}), {}, ("unknown", "failed b")),
        (json.dumps({"error": "a\nb"}), {}, ("unknown", "b")),
        (json.dumps({"message": "ok", "error": None}), {}, ("unknown", "ok")),
    ],
)
def test_level_and_text(raw, labels, expected):
    assert read_line(LogLine(1, labels, raw)) == expected


def test_a_secret_that_starts_before_the_last_line_of_an_exception_is_removed():
    raw = json.dumps({"message": "failed", "exception": f'x {PW}="first\n{VALUE}"'})
    assert VALUE not in read_line(LogLine(1, {}, raw))[1]


def test_the_text_is_cut_after_it_is_redacted():
    """Cut first, and a secret could lose the part that gives it away."""
    text = read_line(line(0, "x" * 1990 + f' {PW}="{VALUE}"'))[1]
    assert len(text) == 2000
    assert VALUE[:4] not in text


# --- Templates ---


def test_lines_that_differ_only_in_ids_are_one_template(db, miner):
    stripe = "_1Abc0123456789"
    mine(
        miner,
        [
            line(1, f"order 0b7e9a52-3c1d-4e5f-8a9b-0c1d2e3f4a5{n} paid with {kind}{stripe}{n}"
                 f" at 2026-12-22T12:00:0{n}.123Z trace 0af7651916cd43dd8448eb211c80319{n}")
            for n, kind in enumerate(["pi", "evt", "acct", "ch", "cs", "seti"])
        ],
    )  # fmt: skip
    [row] = templates(db)
    assert row["template_text"] == "order <UUID> paid with <STRIPE_ID> at <ISO_TS> trace <HEX>"
    assert row["total_count"] == 6


def test_plain_numbers_are_generalised(db, miner):
    mine(miner, [line(n, f"order {n} failed for buyer {n * 7}") for n in range(5)])
    assert [t["template_text"] for t in templates(db)] == ["order <*> failed for buyer <*>"]


def test_envs_services_and_levels_are_separate(db, miner):
    lines = [line(1, "boom"), line(1, "boom", service="orders"), line(1, "boom", "WARNING")]
    mine(miner, lines)
    miner.mine_page("sv-prod", lines[:1], lines[0].ts_ns, NOON)
    rows = query(db, "SELECT env, service, level FROM log_templates ORDER BY env, service, level")
    assert [tuple(r.values()) for r in rows] == [
        ("sv-dev", "orders", "error"),
        ("sv-dev", "payments", "error"),
        ("sv-dev", "payments", "warning"),
        ("sv-prod", "payments", "error"),
    ]


def test_a_stored_template_has_every_field(db, miner):
    deploy(db, 0, A)
    mine(miner, [line(1, "boom"), line(2.5, "boom")])
    [row] = templates(db)
    assert len(row.pop("template_id")) == 64
    assert row == {
        "env": ENV,
        "service": "payments",
        "level": "error",
        "template_text": "boom",
        "first_seen_release": A,
        "first_seen_at": "2026-12-22T12:01:00.000000Z",
        "last_seen_at": "2026-12-22T12:02:30.000000Z",
        "total_count": 2,
    }


def test_a_generalised_template_keeps_its_id_and_is_not_new(db, miner):
    mine(miner, [line(0, "first"), line(100, "card declined for alice today")])
    [_, before] = templates(db)
    assert before["template_text"] == "card declined for alice today"
    again = mine(miner, [line(101, "card declined for bob today")])
    [_, after] = templates(db)
    assert after["template_text"] == "card declined for <*> today"
    assert after["template_id"] == before["template_id"]
    assert after["total_count"] == 2
    assert again.new == {}


def test_the_same_generalised_text_after_a_restart_is_not_new(db):
    mine(Miner(db), [line(0, "first"), *(line(100, f"card declined for {x}") for x in "ab")])
    [_, before] = templates(db)
    mined = mine(Miner(db), [line(101, "card declined for c")])
    assert mined.new == {}
    [_, after] = templates(db)
    assert (after["template_id"], after["total_count"]) == (before["template_id"], 3)


def test_an_evicted_template_seen_again_is_not_new(db, monkeypatch):
    monkeypatch.setattr(miner_module, "MAX_CLUSTERS", 3)
    miner = Miner(db)
    mine(miner, [line(0, "first")])
    mine(miner, [line(100, "card declined for alice"), line(100, "card declined for bob")])
    before = templates(db)[1]
    mined = mine(miner, [line(101, f"{w} is broken") for w in ("disk", "fan", "cpu", "bus", "psu")])
    assert mined.new == {("payments", "error"): 5}
    for miner_now in (miner, Miner(db)):
        assert mine(miner_now, [line(102, "card declined for carol")]).new == {}
    after = templates(db)[1]
    assert (after["template_id"], after["total_count"]) == (before["template_id"], 4)
    assert len(templates(db)) == 7


def test_a_line_that_a_template_in_another_branch_covers_is_not_new(db, miner):
    """Drain3 looks in the branch of the first word only, and that branch can appear later."""
    mine(miner, [line(0, "a1 failed now"), line(0, "b2 failed now")])
    assert templates(db)[0]["template_text"] == "<*> failed now"
    mine(miner, [line(100, "queue has stopped")])  # makes a branch for "queue"
    assert mine(miner, [line(101, "queue failed now")]).new == {}
    assert mine(miner, [line(101, "queue failed now")]).new == {}
    assert templates(db)[0]["total_count"] == 4


# --- Releases ---


def test_a_line_shortly_before_the_deploy_event_belongs_to_the_new_release(db, miner):
    deploy(db, 0, A)
    deploy(db, 60, B)
    mine(miner, [line(58.9, "boom"), line(59.5, "boom"), line(61, "boom")])
    assert releases(db, "boom") == {A: (1, "known"), B: (2, "known")}
    assert query(db, "SELECT max(deployed_at) AS at FROM change_events") == [
        {"at": "2026-12-22T13:00:00.000000Z"}
    ]


def test_a_service_without_a_deploy_event_is_on_an_unknown_release(db, miner):
    deploy(db, 0, A, service="orders")
    deploy(db, 10, A)
    mine(miner, [line(5, "boom")])
    assert releases(db, "boom") == {"unknown": (1, "known")}


# --- New ---


def test_the_first_new_error_of_a_release_is_new_and_the_learning_period_is_not(db, miner):
    deploy(db, 0, A)
    deploy(db, 90, B)
    learned = mine(miner, [line(0, "old"), line(59, "also old")])
    assert learned.new == {}
    mined = mine(miner, [line(91, "old"), line(92, "novel failure"), line(93, "novel failure")])
    assert mined.new == {("payments", "error"): 1}
    assert releases(db, "old") == {A: (1, "known"), B: (1, "known")}
    assert releases(db, "novel") == {B: (2, "new")}


def test_new_is_only_for_the_release_it_was_first_seen_on(db, miner):
    deploy(db, 0, A)
    deploy(db, 200, B)
    mine(miner, [line(0, "old"), line(100, "novel failure")])
    assert mine(miner, [line(150, "novel failure"), line(201, "novel failure")]).new == {}
    assert releases(db, "novel") == {A: (2, "new"), B: (1, "known")}


def test_each_service_learns_on_its_own(db, miner):
    mine(miner, [line(0, "old")])
    mined = mine(miner, [line(100, "boom", service="orders"), line(100, "boom")])
    assert mined.new == {("payments", "error"): 1}


# --- Spiking ---


def spike(db, miner, before: int, after: int, level="ERROR", minutes=60) -> Mined:
    """Release A for 4 hours, `before` lines an hour; then B, `after` lines in `minutes`."""
    deploy(db, 0, A)
    deploy(db, 241, B)
    lines = beat(0, 240 + minutes)
    lines += [line(n * 240 / (before * 4), "slow answer", level) for n in range(before * 4)]
    mine(miner, [x for x in lines if x.ts_ns < ns(240)], to=239.9)
    lines += [line(240.5 + n * (minutes - 1) / after, "slow answer", level) for n in range(after)]
    return mine(miner, [x for x in lines if x.ts_ns >= ns(240)], to=240 + minutes)


@pytest.mark.parametrize("level", ["ERROR", "WARNING"])
def test_five_times_the_rate_is_spiking(db, miner, level):
    mined = spike(db, miner, before=10, after=52, level=level)
    assert mined.spiking == {("payments", level.lower()): 1}
    assert releases(db, "slow") == {A: (40, "known"), B: (52, "spiking")}


@pytest.mark.parametrize(
    ("before", "after", "level", "minutes"),
    [
        (10, 40, "ERROR", 60),  # 4 times
        (10, 60, "INFO", 60),  # not an error or a warning
        (1, 9, "ERROR", 60),  # 9 times, but fewer than 10 lines
        (10, 100, "ERROR", 9),  # not observed for 10 minutes yet
    ],
)
def test_a_small_or_short_jump_is_not_spiking(db, miner, before, after, level, minutes):
    assert spike(db, miner, before, after, level, minutes).spiking == {}


def test_a_spike_is_counted_once_and_stays(db, miner):
    spike(db, miner, before=10, after=60)
    assert mine(miner, [line(302, "slow answer")]).spiking == {}
    assert mine(Miner(db), beat(303, 900)).spiking == {}  # the rate is low again
    assert releases(db, "slow")[B] == (61, "spiking")


def test_a_burst_in_the_first_minutes_spikes_once_the_release_is_10_minutes_old(db, miner):
    assert spike(db, miner, before=10, after=100, minutes=9).spiking == {}
    assert mine(miner, beat(250, 252)).spiking == {("payments", "error"): 1}


def test_an_earlier_rate_below_1_an_hour_counts_as_1(db, miner):
    deploy(db, 0, A)
    deploy(db, 1000, B)
    mine(miner, [*beat(0, 999), line(5, "rare failure")])
    mine(miner, [*beat(1000, 1181), *(line(1001 + n, "rare failure") for n in range(12))])
    assert releases(db, "rare")[B] == (12, "known")  # 12 in 3 h is 4 an hour, 67 times before


def test_an_earlier_release_that_was_hardly_observed_is_passed_over(db, miner):
    deploy(db, 0, A)
    deploy(db, 200, B)
    deploy(db, 205, C)
    lines = [*beat(0, 300), *(line(n * 2, "usual failure") for n in range(99))]
    lines += [line(206 + n * 2, "usual failure") for n in range(45)]
    assert mine(miner, lines).spiking == {}  # B had none in its 5 minutes


def test_time_when_the_lab_was_off_is_not_observed(db, miner):
    """Else a night off would make every usual failure look rare, and then spiking."""
    deploy(db, 0, A)
    deploy(db, 1441, B)
    evening = [*beat(0, 60), *(line(n * 3, "usual failure") for n in range(20))]
    morning = [*beat(1440, 1500), *(line(1441 + n * 3, "usual failure") for n in range(19))]
    mine(miner, evening)
    assert mine(miner, morning).spiking == {}
    [a, b] = query(
        db,
        "SELECT rate_per_hour FROM template_release_counts JOIN log_templates USING (template_id)"
        " WHERE level = 'error' ORDER BY version",
    )
    assert a["rate_per_hour"] == pytest.approx(20 / (59 / 60))
    assert b["rate_per_hour"] == pytest.approx(19 / (59 / 60))


def test_a_rollback_is_compared_with_the_release_it_replaced(db, miner):
    deploy(db, 0, A)
    deploy(db, 100, B)
    deploy(db, 200, A, revision="rolled1")
    lines = [*beat(0, 300), *(line(100 + n, "bad release") for n in range(90))]
    assert mine(miner, lines).spiking == {}
    lines = [*beat(300, 310), *(line(301 + n / 100, "bad release") for n in range(100))]
    assert mine(miner, lines).spiking == {}  # 29 an hour on A, about 54 on B


# --- When a spike began ---


def spike_began(db: Database, version=B) -> str | None:
    [row] = query(
        db,
        "SELECT spike_began_at FROM template_release_counts JOIN log_templates USING (template_id)"
        " WHERE template_text = 'slow answer' AND version = ? AND status = 'spiking'",
        version,
    )
    return row["spike_began_at"]


def minute_text(minute: float) -> str:
    return utc_text(NOON + timedelta(minutes=minute))


@pytest.mark.parametrize("page", [10, 100, 5000])
@pytest.mark.parametrize(
    ("began", "count"),
    [
        (241, 40),  # at once
        (285, 90),  # 45 minutes after the deploy, though it was logged at its usual rate before
    ],
)
def test_a_spike_began_when_the_lines_began_to_come_faster(db, miner, page, began, count):
    """Not when it was marked, nor when the release first logged it: a fault long after an
    innocent deploy must not look like that deploy's doing."""
    deploy(db, 0, A)
    deploy(db, 240, B)
    lines = beat(0, 330)
    lines += [line(n * 15 + 0.5, "slow answer") for n in range(began // 15)]  # 4 an hour
    lines += [line(began + n / 4, "slow answer") for n in range(count)]
    lines.sort(key=lambda x: x.ts_ns)
    for start in range(0, len(lines), page):
        mine(miner, lines[start : start + page])
    assert spike_began(db) == minute_text(began)


def test_a_marked_spike_keeps_its_beginning(db, miner):
    spike(db, miner, before=10, after=60)
    began = spike_began(db)
    assert began == minute_text(240.5)
    mine(miner, [*beat(301, 900), *(line(800 + n / 50, "slow answer") for n in range(900))])
    assert spike_began(db) == began


def test_a_spike_that_was_under_way_before_it_was_followed_has_no_known_beginning(db, miner):
    """As after the upgrade from schema version 1. No time is better than a wrong one."""
    spike(db, miner, before=10, after=100, minutes=9)
    with db.connection() as conn:
        conn.execute("UPDATE template_release_counts SET rise_low = NULL, rise_low_at = NULL")
    mine(miner, [*beat(250, 252), line(250.5, "slow answer")])
    assert spike_began(db) is None


# --- Startup windows ---


def test_a_startup_line_is_counted_but_not_new_or_spiking(db, miner):
    deploy(db, 0, A)
    deploy(db, 100, B)
    mine(miner, [*beat(0, 99), line(5, "slow answer")])
    window = (NOON + 100 * MINUTE, NOON + 103 * MINUTE)
    burst = [line(101 + n / 1000, "slow answer") for n in range(500)]
    burst += [line(102, "not ready"), *beat(100, 140), line(110, "slow answer")]
    mined = mine(miner, burst, windows=[window])
    assert mined.new == mined.spiking == {}
    assert mined.lines == {"payments": 542}
    totals = {t["template_text"]: t["total_count"] for t in templates(db)}
    assert totals == {"slow answer": 502, "not ready": 1}
    # The release's own count, which its rate is made from, leaves the startup lines out.
    assert releases(db, "slow")[B] == (1, "known")
    assert mine(miner, [line(150, "not ready")]).new == {}


# --- Restarts and crashes ---


def busy_lines() -> list[LogLine]:
    lines = [*beat(0, 300), *beat(0, 300, "orders")]
    lines += [line(n * 3 + 0.2, f"order {n} failed for buyer {n}") for n in range(60)]
    lines += [line(201 + n / 2, "order 5 failed for buyer 6") for n in range(150)]
    lines += [line(230 + n, f"novel failure {n}", service="orders") for n in range(20)]
    return sorted(lines, key=lambda x: x.ts_ns)


def test_a_restart_between_pages_changes_nothing(tmp_path):
    results = []
    for name, restart in (("one", False), ("two", True)):
        db = Database(str(tmp_path / name))
        db.migrate()
        deploy(db, 0, A)
        deploy(db, 200, B)
        lines, miner = busy_lines(), Miner(db)
        for start in range(0, len(lines), 50):
            miner = Miner(db) if restart else miner
            mine(miner, lines[start : start + 50])
        results.append(everything(db))
    assert results[0] == results[1]
    statuses = {r["status"] for r in results[0]["template_release_counts"]}
    assert statuses == {"known", "new", "spiking"}
    assert sum(t["total_count"] for t in results[0]["log_templates"]) == len(busy_lines())


def test_a_crash_half_way_through_a_page_loses_and_doubles_nothing(db, miner, monkeypatch):
    mine(miner, [line(0, "first")])
    before = everything(db)
    page = [line(100 + n, f"card declined for {n}") for n in range(10)]
    real, calls = _Page._template, 0

    def fail_at_the_sixth(self, *args):
        nonlocal calls
        calls += 1
        if calls == 6:
            raise RuntimeError("disk full")
        return real(self, *args)

    with monkeypatch.context() as patch:
        patch.setattr(_Page, "_template", fail_at_the_sixth)
        with pytest.raises(RuntimeError, match="disk full"):
            mine(miner, page)
    assert everything(db) == before
    # The same miner goes on, although its trees had seen half of the page.
    assert mine(miner, page).new == {("payments", "error"): 1}
    assert templates(db)[1]["total_count"] == 10
    assert db.checkpoint(checkpoint_key(ENV)) == page[-1].ts_ns


# --- Secrets ---


async def test_no_planted_secret_reaches_a_table_or_a_log_line(db, miner, caplog):
    caplog.set_level(logging.DEBUG)
    lines = []
    for n, (text, _) in enumerate(PLANTED.values()):
        lines += [
            line(n, f"failed with {text}"),
            line(n + 0.1, "failed", exception=f"Traceback\n  {text}\nValueError: {text}"),
            LogLine(ns(n + 0.2), {"service": "payments"}, f"plain {text}"),
            LogLine(ns(n + 0.3), {"service": text, "level": text}, json.dumps({"other": text})),
        ]
    mined = mine(miner, lines)
    kept = json.dumps(everything(db)) + repr(mined) + caplog.text
    assert "[REDACTED" in kept
    assert [kind for kind, (_, secret) in PLANTED.items() if secret in kept] == []


# --- Reading Loki ---

NOW = NOON + timedelta(hours=30)


def fake_loki(lines: list[LogLine], asked: list | None = None) -> Loki:
    def handler(request):
        params = request.url.params
        start, end = int(params["start"]), int(params["end"])
        if asked is not None:
            asked.append((params["query"], start, end))
        streams: dict[str, list] = {}
        for x in [x for x in lines if start <= x.ts_ns < end][: int(params["limit"])]:
            streams.setdefault(x.labels["service"], []).append([str(x.ts_ns), x.raw])
        result = [{"stream": {"service": s}, "values": v} for s, v in streams.items()]
        return httpx.Response(200, json={"data": {"resultType": "streams", "result": result}})

    return Loki("http://loki:3100", transport=httpx.MockTransport(handler))


def fake_prometheus(handler) -> Prometheus:
    return Prometheus("http://prometheus:9090", transport=httpx.MockTransport(handler))


async def test_the_first_read_goes_back_1_hour_and_stops_90_seconds_ago(db, miner):
    asked = []
    late = 30 * 60
    lines = [line(late - 61, "too old"), line(late - 59, "in"), line(late - 1.4, "too recent")]
    await mine_namespace(fake_loki(lines, asked), None, miner, ENV, NOW)
    assert asked == [
        ('{namespace="sv-dev",service!="correlator"}', ns(late - 60), ns(late - 1.5)),
    ]
    assert [t["template_text"] for t in templates(db)] == ["in"]
    assert db.checkpoint("app_logs:sv-dev") == ns(late - 1.5) - 1


async def test_the_next_read_goes_on_where_the_last_one_ended(db, miner):
    lines = [line(30 * 60 - 50 + n / 10, "boom") for n in range(500)]
    for minutes in (0, 0, 5, 10):
        await mine_namespace(fake_loki(lines), None, miner, ENV, NOW + minutes * MINUTE)
    assert templates(db)[0]["total_count"] == 500


async def test_a_long_stop_goes_back_24_hours_and_says_so(db, miner, caplog):
    mine(miner, [line(0, "boom")])
    asked = []
    await mine_namespace(fake_loki([], asked), None, miner, ENV, NOW)
    assert asked[0][1] == to_ns(NOW - timedelta(hours=24))
    assert "skipped after a long stop" in caplog.text


async def test_nothing_is_read_twice_in_a_hurry(db, miner):
    asked = []
    for seconds in (0, 0, -30):
        now = NOW + timedelta(seconds=seconds)
        await mine_namespace(fake_loki([], asked), None, miner, ENV, now)
    assert len(asked) == 1


async def test_the_correlators_own_lines_are_not_mined(db, miner):
    assert mine(miner, [line(1, "boom", service="correlator")]).lines == {}
    assert templates(db) == []


async def test_startup_windows_come_from_prometheus(db, miner):
    mine(miner, [line(29 * 60 - 120, "old")])
    woke = NOW - 30 * MINUTE

    def scrapes(_request):
        at = [woke + n * MINUTE for n in range(30)]
        values = [[t.timestamp(), str(t.timestamp())] for t in at]
        data = {"resultType": "matrix", "result": [{"metric": {}, "values": values}]}
        return httpx.Response(200, json={"data": data})

    lines = [line(30 * 60 - 29, "in the window"), line(30 * 60 - 20, "after the window it broke")]
    found = []
    await mine_namespace(
        fake_loki(lines), fake_prometheus(scrapes), miner, ENV, NOW, lambda *a: found.append(a)
    )
    assert [m.new for _, m in found if m.new] == [{("payments", "error"): 1}]
    assert releases(db, "in the")["unknown"][1] == "known"


async def test_a_failing_prometheus_does_not_stop_the_miner(db, miner, caplog):
    down = fake_prometheus(lambda _r: httpx.Response(503))
    lines = [line(30 * 60 - 20, "boom")]
    await mine_namespace(fake_loki(lines), down, miner, ENV, NOW)
    assert len(templates(db)) == 1
    assert "startup windows unknown" in caplog.text


def test_timestamps_survive_the_round_trip():
    assert utc_text(miner_module.from_ns(ns(1) + 123_456_789)) == "2026-12-22T12:01:00.123456Z"
    assert re.fullmatch(r"\d+", str(ns(1)))
