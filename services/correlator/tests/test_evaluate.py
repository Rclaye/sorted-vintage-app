"""T227 (FR-013, FR-014, SC-002, SC-003): the scorecard, with every number counted by hand."""

import dataclasses
import json
import random
from datetime import UTC, datetime, timedelta

import pytest

from app.evaluate import Run, ScoringError, score, to_json, to_markdown

ALERT = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
FAST_BURN = "CheckoutAvailabilityFastBurn"
FROZEN = "frozen"
LATE = "2026-12-22T11:00:00.001Z"


def event(service, before, version="v2", kind="image_deploy", env="sv-dev") -> dict:
    """A change this many minutes before the alert."""
    return {
        "event_id": f"{service}-{version}-{before}",
        "env": env,
        "service": service,
        "version": version,
        "revision": "1111111",
        "change_type": kind,
        "deployed_at": (ALERT - timedelta(minutes=before)).isoformat(),
    }


def verdict(kind, *suspects, latency=100, config_hash=FROZEN) -> dict:
    """suspects are (service, version) or (service, version, change_type), best first."""
    candidates = [
        {
            "rank": rank,
            "service": service,
            "version": version,
            "change_type": change_type[0] if change_type else "image_deploy",
            "total_score": 0.6,
            "score_time": 0.5,
            "score_graph": 0.8,
            "score_logs": 0.4,
        }
        for rank, (service, version, *change_type) in enumerate(suspects, start=1)
    ]
    named = candidates[0] if kind == "correlated" and candidates else {}
    return {
        "verdict": kind,
        "top_suspect_service": named.get("service"),
        "top_suspect_version": named.get("version"),
        "ranker_config_hash": config_hash,
        "latency_ms": latency,
        "candidates": candidates,
    }


def run(
    scenario_id,
    category,
    culprit=None,
    events=(),
    said=None,
    *,
    alert=FAST_BURN,
    split="held_out",
    **label,
) -> Run:
    """culprit is (service, version) or (service, version, change_type)."""
    if culprit:
        expected = "correlated"
    else:
        expected = "no_alert" if category == "benign_deploy_no_alert" else "no_correlated_change"
    service, version, change_type = (*(culprit or ()), None, None, None)[:3]
    fields = {
        "scenario_id": scenario_id,
        "split": split,
        "category": category,
        "registered_at": "2026-12-22T09:00:00Z",
        "fault_started_at": "2026-12-22T11:00:00Z",
        "fault_reverted_at": None,
        "expected_alert": None if expected == "no_alert" else FAST_BURN,
        "expected_verdict": expected,
        "expected_culprit_service": service,
        "expected_culprit_version": version,
        "expected_change_type": change_type,
        "rubric": "made up for this test",
    }
    fired = alert and {
        "alert_name": alert,
        "env": "sv-dev",
        "severity": "critical",
        "starts_at": ALERT.isoformat(),
    }
    return Run({**fields, **label}, fired, list(events), said)


def right(scenario_id="s1", **more) -> Run:
    """The correlator and the naive baseline both name the culprit."""
    said = verdict("correlated", ("payments", "v2"), config_hash=more.pop("config_hash", FROZEN))
    culprit, events = ("payments", "v2"), [event("payments", 10)]
    return run(scenario_id, "direct_bad_image", culprit, events, said, **more)


def distraction(scenario_id="s1", **more) -> Run:
    """The correlator is right, and the naive baseline blames the later deploy."""
    return run(
        scenario_id,
        "multi_deploy_distraction",
        ("payments", "v2"),
        [event("payments", 15), event("listings", 3)],
        verdict("correlated", ("payments", "v2"), ("listings", "v2")),
        **more,
    )


def quiet_fault(scenario_id="s1", said="no_correlated_change", **more) -> Run:
    return run(scenario_id, "non_change_no_deploy", said=said and verdict(said), **more)


def held_out(*runs) -> dict:
    return score(runs, expected_hash=FROZEN)["held_out"]


def miss_kinds(*runs) -> list[str]:
    return [miss["kind"] for miss in held_out(*runs)["misses"]]


def counts(ratio: dict) -> tuple[int, int]:
    return ratio["k"], ratio["n"]


# --- Worked example ---

EXAMPLE = [
    # Both right.
    run(
        "h01",
        "direct_bad_image",
        ("payments", "v2"),
        [event("payments", 10)],
        verdict("correlated", ("payments", "v2"), latency=100),
    ),
    # Wrong service, with the right one second. Naive right.
    run(
        "h02",
        "downstream_bad_image",
        ("orders", "v2"),
        [event("bff", 30), event("orders", 12)],
        verdict("correlated", ("bff", "v2"), ("orders", "v2"), latency=200),
    ),
    # Wrong change type, with the right one second. Naive right.
    run(
        "h03",
        "config_sync",
        ("orders", "v1", "config_sync"),
        [event("orders", 40, "v1"), event("orders", 8, "v1", "config_sync")],
        verdict("correlated", ("orders", "v1"), ("orders", "v1", "config_sync"), latency=300),
    ),
    # Right. Naive blames the later, innocent deploy.
    run(
        "h04",
        "multi_deploy_distraction",
        ("payments", "v2"),
        [event("payments", 15), event("listings", 3)],
        verdict("correlated", ("payments", "v2"), ("listings", "v2"), latency=400),
    ),
    # Wrong version: both blame the rollback.
    run(
        "h05",
        "post_onset_rollback",
        ("payments", "v2"),
        [event("payments", 20), event("payments", 5, "v1", "rollback")],
        verdict("correlated", ("payments", "v1", "rollback"), ("orders", "v1"), latency=500),
    ),
    # Wrong abstention, with the right one first. Naive right.
    run(
        "h06",
        "direct_bad_image",
        ("listings", "v2"),
        [event("listings", 10)],
        verdict("no_correlated_change", ("listings", "v2"), latency=600),
    ),
    # Degraded. Naive right.
    run(
        "h07",
        "direct_bad_image",
        ("listings", "v2"),
        [event("listings", 10)],
        verdict("degraded", latency=30000),
    ),
    # No verdict. Naive abstains: the deploy is older than 90 minutes.
    run("h08", "downstream_bad_image", ("orders", "v2"), [event("orders", 95)]),
    # The alert never fired, so neither says anything.
    run("h09", "config_sync", ("orders", "v1"), [event("orders", 8, "v1")], alert=None),
    # Both abstain, rightly.
    run(
        "h10",
        "non_change_no_deploy",
        said=verdict("no_correlated_change", latency=700),
    ),
    # Abstains, rightly. Naive blames the innocent deploy.
    run(
        "h11",
        "non_change_with_prior_deploy",
        None,
        [event("orders", 40)],
        verdict("no_correlated_change", ("orders", "v2"), latency=800),
    ),
    # Both blame the innocent deploy.
    run(
        "h12",
        "non_change_with_prior_deploy",
        None,
        [event("orders", 3)],
        verdict("correlated", ("orders", "v2"), latency=900),
    ),
    # No alert and no verdict, rightly.
    run("h13", "benign_deploy_no_alert", None, [event("listings", 4)], alert=None),
    # An alert that should not fire: the correlator abstains and naive blames.
    run(
        "h14",
        "benign_deploy_no_alert",
        None,
        [event("listings", 4)],
        verdict("no_correlated_change", ("listings", "v2"), latency=1000),
    ),
    # Tuning: both right, then both abstain.
    run(
        "t01",
        "direct_bad_image",
        ("payments", "v2"),
        [event("payments", 10)],
        verdict("correlated", ("payments", "v2"), latency=50, config_hash="earlier"),
        split="tuning",
    ),
    run(
        "t02",
        "non_change_no_deploy",
        said=verdict("no_correlated_change", latency=60),
        split="tuning",
    ),
]


def test_worked_example_held_out():
    section = score(EXAMPLE, expected_hash=FROZEN)["held_out"]
    assert section["runs"] == {
        "total": 14,
        "change_caused": 9,  # h01 to h09
        "non_change": 3,  # h10 to h12
        "non_change_answered": 3,
        "no_alert": 2,  # h13, h14
    }
    assert section["correlator"] == {
        "top_1": {"k": 2, "n": 9, "value": 0.222222},  # h01, h04
        "top_2": {"k": 5, "n": 9, "value": 0.555556},  # and h02, h03, h06
        "precision": {"k": 2, "n": 6, "value": 0.333333},  # blamed: h01 to h05, h12
        "recall": {"k": 2, "n": 9, "value": 0.222222},
        "false_blame": {"k": 1, "n": 5, "value": 0.2},  # h12
        "false_blame_non_change": {"k": 1, "n": 3, "value": 0.333333},
        "false_blame_no_alert": {"k": 0, "n": 2, "value": 0.0},
        "correct_abstentions": {"k": 2, "n": 3, "value": 0.666667},  # h10, h11
        "correct_silence": {"k": 1, "n": 2, "value": 0.5},  # h13
    }
    assert section["baselines"]["burn_rate_alert"] == {
        "detections": {"k": 11, "n": 12, "value": 0.916667},  # h01 to h12, not h09
        "attribution": {"k": 0, "n": 9, "value": 0.0},
    }
    assert section["baselines"]["most_recent_deploy"] == {
        "top_1": {"k": 5, "n": 9, "value": 0.555556},  # h01, h02, h03, h06, h07
        "top_2": {"k": 5, "n": 9, "value": 0.555556},
        "precision": {"k": 5, "n": 10, "value": 0.5},  # blamed: h01 to h07, h11, h12, h14
        "recall": {"k": 5, "n": 9, "value": 0.555556},
        "false_blame": {"k": 3, "n": 5, "value": 0.6},  # h11, h12, h14
        "false_blame_non_change": {"k": 2, "n": 3, "value": 0.666667},
        "false_blame_no_alert": {"k": 1, "n": 2, "value": 0.5},
        "correct_abstentions": {"k": 1, "n": 3, "value": 0.333333},  # h10
        "correct_silence": {"k": 1, "n": 2, "value": 0.5},  # h13
    }
    assert section["correlator_minus_most_recent_deploy"] == {
        "right_suspects": -3,
        "changes_blamed": -4,
        "false_blame": -2,
        "correct_abstentions": 1,
    }
    # 11 verdicts: 100 to 1000, and 30000. The ranks are 5.5 and 10.45, rounded up.
    assert section["latency_ms"] == {"n": 11, "p50": 600, "p95": 30000}
    assert section["ranker_config_hashes"] == [FROZEN]


def test_worked_example_misses():
    misses = score(EXAMPLE, expected_hash=FROZEN)["held_out"]["misses"]
    assert [(miss["scenario_id"], miss["kind"]) for miss in misses] == [
        ("h02", "wrong_service"),
        ("h03", "wrong_change_type"),
        ("h05", "wrong_version"),
        ("h06", "wrong_abstention"),
        ("h07", "degraded"),
        ("h08", "no_verdict"),
        ("h09", "alert_not_fired"),
        ("h12", "false_blame"),
        ("h14", "unexpected_alert"),
    ]
    scores = {"total_score": 0.6, "score_time": 0.5, "score_graph": 0.8, "score_logs": 0.4}
    bff = {"service": "bff", "version": "v2", "change_type": "image_deploy"}
    orders = {**bff, "service": "orders"}
    assert misses[0] == {
        "scenario_id": "h02",
        "category": "downstream_bad_image",
        "kind": "wrong_service",
        "expected": {
            "verdict": "correlated",
            "alert": FAST_BURN,
            "service": "orders",
            "version": "v2",
            "change_type": None,
        },
        "actual": {"verdict": "correlated", "alert": FAST_BURN, **bff},
        "top_candidates": [{"rank": 1, **bff, **scores}, {"rank": 2, **orders, **scores}],
    }


def test_worked_example_targets():
    assert score(EXAMPLE, expected_hash=FROZEN)["targets"] == {
        "held_out_runs": {"status": "met", "runs": 14},
        "top_1": {
            "status": "not_met",
            "correlator": {"k": 2, "n": 9, "value": 0.222222},
            "most_recent_deploy": {"k": 5, "n": 9, "value": 0.555556},
        },
        "false_blame": {
            "status": "not_met",
            "false_blame": 1,
            "non_change_runs": 3,
            "non_change_runs_answered": 3,
        },
        "replay_latency": {"status": "not_judged"},
    }


def test_tuning_never_leaks_into_held_out():
    with_tuning = score(EXAMPLE, expected_hash=FROZEN)
    without = score(EXAMPLE[:14], expected_hash=FROZEN)
    assert with_tuning["held_out"] == without["held_out"]
    assert with_tuning["targets"] == without["targets"]

    tuning = with_tuning["tuning"]
    assert (tuning["runs"]["total"], tuning["misses"]) == (2, [])
    assert counts(tuning["correlator"]["top_1"]) == (1, 1)
    assert tuning["latency_ms"] == {"n": 2, "p50": 50, "p95": 60}
    # Tuning verdicts come from before the freeze, so their hashes are only reported.
    assert tuning["ranker_config_hashes"] == ["earlier", FROZEN]

    only_tuning = score([right(f"t{n}", split="tuning") for n in range(9)], expected_hash=FROZEN)
    assert only_tuning["held_out"] == held_out()
    assert only_tuning["targets"]["held_out_runs"]["status"] == "not_enough_runs"
    assert only_tuning["targets"]["top_1"]["status"] == "not_enough_runs"


def test_the_input_order_never_shows():
    expected = score(EXAMPLE, expected_hash=FROZEN)
    shuffler = random.Random(227)  # noqa: S311
    for _ in range(20):
        runs = [
            dataclasses.replace(
                r, change_events=shuffler.sample(r.change_events, len(r.change_events))
            )
            for r in shuffler.sample(EXAMPLE, len(EXAMPLE))
        ]
        again = score(runs, expected_hash=FROZEN)
        assert to_json(again) == to_json(expected)
        assert to_markdown(again) == to_markdown(expected)


# --- Zero denominators ---


def test_empty_input_has_no_values():
    scorecard = score([], expected_hash=FROZEN)
    nothing = {"k": 0, "n": 0, "value": None}
    for section in (scorecard["held_out"], scorecard["tuning"]):
        assert all(ratio == nothing for ratio in section["correlator"].values())
        assert all(ratio == nothing for ratio in section["baselines"]["burn_rate_alert"].values())
        assert section["latency_ms"] == {"n": 0, "p50": None, "p95": None}
    statuses = {name: target["status"] for name, target in scorecard["targets"].items()}
    assert statuses == {
        "held_out_runs": "not_enough_runs",
        "top_1": "not_enough_runs",
        "false_blame": "not_enough_runs",
        "replay_latency": "not_judged",
    }
    assert "0 of 0 (no value)" in to_markdown(scorecard)


def test_precision_has_no_value_when_nothing_was_blamed():
    correlator = held_out(quiet_fault())["correlator"]
    assert correlator["precision"] == {"k": 0, "n": 0, "value": None}
    assert correlator["top_1"] == {"k": 0, "n": 0, "value": None}


# --- Each kind of run ---


@pytest.mark.parametrize("said", [verdict("degraded", ("payments", "v2")), None])
def test_a_change_run_without_an_answer_stays_in_the_denominators(said):
    section = held_out(dataclasses.replace(right(), verdict=said))
    assert counts(section["correlator"]["top_1"]) == (0, 1)
    assert counts(section["correlator"]["recall"]) == (0, 1)
    assert counts(section["correlator"]["precision"]) == (0, 0)
    # Top-2 looks at the candidates, whatever the verdict.
    assert counts(section["correlator"]["top_2"]) == (1 if said else 0, 1)
    assert [miss["kind"] for miss in section["misses"]] == ["degraded" if said else "no_verdict"]


@pytest.mark.parametrize(
    ("said", "alert", "kind"),
    [("degraded", FAST_BURN, "degraded"), (None, FAST_BURN, "no_verdict")]
    + [(None, None, "alert_not_fired")],
)
def test_a_non_change_run_without_an_answer_is_no_correct_abstention(said, alert, kind):
    section = held_out(quiet_fault(said=said, alert=alert))
    assert counts(section["correlator"]["correct_abstentions"]) == (0, 1)
    assert counts(section["correlator"]["false_blame"]) == (0, 1)
    assert [miss["kind"] for miss in section["misses"]] == [kind]


def test_a_missed_alert_stays_in_the_denominators():
    section = held_out(dataclasses.replace(right(), alert=None, verdict=None))
    assert counts(section["correlator"]["top_1"]) == (0, 1)
    assert counts(section["baselines"]["most_recent_deploy"]["top_1"]) == (0, 1)
    assert counts(section["baselines"]["burn_rate_alert"]["detections"]) == (0, 1)
    assert [miss["kind"] for miss in section["misses"]] == ["alert_not_fired"]


def test_another_alert_does_not_stand_in_for_the_expected_one():
    section = held_out(right(alert="BrowseLatencySlowBurn"))
    assert counts(section["correlator"]["top_1"]) == (0, 1)
    assert counts(section["correlator"]["top_2"]) == (0, 1)
    assert counts(section["correlator"]["precision"]) == (0, 1)
    assert counts(section["baselines"]["burn_rate_alert"]["detections"]) == (0, 1)
    assert [miss["kind"] for miss in section["misses"]] == ["alert_not_fired"]


@pytest.mark.parametrize(
    ("named", "kind"),
    [
        (("payments", "v1", "config_sync"), "wrong_version"),
        (("payments", "v2", "image_deploy"), "wrong_change_type"),
        (("orders", "v2", "config_sync"), "wrong_service"),
        (("payments", "v2", "config_sync"), None),
    ],
)
def test_a_suspect_must_match_in_full(named, kind):
    culprit = ("payments", "v2", "config_sync")
    section = held_out(run("s1", "config_sync", culprit, [], verdict("correlated", named)))
    k = 0 if kind else 1
    for name in ("top_1", "top_2", "precision", "recall"):
        assert counts(section["correlator"][name]) == (k, 1)
    assert [miss["kind"] for miss in section["misses"]] == ([kind] if kind else [])


def test_top_2_does_not_reach_the_third_candidate():
    said = verdict("correlated", ("bff", "v2"), ("orders", "v2"), ("payments", "v2"))
    section = held_out(dataclasses.replace(right(), verdict=said))
    assert counts(section["correlator"]["top_2"]) == (0, 1)


def test_candidates_are_read_by_rank():
    said = verdict("correlated", ("payments", "v2"), ("orders", "v2"))
    said["candidates"].reverse()
    assert miss_kinds(dataclasses.replace(right(), verdict=said)) == []


def test_blame_in_a_no_alert_run_is_false_blame():
    said = verdict("correlated", ("listings", "v2"))
    blamed = run("s1", "benign_deploy_no_alert", None, [event("listings", 4)], said)
    section = held_out(right("s0"), blamed)
    assert counts(section["correlator"]["precision"]) == (1, 2)
    assert counts(section["correlator"]["recall"]) == (1, 1)
    assert counts(section["correlator"]["false_blame_no_alert"]) == (1, 1)
    assert [miss["kind"] for miss in section["misses"]] == ["false_blame"]


def test_a_verdict_without_an_alert_is_unexpected():
    said = verdict("no_correlated_change")
    odd = run("s1", "benign_deploy_no_alert", said=said, alert=None)
    assert miss_kinds(odd) == ["unexpected_verdict"]


# --- Naive baseline ---


def test_the_correlator_beats_naive_on_a_distraction():
    section = held_out(distraction())
    assert counts(section["correlator"]["top_1"]) == (1, 1)
    assert counts(section["baselines"]["most_recent_deploy"]["top_1"]) == (0, 1)
    assert section["correlator_minus_most_recent_deploy"]["right_suspects"] == 1


def test_naive_can_win():
    section = held_out(dataclasses.replace(right(), verdict=verdict("correlated", ("bff", "v1"))))
    assert counts(section["baselines"]["most_recent_deploy"]["top_1"]) == (1, 1)
    assert section["correlator_minus_most_recent_deploy"]["right_suspects"] == -1


@pytest.mark.parametrize(
    ("events", "blamed"),
    [
        ([event("orders", 90)], 1),
        ([event("orders", 90.01)], 0),
        ([event("orders", 0)], 1),
        ([event("orders", -0.01)], 0),
        ([event("orders", 5, env="sv-prod")], 0),
        ([event("orders", 5, kind="initial_baseline")], 0),
        ([event("orders", 5, kind="rollback")], 1),
    ],
)
def test_what_naive_blames(events, blamed):
    section = held_out(dataclasses.replace(quiet_fault(), change_events=events))
    assert counts(section["baselines"]["most_recent_deploy"]["false_blame"]) == (blamed, 1)


# --- Targets ---


def target(name: str, runs) -> str:
    return score(runs, expected_hash=FROZEN)["targets"][name]["status"]


def test_all_targets_can_be_met():
    runs = [distraction(f"s{n}") for n in range(6)] + [quiet_fault("q1"), quiet_fault("q2")]
    assert target("held_out_runs", runs) == "met"
    assert target("top_1", runs) == "met"
    assert target("false_blame", runs) == "met"

    assert target("held_out_runs", runs[1:]) == "not_enough_runs"
    assert target("top_1", runs[1:]) == "not_enough_runs"
    assert target("false_blame", runs[:-1]) == "not_enough_runs"


def test_top_1_must_reach_75_percent():
    def with_misses(number):
        missed = [
            dataclasses.replace(distraction(f"m{n}"), verdict=verdict("degraded"))
            for n in range(number)
        ]
        return missed + [distraction(f"s{n}") for n in range(8 - number)]

    assert target("top_1", with_misses(2)) == "met"  # 6 of 8
    assert target("top_1", with_misses(3)) == "not_met"  # 5 of 8


def test_top_1_must_be_above_naive():
    assert target("top_1", [right(f"s{n}") for n in range(8)]) == "not_met"


def test_top_1_needs_a_change_caused_run():
    assert target("top_1", [quiet_fault(f"q{n}") for n in range(8)]) == "not_enough_runs"


def test_runs_without_an_answer_do_not_show_that_it_abstains():
    unanswered = [quiet_fault("q1"), quiet_fault("q2", said="degraded")]
    assert target("false_blame", unanswered) == "not_enough_runs"
    blaming = dataclasses.replace(
        quiet_fault("q1"), verdict=verdict("correlated", ("orders", "v2"))
    )
    assert target("false_blame", [blaming, unanswered[1]]) == "not_met"


# --- Refusals ---


@pytest.mark.parametrize(
    "label",
    [
        {"registered_at": LATE},
        {"registered_at": None},
        {"registered_at": "SENSITIVE"},
        {"registered_at": "2026-12-22T09:00:00"},
        {"expected_culprit_service": None},
        {"expected_culprit_version": None},
        {"expected_change_type": "SENSITIVE"},
        {"expected_alert": None},
        {"expected_verdict": "no_correlated_change"},
        {"category": "SENSITIVE"},
        {"split": "SENSITIVE"},
    ],
)
def test_a_bad_label_is_refused(label):
    good = right("bad-one")
    refused(dataclasses.replace(good, label={**good.label, **label}))


@pytest.mark.parametrize(
    "bad",
    [
        quiet_fault("bad-one", expected_culprit_service="SENSITIVE"),
        quiet_fault("bad-one", expected_change_type="rollback"),
        run("bad-one", "benign_deploy_no_alert", alert=None, expected_alert="SENSITIVE"),
    ],
)
def test_a_label_that_contradicts_itself_is_refused(bad):
    refused(bad)


@pytest.mark.parametrize(
    "change",
    [
        {"verdict": "SENSITIVE"},
        {"candidates": None},
        {"candidates": []},
        {"candidates": [{"rank": 1, "service": "SENSITIVE"}]},
        {"candidates": [{**verdict("degraded", ("payments", "v2"))["candidates"][0], "rank": 2}]},
        {"top_suspect_service": "SENSITIVE"},
        {"latency_ms": None},
        {"ranker_config_hash": None},
    ],
)
def test_a_malformed_verdict_is_refused(change):
    good = right("bad-one")
    refused(dataclasses.replace(good, verdict={**good.verdict, **change}))


def refused(bad: Run) -> None:
    with pytest.raises(ScoringError, match="scenario bad-one: ") as caught:
        score([right("good-one"), bad], expected_hash=FROZEN)
    assert "SENSITIVE" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_a_label_registered_as_the_fault_starts_is_in_time():
    assert miss_kinds(right(registered_at="2026-12-22T11:00:00Z")) == []


def test_a_scenario_id_that_is_not_a_name_is_refused_and_not_quoted():
    with pytest.raises(ScoringError) as caught:
        score([right("NOT A NAME")], expected_hash=FROZEN)
    assert "NOT A NAME" not in str(caught.value)


@pytest.mark.parametrize("split", ["held_out", "tuning"])
def test_a_duplicate_scenario_is_refused(split):
    with pytest.raises(ScoringError, match="scenario twice: "):
        score([right("twice"), right("once"), right("twice", split=split)], expected_hash=FROZEN)


def test_held_out_verdicts_with_two_hashes_are_refused():
    with pytest.raises(ScoringError, match="scenario s2: .* not that of s1"):
        score([right("s1"), right("s2", config_hash="other")], expected_hash=FROZEN)


def test_a_held_out_hash_other_than_the_expected_one_is_refused():
    with pytest.raises(ScoringError, match="scenario s1: .* not the expected one"):
        score([right("s1")], expected_hash="other")


# --- Output ---


def test_json_holds_the_whole_scorecard():
    scorecard = score(EXAMPLE, expected_hash=FROZEN)
    assert json.loads(to_json(scorecard)) == scorecard


def test_markdown_shows_the_same_numbers():
    text = to_markdown(score(EXAMPLE, expected_hash=FROZEN))
    for line in (
        "| At least 8 held-out runs | met | 14 runs |",
        "| Top-1 at least 75% and above the most recent deploy | not met "
        "| 2 of 9 (22.2%), against 5 of 9 (55.6%) |",
        "| Precision | 2 of 6 (33.3%) | 5 of 10 (50.0%) |",
        "| Right suspects | -3 |",
        "Verdict latency (nearest rank, 11 verdicts): p50 600 ms, p95 30000 ms.",
        "### Misses and wrong verdicts: 9",
        f"| h07 | degraded | correlated; alert {FAST_BURN}; listings v2 "
        f"| degraded; alert {FAST_BURN} | none |",
        f"| h09 | alert not fired | correlated; alert {FAST_BURN}; orders v1 "
        "| no verdict; alert none | none |",
    ):
        assert line in text.splitlines()
    assert "1. bff v2 (image_deploy): total 0.6, time 0.5, graph 0.8, logs 0.4<br>2. orders" in text
    assert text.index("## Held-out runs") < text.index("## Tuning runs")


def test_markdown_only_formats_what_it_is_given():
    scorecard = score(EXAMPLE, expected_hash=FROZEN)
    scorecard["held_out"]["correlator"]["top_1"] = {"k": 7, "n": 8, "value": 0.5}
    assert "| Top-1 | 7 of 8 (50.0%) |" in to_markdown(scorecard)


def test_a_name_cannot_break_a_markdown_table():
    said = verdict("correlated", ("a|b\nc", "v2"))
    text = to_markdown(score([dataclasses.replace(right(), verdict=said)], expected_hash=FROZEN))
    assert "a\\|b c v2 (image_deploy)" in text
