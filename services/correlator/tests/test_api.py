"""T222: the Alertmanager webhook and the verdict routes, end to end over a fake lab."""

import asyncio
import dataclasses
import json
import time
import uuid
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app import incidents, main
from app.db import Database
from app.main import create_app
from app.miner import Miner
from app.onset import OnsetConfig
from tests import lab as stories
from tests.conftest import bearer
from tests.lab import BAD, ENV, GOOD, OLD, Lab
from tests.test_correlate import CANDIDATE, SUMMARY, has_shape
from tests.test_redact import PLANTED


@pytest.fixture
def lab() -> Lab:
    return Lab()


def build(settings, lab: Lab, history=True, **sources):
    if history:
        db = Database(settings.db_path)
        db.migrate()
        lab.mine_history(db)
    clients = {"loki": lab.loki(), "prometheus": lab.prometheus(), "grafana": lab.grafana()}
    return create_app(settings, checks={}, **(clients | sources))


def payload(*alerts: dict) -> dict:
    return {
        "version": "4",
        "groupKey": "{}:{}",
        "status": "firing" if any(a["status"] == "firing" for a in alerts) else "resolved",
        "receiver": "correlator",
        "alerts": list(alerts),
    }


def send(client: TestClient, *alerts: dict) -> list[dict]:
    response = client.post("/webhooks/alertmanager", json=payload(*alerts), headers=bearer())
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"processed", "verdicts"}
    assert body["processed"] == len(alerts)
    for verdict in body["verdicts"]:
        has_shape(verdict, SUMMARY)
    return body["verdicts"]


def detail(client: TestClient, verdict: dict) -> dict:
    response = client.get(f"/correlations/{verdict['verdict_id']}", headers=bearer())
    assert response.status_code == 200
    return response.json()


def verdict_lines(log_lines) -> list[dict]:
    return [line for line in log_lines() if line.get("event") == "correlation_verdict"]


def verdict_count(client: TestClient) -> float:
    text = client.get("/metrics").text
    return sum(
        float(line.split()[-1])
        for line in text.splitlines()
        if line.startswith("change_correlations_total{")
    )


# --- The stories of research.md R6 ---


def judge(settings, lab: Lab, name="CheckoutAvailabilityFastBurn") -> dict:
    with TestClient(build(settings, lab)) as client:
        [verdict] = send(client, lab.alert(name))
        return detail(client, verdict)


@pytest.mark.parametrize(
    "story", [stories.bad_release, stories.bad_release_before_onset_distraction]
)
def test_a_bad_release_beats_a_later_harmless_deploy(settings, lab, story):
    story(lab)
    found = judge(settings, lab)
    assert found["verdict"] == "correlated"
    assert (found["top_suspect_service"], found["top_suspect_version"]) == ("payments", BAD)
    assert datetime.fromisoformat(found["onset_at"]) == lab.at(-18)
    assert (found["onset_source"], found["topology_source"]) == ("sli_rate5m", "merged")
    first, second = found["candidates"]
    assert (first["service"], first["score_graph"], first["score_logs"]) == ("payments", 1, 1)
    assert first["new_error_templates"] == 1
    assert second["service"] == "notifications"
    assert found["top_score"] == first["total_score"] > second["total_score"]


def test_a_fault_without_a_deploy_is_not_blamed_on_one(settings, lab):
    stories.no_deploy(lab)
    found = judge(settings, lab)
    assert (found["verdict"], found["candidates"]) == ("no_correlated_change", [])
    assert found["top_score"] is found["top_suspect_service"] is None


def test_an_innocent_deploy_40_minutes_before_the_fault_is_not_blamed(settings, lab):
    stories.innocent_deploy(lab)
    found = judge(settings, lab)
    assert found["verdict"] == "no_correlated_change"
    assert found["top_suspect_service"] is None
    [orders] = found["candidates"]
    assert orders["service"] == "orders"
    assert found["top_score"] == orders["total_score"] < 0.4


def test_a_rollback_after_onset_is_never_the_suspect(settings, lab):
    stories.rollback(lab)
    found = judge(settings, lab)
    assert (found["verdict"], found["top_suspect_version"]) == ("correlated", BAD)
    bad, back = found["candidates"]
    assert (bad["change_type"], bad["post_onset"]) == ("image_deploy", False)
    assert (back["change_type"], back["version"], back["post_onset"]) == ("rollback", OLD, True)


def test_a_spike_that_the_deploy_brought_counts(settings, lab):
    for n in range(4):
        lab.log(-290 + n * 60, "payments", "slow answer from the bank")
    lab.deploy(-25, "payments", BAD)
    lab.fault(-23, new_errors=False)
    for n in range(120):
        lab.log(-23 + n / 6, "payments", "slow answer from the bank")
    [payments] = judge(settings, lab)["candidates"]
    assert (payments["new_error_templates"], payments["spiking_templates"]) == (0, 1)
    assert payments["score_logs"] == 0.6


# --- Alerts without a service map ---


@pytest.mark.parametrize("slo", [None, "search_availability", 'x"} or up{a="'])
def test_an_alert_without_a_known_slo_is_about_the_platform(settings, lab, slo):
    lab.deploy(-3, "payments", BAD)
    with TestClient(build(settings, lab)) as client:
        lab.requests.clear()
        [verdict] = send(client, lab.alert("PlatformPodRestarting", labels={"slo": slo}))
        found = detail(client, verdict)
    assert (found["journey"], found["onset_source"]) == ("platform", "alert_starts_at")
    assert datetime.fromisoformat(found["onset_at"]) == lab.starts_at
    assert (found["verdict"], found["topology_source"]) == (
        "no_correlated_change",
        "static_fallback",
    )
    [candidate] = found["candidates"]
    assert candidate["score_graph"] == 0
    assert (
        "there is no service map for a platform alert: the graph score is 0"
        in (candidate["reasons"])
    )
    queries = [r.url.params["query"] for r in lab.requests if "query" in r.url.params]
    assert not any("slo:" in q or "http_server" in q for q in queries)


def test_an_argo_cd_alert_is_about_the_environment_the_app_is_deployed_to(settings, lab):
    """Its namespace is Argo CD's own, where no service ever changes."""
    lab.deploy(-3, "payments", BAD)
    labels = {"slo": None, "namespace": "argocd", "dest_namespace": ENV}
    with TestClient(build(settings, lab)) as client:
        [verdict] = send(client, lab.alert("ArgoCDAppUnhealthy", labels=labels))
        found = detail(client, verdict)
    assert (found["env"], found["journey"]) == (ENV, "platform")
    assert [c["service"] for c in found["candidates"]] == ["payments"]


def test_a_platform_alert_needs_no_prometheus(settings, lab):
    lab.trouble = lambda r: 500 if r.url.host == "prometheus" else None
    with TestClient(build(settings, lab, history=False)) as client:
        [verdict] = send(client, lab.alert("PlatformPodRestarting", labels={"slo": None}))
    assert verdict["verdict"] == "no_correlated_change"


@pytest.mark.parametrize(
    ("deployed", "verdict"), [(False, "no_correlated_change"), (True, "degraded")]
)
def test_an_environment_that_is_not_mined(settings, lab, deployed, verdict):
    """Its log templates are unknown, which matters only if there is a change to judge."""
    if deployed:
        for version in (OLD, BAD):
            body = {"env": "sv-prod", "app": "payments-prod", "service": "payments"}
            minute = -400 if version == OLD else -3
            body |= {"version": version, "revision": version[:7]}
            lab.deploys.append((lab.at(minute), json.dumps(body)))
    with TestClient(build(settings, lab)) as client:
        [found] = send(client, lab.alert(labels={"namespace": "sv-prod"}))
    assert (found["env"], found["verdict"]) == ("sv-prod", verdict)


# --- One verdict for each incident ---


@pytest.fixture
def running(settings, lab):
    stories.bad_release(lab)
    with TestClient(build(settings, lab)) as client:
        yield client


@pytest.mark.parametrize(
    ("name", "minute"),
    [
        ("CheckoutAvailabilityFastBurn", 0),
        ("CheckoutAvailabilitySlowBurn", 10),
        ("CheckoutLatencyFastBurn", -5),
        ("CheckoutLatencySlowBurn", 60),
        ("CheckoutLatencySlowBurn", -60),
    ],
)
def test_alerts_of_one_journey_within_an_hour_are_one_incident(
    running, lab, log_lines, name, minute
):
    [first] = send(running, lab.alert())
    [again] = send(running, lab.alert(name, minute))
    assert again == first
    assert len(running.get("/correlations", headers=bearer()).json()["items"]) == 1
    assert len(lab.annotations) == len(verdict_lines(log_lines)) == verdict_count(running) == 1


@pytest.mark.parametrize(
    ("name", "minute", "labels"),
    [
        ("BrowseAvailabilityFastBurn", 0, {}),
        ("CheckoutAvailabilityFastBurn", 0, {"namespace": "sv-prod"}),
        ("CheckoutAvailabilityFastBurn", -60.1, {}),
        ("PlatformPodRestarting", 0, {"slo": None}),
    ],
)
def test_another_journey_env_or_hour_is_another_incident(running, lab, name, minute, labels):
    [first] = send(running, lab.alert())
    [other] = send(running, lab.alert(name, minute, labels=labels))
    assert other["verdict_id"] != first["verdict_id"]
    assert other["incident_id"] != first["incident_id"]
    assert len(lab.annotations) == verdict_count(running) == 2


def test_alerts_that_arrive_together(running, lab):
    verdicts = send(
        running,
        lab.alert(),
        lab.alert("CheckoutAvailabilitySlowBurn"),
        lab.alert("BrowseLatencyFastBurn"),
    )
    assert [v["journey"] for v in verdicts] == ["checkout", "browse"]
    assert len(lab.annotations) == 2


async def test_concurrent_webhooks_give_one_annotation(settings, lab):
    stories.bad_release(lab)
    db = Database(settings.db_path)
    db.migrate()
    await asyncio.to_thread(lab.mine_history, db)
    app = build(settings, lab, history=False)
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://correlator") as client:
        names = ["CheckoutAvailabilityFastBurn", "CheckoutAvailabilitySlowBurn"] * 5
        answers = await asyncio.gather(
            *(
                client.post(
                    "/webhooks/alertmanager", json=payload(lab.alert(name)), headers=bearer()
                )
                for name in names
            )
        )
    assert {a.status_code for a in answers} == {200}
    assert len({a.json()["verdicts"][0]["verdict_id"] for a in answers}) == 1
    assert len(lab.annotations) == 1
    # No line was counted twice by two readings at once.
    with app.state.db.connection() as conn:
        [total] = conn.execute("SELECT sum(total_count) FROM log_templates").fetchone()
    assert total == sum(1 for t, _, _ in lab.logs if t < lab.at(-0.85))


def test_a_restart_keeps_the_incident(settings, lab):
    stories.bad_release(lab)
    with TestClient(build(settings, lab)) as client:
        [first] = send(client, lab.alert())
    with TestClient(build(settings, lab, history=False)) as client:
        [again] = send(client, lab.alert())
        assert again == first
        assert verdict_count(client) == 0
    assert len(lab.annotations) == 1


def test_resolved_sets_the_status_and_the_end(running, lab):
    [first] = send(running, lab.alert())
    [resolved] = send(running, lab.resolved())
    assert resolved == first | {"status": "resolved"}
    assert detail(running, first)["status"] == "resolved"
    with running.app.state.db.connection() as conn:
        [ends_at] = conn.execute("SELECT ends_at FROM correlation_verdicts").fetchone()
    assert datetime.fromisoformat(ends_at) == lab.at(0.5)
    assert len(lab.annotations) == verdict_count(running) == 1
    assert detail(running, first)["candidates"]


def test_resolved_for_an_unknown_incident_is_accepted_and_ignored(running, lab):
    assert send(running, lab.resolved()) == []
    assert running.get("/correlations", headers=bearer()).json() == {"items": []}
    assert lab.annotations == []


def test_firing_and_resolved_in_one_payload(running, lab):
    verdicts = send(running, lab.alert(), lab.resolved("BrowseLatencyFastBurn"))
    assert [(v["journey"], v["status"]) for v in verdicts] == [("checkout", "firing")]


def test_a_degraded_verdict_is_replaced_by_the_next_notice(running, lab, log_lines):
    lab.trouble = lambda r: 503 if r.url.host == "loki" else None
    [first] = send(running, lab.alert())
    assert first["verdict"] == "degraded"
    [still] = send(running, lab.alert())
    assert (still["verdict"], still["verdict_id"]) == ("degraded", first["verdict_id"])
    assert len(lab.annotations) == verdict_count(running) == 1  # the second failure is no news

    lab.trouble = lambda _r: None
    [better] = send(running, lab.alert("CheckoutAvailabilitySlowBurn", 1))
    assert better["verdict"] == "correlated"
    for name in ("verdict_id", "incident_id"):
        assert better[name] == first[name]
    items = running.get("/correlations", headers=bearer()).json()["items"]
    assert items == [better]
    assert send(running, lab.alert()) == [better]
    assert [a["tags"][3] for a in lab.annotations] == ["verdict:degraded", "verdict:correlated"]
    assert len(verdict_lines(log_lines)) == 2


# --- Backends that fail or hang ---


def is_loki(request) -> bool:
    return request.url.host == "loki"


def is_deploys(request) -> bool:
    return is_loki(request) and "argocd" in request.url.params["query"]


def is_logs(request) -> bool:
    return is_loki(request) and not is_deploys(request)


def is_sli(request) -> bool:
    return request.url.params.get("query", "").startswith("slo:")


def is_red(request) -> bool:
    return "http_server_request" in request.url.params.get("query", "")


def is_graph(request) -> bool:
    return "service_graph" in request.url.params.get("query", "")


def is_grafana(request) -> bool:
    return request.url.host == "grafana"


@pytest.mark.parametrize("how", [500, "hang"])
@pytest.mark.parametrize(
    ("broken", "verdict", "onset_source", "topology_source"),
    [
        ([is_deploys], "degraded", "sli_rate5m", "merged"),
        ([is_logs], "degraded", "sli_rate5m", "merged"),
        ([is_sli, is_red], "degraded", "alert_starts_at", "merged"),
        ([is_sli], "correlated", "service_red", "merged"),
        ([is_red], "correlated", "sli_rate5m", "merged"),
        ([is_graph], "correlated", "sli_rate5m", "static_fallback"),
        ([is_grafana], "correlated", "sli_rate5m", "merged"),
    ],
)
def test_a_backend_that_fails(settings, lab, how, broken, verdict, onset_source, topology_source):
    stories.bad_release(lab)
    sources = {
        "loki": lab.loki(timeout_s=0.2),
        "prometheus": lab.prometheus(timeout_s=0.2),
        "grafana": lab.grafana(timeout_s=0.2),
    }
    app = build(settings, lab, **sources)
    lab.trouble = lambda r: how if any(is_broken(r) for is_broken in broken) else None
    with TestClient(app) as client:
        [found] = send(client, lab.alert())
        found = detail(client, found)
        text = client.get("/metrics").text
    assert (found["verdict"], found["onset_source"], found["topology_source"]) == (
        verdict,
        onset_source,
        topology_source,
    )
    if verdict == "degraded":
        assert found["candidates"] == []
        assert found["top_suspect_service"] is found["top_score"] is None
    else:
        assert found["top_suspect_service"] == "payments"
    failures = 1.0 if broken == [is_grafana] else 0.0
    assert f"change_correlation_annotation_failures_total {failures}" in text
    assert len(lab.annotations) == 1 - failures


def test_without_the_addresses_of_the_backends_every_verdict_is_degraded(settings, lab):
    app = create_app(settings, checks={})
    with TestClient(app) as client:
        [verdict] = send(client, lab.alert())
    assert verdict["verdict"] == "degraded"


def test_past_the_limit_the_verdict_is_degraded(settings, lab, monkeypatch):
    monkeypatch.setattr(incidents.Incidents.__init__, "__defaults__", (0.3,))
    app = build(settings, lab)
    lab.trouble = lambda r: "hang" if is_graph(r) else None
    with TestClient(app) as client:
        started = time.monotonic()
        [verdict] = send(client, lab.alert())
        assert time.monotonic() - started < 2
    assert (verdict["verdict"], verdict["onset_source"]) == ("degraded", "alert_starts_at")
    assert 250 <= verdict["latency_ms"] < 2000


def test_a_webhook_that_gives_up_does_not_let_two_threads_mine(settings, lab, monkeypatch):
    monkeypatch.setattr(incidents.Incidents.__init__, "__defaults__", (0.2,))
    active, most = 0, 0
    real = Miner.mine_page

    def slow(*args, **kwargs):
        nonlocal active, most
        active += 1
        most = max(most, active)
        time.sleep(0.4)
        try:
            return real(*args, **kwargs)
        finally:
            active -= 1

    app = build(settings, lab)
    monkeypatch.setattr(Miner, "mine_page", slow)
    with TestClient(app) as client:
        for _ in range(3):
            assert send(client, lab.alert())[0]["verdict"] == "degraded"
    assert most == 1


def test_an_error_in_the_evaluation_is_a_degraded_verdict(running, lab, monkeypatch, log_lines):
    planted = PLANTED["secret key"][0]

    def broken(*_args):
        raise ZeroDivisionError(f"about {planted}")

    monkeypatch.setattr(incidents, "evaluate", broken)
    [verdict] = send(running, lab.alert())
    assert verdict["verdict"] == "degraded"
    assert "ZeroDivisionError" in str(log_lines())
    assert planted not in str(log_lines())


def test_a_state_file_that_cannot_be_written_is_still_a_200(running, lab, monkeypatch, log_lines):
    def full(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(Database, "save_verdict", full)
    assert send(running, lab.alert()) == []
    assert lab.annotations == []
    assert "alert not handled" in str(log_lines())


# --- Payloads ---


def without(alert: dict, name: str) -> dict:
    return {k: v for k, v in alert.items() if k != name}


GOOD_ALERT = {
    "status": "firing",
    "labels": {"alertname": "A"},
    "startsAt": "2026-12-22T12:00:00.123456789Z",
}


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "[]",
        "null",
        "[" * 100_000,
        {},
        {"version": "4", "status": "firing"},
        {"version": 4, "status": "firing", "alerts": []},
        {"version": "4", "status": "odd", "alerts": []},
        {"version": "4", "status": "firing", "alerts": {}},
        {"version": "4", "status": "firing", "alerts": ["x"]},
        payload(without(GOOD_ALERT, "status") | {"status": "odd"}),
        payload(GOOD_ALERT | {"labels": {"a": 1}}),
        payload(GOOD_ALERT | {"labels": None}),
        payload(GOOD_ALERT | {"annotations": ["x"]}),
        payload(GOOD_ALERT | {"fingerprint": 1}),
        payload(without(GOOD_ALERT, "startsAt")),
        payload(GOOD_ALERT | {"startsAt": "yesterday"}),
        payload(GOOD_ALERT | {"startsAt": "2026-12-22T12:00:00"}),
        payload(GOOD_ALERT | {"startsAt": "0001-01-01T00:00:00Z"}),
        payload(GOOD_ALERT | {"startsAt": 5}),
        payload(GOOD_ALERT | {"endsAt": "never"}),
        payload(*[GOOD_ALERT] * 501),
        payload(GOOD_ALERT | {"annotations": {"a": "x" * 1024 * 1024}}),
    ],
)
def test_a_malformed_payload_is_a_400(settings, body):
    client = TestClient(create_app(settings, checks={}))
    content = body if isinstance(body, str) else json.dumps(body)
    response = client.post("/webhooks/alertmanager", content=content, headers=bearer())
    assert response.status_code == 400
    assert response.json()["error"] == "malformed_payload"
    assert client.get("/correlations", headers=bearer()).json() == {"items": []}


def test_the_smallest_payload_of_the_contract_is_accepted(settings):
    client = TestClient(create_app(settings, checks={}))
    [verdict] = send(client, GOOD_ALERT)
    assert (verdict["alert_name"], verdict["env"], verdict["severity"]) == (
        "A",
        "unknown",
        "unknown",
    )
    assert send(client) == []


# --- GET /correlations ---


def test_the_detail_has_the_shape_of_the_contract(running, lab):
    [verdict] = send(running, lab.alert())
    found = detail(running, verdict)
    has_shape(found, SUMMARY | {"candidates": list})
    for candidate in found["candidates"]:
        has_shape(candidate, CANDIDATE)
        assert all(isinstance(reason, str) for reason in candidate["reasons"])
    assert {k: v for k, v in found.items() if k != "candidates"} == verdict
    assert uuid.UUID(verdict["verdict_id"]).version == 7
    assert [c["rank"] for c in found["candidates"]] == [1, 2]
    assert found["candidates"][1]["version"] == GOOD


def test_an_unknown_verdict_is_a_404(client):
    response = client.get("/correlations/nope", headers=bearer())
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_the_list_is_newest_first_and_can_be_filtered(running, lab):
    send(running, lab.alert())
    send(running, lab.alert("BrowseLatencyFastBurn"))
    send(running, lab.alert(labels={"namespace": "sv-prod"}))

    def listed(query=""):
        response = running.get(f"/correlations{query}", headers=bearer())
        assert response.status_code == 200
        return [(i["env"], i["journey"]) for i in response.json()["items"]]

    dev, prod = [(ENV, "browse"), (ENV, "checkout")], [("sv-prod", "checkout")]
    assert listed() == prod + dev
    assert listed("?env=sv-dev") == dev
    assert listed("?verdict=correlated") == dev
    assert listed("?verdict=no_correlated_change") == prod
    assert listed("?verdict=degraded") == []
    assert listed("?limit=1") == prod


@pytest.mark.parametrize("query", ["?verdict=odd", "?limit=0", "?limit=201", "?limit=x"])
def test_a_bad_filter_is_refused(client, query):
    assert client.get(f"/correlations{query}", headers=bearer()).status_code == 422


# --- Secrets ---


def test_no_planted_secret_gets_out(settings, lab, log_lines):
    """In every label, annotation and log line at once, for each of the 10 classes."""
    stories.bad_release(lab)
    for text, _ in PLANTED.values():
        lab.log(-17, "payments", text)
        lab.logs.append((lab.at(-16), "payments", text))
        lab.logs.append((lab.at(-16), text, "a hostile label"))
    with TestClient(build(settings, lab)) as client:
        for text, _ in PLANTED.values():
            hostile = dict.fromkeys(("alertname", "namespace", "severity", "slo", "extra"), text)
            notes = {"summary": text, text: text}
            send(client, lab.alert(labels=hostile, annotations=notes, fingerprint=text))
            send(client, lab.alert(labels={"extra": text}, annotations=notes, fingerprint=text))
            bad = payload(lab.alert(startsAt=text))
            assert (
                client.post("/webhooks/alertmanager", json=bad, headers=bearer()).status_code == 400
            )
        metrics = client.get("/metrics").text
        listed = client.get("/correlations", headers=bearer()).text
        with client.app.state.db.connection() as conn:
            stored = "\n".join(conn.iterdump())
    assert len(lab.annotations) == 2
    assert "[REDACTED" in stored
    outputs = {
        "log": json.dumps(log_lines()),
        "database": stored,
        "grafana": json.dumps(lab.annotations),
        "metrics": metrics,
        "api": listed,
    }
    leaks = [
        (where, kind)
        for where, text in outputs.items()
        for kind, (_, secret) in PLANTED.items()
        if secret in text
    ]
    assert leaks == []


def test_the_series_reach_back_far_enough():
    """90 min to onset, 90 more to a deploy, and the 30 min of baseline before its effect."""
    from app.collect import series_reach
    from app.ranker import DEFAULT_CONFIG

    onset = OnsetConfig()
    lead = onset.effect_before + onset.bridge + onset.baseline
    assert series_reach(DEFAULT_CONFIG) == onset.lookback + DEFAULT_CONFIG.lookback + lead


def test_the_app_writes_no_annotation_without_a_url(settings, monkeypatch):
    base = "http://grafana.monitoring"
    made = []
    monkeypatch.setattr(main, "Grafana", lambda *args: made.append(args))
    create_app(settings, checks={})
    assert made == []
    named = dataclasses.replace(settings, grafana_url=base, grafana_user="u", grafana_password="p")
    create_app(named, checks={})
    assert made == [(base, "u", "p")]
