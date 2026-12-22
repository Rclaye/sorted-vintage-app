"""T236: one incident of the fake lab is saved, and judged again from the file alone."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import bundle, cli
from app.db import Database
from app.miner import Miner, checkpoint_key, to_ns
from app.sources import LogLine
from tests import lab as stories
from tests.lab import BAD, ENV, OLD, Lab
from tests.test_api import build, detail, send
from tests.test_bundle import LABEL
from tests.test_redact import PLANTED

SECRET = PLANTED["secret key"][0]
ALERT = "CheckoutAvailabilityFastBurn"
STORIES = [
    stories.bad_release,
    stories.bad_release_before_onset_distraction,
    stories.no_deploy,
    stories.innocent_deploy,
    stories.rollback,
]


@pytest.fixture
def lab() -> Lab:
    """The notice comes late enough that the service has read the logs up to the alert."""
    return Lab(age_s=180)


@pytest.fixture
def files(tmp_path):
    label = tmp_path / "label.json"
    label.write_text(json.dumps(LABEL))
    return label, tmp_path / "bundle.json"


@pytest.fixture
def capture(settings, files, monkeypatch, capsys):
    """Runs the command against the lab. Returns its exit code, and what it said."""

    def run(lab: Lab, *extra: str, alert: str | None = ALERT) -> tuple[int, str]:
        label, output = files
        monkeypatch.setattr(cli, "Prometheus", lambda _url: lab.prometheus())
        args = ["capture", "--label", str(label), "--env", ENV, "--output", str(output)]
        args += ["--db", settings.db_path, "--prometheus-url", "http://prometheus:9090"]
        if alert:
            args += ["--alert-name", alert, "--starts-at", lab.alert()["startsAt"]]
        code = cli.main([*args, *extra])
        out, err = capsys.readouterr()
        return code, out if code == 0 else err

    return run


def replay(path, capsys) -> dict:
    assert cli.main(["correlate", "--input", str(path)]) == 0
    return json.loads(capsys.readouterr().out)


def mine_rest(settings, lab: Lab, until: float = 0) -> None:
    """What the service's loop does once the lines are old enough."""
    db = Database(settings.db_path)
    seen_ns = db.checkpoint(checkpoint_key(ENV))
    lines = [
        LogLine(to_ns(t), {"service": service, "namespace": ENV}, raw)
        for t, service, raw in sorted(lab.logs)
        if seen_ns < to_ns(t) <= to_ns(lab.at(until))
    ]
    Miner(db).mine_page(ENV, lines, to_ns(lab.at(until)), lab.at(until))


def history(settings, lab: Lab) -> None:
    db = Database(settings.db_path)
    db.migrate()
    lab.mine_history(db, until=0)


# Takes nothing from the evidence: made at random, or from the clock.
OWN = ("verdict_id", "latency_ms", "created_at")


@pytest.mark.parametrize("name", [ALERT, "CheckoutLatencySlowBurn", "BrowseAvailabilityFastBurn"])
@pytest.mark.parametrize("story", STORIES)
def test_the_saved_bundle_gives_the_live_verdict(
    settings, lab, capture, files, capsys, story, name
):
    story(lab)
    with TestClient(build(settings, lab)) as client:
        [verdict] = send(client, lab.alert(name))
        live = detail(client, verdict)
    code, said = capture(lab, alert=name)
    assert code == 0, said
    replayed = replay(files[1], capsys)
    # Everything: the verdict, the onset, each candidate with its scores and its reasons.
    assert {k: v for k, v in replayed.items() if k not in OWN} == {
        k: v for k, v in live.items() if k not in OWN
    }
    assert replayed["verdict"] != "degraded"


@pytest.mark.parametrize("story", STORIES)
def test_lines_that_were_mined_after_the_live_verdict_change_no_verdict(
    settings, capture, files, capsys, story
):
    lab = Lab()  # the notice comes after 40 s: the last lines before the alert are not read yet
    story(lab)
    with TestClient(build(settings, lab)) as client:
        [verdict] = send(client, lab.alert())
        live = detail(client, verdict)
    code, said = capture(lab)
    assert code == 2
    assert "try again once the service has read up to" in said
    assert not files[1].exists()

    mine_rest(settings, lab)
    code, said = capture(lab)
    assert code == 0, said
    replayed = replay(files[1], capsys)
    for name in ("verdict", "onset_at", "top_suspect_service", "top_suspect_version", "top_score"):
        assert replayed[name] == live[name]
    scores = ("event_id", "rank", "total_score", "score_time", "score_graph", "score_logs")
    assert [[c[n] for n in scores] for c in replayed["candidates"]] == [
        [c[n] for n in scores] for c in live["candidates"]
    ]


def test_a_run_without_an_alert(settings, lab, capture, files, capsys):
    stories.bad_release(lab)
    history(settings, lab)
    label = LABEL | {"expected_alert": None, "expected_verdict": "no_correlated_change"}
    label |= dict.fromkeys(name for name in LABEL if name.startswith("expected_c"))
    label["fault_reverted_at"] = lab.at(-2).isoformat()
    files[0].write_text(json.dumps(label))
    code, said = capture(lab, alert=None)
    assert code == 0, said
    assert json.loads(said)["until"] == bundle.utc_text(lab.at(-2))
    body = json.loads(files[1].read_text())
    assert body["alert"] is None
    assert body["change_events"]
    assert body["service_red_series"]
    assert replay(files[1], capsys)["verdict"] == "no_alert"


def test_what_is_saved(settings, lab, capture, files):
    stories.bad_release(lab)
    history(settings, lab)
    code, said = capture(lab)
    assert code == 0, said
    body = json.loads(files[1].read_text())
    assert body["label"] == LABEL
    assert (body["alert"]["env"], body["alert"]["journey"]) == (ENV, "checkout")
    services = ("bff", "listings", "notifications", "orders", "payments")
    assert set(body["service_red_series"]) == {
        f"{service}:{kind}" for service in services for kind in ("error_ratio", "p95_s")
    }
    assert {e["source"] for e in body["topology_edges"]} == {bundle.STATIC, bundle.RUNTIME}
    [new] = [t for t in body["log_templates"] if t["status"] == "new"]
    assert (new["service"], new["version"]) == ("payments", BAD)
    # Far enough back for a deploy 90 min before an onset 90 min before the alert, and its baseline.
    first = body["service_red_series"]["payments:error_ratio"][0][0]
    assert first <= lab.at(-90 - 90 - 30).timestamp()


def test_a_spike_has_its_beginning_in_the_bundle(settings, lab, capture, files):
    for minute in range(-300, -20, 10):
        lab.log(minute, "payments", "the bank is slow")
    lab.deploy(-20, "payments", BAD)
    lab.fault(-18, new_errors=False)
    for n in range(17 * 6):
        lab.log(-17 + n / 6, "payments", "the bank is slow")
    history(settings, lab)
    code, said = capture(lab)
    assert code == 0, said
    templates = json.loads(files[1].read_text())["log_templates"]
    [spike] = [t for t in templates if t["status"] == "spiking"]
    began_at = datetime.fromisoformat(spike["spike_began_at"])
    assert lab.at(-20) <= began_at <= lab.at(-14)


# --- When it saves nothing ---


def test_an_existing_file_is_never_overwritten(settings, lab, capture, files):
    history(settings, lab)
    files[1].write_text("mine")
    code, said = capture(lab)
    assert (code, files[1].read_text()) == (2, "mine")
    assert "never overwritten" in said


@pytest.mark.parametrize("broken", ["slo:", "histogram_quantile", "service_graph"])
def test_evidence_that_cannot_be_read(settings, lab, capture, files, broken):
    history(settings, lab)
    lab.trouble = lambda request: 503 if broken in request.url.params["query"] else None
    code, said = capture(lab)
    assert (code, files[1].exists()) == (2, False)
    assert "not everything could be read" in said


def test_a_secret_in_the_state_file(settings, lab, capture, files):
    """In a field that nothing redacts: the file is refused, and the secret is not shown."""
    stories.bad_release(lab)
    history(settings, lab)
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute("UPDATE change_events SET app_name = ?", (SECRET,))
    code, said = capture(lab)
    assert (code, files[1].exists()) == (2, False)
    assert SECRET not in said


def test_a_secret_in_the_label(settings, lab, capture, files):
    history(settings, lab)
    files[0].write_text(json.dumps(LABEL | {"rubric": f"see {SECRET} for more"}))
    code, said = capture(lab)
    assert (code, files[1].exists()) == (2, False)
    assert SECRET not in said


def test_a_template_is_redacted_once_more(settings, lab, capture, files):
    stories.bad_release(lab)
    history(settings, lab)
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute("UPDATE log_templates SET template_text = ?", (f"failed: {SECRET}",))
    code, said = capture(lab)
    assert code == 0, said
    assert SECRET not in files[1].read_text()
    assert json.loads(files[1].read_text())["log_templates"]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--db", "nowhere.db"], "not a state file"),
        (["--starts-at", "2999-01-01T00:00:00Z"], "in the future"),
        (["--prometheus-url", ""], "not everything could be read"),
    ],
)
def test_arguments_that_cannot_be_used(settings, lab, capture, files, monkeypatch, extra, message):
    history(settings, lab)
    if extra[-1] == "":
        monkeypatch.setattr(Lab, "prometheus", lambda _lab: pytest.fail("no address was given"))
    code, said = capture(lab, *extra)
    assert (code, files[1].exists()) == (2, False)
    assert message in said


def test_half_an_alert(settings, lab, capture, files):
    history(settings, lab)
    code, said = capture(lab, "--alert-name", ALERT, alert=None)
    assert (code, files[1].exists()) == (2, False)
    assert "neither if no alert fired" in said


def test_a_label_that_the_contract_does_not_allow(settings, lab, capture, files):
    history(settings, lab)
    files[0].write_text(json.dumps(LABEL | {"split": "both"}))
    code, said = capture(lab)
    assert (code, files[1].exists()) == (2, False)
    assert "label.split" in said


def test_a_state_file_of_the_schema_before(settings, lab, capture, files):
    history(settings, lab)
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute("PRAGMA user_version = 1")
    before = Path(settings.db_path).read_bytes()
    code, said = capture(lab)
    assert (code, files[1].exists()) == (2, False)
    assert "not a state file" in said
    assert Path(settings.db_path).read_bytes() == before


def test_the_state_file_is_left_as_it_is(settings, lab, capture, files):
    stories.bad_release(lab)
    history(settings, lab)
    with sqlite3.connect(settings.db_path) as conn:
        before = list(conn.iterdump())
    assert capture(lab)[0] == 0
    with sqlite3.connect(settings.db_path) as conn:
        assert list(conn.iterdump()) == before
    assert {r.method for r in lab.requests} == {"GET"}


def test_a_database_opened_read_only_cannot_be_written(settings, lab):
    history(settings, lab)
    db = Database(settings.db_path, read_only=True)
    with pytest.raises(sqlite3.OperationalError), db.connection() as conn:
        conn.execute("DELETE FROM change_events")


def test_the_bundle_is_the_same_whoever_reads_it_later(settings, lab, capture, files):
    """A later release or line does not get into the evidence of an earlier alert."""
    stories.bad_release(lab)
    history(settings, lab)
    assert capture(lab)[0] == 0
    first = json.loads(files[1].read_text())
    files[1].unlink()

    db = Database(settings.db_path)
    lab.deploy(1, "orders", OLD, revision="e" * 7)
    lab.mine_history(db, until=1)
    assert capture(lab)[0] == 0
    second = json.loads(files[1].read_text())
    for name in ("alert", "change_events", "sli_series", "service_red_series", "topology_edges"):
        assert second[name] == first[name]
    assert datetime.fromisoformat(second["captured_at"]) <= datetime.now(UTC) + timedelta(seconds=1)
