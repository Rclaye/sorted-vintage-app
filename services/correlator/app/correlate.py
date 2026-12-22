"""From evidence to a verdict (T222, T223): what the ranker is given, and what its answer means.

Pure: no I/O, no clock and no randomness. The webhook, `correlate` and `capture` all come through
here, so live and offline cannot differ. ranker_config_hash covers this file.
"""

import dataclasses
import hashlib
import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.bundle import RUNTIME, Alert, Evidence
from app.db import utc_text
from app.onset import Onset, find_onset, has_risen, sli_metric
from app.ranker import DEFAULT_CONFIG, Candidate, Change, RankerConfig, TemplateSignal, rank
from app.topology import confirm, journey_services

DEGRADED = "degraded"

# Evidence that could not be read, as opposed to evidence that is not there.
CHANGES = "change events"
SLI = "SLI series"
RED = "service series"
TEMPLATES = "log templates"


@dataclass(frozen=True)
class Judgement:
    verdict: str  # "correlated", "no_correlated_change" or "degraded"
    onset: Onset
    topology_source: str
    suspect: Candidate | None = None
    # Of the best change that can be the cause. A change after onset can score more, and is not it.
    top_score: float | None = None
    candidates: tuple[Candidate, ...] = ()


def is_degraded(unread: Collection[str]) -> bool:
    """Without the SLI the services' own series still show the onset, and the other way round. The
    runtime graph never decides anything, so it is not in this list."""
    return CHANGES in unread or TEMPLATES in unread or {SLI, RED} <= set(unread)


def evaluate(
    evidence: Evidence, unread: Collection[str] = (), config: RankerConfig = DEFAULT_CONFIG
) -> Judgement:
    alert = evidence.alert
    if alert is None:
        raise ValueError("no alert fired, so there is nothing to explain")
    services = journey_services(alert.journey, config.topology)
    red = {service: evidence.red(service) for service in services}
    sli = _sli(evidence, alert)
    samples = next((s.samples for s in evidence.sli_series if s.metric == sli_metric(sli)), [])
    onset = find_onset(sli, samples, red.values(), alert.starts_at, config.onset)
    runtime = [edge for edge, source in evidence.edges if source == RUNTIME]
    topology = confirm(alert.journey, runtime, config.topology)
    if is_degraded(unread):
        return Judgement(DEGRADED, onset, topology.source)

    changes = [
        Change(
            change.event,
            change.change_type,
            red_rise=change.event.service in red
            and has_risen(
                red[change.event.service], change.event.deployed_at, alert.starts_at, config.onset
            ),
        )
        for change in evidence.changes
    ]
    ranking = rank(
        changes,
        _signals(evidence, alert.env),
        env=alert.env,
        onset_at=onset.onset_at,
        starts_at=alert.starts_at,
        topology=topology,
        config=config,
    )
    candidates = ranking.candidates
    if not services:
        why = f"there is no service map for a {alert.journey} alert: the graph score is 0"
        candidates = tuple(dataclasses.replace(c, reasons=(*c.reasons, why)) for c in candidates)
    before_onset = [c for c in candidates if not c.post_onset]
    return Judgement(
        verdict=ranking.verdict,
        onset=onset,
        topology_source=topology.source,
        suspect=candidates[0] if ranking.suspect else None,
        top_score=before_onset[0].total_score if before_onset else None,
        candidates=candidates,
    )


def _sli(evidence: Evidence, alert: Alert) -> str:
    """A bundle that was not captured by this service may only show it by its one series."""
    if alert.slo is None and len(evidence.sli_series) == 1:
        return evidence.sli_series[0].metric.removeprefix("slo:").partition(":")[0]
    return alert.slo or ""


def _signals(evidence: Evidence, env: str) -> list[TemplateSignal]:
    began = [
        (t, t.first_seen_at if t.status == "new" else t.spike_began_at)
        for t in evidence.templates
        if t.status in ("new", "spiking")
    ]
    return [
        TemplateSignal(env, t.service, t.version, t.level, t.status, began_at)
        for t, began_at in began
        if began_at is not None
    ]


# --- As the API, the state file and the command line show it ---


def incident_id(alert: Alert) -> str:
    parts = [alert.env, alert.journey, utc_text(alert.starts_at)]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def verdict_record(
    alert: Alert,
    judgement: Judgement,
    *,
    verdict_id: str,
    config_hash: str,
    latency_ms: int,
    created_at: datetime,
    config: RankerConfig = DEFAULT_CONFIG,
) -> dict[str, Any]:
    """Every column of correlation_verdicts, and the candidates as in the API contract."""
    suspect = judgement.suspect
    return {
        "verdict_id": verdict_id,
        "incident_id": incident_id(alert),
        "alert_fingerprint": alert.fingerprint,
        "alert_name": alert.alert_name,
        "env": alert.env,
        "journey": alert.journey,
        "severity": alert.severity,
        "status": "resolved" if alert.ends_at else "firing",
        "verdict": judgement.verdict,
        "abstention_threshold": config.theta,
        "ranker_config_hash": config_hash,
        "starts_at": utc_text(alert.starts_at),
        "ends_at": alert.ends_at and utc_text(alert.ends_at),
        "onset_at": utc_text(judgement.onset.onset_at),
        "onset_source": judgement.onset.onset_source,
        "topology_source": judgement.topology_source,
        "top_suspect_service": suspect and suspect.event.service,
        "top_suspect_version": suspect and suspect.event.version,
        "top_score": judgement.top_score,
        "latency_ms": latency_ms,
        "created_at": utc_text(created_at),
        "candidates": [_candidate(c) for c in judgement.candidates],
    }


def _candidate(candidate: Candidate) -> dict[str, Any]:
    event = candidate.event
    return {
        "rank": candidate.rank,
        "event_id": event.event_id,
        "service": event.service,
        "version": event.version,
        "revision": event.revision,
        "change_type": candidate.change_type,
        "deployed_at": utc_text(event.deployed_at),
        "post_onset": candidate.post_onset,
        "total_score": candidate.total_score,
        "score_time": candidate.score_time,
        "score_graph": candidate.score_graph,
        "score_logs": candidate.score_logs,
        "new_error_templates": candidate.new_error_templates,
        "spiking_templates": candidate.spiking_templates,
        "reasons": list(candidate.reasons),
    }
