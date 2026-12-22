"""Which change most likely caused an alert, or that none did (T220, FR-005, research R3).

Pure and deterministic: the same input gives the same bytes. No I/O, no clock, no randomness and no
language model. The settings and the source of the scoring code are frozen by ranker_config_hash
before the held-out runs are scored.
"""

import dataclasses
import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from app import onset as onset_module
from app import topology as topology_module
from app.db import ChangeEvent
from app.onset import OnsetConfig
from app.topology import Topology, TopologyConfig


@dataclass(frozen=True)
class RankerConfig:
    """Every setting of the ranking model. Changing one changes the freeze fingerprint."""

    weight_time: float = 0.35
    weight_graph: float = 0.35
    weight_logs: float = 0.30

    lookback: timedelta = timedelta(minutes=90)
    tau: timedelta = timedelta(minutes=20)
    # t0 is only known to within a sample or two, so a change this soon after it can be the cause.
    onset_margin: timedelta = timedelta(seconds=60)
    time_post_onset: float = 0.15

    graph_risen: float = 1.0
    graph_near: float = 0.8
    graph_far: float = 0.5
    graph_async: float = 0.2
    near_distance: int = 1

    logs_new: float = 1.0
    logs_spiking: float = 0.6

    theta: float = 0.40
    decimals: int = 6

    # onset.effect_before and effect_after are also the window for log templates.
    onset: OnsetConfig = OnsetConfig()
    topology: TopologyConfig = TopologyConfig()


DEFAULT_CONFIG = RankerConfig()


@dataclass(frozen=True)
class Change:
    event: ChangeEvent
    change_type: str
    # From onset.rose_after_deploy for this service and deployed_at.
    red_rise: bool = False


@dataclass(frozen=True)
class TemplateSignal:
    """One log template that is new, or spiking, on one release."""

    env: str
    service: str
    version: str
    level: str
    status: str  # "new" or "spiking"
    began_at: datetime  # first seen, or when the spike started


@dataclass(frozen=True)
class Candidate:
    rank: int
    event: ChangeEvent
    change_type: str
    post_onset: bool
    total_score: float
    score_time: float
    score_graph: float
    score_logs: float
    new_error_templates: int
    spiking_templates: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Ranking:
    verdict: str  # "correlated" or "no_correlated_change"
    suspect: Candidate | None
    candidates: tuple[Candidate, ...]


def rank(
    changes: Iterable[Change],
    templates: Iterable[TemplateSignal],
    *,
    env: str,
    onset_at: datetime,
    starts_at: datetime,
    topology: Topology,
    config: RankerConfig = DEFAULT_CONFIG,
) -> Ranking:
    signals = list(templates)
    scored = [
        _score(change, signals, onset_at, starts_at, topology, config)
        for change in changes
        if change.event.env == env
        and change.change_type != "initial_baseline"
        and onset_at - config.lookback <= change.event.deployed_at <= starts_at
    ]
    scored.sort(key=lambda candidate: _order(candidate, onset_at))
    candidates = tuple(dataclasses.replace(c, rank=n) for n, c in enumerate(scored, start=1))
    # Pre-onset candidates come first, so if the first one is post-onset there is no other.
    best = candidates[0] if candidates else None
    if best and not best.post_onset and best.total_score >= config.theta:
        return Ranking("correlated", best, candidates)
    return Ranking("no_correlated_change", None, candidates)


def _order(candidate: Candidate, onset_at: datetime) -> tuple:
    event = candidate.event
    return (
        candidate.post_onset,
        -candidate.total_score,
        -candidate.score_graph,
        -candidate.score_logs,
        abs(onset_at - event.deployed_at),
        event.service,
        event.version,
        # Only for two events of one release, so that the input order never shows.
        event.event_id,
    )


def _score(
    change: Change,
    templates: list[TemplateSignal],
    onset_at: datetime,
    starts_at: datetime,
    topology: Topology,
    config: RankerConfig,
) -> Candidate:
    event = change.event
    post_onset = event.deployed_at > onset_at + config.onset_margin
    new, spiking = _count_templates(event, templates, starts_at, config)
    score_time = _score_time(event.deployed_at, onset_at, post_onset, config)
    score_graph = _score_graph(change, topology, config)
    score_logs = config.logs_new if new else config.logs_spiking if spiking else 0.0
    total = (
        config.weight_time * score_time
        + config.weight_graph * score_graph
        + config.weight_logs * score_logs
    )
    return Candidate(
        rank=0,  # set once all are ordered
        event=event,
        change_type=change.change_type,
        post_onset=post_onset,
        total_score=round(total, config.decimals),
        score_time=round(score_time, config.decimals),
        score_graph=score_graph,
        score_logs=score_logs,
        new_error_templates=new,
        spiking_templates=spiking,
        reasons=(
            _time_reason(event.deployed_at, onset_at, post_onset),
            *_graph_reasons(change, topology, config),
            *_log_reasons(event.version, new, spiking),
        ),
    )


def _score_time(
    deployed_at: datetime, onset_at: datetime, post_onset: bool, config: RankerConfig
) -> float:
    if post_onset:
        return config.time_post_onset
    if deployed_at > onset_at:
        return 1.0
    return math.exp(-((onset_at - deployed_at) / config.tau))


def _score_graph(change: Change, topology: Topology, config: RankerConfig) -> float:
    reach = topology.services.get(change.event.service)
    if reach is None:
        return 0.0
    if change.red_rise:
        return config.graph_risen
    if reach.asynchronous:
        return config.graph_async
    return config.graph_near if reach.distance <= config.near_distance else config.graph_far


def _count_templates(
    event: ChangeEvent, templates: list[TemplateSignal], starts_at: datetime, config: RankerConfig
) -> tuple[int, int]:
    """New error templates, and spiking error or warning ones, that this deploy can explain."""
    first = event.deployed_at - config.onset.effect_before
    last = event.deployed_at + config.onset.effect_after
    release = (event.env, event.service, event.version)
    found = [
        (t.status, t.level)
        for t in templates
        if (t.env, t.service, t.version) == release
        and first <= t.began_at <= last
        and t.began_at < starts_at
    ]
    new = found.count(("new", "error"))
    return new, found.count(("spiking", "error")) + found.count(("spiking", "warning"))


# --- Reasons ---


def _time_reason(deployed_at: datetime, onset_at: datetime, post_onset: bool) -> str:
    if deployed_at == onset_at:
        return "deployed at onset"
    if deployed_at < onset_at:
        return f"deployed {_span(onset_at - deployed_at)} before onset"
    after = f"deployed {_span(deployed_at - onset_at)} after onset"
    return f"{after}: too late to be the cause" if post_onset else after


def _graph_reasons(change: Change, topology: Topology, config: RankerConfig) -> list[str]:
    reach = topology.services.get(change.event.service)
    if reach is None:
        return [f"not part of the {topology.journey} journey"]
    if reach.distance == 0:
        where = f"the {topology.journey} entry point"
    else:
        calls = _count(reach.distance, "call")
        where = f"{calls} from the {topology.journey} entry point"
        if reach.asynchronous:
            where += ", only over an asynchronous edge"
    if not change.red_rise:
        return [where]
    before, after = _span(config.onset.effect_before), _span(config.onset.effect_after)
    rise = f"began to rise between {before} before and {after} after the deploy"
    return [where, f"its own errors or latency {rise}"]


def _log_reasons(version: str, new: int, spiking: int) -> list[str]:
    reasons = []
    if new:
        reasons.append(f"{_count(new, 'new error template')} first seen on {version}")
    if spiking:
        templates = _count(spiking, "error or warning template")
        reasons.append(f"{templates} started spiking on {version}")
    return reasons or ["no new or spiking error templates"]


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _span(length: timedelta) -> str:
    """Such as "11 min", "2 min 30 s" or "40 s", to the nearest second."""
    minutes, seconds = divmod(round(length.total_seconds()), 60)
    parts = [f"{minutes} min"] if minutes else []
    if seconds or not minutes:
        parts.append(f"{seconds} s")
    return " ".join(parts)


# --- Freeze fingerprint ---


def scoring_sources() -> dict[str, str]:
    """The scoring code, by file name. The only function here that reads files."""
    # correlate.py decides what the ranker is given. It imports this module, so it is only named.
    correlate = Path(__file__).with_name("correlate.py")
    paths = [Path(p) for p in (__file__, onset_module.__file__, topology_module.__file__)]
    paths.append(correlate)
    return {path.name: path.read_text(encoding="utf-8") for path in paths}


def ranker_config_hash(
    config: RankerConfig = DEFAULT_CONFIG, sources: Mapping[str, str] | None = None
) -> str:
    """SHA256 over the settings and the scoring code: any change to either changes it."""
    texts = scoring_sources() if sources is None else sources
    frozen = {
        "config": dataclasses.asdict(config),
        "sources": {
            name: text.replace("\r\n", "\n").replace("\r", "\n") for name, text in texts.items()
        },
    }
    canonical = json.dumps(frozen, sort_keys=True, separators=(",", ":"), default=_seconds)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _seconds(value: object) -> float:
    if isinstance(value, timedelta):
        return value.total_seconds()
    raise TypeError(f"{type(value).__name__} is not a setting that can be frozen")
