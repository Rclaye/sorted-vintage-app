"""The scorecard of the Failure Lab runs: how often the right change was named (T227, FR-014).

Pure and deterministic: the same runs in any order give the same bytes. No I/O, no clock and no
randomness. The counting rules were fixed before any held-out run was scored. A run that cannot be
scored honestly is refused, never left out.
"""

import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

CORRELATED = "correlated"
NO_CHANGE = "no_correlated_change"
NO_ALERT = "no_alert"
DEGRADED = "degraded"

TUNING = "tuning"
HELD_OUT = "held_out"

# What the label of each category must expect.
CATEGORIES = {
    "direct_bad_image": CORRELATED,
    "downstream_bad_image": CORRELATED,
    "config_sync": CORRELATED,
    "multi_deploy_distraction": CORRELATED,
    "post_onset_rollback": CORRELATED,
    "non_change_no_deploy": NO_CHANGE,
    "non_change_with_prior_deploy": NO_CHANGE,
    "benign_deploy_no_alert": NO_ALERT,
}
CHANGE_TYPES = ("image_deploy", "config_sync", "rollback")

NAIVE_LOOKBACK = timedelta(minutes=90)
MIN_HELD_OUT_RUNS = 8
MIN_NON_CHANGE_RUNS = 2
TOP_1_PERCENT = 75
LISTED_CANDIDATES = 3
DECIMALS = 6

MET = "met"
NOT_MET = "not_met"
NOT_ENOUGH_RUNS = "not_enough_runs"
NOT_JUDGED = "not_judged"


class ScoringError(ValueError):
    """These runs cannot be scored. Names the scenario and the field, never a value."""


@dataclass(frozen=True)
class Run:
    """One Failure Lab run: three parts of its evidence bundle, and what the correlator said."""

    label: Mapping[str, Any]
    alert: Mapping[str, Any] | None
    change_events: Sequence[Mapping[str, Any]]
    # Shaped like VerdictDetail; None if nothing was evaluated.
    verdict: Mapping[str, Any] | None
    # The verdict of an offline replay. Its latency is not that of the live service: not counted.
    replayed: bool = False


@dataclass(frozen=True)
class _Answer:
    """What the correlator, or the naive baseline, said about one run."""

    verdict: str | None
    candidates: tuple[dict[str, Any], ...] = ()  # best first

    @property
    def suspect(self) -> dict[str, Any] | None:
        return self.candidates[0] if self.verdict == CORRELATED else None


@dataclass(frozen=True)
class _Case:
    """One checked run."""

    scenario_id: str
    split: str
    category: str
    expected: str
    culprit: dict[str, str | None]
    expected_alert: str | None
    alert_name: str | None
    correlator: _Answer
    naive: _Answer
    config_hash: str | None
    latency_ms: int | None

    @property
    def detected(self) -> bool:
        """The alert the label expects fired. Another alert in its place does not count."""
        return self.expected_alert is not None and self.alert_name == self.expected_alert


@dataclass(frozen=True)
class _Outcome:
    blamed: bool
    right: bool  # the right change was named
    in_top_2: bool
    miss: str | None  # None if the run went as the label expects


def score(runs: Iterable[Run], *, expected_hash: str) -> dict[str, Any]:
    """The scorecard as plain JSON data. expected_hash is the ranker_config_hash of the freeze."""
    cases = [_check(run) for run in runs]
    cases.sort(key=lambda case: case.scenario_id)
    for case, following in zip(cases, cases[1:], strict=False):
        if case.scenario_id == following.scenario_id:
            raise _refusal(case.scenario_id, "the scenario id is used by more than one run")
    held_out = [case for case in cases if case.split == HELD_OUT]
    tuning = [case for case in cases if case.split == TUNING]
    _check_freeze(held_out, expected_hash)
    section = _section(held_out)
    return {
        "expected_ranker_config_hash": expected_hash,
        "targets": _targets(section),
        "held_out": section,
        "tuning": _section(tuning),
    }


def to_json(scorecard: Mapping[str, Any]) -> str:
    return json.dumps(scorecard, indent=2, sort_keys=True, allow_nan=False) + "\n"


# --- Checks ---


def _refusal(scenario_id: str, problem: str) -> ScoringError:
    return ScoringError(f"scenario {scenario_id}: {problem}")


def _check(run: Run) -> _Case:
    label = run.label
    scenario_id = label.get("scenario_id")
    if not isinstance(scenario_id, str) or not re.fullmatch(r"[a-z0-9-]+", scenario_id):
        raise ScoringError("a run has no valid scenario_id")

    split = _one_of(scenario_id, label, "split", (TUNING, HELD_OUT))
    category = _one_of(scenario_id, label, "category", CATEGORIES)
    expected = _one_of(scenario_id, label, "expected_verdict", (CORRELATED, NO_CHANGE, NO_ALERT))
    if CATEGORIES[category] != expected:
        raise _refusal(scenario_id, "expected_verdict does not fit the category")
    if _time(scenario_id, label, "registered_at") > _time(scenario_id, label, "fault_started_at"):
        raise _refusal(scenario_id, "registered_at is later than fault_started_at")

    alert_name = None if run.alert is None else _text(scenario_id, run.alert, "alert_name")
    verdict = run.verdict
    return _Case(
        scenario_id=scenario_id,
        split=split,
        category=category,
        expected=expected,
        culprit=_culprit(scenario_id, label, expected),
        expected_alert=_expected_alert(scenario_id, label, expected),
        alert_name=alert_name,
        correlator=_Answer(None) if verdict is None else _answer(scenario_id, verdict),
        naive=_most_recent_deploy(scenario_id, run),
        config_hash=None if verdict is None else _text(scenario_id, verdict, "ranker_config_hash"),
        latency_ms=None
        if verdict is None or run.replayed
        else _whole(scenario_id, verdict, "latency_ms"),
    )


def _culprit(scenario_id: str, label: Mapping[str, Any], expected: str) -> dict[str, str | None]:
    names = {
        "service": "expected_culprit_service",
        "version": "expected_culprit_version",
        "change_type": "expected_change_type",
    }
    if expected != CORRELATED:
        for name in names.values():
            if label.get(name) is not None:
                raise _refusal(scenario_id, f"{name} is set, but no change is expected")
        return dict.fromkeys(names)
    change_type = None
    if label.get(names["change_type"]) is not None:
        change_type = _one_of(scenario_id, label, names["change_type"], CHANGE_TYPES)
    return {
        "service": _text(scenario_id, label, names["service"]),
        "version": _text(scenario_id, label, names["version"]),
        "change_type": change_type,
    }


def _expected_alert(scenario_id: str, label: Mapping[str, Any], expected: str) -> str | None:
    if expected != NO_ALERT:
        return _text(scenario_id, label, "expected_alert")
    if label.get("expected_alert") is not None:
        raise _refusal(scenario_id, "expected_alert is set, but expected_verdict is no_alert")
    return None


def _answer(scenario_id: str, verdict: Mapping[str, Any]) -> _Answer:
    kind = _one_of(scenario_id, verdict, "verdict", (CORRELATED, NO_CHANGE, DEGRADED))
    listed = verdict.get("candidates")
    if not isinstance(listed, list | tuple):
        raise _refusal(scenario_id, "candidates is missing or malformed")
    candidates = sorted((_candidate(scenario_id, c) for c in listed), key=lambda c: c["rank"])
    if [c["rank"] for c in candidates] != list(range(1, len(candidates) + 1)):
        raise _refusal(scenario_id, "the candidate ranks are not 1, 2, 3 and so on")
    if kind == CORRELATED:
        if not candidates:
            raise _refusal(scenario_id, "the verdict is correlated, but there is no candidate")
        for name in ("service", "version"):
            if verdict.get(f"top_suspect_{name}") not in (None, candidates[0][name]):
                raise _refusal(scenario_id, f"top_suspect_{name} is not the first candidate's")
    return _Answer(kind, tuple(candidates))


def _candidate(scenario_id: str, candidate: Mapping[str, Any]) -> dict[str, Any]:
    texts = ("service", "version", "change_type")
    scores = ("total_score", "score_time", "score_graph", "score_logs")
    return {
        "rank": _whole(scenario_id, candidate, "rank"),
        **{name: _text(scenario_id, candidate, name) for name in texts},
        **{name: _number(scenario_id, candidate, name) for name in scores},
    }


def _check_freeze(held_out: list[_Case], expected_hash: str) -> None:
    first = None
    for case in held_out:
        if case.config_hash is None:
            continue
        first = first or case
        if case.config_hash != first.config_hash:
            raise _refusal(
                case.scenario_id,
                f"its ranker_config_hash is not that of {first.scenario_id}, also held out",
            )
    if first and first.config_hash != expected_hash:
        raise _refusal(first.scenario_id, "its ranker_config_hash is not the expected one")


def _value(
    scenario_id: str, source: Mapping[str, Any], name: str, valid: Callable[[Any], bool]
) -> Any:
    value = source.get(name)
    if not valid(value):
        raise _refusal(scenario_id, f"{name} is missing or malformed")
    return value


def _text(scenario_id: str, source: Mapping[str, Any], name: str) -> str:
    return _value(scenario_id, source, name, lambda v: isinstance(v, str) and v != "")


def _one_of(scenario_id: str, source: Mapping[str, Any], name: str, known: Iterable[str]) -> str:
    return _value(scenario_id, source, name, lambda v: isinstance(v, str) and v in known)


def _whole(scenario_id: str, source: Mapping[str, Any], name: str) -> int:
    return _value(scenario_id, source, name, lambda v: type(v) is int and v >= 0)


def _number(scenario_id: str, source: Mapping[str, Any], name: str) -> float:
    return _value(scenario_id, source, name, lambda v: type(v) in (int, float) and math.isfinite(v))


def _time(scenario_id: str, source: Mapping[str, Any], name: str) -> datetime:
    text = _text(scenario_id, source, name)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        moment = None
    # Raised out here, so that the parser's error, which quotes the text, is not attached.
    if moment is None or moment.tzinfo is None:
        raise _refusal(scenario_id, f"{name} is not a time with a time zone")
    return moment


# --- Naive baseline ---


def _most_recent_deploy(scenario_id: str, run: Run) -> _Answer:
    """Blames the last change before the alert, whenever there is one."""
    if run.alert is None:
        return _Answer(None)
    env = _text(scenario_id, run.alert, "env")
    starts_at = _time(scenario_id, run.alert, "starts_at")
    recent = []
    for event in run.change_events:
        age = starts_at - _time(scenario_id, event, "deployed_at")
        names = ("service", "version", "change_type", "event_id")
        change = {name: _text(scenario_id, event, name) for name in names}
        if (
            _text(scenario_id, event, "env") == env
            and change["change_type"] != "initial_baseline"
            and timedelta(0) <= age <= NAIVE_LOOKBACK
        ):
            # The names only settle a tie, so that the input order never shows.
            recent.append((age, *change.values()))
    if not recent:
        return _Answer(NO_CHANGE)
    _, service, version, change_type, _ = min(recent)
    suspect = {"service": service, "version": version, "change_type": change_type}
    return _Answer(CORRELATED, (suspect,))


# --- Counting ---


def _judge(case: _Case, answer: _Answer) -> _Outcome:
    blamed = answer.suspect is not None
    if case.expected != CORRELATED:
        return _Outcome(blamed, right=False, in_top_2=False, miss=_other_miss(case, answer))
    miss = _change_miss(case, answer)
    in_top_2 = case.detected and any(
        _difference(case, candidate) is None for candidate in answer.candidates[:2]
    )
    return _Outcome(blamed, right=miss is None, in_top_2=in_top_2, miss=miss)


def _change_miss(case: _Case, answer: _Answer) -> str | None:
    if not case.detected:
        return "alert_not_fired"
    if answer.suspect is None:
        return _no_answer(answer) or "wrong_abstention"
    return _difference(case, answer.suspect)


def _other_miss(case: _Case, answer: _Answer) -> str | None:
    if answer.suspect is not None:
        return "false_blame"
    if case.expected == NO_ALERT:
        if case.alert_name is not None:
            return "unexpected_alert"
        return None if answer.verdict is None else "unexpected_verdict"
    return _no_answer(answer) if case.detected else "alert_not_fired"


def _no_answer(answer: _Answer) -> str | None:
    return {None: "no_verdict", DEGRADED: "degraded"}.get(answer.verdict)


def _difference(case: _Case, change: Mapping[str, Any]) -> str | None:
    """The first way in which this change is not the culprit, or None if it is."""
    for name, expected in case.culprit.items():
        if expected is not None and change[name] != expected:
            return f"wrong_{name}"
    return None


def _ratio(k: int, n: int) -> dict[str, Any]:
    return {"k": k, "n": n, "value": round(k / n, DECIMALS) if n else None}


def _tally(cases: list[_Case], outcomes: list[_Outcome]) -> dict[str, Any]:
    pairs = list(zip(cases, outcomes, strict=True))
    n = {kind: sum(case.expected == kind for case in cases) for kind in CATEGORIES.values()}
    right = sum(outcome.right for outcome in outcomes)
    blamed = sum(outcome.blamed for outcome in outcomes)

    def count(kind: str, test: Callable[[_Outcome], bool]) -> int:
        return sum(case.expected == kind and test(outcome) for case, outcome in pairs)

    false_non_change = count(NO_CHANGE, lambda outcome: outcome.blamed)
    false_no_alert = count(NO_ALERT, lambda outcome: outcome.blamed)
    return {
        "top_1": _ratio(right, n[CORRELATED]),
        "top_2": _ratio(sum(outcome.in_top_2 for outcome in outcomes), n[CORRELATED]),
        "precision": _ratio(right, blamed),
        "recall": _ratio(right, n[CORRELATED]),
        "false_blame": _ratio(false_non_change + false_no_alert, n[NO_CHANGE] + n[NO_ALERT]),
        "false_blame_non_change": _ratio(false_non_change, n[NO_CHANGE]),
        "false_blame_no_alert": _ratio(false_no_alert, n[NO_ALERT]),
        "correct_abstentions": _ratio(count(NO_CHANGE, lambda o: o.miss is None), n[NO_CHANGE]),
        "correct_silence": _ratio(count(NO_ALERT, lambda o: o.miss is None), n[NO_ALERT]),
    }


def _section(cases: list[_Case]) -> dict[str, Any]:
    outcomes = [_judge(case, case.correlator) for case in cases]
    correlator = _tally(cases, outcomes)
    naive = _tally(cases, [_judge(case, case.naive) for case in cases])
    expecting = [case for case in cases if case.expected_alert is not None]
    non_change = [case for case in cases if case.expected == NO_CHANGE]
    answered = [c for c in non_change if c.detected and _no_answer(c.correlator) is None]
    return {
        "runs": {
            "total": len(cases),
            "change_caused": correlator["top_1"]["n"],
            "non_change": len(non_change),
            "non_change_answered": len(answered),
            "no_alert": correlator["correct_silence"]["n"],
        },
        "ranker_config_hashes": sorted({c.config_hash for c in cases if c.config_hash}),
        "correlator": correlator,
        "latency_ms": _latency([c.latency_ms for c in cases if c.latency_ms is not None]),
        "misses": [
            _miss(case, outcome.miss)
            for case, outcome in zip(cases, outcomes, strict=True)
            if outcome.miss
        ],
        "baselines": {
            "burn_rate_alert": {
                "detections": _ratio(sum(case.detected for case in cases), len(expecting)),
                "attribution": _ratio(0, correlator["top_1"]["n"]),
            },
            "most_recent_deploy": naive,
        },
        "correlator_minus_most_recent_deploy": {
            "right_suspects": correlator["top_1"]["k"] - naive["top_1"]["k"],
            "changes_blamed": correlator["precision"]["n"] - naive["precision"]["n"],
            "false_blame": correlator["false_blame"]["k"] - naive["false_blame"]["k"],
            "correct_abstentions": correlator["correct_abstentions"]["k"]
            - naive["correct_abstentions"]["k"],
        },
    }


def _latency(values: list[int]) -> dict[str, int | None]:
    ordered = sorted(values)

    def nearest_rank(percent: int) -> int | None:
        # Whole numbers only: the rank is percent * n / 100, rounded up.
        return ordered[-(-percent * len(ordered) // 100) - 1] if ordered else None

    return {"n": len(ordered), "p50": nearest_rank(50), "p95": nearest_rank(95)}


def _miss(case: _Case, kind: str) -> dict[str, Any]:
    suspect = case.correlator.suspect or {}
    return {
        "scenario_id": case.scenario_id,
        "category": case.category,
        "kind": kind,
        "expected": {
            "verdict": case.expected,
            "alert": case.expected_alert,
            **case.culprit,
        },
        "actual": {
            "verdict": case.correlator.verdict,
            "alert": case.alert_name,
            **{name: suspect.get(name) for name in case.culprit},
        },
        "top_candidates": list(case.correlator.candidates[:LISTED_CANDIDATES]),
    }


def _targets(held_out: Mapping[str, Any]) -> dict[str, Any]:
    runs, top_1 = held_out["runs"], held_out["correlator"]["top_1"]
    naive = held_out["baselines"]["most_recent_deploy"]["top_1"]
    blames = held_out["correlator"]["false_blame"]["k"]
    enough = runs["total"] >= MIN_HELD_OUT_RUNS

    top_1_status = NOT_ENOUGH_RUNS
    if enough and top_1["n"]:
        high = 100 * top_1["k"] >= TOP_1_PERCENT * top_1["n"]
        top_1_status = MET if high and top_1["k"] > naive["k"] else NOT_MET

    blame_status = NOT_ENOUGH_RUNS
    if runs["non_change"] >= MIN_NON_CHANGE_RUNS:
        if blames:
            blame_status = NOT_MET
        # A run without an answer blames nobody, but does not show that the correlator abstains.
        elif runs["non_change_answered"] >= MIN_NON_CHANGE_RUNS:
            blame_status = MET
    return {
        "held_out_runs": {"status": MET if enough else NOT_ENOUGH_RUNS, "runs": runs["total"]},
        "top_1": {"status": top_1_status, "correlator": top_1, "most_recent_deploy": naive},
        "false_blame": {
            "status": blame_status,
            "false_blame": blames,
            "non_change_runs": runs["non_change"],
            "non_change_runs_answered": runs["non_change_answered"],
        },
        "replay_latency": {"status": NOT_JUDGED},
    }


# --- Markdown ---

_METRICS = {
    "top_1": "Top-1",
    "top_2": "Top-2 (beside Top-1, not instead of it)",
    "precision": "Precision",
    "recall": "Recall",
    "false_blame": "False blame, all (lower is better)",
    "false_blame_non_change": "False blame, non-change runs",
    "false_blame_no_alert": "False blame, no-alert runs",
    "correct_abstentions": "Correct abstentions",
    "correct_silence": "No-alert runs that stayed silent",
}
_DIFFERENCES = {
    "right_suspects": "Right suspects",
    "changes_blamed": "Changes blamed",
    "false_blame": "False blame (lower is better)",
    "correct_abstentions": "Correct abstentions",
}


def to_markdown(scorecard: Mapping[str, Any]) -> str:
    """The same scorecard to read. It only formats: no number is worked out here."""
    targets = scorecard["targets"]
    top_1, blame = targets["top_1"], targets["false_blame"]
    lines = [
        "# Change correlation scorecard",
        "",
        f"Expected ranker_config_hash: `{_cell(scorecard['expected_ranker_config_hash'])}`",
        "",
        "## Targets (held-out runs only)",
        "",
        *_table(
            ("Target", "Status", "Result"),
            [
                (
                    f"At least {MIN_HELD_OUT_RUNS} held-out runs",
                    _words(targets["held_out_runs"]["status"]),
                    f"{targets['held_out_runs']['runs']} runs",
                ),
                (
                    f"Top-1 at least {TOP_1_PERCENT}% and above the most recent deploy",
                    _words(top_1["status"]),
                    f"{_fraction(top_1['correlator'])}, against "
                    f"{_fraction(top_1['most_recent_deploy'])}",
                ),
                (
                    f"0 false blame over at least {MIN_NON_CHANGE_RUNS} non-change runs",
                    _words(blame["status"]),
                    f"{blame['false_blame']} false blame; {blame['non_change_runs']} non-change "
                    f"runs, {blame['non_change_runs_answered']} with an answer",
                ),
                ("Replay latency", _words(targets["replay_latency"]["status"]), "-"),
            ],
        ),
        "",
        *_section_lines("Held-out runs", scorecard["held_out"]),
        "",
        *_section_lines("Tuning runs (count for no target)", scorecard["tuning"]),
    ]
    return "\n".join(lines) + "\n"


def _section_lines(title: str, section: Mapping[str, Any]) -> list[str]:
    runs, latency = section["runs"], section["latency_ms"]
    alert = section["baselines"]["burn_rate_alert"]
    naive = section["baselines"]["most_recent_deploy"]
    difference = section["correlator_minus_most_recent_deploy"]
    hashes = ", ".join(f"`{_cell(text)}`" for text in section["ranker_config_hashes"])
    return [
        f"## {title}",
        "",
        f"{runs['total']} runs: {runs['change_caused']} change-caused, "
        f"{runs['non_change']} non-change, {runs['no_alert']} no-alert.",
        "",
        f"ranker_config_hash of the verdicts: {hashes or 'no verdicts'}",
        "",
        *_table(
            ("Measure", "Correlator", "Most recent deploy"),
            [
                (name, _fraction(section["correlator"][key]), _fraction(naive[key]))
                for key, name in _METRICS.items()
            ],
        ),
        "",
        "The most recent deploy rule names one change, so its Top-2 is its Top-1.",
        "",
        *_table(
            ("Correlator minus most recent deploy", "Runs"),
            [(name, f"{difference[key]:+d}") for key, name in _DIFFERENCES.items()],
        ),
        "",
        f"Burn-rate alert alone: detected {_fraction(alert['detections'])}, "
        f"named the change in {_fraction(alert['attribution'])}.",
        "",
        f"Verdict latency (nearest rank, {latency['n']} verdicts): "
        f"p50 {_milliseconds(latency['p50'])}, p95 {_milliseconds(latency['p95'])}.",
        "",
        f"### Misses and wrong verdicts: {len(section['misses'])}",
        "",
        *_miss_lines(section["misses"]),
    ]


def _miss_lines(misses: Sequence[Mapping[str, Any]]) -> list[str]:
    if not misses:
        return ["None."]
    rows = [
        (
            miss["scenario_id"],
            _words(miss["kind"]),
            _result(miss["expected"]),
            _result(miss["actual"]),
            "<br>".join(map(_candidate_text, miss["top_candidates"])) or "none",
        )
        for miss in misses
    ]
    return _table(("Scenario", "Kind", "Expected", "Actual", "Top candidates"), rows)


def _result(side: Mapping[str, Any]) -> str:
    text = f"{side['verdict'] or 'no verdict'}; alert {side['alert'] or 'none'}"
    return f"{text}; {_change_text(side)}" if side["service"] else text


def _change_text(change: Mapping[str, Any]) -> str:
    text = f"{change['service']} {change['version']}"
    return f"{text} ({change['change_type']})" if change["change_type"] else text


def _candidate_text(candidate: Mapping[str, Any]) -> str:
    return (
        f"{candidate['rank']}. {_change_text(candidate)}: total {candidate['total_score']}, "
        f"time {candidate['score_time']}, graph {candidate['score_graph']}, "
        f"logs {candidate['score_logs']}"
    )


def _fraction(ratio: Mapping[str, Any]) -> str:
    value = "no value" if ratio["value"] is None else f"{ratio['value']:.1%}"
    return f"{ratio['k']} of {ratio['n']} ({value})"


def _milliseconds(value: int | None) -> str:
    return "no value" if value is None else f"{value} ms"


def _words(code: str) -> str:
    return code.replace("_", " ")


def _table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    lines = [header, ["---"] * len(header), *rows]
    return [f"| {' | '.join(map(_cell, line))} |" for line in lines]


def _cell(text: str) -> str:
    """On one line and with its pipes escaped, so that a name cannot break the table."""
    return " ".join(text.split()).replace("|", "\\|")
