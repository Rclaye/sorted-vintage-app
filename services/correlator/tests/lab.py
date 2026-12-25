"""A fake lab for the end-to-end tests: Loki, Prometheus and Grafana behind the real clients.

Times are minutes before (negative) or after the alert, which started 40 seconds ago unless told
otherwise: Alertmanager waits 30 s before it sends one."""

import asyncio
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from app.db import Database
from app.emit import Grafana
from app.miner import Miner, to_ns
from app.sources import LogLine, Loki, Prometheus, ingest_changes

ENV = "sv-dev"
OLD, BAD, GOOD = "a" * 40, "b" * 40, "c" * 40
EDGES = [
    ("bff", "orders", ""),
    ("orders", "listings", ""),
    ("orders", "payments", ""),
    ("orders", "notifications", "messaging_system"),
    ("bff", "listings", ""),
]


def steps(first: float, last: float, value: float) -> dict[float, float]:
    """One sample every 30 s."""
    return {first + n / 2: value for n in range(int((last - first) * 2) + 1)}


class Lab:
    def __init__(self, age_s: float = 40) -> None:
        self.starts_at = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=age_s)
        self.deploys: list[tuple[datetime, str]] = []
        self.logs: list[tuple[datetime, str, str]] = []  # time, service, raw line
        self.series: dict[object, dict[float, float]] = {}
        self.edges = EDGES
        self.annotations: list[dict] = []
        self.requests: list[httpx.Request] = []
        # Says how to answer a request instead of properly: a status, or "hang". None: properly.
        self.trouble: Callable[[httpx.Request], int | str | None] = lambda _request: None

        for service in ("bff", "listings", "orders", "payments", "notifications"):
            self.deploy(-400, service, OLD)
            for minute in range(-300, 1):
                self.log(minute, service, "request", "INFO")
            self.series[service, "errors"] = steps(-220, 0, 0.0)
            self.series[service, "p95"] = steps(-220, 0, 0.05)
        self.series["slo"] = steps(-220, 0, 0.0)

    # --- What happens in it ---

    def at(self, minute: float) -> datetime:
        return self.starts_at + timedelta(minutes=minute)

    def deploy(self, minute: float, service: str, version: str, revision: str = "") -> None:
        body = {"env": ENV, "app": f"{service}-dev", "service": service, "version": version}
        body["revision"] = revision or version[:7]
        self.deploys.append((self.at(minute), json.dumps(body)))

    def log(self, minute: float, service: str, message: str, level: str = "ERROR") -> None:
        raw = json.dumps({"level": level, "message": message})
        self.logs.append((self.at(minute), service, raw))

    def fault(self, minute: float, service: str = "payments", *, new_errors: bool = True) -> None:
        """Checkout fails from this minute on, because of this service."""
        self.series["slo"] |= steps(minute, 0, 0.5)
        self.series[service, "errors"] |= steps(minute, 0, 0.6)
        if new_errors:
            for n in range(int(-minute)):
                self.log(minute + n + 0.1, service, f"order {n} was refused by the bank")

    # --- The clients ---

    def loki(self, **kwargs) -> Loki:
        return Loki("http://loki:3100", transport=self._transport(self._loki), **kwargs)

    def prometheus(self, **kwargs) -> Prometheus:
        transport = self._transport(self._prometheus)
        return Prometheus("http://prometheus:9090", transport=transport, **kwargs)

    def grafana(self, **kwargs) -> Grafana:
        transport = self._transport(self._grafana)
        return Grafana("http://grafana", "robot", "not-real", transport=transport, **kwargs)

    def _transport(self, answer) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            trouble = self.trouble(request)
            if trouble == "hang":
                await asyncio.sleep(60)
            if trouble is not None:
                return httpx.Response(trouble)
            return answer(request)

        return httpx.MockTransport(handler)

    def _loki(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        start, end = int(params["start"]), int(params["end"])
        if "argocd" in params["query"]:
            lines = [(t, "argocd-notifications", raw) for t, raw in self.deploys]
        else:
            lines = self.logs
        streams: dict[str, list] = {}
        for t, service, raw in sorted(lines):
            if start <= to_ns(t) < end:
                streams.setdefault(service, []).append([str(to_ns(t)), raw])
        result = [
            {"stream": {"service": service, "namespace": ENV}, "values": values}
            for service, values in streams.items()
        ]
        return _answer("streams", result)

    def _prometheus(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        query = params["query"]
        if "service_graph" in query:
            result = [
                {
                    "metric": {"client": a, "server": b, "connection_type": kind},
                    "value": [float(params["time"]), "5"],
                }
                for a, b, kind in self.edges
            ]
            return _answer("vector", result)
        start, end, step = (float(params[name]) for name in ("start", "end", "step"))
        if "timestamp(up)" in query:  # the lab was never off
            times = [start + n * step for n in range(int((end - start) / step) + 1)]
            return _answer("matrix", [{"metric": {}, "values": [[t, str(t)] for t in times]}])
        if f'"{ENV}"' not in query:
            return _answer("matrix", [])
        key: object = "slo"
        if not query.startswith("slo:"):
            service = re.search(r'service="([^"]+)"', query)[1]
            key = service, "p95" if query.startswith("histogram_quantile") else "errors"
        values = [
            [self.at(minute).timestamp(), str(value)]
            for minute, value in sorted(self.series.get(key, {}).items())
            if start <= self.at(minute).timestamp() <= end
        ]
        return _answer("matrix", [{"metric": {}, "values": values}] if values else [])

    def _grafana(self, request: httpx.Request) -> httpx.Response:
        self.annotations.append(json.loads(request.content))
        return httpx.Response(200, json={"id": len(self.annotations)})

    # --- Its history, as a service that has run for hours has it ---

    def mine_history(self, db: Database, until: float = -30) -> None:
        """Everything up to that minute. The service's own cycle has to read the rest."""

        async def ingest() -> None:
            await ingest_changes(self.loki(), db, self.at(until))

        asyncio.run(ingest())
        lines = [
            LogLine(to_ns(t), {"service": service, "namespace": ENV}, raw)
            for t, service, raw in sorted(self.logs)
            if t <= self.at(until)
        ]
        Miner(db).mine_page(ENV, lines, to_ns(self.at(until)), self.at(until))

    # --- Alerts ---

    def alert(self, name="CheckoutAvailabilityFastBurn", minute: float = 0, **changes) -> dict:
        slo = "_".join(re.findall("[A-Z][a-z]+", name)[:2]).lower()
        severity = "critical" if "Fast" in name else "warning"
        labels = {"alertname": name, "namespace": ENV, "severity": severity, "slo": slo}
        labels |= changes.pop("labels", {})
        return {
            "status": "firing",
            "labels": {k: v for k, v in labels.items() if v is not None},
            "annotations": {"summary": "Checkout is failing"},
            "startsAt": self.at(minute).isoformat().replace("+00:00", "Z"),
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "http://prometheus:9090/graph",
            "fingerprint": "1234567890abcdef",
        } | changes

    def resolved(self, name="CheckoutAvailabilityFastBurn", minute: float = 0) -> dict:
        ends_at = self.at(minute + 0.5).isoformat()
        return self.alert(name, minute, status="resolved", endsAt=ends_at)


def _answer(result_type: str, result: list) -> httpx.Response:
    return httpx.Response(200, json={"data": {"resultType": result_type, "result": result}})


# --- The stories of research.md R6 ---


def bad_release(lab: Lab) -> None:
    """A bad payments release, and a harmless one of another service just before the alert."""
    lab.deploy(-20, "payments", BAD)
    lab.fault(-18)
    lab.deploy(-3, "notifications", GOOD)


def bad_release_before_onset_distraction(lab: Lab) -> None:
    """The harmless release is the last one before the symptom."""
    lab.deploy(-24, "payments", BAD)
    lab.deploy(-19, "notifications", GOOD)
    lab.fault(-18)


def no_deploy(lab: Lab) -> None:
    lab.fault(-18)


def innocent_deploy(lab: Lab) -> None:
    lab.deploy(-58, "orders", GOOD)
    lab.fault(-18)


def rollback(lab: Lab) -> None:
    lab.deploy(-20, "payments", BAD)
    lab.fault(-18)
    lab.deploy(-5, "payments", OLD, revision="d" * 7)
