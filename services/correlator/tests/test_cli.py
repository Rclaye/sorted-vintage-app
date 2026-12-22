"""T216: `mine-once` replays a saved log file through the service's own miner, offline."""

import json
import os
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.cli import main
from app.miner import to_ns
from tests.test_redact import PLANTED

NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
A, B = "aaaaaaaaaaaa", "bbbbbbbbbbbb"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a network call")

    monkeypatch.setattr(socket, "socket", refuse)


def write(path: Path, rows: list[dict]) -> str:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return str(path)


def log(minute: float, message: str, level="ERROR", env="sv-dev") -> dict:
    return {
        "ts_ns": to_ns(NOON + timedelta(minutes=minute)),
        "labels": {"namespace": env, "service": "payments"},
        "raw": json.dumps({"level": level, "message": message}),
    }


def fields(version: str) -> dict:
    return {"env": "sv-dev", "service": "payments", "version": version, "revision": version[:7]}


@pytest.fixture
def files(tmp_path) -> list[str]:
    rows = [log(m, "tick", "INFO") for m in range(200)]
    rows += [log(m, "slow answer") for m in range(0, 99, 20)]
    rows += [log(110 + n / 10, f"slow answer {n}"[:11]) for n in range(200)]
    rows += [log(150 + n, f"order {n} failed for good") for n in range(3)]
    at = NOON + timedelta(minutes=100)
    saved = {"ts_ns": to_ns(NOON), "labels": {}, "raw": json.dumps(fields(A) | {"app": "p"})}
    row = fields(B) | {"app_name": "p", "deployed_at": at.isoformat()}
    return [
        "mine-once",
        *("--input", write(tmp_path / "logs.jsonl", rows[::-1])),  # in any order
        *("--changes", write(tmp_path / "changes.jsonl", [saved, row])),
    ]


def run(capsys, *args: str) -> dict:
    assert main(list(args)) == 0
    return json.loads(capsys.readouterr().out)


def test_a_replay_finds_the_new_and_the_spiking_template(files, capsys):
    result = run(capsys, *files)
    assert result["lines_mined"] == 408
    assert (result["templates_new"], result["templates_spiking"]) == (1, 1)
    found = {(t["template_text"], t["version"]): t for t in result["templates"]}
    assert found["order <*> failed for good", B]["status"] == "new"
    assert found["order <*> failed for good", B]["line_count"] == 3
    assert found["slow answer", A]["status"] == "known"
    assert found["slow answer", B]["status"] == "spiking"


def test_the_same_input_gives_the_same_bytes(files):
    command = [sys.executable, "-m", "app.cli", *files]
    outputs = [
        subprocess.run(  # noqa: S603
            command,
            cwd=Path(__file__).parent.parent,
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            check=True,
        )
        for seed in ("1", "2")
    ]
    assert outputs[0].stdout == outputs[1].stdout
    assert json.loads(outputs[0].stdout)["lines_mined"] == 408
    assert outputs[0].stderr == b""


def test_a_kept_database_does_not_count_lines_twice(files, tmp_path, capsys):
    db = ("--db", str(tmp_path / "kept.db"))
    first = run(capsys, *files, *db)
    second = run(capsys, *files, *db)
    assert second["lines_mined"] == 0
    assert second["templates"] == first["templates"]


def test_learn_minutes(tmp_path, capsys):
    logs = write(tmp_path / "logs.jsonl", [log(0, "a b"), log(5, "c d"), log(20, "e f")])
    counts = [
        run(capsys, "mine-once", "--input", logs, "--learn-minutes", n)["templates_new"]
        for n in ("0", "10", "60")
    ]
    assert counts == [3, 1, 0]


def test_each_namespace_is_mined(tmp_path, capsys):
    logs = write(tmp_path / "logs.jsonl", [log(5, "a"), log(0, "a", env="sv-prod")])
    result = run(capsys, "mine-once", "--input", logs)
    assert [t["env"] for t in result["templates"]] == ["sv-dev", "sv-prod"]


def test_no_planted_secret_is_printed(tmp_path, capsys):
    logs = write(tmp_path / "logs.jsonl", [log(0, text) for text, _ in PLANTED.values()])
    assert main(["mine-once", "--input", logs]) == 0
    out, err = capsys.readouterr()
    assert [kind for kind, (_, secret) in PLANTED.items() if secret in out + err] == []


@pytest.mark.parametrize(
    "bad", ["not json", "[]", '{"ts_ns": 1}', '{"ts_ns": "1", "labels": {}, "raw": "x"}']
)
def test_a_bad_line_is_named_but_not_quoted(tmp_path, capsys, bad):
    path = tmp_path / "logs.jsonl"
    path.write_text(json.dumps(log(0, "fine")) + "\n" + bad + "\n")
    assert main(["mine-once", "--input", str(path)]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == f"error: {path}, line 2: not usable\n"


def test_a_missing_file_is_an_error(tmp_path, capsys):
    assert main(["mine-once", "--input", str(tmp_path / "none")]) == 2
    assert "none" in capsys.readouterr().err
