"""Read-only access to Prometheus and Loki, and the change events Loki holds (T213).

Every request goes through ReadOnlyTransport, which lets through only a GET to a query path of the
one server the client was made for. Anything else raises before a connection opens, so the
correlator cannot change what it observes (FR-007, SC-005).
"""

import asyncio
import json
import logging
import math
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.db import ChangeEvent, Database

log = logging.getLogger(__name__)

# For a whole request, not each read: a verdict is due within 30 s (SC-001).
TIMEOUT_S = 10.0


class NotAllowedError(RuntimeError):
    """A request the correlator is not allowed to make."""


class SourceError(RuntimeError):
    """Prometheus or Loki gave no usable answer. Never holds the query or the response text."""


class ReadOnlyTransport(httpx.AsyncBaseTransport):
    def __init__(self, base_url: str, paths: frozenset[str], inner: httpx.AsyncBaseTransport):
        self._server = _server(httpx.URL(base_url))
        self._paths = paths
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if request.method != "GET" or _server(url) != self._server or url.path not in self._paths:
            raise NotAllowedError(f"{request.method} {url.path} is not allowed: read-only client")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _server(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


class _Source:
    name: str
    paths: frozenset[str]

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = TIMEOUT_S,
    ):
        """Tests pass a fake transport; it is wrapped like the real one."""
        inner = transport or httpx.AsyncHTTPTransport()
        self._timeout_s = timeout_s
        self._http = httpx.AsyncClient(
            base_url=base_url,
            transport=ReadOnlyTransport(base_url, self.paths, inner),
            timeout=timeout_s,
            trust_env=False,  # no proxy: these are in-cluster addresses
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict[str, Any], result_type: str) -> list:
        """The result list of a Prometheus-style answer."""
        where = f"{self.name} {path}"
        try:
            async with asyncio.timeout(self._timeout_s):
                response = await self._http.get(path, params=params)
        except TimeoutError as exc:
            raise SourceError(f"{where}: no answer in {self._timeout_s:g} s") from exc
        except httpx.HTTPError as exc:
            raise SourceError(f"{where}: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise SourceError(f"{where}: HTTP {response.status_code}")
        try:
            data = response.json()["data"]
            if data["resultType"] != result_type:
                raise SourceError(f"{where}: expected {result_type} data")
            return data["result"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceError(f"{where}: not a query answer") from exc


@dataclass(frozen=True)
class Series:
    labels: dict[str, str]
    # (Unix seconds, value). NaN and infinity (such as 0/0 with no traffic) are left out.
    samples: list[tuple[float, float]]


class Prometheus(_Source):
    name = "prometheus"
    paths = frozenset({"/api/v1/query", "/api/v1/query_range"})

    async def query(self, promql: str, at: datetime) -> list[Series]:
        result = await self._get(
            "/api/v1/query", {"query": promql, "time": at.timestamp()}, "vector"
        )
        return [Series(r["metric"], _finite([r["value"]])) for r in result]

    async def query_range(
        self, promql: str, start: datetime, end: datetime, step: timedelta
    ) -> list[Series]:
        params = {
            "query": promql,
            "start": start.timestamp(),
            "end": end.timestamp(),
            "step": step.total_seconds(),
        }
        result = await self._get("/api/v1/query_range", params, "matrix")
        return [Series(r["metric"], _finite(r["values"])) for r in result]

    async def startup_windows(
        self,
        start: datetime,
        end: datetime,
        *,
        gap: timedelta = timedelta(minutes=10),
        settle: timedelta = timedelta(minutes=3),
    ) -> list[tuple[datetime, datetime]]:
        """The first minutes after each time the lab was off, where noise is expected (R3).

        The lab was off if no target was scraped for longer than `gap`. The query reads real
        scrape times: a plain `up` would hide the first 5 minutes of every gap, because Prometheus
        repeats a series' last value for that long.
        """
        step = timedelta(minutes=1)
        # Early enough to see the whole gap before a start that is still settling at `start`.
        since = start - settle - gap - step
        series = await self.query_range("max(timestamp(up))", since, end, step)
        scrapes = sorted({value for s in series for _, value in s.samples})
        windows = []
        # Nothing at the beginning of the range counts as a gap too: it began before `since`.
        previous = since.timestamp()
        for scrape in scrapes:
            if scrape - previous > gap.total_seconds():
                woke = datetime.fromtimestamp(scrape, UTC)
                if woke + settle > start:
                    windows.append((woke, woke + settle))
            previous = scrape
        return windows


def _finite(samples: list) -> list[tuple[float, float]]:
    return [(float(ts), float(v)) for ts, v in samples if math.isfinite(float(v))]


@dataclass(frozen=True)
class LogLine:
    ts_ns: int
    labels: dict[str, str]
    # As Loki holds it. Pass it through app.redact before it is mined, stored or logged (FR-012).
    raw: str


class Loki(_Source):
    name = "loki"
    paths = frozenset({"/loki/api/v1/query_range"})

    async def pages(
        self, logql: str, start_ns: int, end_ns: int, *, page: int = 1000
    ) -> AsyncIterator[list[LogLine]]:
        """Every line in [start_ns, end_ns), oldest first, one page in memory at a time.

        An answer cut at the limit is never used: it can lack a line from before its own end, one
        that reached Loki out of order. The time window is halved until the answer is whole.
        """
        window = end_ns - start_ns
        while start_ns < end_ns:
            until = min(start_ns + window, end_ns)
            params = {
                "query": logql,
                "start": start_ns,
                "end": until,
                "limit": page,
                "direction": "forward",
            }
            result = await self._get("/loki/api/v1/query_range", params, "streams")
            lines = sorted(
                (
                    LogLine(int(ts), stream["stream"], raw)
                    for stream in result
                    for ts, raw in stream["values"]
                ),
                key=lambda line: line.ts_ns,
            )
            if len(lines) >= page:
                if until - start_ns > 1:
                    window = (until - start_ns) // 2
                    continue
                log.warning("more lines share one timestamp than fit a page: some are skipped")
            if lines:
                yield lines
            start_ns = until
            if len(lines) < page // 4:
                window *= 2


# --- Change events, as argocd-notifications writes them (gitops platform/argocd/notifications) ---

DEPLOY_EVENTS = '{namespace="argocd",service="argocd-notifications",event="deployed"}'
CHECKPOINT = "argocd_events"
FIRST_READ = timedelta(days=7)
# Read again on every pass, for an event that reached Loki late. Events are stored once each.
OVERLAP = timedelta(minutes=5)

_FIELDS = ("env", "app", "service", "version", "revision")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,127}")


def parse_deploy(line: LogLine) -> ChangeEvent | None:
    """None if the line is not a deploy event. Only name-shaped values are ever stored."""
    try:
        body = json.loads(line.raw)
        values = [body[field] for field in _FIELDS]
    except (ValueError, KeyError, TypeError):
        return None
    if not all(isinstance(v, str) and _NAME.fullmatch(v) for v in values):
        return None
    env, app_name, service, version, revision = values
    return ChangeEvent(
        env=env,
        app_name=app_name,
        service=service,
        version=version,
        revision=revision,
        deployed_at=datetime.fromtimestamp(line.ts_ns // 1_000_000_000, UTC)
        + timedelta(microseconds=line.ts_ns % 1_000_000_000 // 1000),
    )


async def ingest_changes(loki: Loki, db: Database, now: datetime) -> int:
    """Stores the deploy events that arrived since the last call. Returns how many were changes."""
    seen_ns = await asyncio.to_thread(db.checkpoint, CHECKPOINT)
    since = now - FIRST_READ
    start_ns = int(since.timestamp()) * 1_000_000_000
    if seen_ns is not None:
        start_ns = max(start_ns, seen_ns - int(OVERLAP.total_seconds()) * 1_000_000_000)
    end_ns = (int(now.timestamp()) + 1) * 1_000_000_000

    stored = 0
    async for lines in loki.pages(DEPLOY_EVENTS, start_ns, end_ns):
        events = [event for line in lines if (event := parse_deploy(line))]
        if len(events) < len(lines):
            log.warning("deploy events skipped", extra={"count": len(lines) - len(events)})
        cursor = max(lines[-1].ts_ns, seen_ns or 0)
        stored += await asyncio.to_thread(db.record_changes, events, CHECKPOINT, cursor, now)
    return stored
