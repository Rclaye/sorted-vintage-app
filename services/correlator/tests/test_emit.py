"""T221: the log line, the Grafana annotation and the metrics of a verdict."""

import base64
import json
from datetime import UTC, datetime

import httpx
import pytest
from prometheus_client import CollectorRegistry, generate_latest

from app.emit import (
    LOGGED,
    SLO_ALERTS,
    AnnotateOnlyTransport,
    Emitter,
    Grafana,
    GrafanaError,
    VerdictMetrics,
    annotation,
)
from app.logging_json import configure_logging
from app.sources import NotAllowedError

BASE = "http://grafana.monitoring"
VERSION = "442d248"
VERDICT = {
    "verdict_id": "0194",
    "incident_id": "a1b2",
    "env": "sv-dev",
    "alert_name": "CheckoutAvailabilityFastBurn",
    "verdict": "correlated",
    "onset_at": "2026-12-22T18:04:30.000000Z",
    "onset_source": "sli_rate5m",
    "topology_source": "merged",
    "top_suspect_service": "payments",
    "top_suspect_version": VERSION,
    "top_score": 0.87,
    "abstention_threshold": 0.4,
    "ranker_config_hash": "abcd",
    "latency_ms": 142,
}
ABSTAINED = VERDICT | {
    "verdict": "no_correlated_change",
    "top_suspect_service": None,
    "top_suspect_version": None,
    "top_score": 0.21,
}


@pytest.fixture
def registry() -> CollectorRegistry:
    return CollectorRegistry()


def grafana(answer=None, sent: list | None = None, **kwargs) -> Grafana:
    async def handler(request):
        if sent is not None:
            sent.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer or httpx.Response(200, json={"id": 1})

    return Grafana(BASE, "robot", "not-real", transport=httpx.MockTransport(handler), **kwargs)


# --- The annotation ---


def test_the_annotation_of_a_suspect():
    assert annotation(VERDICT) == {
        "time": int(datetime(2026, 12, 22, 18, 4, 30, tzinfo=UTC).timestamp() * 1000),
        "text": "Correlated CheckoutAvailabilityFastBurn (sv-dev): payments@442d248"
        " (score 0.87, onset 18:04:30Z)",
        "tags": [
            "correlation",
            "env:sv-dev",
            "alert:CheckoutAvailabilityFastBurn",
            "verdict:correlated",
            "suspect:payments:442d248",
        ],
    }


@pytest.mark.parametrize(
    ("changes", "text"),
    [
        (
            {},
            "No correlated change for CheckoutAvailabilityFastBurn (sv-dev)"
            " (max score 0.21 < 0.40)",
        ),
        (
            {"top_score": 0.399},
            "No correlated change for CheckoutAvailabilityFastBurn (sv-dev)"
            " (max score 0.39 < 0.40)",
        ),
        (
            {"top_score": 0.29},  # 28.999999999999996 hundredths as a float
            "No correlated change for CheckoutAvailabilityFastBurn (sv-dev)"
            " (max score 0.29 < 0.40)",
        ),
        (
            {"top_score": None},
            "No correlated change for CheckoutAvailabilityFastBurn (sv-dev)"
            " (no change before the onset)",
        ),
        (
            {"verdict": "degraded", "top_score": None},
            "No verdict on CheckoutAvailabilityFastBurn (sv-dev): evidence could not be read",
        ),
    ],
)
def test_the_annotation_without_a_suspect(changes, text):
    body = annotation(ABSTAINED | changes)
    assert body["text"] == text
    assert len(body["tags"]) == 4


async def test_the_request_to_grafana():
    sent = []
    await grafana(sent=sent).annotate({"text": "x"})
    [request] = sent
    assert (request.method, str(request.url)) == ("POST", f"{BASE}/api/annotations")
    login = base64.b64encode(b"robot:" + b"not-real").decode()
    assert request.headers["authorization"] == f"Basic {login}"
    assert json.loads(request.content) == {"text": "x"}


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", f"{BASE}/api/annotations"),
        ("DELETE", f"{BASE}/api/annotations"),
        ("PATCH", f"{BASE}/api/annotations"),
        ("POST", f"{BASE}/api/annotations/1"),
        ("POST", f"{BASE}/api/annotations/"),
        ("POST", f"{BASE}/api/annotations?x=1"),
        ("POST", f"{BASE}/api/annotations/../admin/users"),
        ("POST", f"{BASE}/api/dashboards/db"),
        ("POST", f"{BASE}:3000/api/annotations"),
        ("POST", "https://grafana.monitoring/api/annotations"),
        ("POST", "http://elsewhere.example/api/annotations"),
    ],
)
async def test_anything_but_an_annotation_is_refused_before_a_connection_opens(method, url):
    sent = []
    with pytest.raises(NotAllowedError):
        await grafana(sent=sent)._http.request(method, url)
    assert sent == []


async def test_the_real_transport_is_wrapped_too():
    client = Grafana(BASE, "robot", "not-real")
    assert isinstance(client._http._transport, AnnotateOnlyTransport)
    assert client._http._mounts == {}
    with pytest.raises(NotAllowedError):
        await client._http.get("/api/annotations")
    await client.aclose()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, text="not-real"),
        httpx.Response(302, headers={"location": "http://elsewhere.example/"}),
        httpx.ConnectError("robot:" + "not-real"),
    ],
)
async def test_a_failure_does_not_hold_the_login_or_the_answer(answer):
    with pytest.raises(GrafanaError) as error:
        await grafana(answer).annotate({})
    assert "not-real" not in str(error.value)


async def test_a_failure_is_logged_and_counted_and_does_not_raise(registry, caplog):
    emitter = Emitter(VerdictMetrics(registry), grafana(httpx.Response(500)))
    await emitter.emit(VERDICT)
    assert registry.get_sample_value("change_correlation_annotation_failures_total") == 1
    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert (warning.message, warning.cause) == ("Grafana annotation not written", "HTTP 500")


async def test_without_grafana_the_rest_is_written(registry):
    await Emitter(VerdictMetrics(registry), None).emit(VERDICT)
    assert registry.get_sample_value("change_correlation_annotation_failures_total") == 0
    assert 'verdict="correlated"} 1.0' in generate_latest(registry).decode()


# --- The log line ---


@pytest.fixture
def root_logger():
    import logging

    root = logging.getLogger()
    before = root.handlers[:], root.level
    yield
    root.handlers[:], level = before
    root.setLevel(level)


async def test_one_line_on_stdout_with_every_field(registry, capsys, root_logger):
    """Even if ordinary messages are switched off."""
    configure_logging("correlator", "dev", "ERROR")
    await Emitter(VerdictMetrics(registry), None).emit(VERDICT)
    [line] = capsys.readouterr().out.splitlines()
    body = json.loads(line)
    # Its own env ("dev") gives way to the one the verdict is about.
    assert {name: body[name] for name in LOGGED} == {name: VERDICT[name] for name in LOGGED}
    assert (body["level"], body["event"]) == ("info", "correlation_verdict")
    assert body["service"] == "correlator"


# --- Metrics ---


def test_the_alert_names_are_those_of_the_lab():
    assert sorted(SLO_ALERTS) == [
        f"{journey}{kind}{speed}Burn"
        for journey in ("Browse", "Checkout")
        for kind in ("Availability", "Latency")
        for speed in ("Fast", "Slow")
    ]
    assert SLO_ALERTS["CheckoutLatencySlowBurn"] == "checkout_latency"


def test_unknown_names_become_other(registry):
    metrics = VerdictMetrics(registry, ("sv-test",))
    before = len(list(series(registry, "change_correlations_total")))
    for n in range(100):
        metrics.record(VERDICT | {"env": f"env-{n}", "alert_name": f"Alert{n}"})
    metrics.record(VERDICT | {"env": "sv-test"})
    found = dict(series(registry, "change_correlations_total"))
    assert found["other", "other", "correlated"] == 100
    assert found["sv-test", "CheckoutAvailabilityFastBurn", "correlated"] == 1
    assert len(found) == before + 1


def series(registry, name):
    for family in registry.collect():
        for s in family.samples:
            if s.name == name:
                yield (s.labels["env"], s.labels["alertname"], s.labels["verdict"]), s.value


def test_every_known_series_starts_at_0(registry):
    VerdictMetrics(registry)
    found = dict(series(registry, "change_correlations_total"))
    assert set(found.values()) == {0}
    assert ("sv-prod", "BrowseLatencyFastBurn", "degraded") in found


def test_the_duration_is_in_seconds(registry):
    VerdictMetrics(registry).record(VERDICT)
    name = "change_correlation_duration_seconds"
    assert registry.get_sample_value(f"{name}_sum", {"env": "sv-dev"}) == pytest.approx(0.142)
