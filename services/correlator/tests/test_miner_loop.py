"""T215: the background miner loop, GET /templates/new and the miner's metrics."""

import asyncio
import contextlib
import dataclasses
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry, generate_latest

import app.main as main
from app.config import Settings
from app.db import ChangeEvent, Database
from app.main import create_app, mine_forever
from app.metrics import MinerMetrics
from app.miner import Mined, Miner, to_ns
from app.sources import LogLine, Loki
from tests.conftest import StaticKeys
from tests.test_auth import bearer
from tests.test_redact import PLANTED

GAUGE = "correlator_miner_last_success_timestamp_seconds"


def loki_with(streams: dict[str, list[tuple[datetime, str]]], fail=lambda query: False) -> Loki:
    """service -> its lines. Deploy events are the service "argocd-notifications"."""

    def handler(request):
        params = request.url.params
        if fail(params["query"]):
            return httpx.Response(503)
        deploys = 'namespace="argocd"' in params["query"]
        start, end = int(params["start"]), int(params["end"])
        result = [
            {
                "stream": {"service": service},
                "values": [[str(to_ns(t)), raw] for t, raw in lines if start <= to_ns(t) < end],
            }
            for service, lines in streams.items()
            if deploys == (service == "argocd-notifications")
        ]
        return httpx.Response(200, json={"data": {"resultType": "streams", "result": result}})

    return Loki("http://loki:3100", transport=httpx.MockTransport(handler))


def lines(*messages: str, minutes_ago=30.0) -> list[tuple[datetime, str]]:
    at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return [(at, json.dumps({"level": "ERROR", "message": m})) for m in messages]


def service_app(settings, private_key, loki=None, **kwargs):
    keys = StaticKeys(private_key.public_key())
    return create_app(settings, keys=keys, checks={}, loki=loki, **kwargs)


def value(text: str, series: str) -> float:
    [line] = [x for x in text.splitlines() if x.startswith(series + " ")]
    return float(line.split()[-1])


def wait_for(condition) -> None:
    until = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < until, "it did not happen in 5 s"
        time.sleep(0.01)


# --- The loop ---


def test_without_loki_the_loop_does_not_start(settings, private_key, monkeypatch):
    async def fail(*_args):
        raise AssertionError("started")

    monkeypatch.setattr(main, "mine_forever", fail)
    with TestClient(service_app(settings, private_key)) as client:
        assert client.get("/healthz").status_code == 200
        assert value(client.get("/metrics").text, GAUGE) == 0


def test_a_cycle_stores_deploys_then_mines_with_them(settings, private_key, make_token):
    deploy = {"env": "sv-dev", "app": "payments-dev", "service": "payments"}
    deploy |= {"version": "aaaaaaaaaaaa", "revision": "1111111"}
    deployed = datetime.now(UTC) - timedelta(minutes=40)
    loki = loki_with(
        {
            "argocd-notifications": [(deployed, json.dumps(deploy))],
            "payments": lines("boom", "boom"),
        }
    )
    closed = []
    loki.aclose = lambda real=loki.aclose: closed.append(1) or real()
    app = service_app(settings, private_key, loki)
    with TestClient(app) as client:
        wait_for(lambda: value(client.get("/metrics").text, GAUGE) > 0)
        text = client.get("/metrics").text
    assert value(text, 'log_templates_mined_lines_total{env="sv-dev",service="payments"}') == 2
    with app.state.db.connection() as conn:
        [row] = conn.execute("SELECT version, line_count, status FROM template_release_counts")
    assert tuple(row) == ("aaaaaaaaaaaa", 2, "known")
    assert closed == [1]


async def test_a_failed_cycle_is_logged_and_the_next_one_runs(settings, caplog):
    db = Database(settings.db_path)
    db.migrate()
    failures = 2
    seen = []

    def fail(query):
        nonlocal failures
        seen.append(query)
        failures -= 1
        return failures >= 0

    registry = CollectorRegistry()
    metrics = MinerMetrics(registry)
    gauges = []

    async def sleep(seconds):
        assert seconds == 300
        gauges.append(registry.get_sample_value(GAUGE))
        if len(gauges) == 3:
            raise asyncio.CancelledError

    loki = loki_with({"payments": lines("boom")}, fail)
    with pytest.MonkeyPatch.context() as patch, contextlib.suppress(asyncio.CancelledError):
        patch.setattr(main.asyncio, "sleep", sleep)
        await mine_forever(loki, None, Miner(db), settings, metrics)
    assert gauges[:2] == [0, 0]
    assert gauges[2] == pytest.approx(time.time(), abs=60)
    assert caplog.text.count("miner cycle failed") == 2
    # No mining without the deploy events: the lines would get the wrong release for good.
    assert [("argocd" in q) for q in seen] == [True, True, True, False]


def test_healthz_answers_while_a_page_is_mined_and_shutdown_is_clean(
    settings, private_key, monkeypatch
):
    started = []

    def slow(*_args):
        started.append(1)
        time.sleep(1)
        return Mined()

    monkeypatch.setattr(Miner, "mine_page", slow)
    app = service_app(settings, private_key, loki_with({"payments": lines("boom")}))
    with TestClient(app) as client:
        wait_for(lambda: started)
        before = time.perf_counter()
        assert client.get("/healthz").status_code == 200
        assert time.perf_counter() - before < 0.5


# --- GET /templates/new ---


@pytest.fixture
def listing(settings, private_key, make_token):
    """A client whose database has a new template on orders and a spiking one on payments."""
    app = service_app(settings, private_key)
    db: Database = app.state.db
    noon = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    for minute, version in ((0, "aaaaaaaaaaaa"), (100, "bbbbbbbbbbbb")):
        at = noon + timedelta(minutes=minute)
        event = ChangeEvent("sv-dev", "payments-dev", "payments", version, version[:7], at)
        db.record_changes([event], "argocd_events", 1, at)

    def line(minute, message, service="payments"):
        raw = json.dumps({"level": "ERROR", "message": message})
        return LogLine(to_ns(noon + timedelta(minutes=minute)), {"service": service}, raw)

    page = [line(m, "slow answer") for m in range(0, 99, 20)]
    page += [line(m, "tick") for m in range(200)]
    page += [line(110 + n / 10, "slow answer") for n in range(200)]
    page += [line(0, "hello", "orders"), line(150, "novel failure", "orders")]
    page.sort(key=lambda x: x.ts_ns)
    Miner(db).mine_page("sv-dev", page, page[-1].ts_ns, noon)
    client = TestClient(app)
    return lambda query="": client.get(f"/templates/new{query}", headers=bearer(make_token()))


def test_the_list_needs_a_token(client):
    assert client.get("/templates/new").status_code == 401


def test_the_list_has_every_field_newest_first(listing):
    items = listing().json()["items"]
    assert [(i["template_text"], i["version"], i["status"]) for i in items] == [
        ("novel failure", "unknown", "new"),
        ("slow answer", "bbbbbbbbbbbb", "spiking"),
    ]
    first = items[0]
    assert len(first.pop("template_id")) == 64
    assert first.pop("rate_per_hour") > 0
    assert first == {
        "env": "sv-dev",
        "service": "orders",
        "level": "error",
        "template_text": "novel failure",
        "version": "unknown",
        "status": "new",
        "line_count": 1,
        "first_seen_at": "2026-12-22T14:30:00.000000Z",
        "last_seen_at": "2026-12-22T14:30:00.000000Z",
    }


@pytest.mark.parametrize(
    ("query", "services"),
    [
        ("?env=sv-dev", ["orders", "payments"]),
        ("?env=sv-prod", []),
        ("?service=payments", ["payments"]),
        ("?status=new", ["orders"]),
        ("?status=spiking", ["payments"]),
        ("?status=new&service=payments", []),
        ("?limit=1", ["orders"]),
    ],
)
def test_filters(listing, query, services):
    assert [i["service"] for i in listing(query).json()["items"]] == services


@pytest.mark.parametrize("query", ["?status=known", "?limit=0", "?limit=201", "?limit=x"])
def test_a_bad_filter_is_refused(listing, query):
    response = listing(query)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_error"


# --- Metrics ---


def test_metrics_have_only_the_agreed_labels_and_start_at_0(tmp_path):
    registry = CollectorRegistry()
    metrics = MinerMetrics(registry)
    mined = Mined()
    mined.lines["payments"] = 3
    metrics.record("sv-dev", mined)
    labels = {"service": "payments", "env": "sv-dev", "level": "error"}
    assert registry.get_sample_value("log_templates_new_total", labels) == 0
    mined.new["payments", "error"] = 2
    mined.spiking["payments", "error"] = 1
    metrics.record("sv-dev", mined)
    assert registry.get_sample_value("log_templates_new_total", labels) == 2
    assert registry.get_sample_value("log_templates_spiking_total", labels) == 1
    names = {
        (s.name, *sorted(s.labels))
        for family in registry.collect()
        for s in family.samples
        if not s.name.endswith("_created")
    }
    assert names == {
        ("log_templates_new_total", "env", "level", "service"),
        ("log_templates_spiking_total", "env", "level", "service"),
        ("log_templates_mined_lines_total", "env", "service"),
        (GAUGE,),
    }


def test_no_planted_secret_reaches_a_metric(tmp_path):
    db = Database(str(tmp_path / "state.db"))
    db.migrate()
    registry = CollectorRegistry()
    metrics = MinerMetrics(registry)
    page = [
        LogLine(n, {"service": text, "level": text}, json.dumps({"level": text, "message": text}))
        for n, (text, _) in enumerate(PLANTED.values(), start=10**18)
    ]
    metrics.record("sv-dev", Miner(db).mine_page("sv-dev", page, 10**18 + 9, datetime.now(UTC)))
    text = generate_latest(registry).decode()
    assert 'log_templates_mined_lines_total{env="sv-dev",service="unknown"} 10.0' in text
    assert [kind for kind, (_, secret) in PLANTED.items() if secret in text] == []


# --- Settings ---


def test_miner_settings_come_from_the_environment(monkeypatch):
    names = ("LOKI_URL", "PROMETHEUS_URL", "MINER_NAMESPACES", "MINER_INTERVAL_S")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert (s.loki_url, s.prometheus_url) == ("", "")
    assert (s.miner_namespaces, s.miner_interval_s) == (("sv-dev",), 300)
    for name, text in zip(names, ("http://l", "http://p", "sv-dev, sv-prod", "60"), strict=True):
        monkeypatch.setenv(name, text)
    s = Settings.from_env()
    assert (s.loki_url, s.prometheus_url) == ("http://l", "http://p")
    assert (s.miner_namespaces, s.miner_interval_s) == (("sv-dev", "sv-prod"), 60)


@pytest.mark.parametrize(
    "bad", [{"miner_interval_s": 0}, {"miner_namespaces": ('sv-dev"} or {a="b',)}]
)
def test_unusable_miner_settings_refuse_to_start(settings, bad):
    with pytest.raises(RuntimeError, match="MINER_"):
        create_app(dataclasses.replace(settings, **bad), keys=object(), checks={})
