"""Scores a folder of saved Failure Lab runs, offline (T227, FR-014).

Each scenario is up to three files with the same name:

  NAME.label.json    the label, written before the run (optional)
  NAME.json          the evidence bundle that `capture` saved
  NAME.verdict.json  what the live service said: GET /correlations/{verdict_id} (optional)

The live answer is the one that is scored, because it is what somebody got during the incident. A
replay that says something else is listed. Without a live answer the replay is scored, and that is
listed too: it has no latency, and it cannot show that the live service failed to answer.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import bundle
from app.correlate import evaluate, incident_id, verdict_record
from app.db import summary
from app.evaluate import Run, ScoringError, score, to_markdown
from app.ranker import ranker_config_hash

LABEL, VERDICT = ".label.json", ".verdict.json"


@dataclass(frozen=True)
class _Scenario:
    run: Run
    replayed: dict[str, Any] | None
    has_live: bool

    @property
    def scenario_id(self) -> str:
        return self.run.label["scenario_id"]


def replay(saved: bundle.Bundle) -> dict[str, Any] | None:
    """The verdict on a saved bundle, as GET /correlations/{verdict_id} shows one. None without an
    alert.

    What a live verdict takes from the clock or at random comes from the bundle here, so that the
    same bundle always gives the same bytes: the id is made from the incident's, `created_at` is
    when the bundle was captured, and `latency_ms` is 0.
    """
    alert = saved.evidence.alert
    if alert is None:
        return None
    record = verdict_record(
        alert,
        evaluate(saved.evidence),
        verdict_id=f"replay-{incident_id(alert)[:32]}",
        config_hash=ranker_config_hash(),
        latency_ms=0,
        created_at=saved.captured_at,
    )
    return summary(record) | {"candidates": record["candidates"]}


def score_folders(folders: Sequence[Path], expected_hash: str | None) -> dict[str, Any]:
    """The scorecard, with `answers`: where the scored answers came from."""
    scenarios = [_load(path) for folder in folders for path in _bundles(folder)]
    this_code = ranker_config_hash()
    if expected_hash is None:
        if any(s.run.label["split"] == "held_out" for s in scenarios):
            raise ScoringError("held-out runs need --expected-hash, the hash of the freeze")
        expected_hash = this_code
    if expected_hash != this_code:
        raise ScoringError(
            f"this code is not the frozen one: its ranker_config_hash is {this_code}"
        )
    scorecard = score([s.run for s in scenarios], expected_hash=expected_hash)
    scenarios.sort(key=lambda s: s.scenario_id)
    return scorecard | {
        "answers": {
            "live": sum(s.has_live for s in scenarios),
            "replay_only": [s.scenario_id for s in scenarios if s.replayed and not s.has_live],
            "replay_differs": [
                {
                    "scenario_id": s.scenario_id,
                    "live": _said(s.run.verdict),
                    "replay": _said(s.replayed),
                }
                for s in scenarios
                if s.has_live and _said(s.run.verdict) != _said(s.replayed)
            ],
        }
    }


def markdown(scorecard: dict[str, Any]) -> str:
    answers = scorecard["answers"]
    lines = [
        "## Where the answers came from",
        "",
        f"Scored as the live service gave them: {answers['live']}.",
    ]
    if answers["replay_only"]:
        names = ", ".join(answers["replay_only"])
        lines += ["", f"No live verdict was saved, so the replay was scored: {names}."]
    for one in answers["replay_differs"]:
        lines += [
            "",
            f"The replay differs for {one['scenario_id']}: live {_text(one['live'])}, "
            f"replay {_text(one['replay'])}. The live answer was scored.",
        ]
    return to_markdown(scorecard) + "\n" + "\n".join(lines) + "\n"


# --- Reading ---


def _bundles(folder: Path) -> list[Path]:
    """Every scenario of the folder. One without its bundle is refused, never left out."""
    files = sorted(folder.iterdir())
    bundles = [f for f in files if f.suffix == ".json" and not f.name.endswith((LABEL, VERDICT))]
    names = {path.stem for path in bundles}
    for path in files:
        for ending in (LABEL, VERDICT):
            if path.name.endswith(ending) and path.name.removesuffix(ending) not in names:
                raise ScoringError(f"{path}: this scenario has no evidence bundle")
    if not bundles:
        raise ScoringError(f"{folder}: there is no evidence bundle here")
    return bundles


def _load(path: Path) -> _Scenario:
    body = bundle.read_json(path)
    try:
        saved = bundle.parse(body)
    except bundle.BundleError as exc:
        raise bundle.BundleError(f"{path}: {exc}") from exc
    replayed = replay(saved)
    live_path = path.with_name(path.stem + VERDICT)
    has_live = live_path.exists()
    run = Run(
        label=body["label"],
        alert=body["alert"],
        change_events=body["change_events"],
        verdict=_live(live_path, saved) if has_live else replayed,
        replayed=not has_live,
    )
    return _Scenario(run, replayed, has_live)


def _live(path: Path, saved: bundle.Bundle) -> dict[str, Any]:
    verdict = bundle.read_json(path)
    if not isinstance(verdict, dict):
        raise ScoringError(f"{path}: not a verdict")
    alert = saved.evidence.alert
    if alert is not None and verdict.get("incident_id") != incident_id(alert):
        raise ScoringError(f"{path}: this verdict is not about the alert in the bundle")
    return verdict


# --- Comparing ---


def _said(verdict: dict[str, Any] | None) -> dict[str, Any]:
    names = ("verdict", "top_suspect_service", "top_suspect_version", "top_score")
    return {name: (verdict or {}).get(name) for name in names}


def _text(said: dict[str, Any]) -> str:
    if said["top_suspect_service"] is None:
        return str(said["verdict"])
    return f"{said['verdict']} ({said['top_suspect_service']} {said['top_suspect_version']})"
