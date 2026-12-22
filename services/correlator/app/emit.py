"""Where a verdict is shown: one JSON log line, one Grafana annotation, two metrics (T221, FR-007).

The annotation client can only POST to one path of one server. Grafana being down is logged and
counted, and never changes or delays a verdict for long.
"""

import asyncio
import logging
import math
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import httpx
from prometheus_client import CollectorRegistry, Counter, Histogram

from app.onset import DEFAULT_ONSET
from app.sources import NotAllowedError

log = logging.getLogger(__name__)
# A log line, but also an output of the service: LOG_LEVEL does not switch it off.
_verdicts = logging.getLogger(f"{__name__}.verdict")
_verdicts.setLevel(logging.INFO)

ANNOTATIONS = "/api/annotations"
TIMEOUT_S = 3.0

LOGGED = (
    "verdict_id",
    "incident_id",
    "env",
    "alert_name",
    "verdict",
    "onset_at",
    "onset_source",
    "topology_source",
    "top_suspect_service",
    "top_suspect_version",
    "top_score",
    "abstention_threshold",
    "ranker_config_hash",
    "latency_ms",
)

# --- Metrics. Both names come from a webhook, so only the known ones become a label. ---

OTHER = "other"
ENVS = ("sv-dev", "sv-prod")
# As in gitops platform/observability/alerts/slo-burn.yaml.
SLO_ALERTS = {
    f"{sli.title().replace('_', '')}{speed}Burn": sli
    for sli, _ in DEFAULT_ONSET.burn_thresholds
    for speed in ("Fast", "Slow")
}
VERDICTS = ("correlated", "no_correlated_change", "degraded")
BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0)


class VerdictMetrics:
    def __init__(self, registry: CollectorRegistry, envs: Iterable[str] = ()):
        self._envs = {*ENVS, *envs}
        self._verdicts = Counter(
            "change_correlations",
            "Verdicts on alerts: one for each incident.",
            ["env", "alertname", "verdict"],
            registry=registry,
        )
        self._duration = Histogram(
            "change_correlation_duration_seconds",
            "From the arrival of an alert to its verdict.",
            ["env"],
            buckets=BUCKETS,
            registry=registry,
        )
        self.annotation_failures = Counter(
            "change_correlation_annotation_failures",
            "Verdicts that Grafana did not take.",
            registry=registry,
        )
        # Shown as 0 from the start: increase() cannot see a counter that begins at 1.
        for env in self._envs:
            for alert_name in (*SLO_ALERTS, OTHER):
                for verdict in VERDICTS:
                    self._verdicts.labels(env, alert_name, verdict)

    def record(self, verdict: dict[str, Any]) -> None:
        env = verdict["env"] if verdict["env"] in self._envs else OTHER
        alert_name = verdict["alert_name"] if verdict["alert_name"] in SLO_ALERTS else OTHER
        self._verdicts.labels(env, alert_name, verdict["verdict"]).inc()
        self._duration.labels(env).observe(verdict["latency_ms"] / 1000)


# --- Grafana ---


class AnnotateOnlyTransport(httpx.AsyncBaseTransport):
    """Lets through a POST to the annotations path of one server. Anything else raises before a
    connection opens."""

    def __init__(self, base_url: str, inner: httpx.AsyncBaseTransport):
        self._target = httpx.URL(base_url).join(ANNOTATIONS)
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or request.url != self._target:
            raise NotAllowedError(f"{request.method} is not allowed: annotations only")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class GrafanaError(RuntimeError):
    """Grafana did not take the annotation. Never holds its answer or the login."""


class Grafana:
    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = TIMEOUT_S,
    ):
        """Tests pass a fake transport; it is wrapped like the real one."""
        inner = transport or httpx.AsyncHTTPTransport()
        self._timeout_s = timeout_s
        self._http = httpx.AsyncClient(
            base_url=base_url,
            auth=httpx.BasicAuth(user, password),
            transport=AnnotateOnlyTransport(base_url, inner),
            timeout=timeout_s,
            trust_env=False,  # no proxy, and no other login from a .netrc file
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def annotate(self, body: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(self._timeout_s):
                response = await self._http.post(ANNOTATIONS, json=body)
        except TimeoutError as exc:
            raise GrafanaError(f"no answer in {self._timeout_s:g} s") from exc
        except httpx.HTTPError as exc:
            raise GrafanaError(type(exc).__name__) from exc
        if response.status_code != 200:
            raise GrafanaError(f"HTTP {response.status_code}")


def annotation(verdict: dict[str, Any]) -> dict[str, Any]:
    onset_at = datetime.fromisoformat(verdict["onset_at"])
    env, alert_name = verdict["env"], verdict["alert_name"]
    tags = ["correlation", f"env:{env}", f"alert:{alert_name}", f"verdict:{verdict['verdict']}"]
    if verdict["verdict"] == "correlated":
        service, version = verdict["top_suspect_service"], verdict["top_suspect_version"]
        tags.append(f"suspect:{service}:{version}")
    return {
        "time": round(onset_at.timestamp() * 1000),
        "tags": tags,
        "text": _text(verdict, onset_at),
    }


def _text(verdict: dict[str, Any], onset_at: datetime) -> str:
    alert = f"{verdict['alert_name']} ({verdict['env']})"
    score, theta = verdict["top_score"], verdict["abstention_threshold"]
    if verdict["verdict"] == "degraded":
        return f"No verdict on {alert}: evidence could not be read"
    if verdict["verdict"] == "correlated":
        suspect = f"{verdict['top_suspect_service']}@{verdict['top_suspect_version']}"
        return f"Correlated {alert}: {suspect} (score {score:.2f}, onset {onset_at:%H:%M:%SZ})"
    if score is None:
        return f"No correlated change for {alert} (no change before the onset)"
    # Cut, not rounded: 0.399 is not "0.40 < 0.40".
    return f"No correlated change for {alert} (max score {_cut(score)} < {theta:.2f})"


def _cut(score: float) -> str:
    return f"{math.floor(round(score * 100, 4)) / 100:.2f}"


# --- All of them ---


class Emitter:
    def __init__(self, metrics: VerdictMetrics, grafana: Grafana | None):
        self._metrics = metrics
        self._grafana = grafana

    async def emit(self, verdict: dict[str, Any]) -> None:
        """Call it once for each verdict. It does not raise."""
        fields = {name: verdict[name] for name in LOGGED}
        _verdicts.info(
            "correlation verdict",
            extra={"level": "info", "event": "correlation_verdict", **fields},
        )
        self._metrics.record(verdict)
        if self._grafana is None:
            return
        try:
            await self._grafana.annotate(annotation(verdict))
        except Exception as exc:
            self._metrics.annotation_failures.inc()
            cause = str(exc) if isinstance(exc, GrafanaError) else type(exc).__name__
            log.warning("Grafana annotation not written", extra={"cause": cause})
