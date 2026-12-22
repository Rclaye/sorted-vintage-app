"""Reads the evidence for one verdict: from the state file and, with GET only, from Prometheus."""

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.bundle import (
    RUNTIME,
    STATIC,
    Alert,
    Evidence,
    LogTemplate,
    RecordedChange,
    SavedEvent,
    SliSeries,
    red_keys,
)
from app.correlate import CHANGES, RED, SLI, TEMPLATES
from app.db import Database, from_ns
from app.miner import READ_DELAY, checkpoint_key, safe_name
from app.onset import Samples, read_samples, red_queries, sli_metric, sli_query
from app.ranker import DEFAULT_CONFIG, RankerConfig
from app.sources import Prometheus, SourceError
from app.topology import Edge, journey_of, journey_services, runtime_edges

log = logging.getLogger(__name__)

RUNTIME_GRAPH = "runtime graph"
# A webhook comes seconds after the alert began. This much older is a miner that stopped.
MINED_SLACK = READ_DELAY + timedelta(minutes=1)


@dataclass(frozen=True)
class Collected:
    evidence: Evidence
    # What could not be read, by the names in app/correlate.py, and why. A series Prometheus does
    # not have was read: it is empty.
    unread: dict[str, str]
    mined_to: datetime | None  # None: the logs of this environment are not mined


async def collect(
    db: Database,
    prometheus: Prometheus | None,
    env: str,
    until: datetime,
    alert: Alert | None,
    config: RankerConfig = DEFAULT_CONFIG,
) -> Collected:
    """Everything up to `until`, the start of the alert. Without an alert: of every journey."""
    unread: dict[str, str] = {}
    if alert is None:
        slis = [sli for sli, _ in config.onset.burn_thresholds]
    else:
        slis = [alert.slo] if alert.slo else []
    journeys = sorted({journey_of(sli) for sli in slis})

    stored, sampled = await asyncio.gather(
        _from_state(db, env, until, config, unread),
        _from_prometheus(prometheus, env, slis, journeys, until, config, unread),
    )
    changes, templates, mined_to = stored
    sli_series, red_series, runtime = sampled
    edges = [
        (edge, STATIC)
        for journey, journey_edges in config.topology.journeys
        if journey in journeys
        for edge in journey_edges
    ]
    edges += [(edge, RUNTIME) for edge in sorted(runtime)]
    if unread:
        log.warning("evidence not read", extra={"causes": unread})
    evidence = Evidence(
        alert=alert,
        changes=changes,
        sli_series=sli_series,
        red_series=red_series,
        edges=tuple(edges),
        templates=templates,
    )
    return Collected(evidence, unread, mined_to)


def series_reach(config: RankerConfig) -> timedelta:
    """How long before the alert the series begin: onset can be `onset.lookback` before it, a deploy
    `lookback` before that, and a rise needs its baseline before the deploy. Whole steps, so that
    the samples fall on the same times as in estimate_onset."""
    onset = config.onset
    rise = onset.effect_before + onset.bridge + onset.baseline
    reach = onset.lookback + config.lookback + rise
    return -(-reach // onset.step) * onset.step


async def _from_state(
    db: Database, env: str, until: datetime, config: RankerConfig, unread: dict[str, str]
) -> tuple[tuple[RecordedChange, ...], tuple[LogTemplate, ...], datetime | None]:
    since = until - series_reach(config)

    def read():
        seen_ns = db.checkpoint(checkpoint_key(env))
        return db.changes(env, since, until), db.signals(env, since, until), seen_ns

    try:
        rows, signals, seen_ns = await asyncio.to_thread(read)
    except sqlite3.Error as exc:
        unread[CHANGES] = unread[TEMPLATES] = f"state file: {type(exc).__name__}"
        return (), (), None
    mined_to = None if seen_ns is None else from_ns(seen_ns)
    suspects = any(row["change_type"] != "initial_baseline" for row in rows)
    # With no change to explain, the templates cannot matter. This is the ordinary case for an alert
    # about a platform namespace, which nobody mines.
    if suspects and (mined_to is None or mined_to < until - MINED_SLACK):
        unread[TEMPLATES] = "the logs of this environment are not mined up to the alert"
    return tuple(map(_change, rows)), tuple(map(_template, signals)), mined_to


def _change(row: dict) -> RecordedChange:
    event = SavedEvent(
        env=row["env"],
        app_name=row["app_name"],
        service=row["service"],
        version=row["version"],
        revision=row["revision"],
        deployed_at=datetime.fromisoformat(row["deployed_at"]),
        saved_id=row["event_id"],
    )
    return RecordedChange(event, row["change_type"], row["prior_version"])


def _template(row: dict) -> LogTemplate:
    began = row["spike_began_at"]
    times = {
        "first_seen_at": datetime.fromisoformat(row["first_seen_at"]),
        "spike_began_at": began and datetime.fromisoformat(began),
    }
    return LogTemplate(**{**row, **times})


async def _from_prometheus(
    prometheus: Prometheus | None,
    env: str,
    slis: list[str],
    journeys: list[str],
    until: datetime,
    config: RankerConfig,
    unread: dict[str, str],
) -> tuple[tuple[SliSeries, ...], dict[str, Samples], set[Edge]]:
    if not slis:  # no service map, so no series is about this alert
        return (), {}, set()
    services = sorted({s for j in journeys for s in journey_services(j, config.topology)})
    if prometheus is None:
        unread |= dict.fromkeys((SLI, RED, RUNTIME_GRAPH), "PROMETHEUS_URL is not set")
        return (), {}, set()

    end = until.replace(microsecond=0)
    start = end - series_reach(config)

    async def samples(promql: str, evidence: str) -> Samples:
        try:
            return await read_samples(prometheus, promql, start, end, config.onset)
        except SourceError as exc:
            unread[evidence] = str(exc)
            return []

    async def graph() -> set[Edge]:
        try:
            edges = await runtime_edges(prometheus, until, config.topology)
        except SourceError as exc:
            unread[RUNTIME_GRAPH] = str(exc)
            return set()
        # Names come from trace data, so anything that is not a plain name is left out.
        return {e for e in edges if all(safe_name(n) == n for n in (e.client, e.server))}

    queries = [(sli_query(env, sli), SLI) for sli in slis]
    queries += [(promql, RED) for service in services for promql in red_queries(env, service)]
    runtime, *found = await asyncio.gather(graph(), *(samples(*query) for query in queries))
    thresholds = dict(config.onset.burn_thresholds)
    series = tuple(SliSeries(sli_metric(sli), thresholds[sli], found.pop(0)) for sli in slis)
    keys = [key for service in services for key in red_keys(service)]
    return series, dict(zip(keys, found, strict=True)), runtime
