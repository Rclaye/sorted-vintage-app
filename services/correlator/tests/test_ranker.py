"""T220 (FR-005, FR-006, research R3): the ranking, with exact totals."""

import dataclasses
import itertools
from datetime import UTC, datetime, timedelta

import pytest

from app.db import ChangeEvent
from app.ranker import (
    DEFAULT_CONFIG,
    Change,
    Ranking,
    TemplateSignal,
    rank,
    ranker_config_hash,
    scoring_sources,
)
from app.topology import Reach, Topology, journey_services

T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
ALERT = T0 + timedelta(minutes=24)
CHECKOUT = Topology("checkout", "merged", journey_services("checkout"))
BROWSE = Topology("browse", "merged", journey_services("browse"))


def after(minutes: float = 0, **more) -> datetime:
    return T0 + timedelta(minutes=minutes, **more)


def change(
    service: str,
    deployed_at: datetime | float,
    *,
    rise=False,
    kind="image_deploy",
    version="abc123",
    env="sv-dev",
    revision="1111111",
) -> Change:
    if not isinstance(deployed_at, datetime):
        deployed_at = after(deployed_at)
    app_name = f"{service}-{env.removeprefix('sv-')}"
    event = ChangeEvent(env, app_name, service, version, revision, deployed_at)
    return Change(event, kind, rise)


def template(
    service: str,
    began_at: datetime | float,
    *,
    status="new",
    level="error",
    version="abc123",
    env="sv-dev",
) -> TemplateSignal:
    if not isinstance(began_at, datetime):
        began_at = after(began_at)
    return TemplateSignal(env, service, version, level, status, began_at)


def ranked(changes, templates=(), *, topology=CHECKOUT, starts_at=ALERT, **config) -> Ranking:
    return rank(
        changes,
        templates,
        env="sv-dev",
        onset_at=T0,
        starts_at=starts_at,
        topology=topology,
        config=dataclasses.replace(DEFAULT_CONFIG, **config),
    )


def totals(ranking: Ranking) -> list[tuple[str, float]]:
    return [(c.event.service, c.total_score) for c in ranking.candidates]


# --- Scenarios ---


def test_an_innocent_deploy_40_minutes_before_a_fault_is_not_blamed():
    result = ranked([change("orders", -40)], [template("orders", 0)])
    assert totals(result) == [("orders", 0.327367)]
    assert (result.verdict, result.suspect) == ("no_correlated_change", None)
    assert result.candidates[0].new_error_templates == 0


def test_a_bad_deploy_beats_later_benign_ones():
    result = ranked(
        [change("listings", -3), change("payments", -15, rise=True), change("notifications", -3)],
        [template("payments", -14)],
    )
    assert totals(result) == [
        ("payments", 0.815328),
        ("listings", 0.476248),
        ("notifications", 0.371248),
    ]
    assert [c.rank for c in result.candidates] == [1, 2, 3]
    assert result.verdict == "correlated"
    assert result.suspect == result.candidates[0]


def test_a_post_onset_rollback_is_never_the_suspect():
    rollback = change("payments", 10, rise=True, kind="rollback", version="old")
    signals = [template("payments", 11, version="old")]

    alone = ranked([rollback], signals)
    assert totals(alone) == [("payments", 0.7025)]
    assert alone.candidates[0].post_onset is True
    assert (alone.verdict, alone.suspect) == ("no_correlated_change", None)

    both = ranked([rollback, change("orders", -5)], signals)
    assert totals(both) == [("orders", 0.55258), ("payments", 0.7025)]
    assert both.suspect.event.service == "orders"

    # A pre-onset candidate below theta stays first, and is not blamed either.
    weak = ranked([rollback, change("notifications", -80)], signals)
    assert totals(weak) == [("notifications", 0.07641), ("payments", 0.7025)]
    assert (weak.verdict, weak.suspect) == ("no_correlated_change", None)


def test_a_config_sync_can_be_the_suspect():
    result = ranked([change("orders", -5, rise=True, kind="config_sync")])
    assert result.verdict == "correlated"
    assert result.suspect.change_type == "config_sync"


def test_an_initial_baseline_is_never_a_candidate():
    baseline = change("payments", -5, rise=True, kind="initial_baseline")
    result = ranked([baseline], [template("payments", -4)])
    assert result == Ranking("no_correlated_change", None, ())


def test_without_candidates_it_abstains():
    assert ranked([]) == Ranking("no_correlated_change", None, ())


def test_another_environment_is_ignored():
    """The same image runs in both, so its version alone does not tell them apart."""
    assert ranked([change("payments", -5, rise=True, env="sv-prod")]).candidates == ()
    result = ranked([change("payments", -5)], [template("payments", -4, env="sv-prod")])
    assert result.candidates[0].score_logs == 0


def test_a_service_outside_the_journey_has_no_graph_score():
    result = ranked([change("notifications", -3, rise=True)], topology=BROWSE)
    [candidate] = result.candidates
    assert (candidate.score_graph, candidate.total_score) == (0, 0.301248)
    assert candidate.reasons == (
        "deployed 3 min before onset",
        "not part of the browse journey",
        "no new or spiking error templates",
    )


def test_known_limit_an_innocent_deploy_just_before_a_fault_is_blamed():
    """KNOWN LIMIT, asserted as it is and not fixed: with these weights, time and distance alone
    reach theta for about 21 minutes after an `orders` deploy. Theta may be tuned once, on the
    tuning runs only."""
    result = ranked([change("orders", -3)])
    assert totals(result) == [("orders", 0.581248)]
    assert result.verdict == "correlated"
    assert ranked([change("orders", -21)]).verdict == "correlated"
    assert ranked([change("orders", -22)]).verdict == "no_correlated_change"


# --- Sub-scores ---


@pytest.mark.parametrize(
    ("service", "rise", "topology", "score"),
    [
        ("bff", False, CHECKOUT, 0.8),
        ("orders", False, CHECKOUT, 0.8),
        ("payments", False, CHECKOUT, 0.5),
        ("listings", False, CHECKOUT, 0.5),
        ("notifications", False, CHECKOUT, 0.2),
        ("payments", True, CHECKOUT, 1.0),
        ("notifications", True, CHECKOUT, 1.0),
        ("listings", False, BROWSE, 0.8),
        ("payments", True, BROWSE, 0.0),
    ],
)
def test_graph_score(service, rise, topology, score):
    result = ranked([change(service, -5, rise=rise)], topology=topology)
    assert result.candidates[0].score_graph == score


def test_an_asynchronous_edge_counts_as_one_at_any_distance():
    near = Topology("x", "merged", {"orders": Reach(1, asynchronous=True)})
    assert ranked([change("orders", -5)], topology=near).candidates[0].score_graph == 0.2


@pytest.mark.parametrize(
    ("signals", "score", "counts"),
    [
        ([("new", "error")], 1.0, (1, 0)),
        ([("new", "error"), ("new", "error"), ("spiking", "warning")], 1.0, (2, 1)),
        ([("spiking", "error"), ("spiking", "warning")], 0.6, (0, 2)),
        ([("new", "warning"), ("new", "info"), ("spiking", "info")], 0.0, (0, 0)),
        ([("known", "error")], 0.0, (0, 0)),
    ],
)
def test_log_score(signals, score, counts):
    templates = [template("orders", -4, status=s, level=level) for s, level in signals]
    [candidate] = ranked([change("orders", -5)], templates).candidates
    assert candidate.score_logs == score
    assert (candidate.new_error_templates, candidate.spiking_templates) == counts


def test_templates_of_another_release_do_not_count():
    others = [template("orders", -4, version="other"), template("payments", -4)]
    assert ranked([change("orders", -5)], others).candidates[0].score_logs == 0


# --- Boundaries ---

TICK = timedelta(microseconds=1)


@pytest.mark.parametrize(
    ("deployed_at", "post_onset", "score"),
    [
        (T0, False, 1.0),
        (T0 + TICK, False, 1.0),
        (after(1), False, 1.0),
        (after(1) + TICK, True, 0.15),
        (after(-20), False, 0.367879),
    ],
)
def test_time_score_around_onset(deployed_at, post_onset, score):
    [candidate] = ranked([change("orders", deployed_at)]).candidates
    assert (candidate.post_onset, candidate.score_time) == (post_onset, score)


@pytest.mark.parametrize(
    ("deployed_at", "found"),
    [(after(-90), 1), (after(-90) - TICK, 0), (ALERT, 1), (ALERT + TICK, 0)],
)
def test_candidates_are_from_90_minutes_before_onset_to_the_alert(deployed_at, found):
    assert len(ranked([change("orders", deployed_at)]).candidates) == found


@pytest.mark.parametrize("status", ["new", "spiking"])
@pytest.mark.parametrize(
    ("began_at", "counts"),
    [
        (after(-6), True),
        (after(-6) - TICK, False),
        (after(10), True),
        (after(10) + TICK, False),
    ],
)
def test_templates_count_from_60_s_before_the_deploy_to_15_min_after(began_at, counts, status):
    result = ranked([change("orders", -5)], [template("orders", began_at, status=status)])
    assert (result.candidates[0].score_logs > 0) is counts


@pytest.mark.parametrize("status", ["new", "spiking"])
def test_templates_must_begin_before_the_alert(status):
    starts_at = after(5)
    for began_at, counts in [(starts_at - TICK, True), (starts_at, False)]:
        signals = [template("orders", began_at, status=status)]
        result = ranked([change("orders", -5)], signals, starts_at=starts_at)
        assert (result.candidates[0].score_logs > 0) is counts


def test_exactly_theta_is_enough():
    # 0.35 * 0.8 + 0.35 * exp(-t / 20 min) is 0.4 at this t, to 6 decimals.
    at_theta = change("orders", T0 - timedelta(seconds=1284.529))
    below = change("orders", T0 - timedelta(seconds=1284.6))
    assert totals(ranked([at_theta])) == [("orders", 0.4)]
    assert ranked([at_theta]).verdict == "correlated"
    assert totals(ranked([below])) == [("orders", 0.399993)]
    assert ranked([below]).verdict == "no_correlated_change"


# --- Order ---


def order(changes, templates=(), **config) -> list[str]:
    result = ranked(changes, templates, **config)
    assert len({c.total_score for c in result.candidates}) == 1  # or it is no tie
    return [f"{c.event.service} {c.event.version}" for c in result.candidates]


def test_a_tie_goes_to_the_higher_graph_score():
    # Equal weights, and the first and second candidate have 0.8 + 0 and 0.2 + 0.6.
    weights = {"weight_time": 0.0, "weight_graph": 0.5, "weight_logs": 0.5}
    changes = [change("notifications", -1), change("orders", -5)]
    signals = [template("notifications", 0, status="spiking")]
    assert order(changes, signals, **weights) == ["orders abc123", "notifications abc123"]


def test_then_to_the_higher_log_score():
    weights = {"weight_time": 0.5, "weight_graph": 0.0, "weight_logs": 0.0}
    changes = [change("bff", 0.5), change("orders", 0.75)]
    signals = [template("orders", 1)]
    assert order(changes, signals, **weights) == ["orders abc123", "bff abc123"]


def test_then_to_the_one_closest_to_onset():
    assert order([change("bff", 0.75), change("orders", 0.5)]) == ["orders abc123", "bff abc123"]
    assert order([change("bff", 20), change("orders", 5)]) == ["orders abc123", "bff abc123"]


def test_then_by_service_and_version():
    changes = [
        change("orders", -5, version="b"),
        change("orders", -5, version="a"),
        change("bff", -5, version="c"),
    ]
    assert order(changes) == ["bff c", "orders a", "orders b"]


def test_the_total_is_rounded_before_it_is_compared():
    """`orders` is behind by less than 6 decimals show: a tie, which its graph score wins."""
    changes = [change("payments", T0), change("orders", T0 - timedelta(seconds=428.01))]
    assert order(changes, decimals=6) == ["orders abc123", "payments abc123"]
    unrounded = ranked(changes, decimals=12)
    assert [c.event.service for c in unrounded.candidates] == ["payments", "orders"]


def test_any_input_order_gives_the_same_bytes():
    changes = [
        change("payments", -15, rise=True),
        change("listings", -3),
        change("orders", -5, revision="1111111"),
        change("orders", -5, revision="2222222"),  # the same release at the same moment
        change("payments", 10, kind="rollback", version="old"),
    ]
    signals = [
        template("payments", -14),
        template("payments", -13, status="spiking"),
        template("orders", -4, status="spiking", level="warning"),
    ]
    outputs = {
        repr(ranked(c, s))
        for c in itertools.permutations(changes)
        for s in itertools.permutations(signals)
    }
    assert len(outputs) == 1
    assert repr(ranked(iter(changes), iter(signals))) in outputs


# --- Reasons ---


def test_reasons_have_exact_numbers():
    result = ranked(
        [change("payments", -11, rise=True), change("orders", after(-2, seconds=-30))],
        [template("payments", -10), template("payments", -9)]
        + [template("orders", -2, status="spiking")],
    )
    assert [c.reasons for c in result.candidates] == [
        (
            "deployed 11 min before onset",
            "2 calls from the checkout entry point",
            "its own errors or latency began to rise between 1 min before and 15 min after"
            " the deploy",
            "2 new error templates first seen on abc123",
        ),
        (
            "deployed 2 min 30 s before onset",
            "1 call from the checkout entry point",
            "1 error or warning template started spiking on abc123",
        ),
    ]


@pytest.mark.parametrize(
    ("service", "deployed_at", "reasons"),
    [
        ("bff", T0, ("deployed at onset", "the checkout entry point")),
        (
            "notifications",
            after(0, seconds=40),
            (
                "deployed 40 s after onset",
                "2 calls from the checkout entry point, only over an asynchronous edge",
            ),
        ),
        (
            "orders",
            after(6),
            (
                "deployed 6 min after onset: too late to be the cause",
                "1 call from the checkout entry point",
            ),
        ),
    ],
)
def test_reasons_for_the_other_cases(service, deployed_at, reasons):
    [candidate] = ranked([change(service, deployed_at)]).candidates
    assert candidate.reasons == (*reasons, "no new or spiking error templates")


# --- Freeze fingerprint ---


def variants(config) -> dict[str, object]:
    """The config with one field changed at a time, by the name of that field."""
    changed = {}
    for field in dataclasses.fields(config):
        value = getattr(config, field.name)
        if dataclasses.is_dataclass(value):
            for name, inner in variants(value).items():
                changed[f"{field.name}.{name}"] = dataclasses.replace(config, **{field.name: inner})
            continue
        if isinstance(value, timedelta):
            other = value + timedelta(milliseconds=1)
        elif isinstance(value, str):
            other = value + "x"
        elif isinstance(value, tuple):
            other = value[1:]
        else:
            other = value + 1
        changed[field.name] = dataclasses.replace(config, **{field.name: other})
    return changed


def test_the_hash_changes_with_every_setting():
    configs = variants(DEFAULT_CONFIG)
    assert {"theta", "onset.bridge", "topology.journeys"} <= set(configs)
    hashes = {ranker_config_hash(c) for c in [DEFAULT_CONFIG, *configs.values()]}
    assert len(hashes) == len(configs) + 1


def test_the_hash_changes_with_the_source_of_each_scoring_module():
    sources = scoring_sources()
    assert sorted(sources) == ["correlate.py", "onset.py", "ranker.py", "topology.py"]
    assert "def rank(" in sources["ranker.py"]
    edited = [{**sources, name: text + "#"} for name, text in sources.items()]
    hashes = {ranker_config_hash(sources=s) for s in [sources, *edited]}
    assert len(hashes) == 5


def test_the_hash_is_stable_otherwise():
    sources = scoring_sources()
    expected = ranker_config_hash()
    assert len(expected) == 64
    assert ranker_config_hash(dataclasses.replace(DEFAULT_CONFIG), dict(sources)) == expected
    backwards = dict(reversed(sources.items()))
    windows = {name: text.replace("\n", "\r\n") for name, text in sources.items()}
    assert ranker_config_hash(sources=backwards) == expected
    assert ranker_config_hash(sources=windows) == expected
