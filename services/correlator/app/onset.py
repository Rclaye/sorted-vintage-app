"""When the symptom behind an alert began, and whether a service got worse after a deploy (T218).

Burn-rate alerts fire up to 24 minutes after the fault. Counting back from the alert instead of
from the symptom would favour whatever was deployed last over the change that did it (research R3).
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from statistics import median

from app.sources import Prometheus, SourceError
from app.topology import DEFAULT_TOPOLOGY, TopologyConfig, journey_of, journey_services

log = logging.getLogger(__name__)

# (Unix seconds, value), oldest first, as Prometheus returns them.
Samples = list[tuple[float, float]]


@dataclass(frozen=True)
class OnsetConfig:
    """Part of RankerConfig, so part of the freeze fingerprint."""

    lookback: timedelta = timedelta(minutes=90)
    step: timedelta = timedelta(seconds=30)
    # The longest time between two bad samples that still belong to one run.
    bridge: timedelta = timedelta(minutes=3)
    min_samples: int = 2
    # 1x burn: 1 minus the objective.
    burn_thresholds: tuple[tuple[str, float], ...] = (
        ("browse_availability", 0.001),
        ("browse_latency", 0.01),
        ("checkout_availability", 0.01),
        ("checkout_latency", 0.05),
    )
    # A rise of a service's own errors or latency: at least the floor, and this many times its
    # baseline.
    baseline: timedelta = timedelta(minutes=30)
    error_floor: float = 0.01
    error_factor: float = 3.0
    p95_floor_s: float = 0.25
    p95_factor: float = 2.0
    # Where a deploy's effect must begin. Argo CD writes its event 10-35 s after new pods start,
    # once the app is Healthy, so the effect can come before the event.
    effect_before: timedelta = timedelta(seconds=60)
    effect_after: timedelta = timedelta(minutes=15)


DEFAULT_ONSET = OnsetConfig()


@dataclass(frozen=True)
class Onset:
    onset_at: datetime
    onset_source: str  # "sli_rate5m", "service_red" or "alert_starts_at"


@dataclass(frozen=True)
class Rise:
    began_at: float
    # The last sample that was still as bad as a rise from the same baseline.
    lasted_until: float


async def estimate_onset(
    prometheus: Prometheus,
    env: str,
    sli: str,
    starts_at: datetime,
    config: OnsetConfig = DEFAULT_ONSET,
    topology: TopologyConfig = DEFAULT_TOPOLOGY,
) -> Onset:
    """`t0`. A symptom older than the lookback gets the time of the first sample inside it."""
    end = _whole_second(starts_at)
    since = end - config.lookback
    threshold = dict(config.burn_thresholds).get(sli)
    if threshold is None:  # never put an unknown name into a query
        log.warning("no burn threshold for this SLI: onset is not read from it")
    else:
        promql = f"slo:{sli}:bad_ratio_rate5m{{namespace={_quoted(env)}}}"
        samples = await _samples(prometheus, promql, since, end, config)
        began_at = run_into(samples, threshold, end, config)
        if began_at is not None:
            return Onset(_moment(began_at), "sli_rate5m")

    services = journey_services(journey_of(sli), topology)
    found = await asyncio.gather(
        *(service_rises(prometheus, env, s, since, end, config) for s in services)
    )
    latest = (end - config.bridge).timestamp()
    leading = [r.began_at for rises in found for r in rises if r.lasted_until >= latest]
    if leading:
        return Onset(_moment(min(leading)), "service_red")
    return Onset(starts_at, "alert_starts_at")


async def rose_after_deploy(
    prometheus: Prometheus,
    env: str,
    service: str,
    deployed_at: datetime,
    starts_at: datetime,
    config: OnsetConfig = DEFAULT_ONSET,
) -> bool:
    """Whether the service's own errors or latency began to rise because of this deploy, in time.

    Nothing after `starts_at` is read: how much of it exists depends on when this runs.
    """
    deploy = _whole_second(deployed_at)
    first = deploy - config.effect_before
    last = deploy + config.effect_after
    # From a bridge earlier, to see a rise that was already going on; to a bridge later, to see
    # the second sample of a rise that began at the very end.
    until = min(last + config.bridge, _whole_second(starts_at))
    rises = await service_rises(prometheus, env, service, first - config.bridge, until, config)
    return any(first.timestamp() <= rise.began_at <= last.timestamp() for rise in rises)


async def service_rises(
    prometheus: Prometheus,
    env: str,
    service: str,
    start: datetime,
    end: datetime,
    config: OnsetConfig = DEFAULT_ONSET,
) -> list[Rise]:
    """Every rise of the service's 5-minute 5xx ratio or p95 that began in [start, end]."""
    # Kubernetes probes are left out: they outnumber the requests, which hides slow ones from the
    # p95, and a new pod answers 503 to them until it is ready.
    labels = f'namespace={_quoted(env)},service={_quoted(service)},route!="/healthz"'
    name = "http_server_request_duration_seconds"
    total = f"sum(rate({name}_count{{{labels}}}[5m]))"
    failed = f'sum(rate({name}_count{{{labels},status=~"5.."}}[5m]))'
    # "or": a service that never failed has no 5xx series, which is a ratio of 0 and not a hole.
    errors = f"({failed} or 0 * {total}) / {total}"
    p95 = f"histogram_quantile(0.95, sum by (le) (rate({name}_bucket{{{labels}}}[5m])))"
    since = start - config.baseline
    error_samples, p95_samples = await asyncio.gather(
        _samples(prometheus, errors, since, end, config),
        _samples(prometheus, p95, since, end, config),
    )
    return find_rises(
        error_samples, start, config.error_floor, config.error_factor, config
    ) + find_rises(p95_samples, start, config.p95_floor_s, config.p95_factor, config)


def run_into(
    samples: Samples, threshold: float, starts_at: datetime, config: OnsetConfig = DEFAULT_ONSET
) -> float | None:
    """The start of the run of samples above the threshold that leads into the alert.

    Walks back from the alert and stops at the first gap that is too long to bridge, so an
    earlier, separate blip is not reached.
    """
    bridge = config.bridge.total_seconds()
    began_at = starts_at.timestamp()
    count = 0
    for ts, value in reversed(samples):
        if value > threshold:
            if began_at - ts > bridge:
                break
            began_at = ts
            count += 1
    return began_at if count >= config.min_samples else None


def find_rises(
    samples: Samples,
    start: datetime,
    floor: float,
    factor: float,
    config: OnsetConfig = DEFAULT_ONSET,
) -> list[Rise]:
    """A rise begins with `min_samples` in a row at or above both the floor and `factor` times the
    median of the baseline period before each of them. Samples before `start` are only baseline.

    A sample with nothing before it is never a rise: it may have been that bad all along.
    """
    bridge = config.bridge.total_seconds()
    levels = [_level(samples, i, floor, factor, config) for i in range(len(samples))]
    rises: list[Rise] = []
    last_bad = None  # the last sample of the rise being followed
    for i, (ts, _) in enumerate(samples):
        if ts < start.timestamp() or not _is_bad(samples, levels, i):
            continue
        if last_bad is not None and ts - last_bad <= bridge:
            last_bad = ts
            continue
        row = range(i, i + config.min_samples)
        if row[-1] >= len(samples) or not all(_is_bad(samples, levels, j) for j in row):
            continue
        if any(b[0] - a[0] > bridge for a, b in pairwise(samples[i : row[-1] + 1])):
            continue
        last_bad = ts
        rises.append(Rise(ts, _lasted_until(samples[i:], levels[i], bridge)))
    return rises


def _is_bad(samples: Samples, levels: list[float | None], i: int) -> bool:
    level = levels[i]
    return level is not None and samples[i][1] >= level


def _level(
    samples: Samples, i: int, floor: float, factor: float, config: OnsetConfig
) -> float | None:
    """What sample `i` must reach to count as risen, or None without a baseline."""
    ts = samples[i][0]
    since = ts - config.baseline.total_seconds()
    before = [value for t, value in samples[:i] if t >= since]
    return max(floor, factor * median(before)) if before else None


def _lasted_until(samples: Samples, level: float, bridge: float) -> float:
    """Judged against the baseline from before the rise. The moving one takes in the fault itself,
    so after half the baseline period a steady fault would no longer look like a rise."""
    last = samples[0][0]
    for ts, value in samples:
        if ts - last > bridge:
            break
        if value >= level:
            last = ts
    return last


async def _samples(
    prometheus: Prometheus, promql: str, start: datetime, end: datetime, config: OnsetConfig
) -> Samples:
    """Empty if Prometheus gives no usable answer: the caller then falls back."""
    try:
        series = await prometheus.query_range(promql, start, end, config.step)
    except SourceError as exc:
        log.warning("onset signal not read: taken as no data", extra={"cause": str(exc)})
        return []
    # Each query selects one series. If there were more, the worst value at each time counts.
    worst: dict[float, float] = {}
    for ts, value in (sample for s in series for sample in s.samples):
        worst[ts] = max(value, worst.get(ts, value))
    return sorted(worst.items())


def _quoted(label_value: str) -> str:
    """As a PromQL string, so that a label value cannot change the query."""
    return json.dumps(label_value)


def _whole_second(moment: datetime) -> datetime:
    """Prometheus keeps milliseconds. Without fractions, 3 minutes is exactly 3 minutes."""
    return moment.replace(microsecond=0)


def _moment(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)
