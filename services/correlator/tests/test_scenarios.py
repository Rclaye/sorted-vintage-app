"""T227: the `score` command on folders of saved runs."""

import copy
import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import bundle, cli
from app.bundle import Bundle
from app.ranker import ranker_config_hash
from tests.test_bundle import LABEL, NOON, evidence  # noqa: F401  (a fixture)

SERVICE = Path(__file__).parent.parent
FROZEN = ranker_config_hash()


@pytest.fixture
def folder(tmp_path) -> Path:
    path = tmp_path / "runs"
    path.mkdir()
    return path


@pytest.fixture
def save(folder, evidence, capsys):  # noqa: F811
    """Saves a run as `capture` does. Returns what `correlate` says about it."""

    def run(name: str, alert=True, **label) -> dict:
        body = LABEL | {"scenario_id": name, "split": "held_out"} | label
        found = evidence if alert else dataclasses.replace(evidence, alert=None)
        path = folder / f"{name}.json"
        path.write_text(json.dumps(bundle.to_json(Bundle(body, NOON, found))))
        assert cli.main(["correlate", "--input", str(path)]) == 0
        return json.loads(capsys.readouterr().out)

    return run


def live(folder: Path, name: str, said: dict, **changes) -> None:
    saved = copy.deepcopy(said) | {"verdict_id": "live-1", "latency_ms": 1234} | changes
    (folder / f"{name}.verdict.json").write_text(json.dumps(saved))


@pytest.fixture
def score(folder, capsys):
    def run(*extra: str, expected: str | None = FROZEN, folders=()) -> tuple[int, str]:
        args = ["score", "--scenarios", *map(str, folders or [folder])]
        args += ["--expected-hash", expected] if expected else []
        code = cli.main([*args, *extra])
        out, err = capsys.readouterr()
        assert (out == "") == (code != 0)
        return code, out if code == 0 else err

    return run


def scored(answer: tuple[int, str]) -> dict:
    assert answer[0] == 0, answer[1]
    return json.loads(answer[1])


def test_a_replay_is_scored_without_a_latency(save, score):
    """A replay's latency_ms is always 0, which must never be published as a measured one."""
    said = save("run-1")
    assert said["verdict"] == "correlated"
    card = scored(score())
    assert card["held_out"]["correlator"]["top_1"] == {"k": 1, "n": 1, "value": 1.0}
    assert card["held_out"]["latency_ms"] == {"n": 0, "p50": None, "p95": None}
    assert card["answers"] == {"live": 0, "replay_only": ["run-1"], "replay_differs": []}


def test_the_live_latency_is_used(folder, save, score):
    live(folder, "run-1", save("run-1"))
    card = scored(score())
    assert card["held_out"]["latency_ms"] == {"n": 1, "p50": 1234, "p95": 1234}
    assert card["answers"] == {"live": 1, "replay_only": [], "replay_differs": []}


def test_a_live_failure_is_a_miss_even_if_the_replay_is_right(folder, save, score):
    nothing = {"top_suspect_service": None, "top_suspect_version": None, "top_score": None}
    live(folder, "run-1", save("run-1"), verdict="degraded", candidates=[], **nothing)
    card = scored(score())
    assert card["held_out"]["correlator"]["top_1"]["k"] == 0
    assert [miss["kind"] for miss in card["held_out"]["misses"]] == ["degraded"]
    [difference] = card["answers"]["replay_differs"]
    assert difference["scenario_id"] == "run-1"
    assert difference["live"]["verdict"] == "degraded"
    assert difference["replay"]["verdict"] == "correlated"


def test_markdown_says_the_same(folder, save, score):
    live(folder, "run-1", save("run-1"), verdict="no_correlated_change", top_suspect_service=None)
    save("run-2")
    code, text = score("--markdown")
    assert code == 0
    assert "# Change correlation scorecard" in text
    assert "1 of 2 (50.0%)" in text
    assert "Scored as the live service gave them: 1." in text
    assert "the replay was scored: run-2." in text
    assert "The replay differs for run-1: live no_correlated_change, replay correlated (" in text


def test_a_run_without_an_alert(save, score):
    label = {"category": "benign_deploy_no_alert", "expected_verdict": "no_alert"}
    label |= {"expected_alert": None, "expected_culprit_service": None}
    label |= {"expected_culprit_version": None, "expected_change_type": None}
    save("quiet", alert=False, **label)
    card = scored(score())
    assert card["held_out"]["correlator"]["correct_silence"] == {"k": 1, "n": 1, "value": 1.0}
    assert card["answers"] == {"live": 0, "replay_only": [], "replay_differs": []}


def test_an_alert_that_did_not_fire_stays_in_the_count(save, score):
    save("silent", alert=False)
    card = scored(score())
    assert card["held_out"]["correlator"]["top_1"] == {"k": 0, "n": 1, "value": 0.0}
    assert [miss["kind"] for miss in card["held_out"]["misses"]] == ["alert_not_fired"]


def test_several_folders(folder, save, score, tmp_path):
    save("run-1")
    other = tmp_path / "tuning"
    other.mkdir()
    save("run-2", split="tuning")
    (folder / "run-2.json").rename(other / "run-2.json")
    card = scored(score(folders=[other, folder]))
    assert (card["held_out"]["runs"]["total"], card["tuning"]["runs"]["total"]) == (1, 1)
    assert card == scored(score(folders=[folder, other]))


def test_tuning_runs_need_no_expected_hash(save, score):
    save("run-1", split="tuning")
    assert scored(score(expected=None))["expected_ranker_config_hash"] == FROZEN


def test_held_out_runs_need_the_hash_of_the_freeze(save, score):
    save("run-1")
    code, error = score(expected=None)
    assert code == 2
    assert "--expected-hash" in error


def test_code_that_is_not_the_frozen_one_is_refused(save, score):
    save("run-1")
    code, error = score(expected="0" * 64)
    assert code == 2
    assert f"this code is not the frozen one: its ranker_config_hash is {FROZEN}" in error


def test_a_live_verdict_of_other_code_is_refused(folder, save, score):
    live(folder, "run-1", save("run-1"), ranker_config_hash="0" * 64)
    code, error = score()
    assert code == 2
    assert "run-1: its ranker_config_hash is not the expected one" in error


def test_a_live_verdict_about_another_incident_is_refused(folder, save, score):
    live(folder, "run-1", save("run-1"), incident_id="f" * 64)
    code, error = score()
    assert code == 2
    assert "run-1.verdict.json: this verdict is not about the alert in the bundle" in error


@pytest.mark.parametrize("ending", ["label", "verdict"])
def test_a_scenario_without_its_bundle_is_never_left_out(folder, save, score, ending):
    save("run-1")
    (folder / f"run-2.{ending}.json").write_text(json.dumps(LABEL))
    code, error = score()
    assert code == 2
    assert f"run-2.{ending}.json: this scenario has no evidence bundle" in error


def test_a_label_beside_its_bundle_is_no_run_of_its_own(folder, save, score):
    save("run-1")
    (folder / "run-1.label.json").write_text(json.dumps(LABEL))
    assert scored(score())["held_out"]["runs"]["total"] == 1


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        ("run-1.json", "{}", "run-1.json: "),
        ("run-1.json", "{", "run-1.json: not JSON"),
        ("run-1.verdict.json", "[]", "run-1.verdict.json: not a verdict"),
    ],
)
def test_a_file_that_cannot_be_used_is_named(folder, save, score, name, text, message):
    save("run-1")
    (folder / name).write_text(text)
    code, error = score()
    assert code == 2
    assert message in error


def test_an_empty_or_missing_folder(folder, score, tmp_path):
    assert "there is no evidence bundle here" in score()[1]
    assert score(folders=[tmp_path / "nowhere"])[0] == 2


def test_the_same_bytes_in_every_process(folder, save):
    for name in ("b", "a", "c"):
        save(name)
    args = ["-m", "app.cli", "score", "--scenarios", str(folder), "--expected-hash", FROZEN]
    found = {
        subprocess.run(  # noqa: S603
            [sys.executable, *args],
            cwd=SERVICE,
            env=os.environ | {"PYTHONHASHSEED": seed, "TZ": zone},
            capture_output=True,
            check=True,
        ).stdout
        for seed, zone in [("1", "UTC"), ("2", "Asia/Tokyo")]
    }
    assert len(found) == 1
