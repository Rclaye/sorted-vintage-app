"""T223: the verdict on a saved bundle, with nothing but the bundle."""

import dataclasses
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import bundle, cli
from app.bundle import Bundle
from app.correlate import evaluate
from tests.test_bundle import LABEL, NOON, change, evidence  # noqa: F401  (a fixture)

SERVICE = Path(__file__).parent.parent

# The fields of the API contract.
SUMMARY = {
    "verdict_id": str,
    "incident_id": str,
    "alert_name": str,
    "env": str,
    "journey": (str, type(None)),
    "severity": str,
    "status": str,
    "verdict": str,
    "onset_at": str,
    "onset_source": str,
    "topology_source": str,
    "abstention_threshold": float,
    "ranker_config_hash": str,
    "top_suspect_service": (str, type(None)),
    "top_suspect_version": (str, type(None)),
    "top_score": (float, type(None)),
    "latency_ms": int,
    "created_at": str,
}
CANDIDATE = {
    "rank": int,
    "event_id": str,
    "service": str,
    "version": str,
    "revision": str,
    "change_type": str,
    "deployed_at": str,
    "post_onset": bool,
    "total_score": float,
    "score_time": float,
    "score_graph": float,
    "score_logs": float,
    "new_error_templates": int,
    "spiking_templates": int,
    "reasons": list,
}


def has_shape(found: dict, shape: dict) -> None:
    assert set(found) == set(shape)
    assert [k for k, kind in shape.items() if not isinstance(found[k], kind)] == []


@pytest.fixture
def saved(evidence, tmp_path) -> Path:  # noqa: F811
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle.to_json(Bundle(LABEL, NOON, evidence))))
    return path


def correlate(capsys, path, *extra) -> dict:
    assert cli.main(["correlate", "--input", str(path), *map(str, extra)]) == 0
    return json.loads(capsys.readouterr().out)


def test_the_verdict(saved, capsys):
    found = correlate(capsys, saved)
    has_shape({k: v for k, v in found.items() if k != "candidates"}, SUMMARY)
    assert (found["verdict"], found["top_suspect_service"]) == ("correlated", "payments")
    assert found["top_suspect_version"] == "b" * 40
    for candidate in found["candidates"]:
        has_shape(candidate, CANDIDATE)
    # Nothing from the clock or at random.
    assert (found["latency_ms"], found["created_at"]) == (0, "2026-12-22T12:00:00.000000Z")
    assert found["verdict_id"] == f"replay-{found['incident_id'][:32]}"


def test_the_same_bytes_in_every_process_without_a_network(saved, tmp_path):
    """Each in its own process, with its own hash seed, time zone and folder. Any use of a socket or
    of the clock ends it."""
    script = """
import datetime, runpy, socket, sys, time
def refused(*args, **kwargs):
    raise SystemExit("not allowed in a replay")
class NoClock(datetime.datetime):
    now = utcnow = today = refused
import app.cli
socket.socket.connect = socket.getaddrinfo = refused
for name, module in list(sys.modules.items()):
    if name.startswith("app.") and hasattr(module, "datetime"):
        module.datetime = NoClock
time.time = time.time_ns = refused
sys.exit(app.cli.main(["correlate", "--input", sys.argv[1]]))
"""
    outputs = []
    for seed, zone in (("0", "UTC"), ("1", "Asia/Tokyo"), ("2", "America/New_York")):
        env = os.environ | {"PYTHONHASHSEED": seed, "TZ": zone, "PYTHONPATH": str(SERVICE)}
        started = time.monotonic()
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script, str(saved)],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            check=False,
        )
        assert time.monotonic() - started < 5
        assert done.returncode == 0, done.stderr.decode()
        outputs.append(done.stdout)
    assert json.loads(outputs[0])["verdict"] == "correlated"
    assert len(set(outputs)) == 1


def test_the_order_in_the_file_does_not_matter(saved, capsys):
    first = correlate(capsys, saved)
    body = json.loads(saved.read_text())
    for name in ("change_events", "topology_edges", "log_templates"):
        body[name].reverse()
    body["service_red_series"] = dict(reversed(body["service_red_series"].items()))
    saved.write_text(json.dumps(body))
    assert correlate(capsys, saved) == first


def test_no_socket_is_opened(saved, capsys, monkeypatch):
    monkeypatch.setattr(socket, "socket", lambda *_a, **_k: pytest.fail("a socket was opened"))
    correlate(capsys, saved)


def test_no_alert(saved, capsys):
    body = json.loads(saved.read_text()) | {"alert": None}
    saved.write_text(json.dumps(body))
    found = correlate(capsys, saved)
    assert (found["verdict"], found["candidates"]) == ("no_alert", [])
    assert set(found) == {*SUMMARY, "candidates"}


@pytest.mark.parametrize("text", ["", "{}", '{"schema_version": "a-private-thing"}'])
def test_a_file_that_is_not_a_bundle(tmp_path, capsys, text):
    path = tmp_path / "bad.json"
    path.write_text(text)
    assert cli.main(["correlate", "--input", str(path)]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("error: ")
    assert "a-private-thing" not in err


def test_a_file_that_is_not_there(tmp_path, capsys):
    assert cli.main(["correlate", "--input", str(tmp_path / "none.json")]) == 2
    assert capsys.readouterr().err.startswith("error: ")


def test_evaluate_does_not_change_its_evidence(evidence):  # noqa: F811
    before = json.dumps(bundle.to_json(Bundle(LABEL, NOON, evidence)))
    first = evaluate(evidence)
    second = evaluate(evidence)
    assert first == second
    assert json.dumps(bundle.to_json(Bundle(LABEL, NOON, evidence))) == before


# --- --git-repo ---


def git(repo: Path, *args: str) -> str:
    who = ["-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    command = ["git", *who, *args]
    done = subprocess.run(command, cwd=repo, env=env, capture_output=True, check=True)  # noqa: S603
    return done.stdout.decode().strip()


@pytest.fixture
def repo(tmp_path) -> tuple[Path, str]:
    path = tmp_path / "clone"
    path.mkdir()
    git(path, "init", "-q")
    for name in ("a", "b with space", "c\nd"):
        (path / name).write_text("x")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "fix: round prices; $(touch pwned)\n\nMore.")
    return path, git(path, "rev-parse", "HEAD")


def with_change(evidence, version: str, tmp_path) -> Path:  # noqa: F811
    changes = (change(-20, "payments", version), *evidence.changes[1:])
    found = dataclasses.replace(evidence, changes=changes)
    path = tmp_path / "with-commit.json"
    path.write_text(json.dumps(bundle.to_json(Bundle(LABEL, NOON, found))))
    return path


def test_commits_of_a_local_clone(evidence, repo, tmp_path, capsys):  # noqa: F811
    folder, commit = repo
    path = with_change(evidence, commit, tmp_path)
    plain = correlate(capsys, path)
    before = {p: p.stat().st_mtime_ns for p in folder.rglob("*")}
    found = correlate(capsys, path, "--git-repo", folder)
    assert {p: p.stat().st_mtime_ns for p in folder.rglob("*")} == before

    entry = {"commit": commit, "subject": "fix: round prices; $(touch pwned)", "changed_files": 3}
    [payments] = [c for c in found["candidates"] if c["service"] == "payments"]
    assert payments["commits"] == [
        {"matched": "version"} | entry,
        {"matched": "revision"} | entry,
    ]
    # The rest is as it was without the clone: no score changes.
    for candidate in found["candidates"]:
        candidate.pop("commits")
    assert found == plain


@pytest.mark.parametrize("version", ["--output=pwned", "HEAD", "$(touch pwned)", "f" * 40])
def test_only_a_commit_id_reaches_git(evidence, repo, tmp_path, capsys, version):  # noqa: F811
    folder, _ = repo
    path = with_change(evidence, version, tmp_path)
    found = correlate(capsys, path, "--git-repo", folder)
    assert [c["commits"] for c in found["candidates"]] == [[], []]
    assert not list(tmp_path.rglob("pwned"))


def test_a_folder_that_is_not_a_clone(saved, tmp_path, capsys):
    folder = tmp_path / "plain"
    folder.mkdir()
    args = ["correlate", "--input", str(saved), "--git-repo", str(folder)]
    assert cli.main(args) == 2
    assert "not a git repository" in capsys.readouterr().err
