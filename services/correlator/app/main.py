"""Application factory. Run with: uvicorn app.main:create_app --factory."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Annotated, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from app.auth import TokenAuthMiddleware
from app.config import Settings
from app.db import Database
from app.emit import Emitter, Grafana, VerdictMetrics
from app.errors import ApiError, error_response, install_error_handlers
from app.health import Check, checks_from_settings, failing
from app.incidents import Incidents
from app.logging_json import configure_logging
from app.metrics import MetricsMiddleware, MinerMetrics, make_histogram
from app.miner import Miner
from app.mining import MiningCycle
from app.sources import Loki, Prometheus
from app.telemetry import build_tracer_provider, instrument
from app.webhook import MAX_BYTES, PayloadError, parse_payload

log = logging.getLogger(__name__)


async def mine_forever(cycle: MiningCycle, interval_s: float) -> None:
    """One cycle now and one after each interval. A failed cycle is retried at the next one."""
    while True:
        try:
            await cycle.run()
        except Exception:
            log.exception("miner cycle failed")
        await asyncio.sleep(interval_s)


async def _read_body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise PayloadError(f"the body is longer than {limit} bytes")
    return bytes(body)


def create_app(
    settings: Settings | None = None,
    *,
    checks: dict[str, Check] | None = None,
    tracer_provider: TracerProvider | None = None,
    loki: Loki | None = None,
    prometheus: Prometheus | None = None,
    grafana: Grafana | None = None,
) -> FastAPI:
    """Tests pass fakes for everything after settings; production reads the environment."""
    settings = settings or Settings.from_env()
    settings.validate()
    configure_logging(settings.service_name, settings.env, settings.log_level)
    db = Database(settings.db_path)
    if checks is None:
        checks = checks_from_settings(settings.database_url, settings.amqp_url)
        checks["state"] = db.check
    db.migrate()
    if loki is None and settings.loki_url:
        loki = Loki(settings.loki_url)
    if prometheus is None and settings.prometheus_url:
        prometheus = Prometheus(settings.prometheus_url)
    if grafana is None and settings.grafana_url:
        grafana = Grafana(settings.grafana_url, settings.grafana_user, settings.grafana_password)

    registry = CollectorRegistry()
    histogram = make_histogram(registry)
    cycle = None
    if loki is not None:
        cycle = MiningCycle(
            loki, prometheus, Miner(db), settings.miner_namespaces, MinerMetrics(registry)
        )
    else:
        MinerMetrics(registry)  # shown all the same: "never" is what its gauge then says
    emitter = Emitter(VerdictMetrics(registry, settings.miner_namespaces), grafana)
    incidents = Incidents(db, prometheus, cycle, emitter)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = None
        if cycle is not None:
            task = asyncio.create_task(mine_forever(cycle, settings.miner_interval_s))
        else:
            log.info("log miner off: LOKI_URL is not set")
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if cycle is not None:
                await cycle.stop()
            for source in (loki, prometheus, grafana):
                if source is not None:
                    await source.aclose()

    app = FastAPI(
        lifespan=lifespan,
        title=settings.service_name,
        description="Links SLO alerts to the deploys and config changes that likely caused them",  # noqa: E501
    )
    app.state.settings = settings
    app.state.db = db
    install_error_handlers(app)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> Response:
        down = await failing(checks)
        if down:
            return error_response(
                503, "dependency_unavailable", f"Not reachable: {', '.join(down)}."
            )
        return JSONResponse({"status": "ok"})

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    # Each route from here on needs the token.

    @app.post("/webhooks/alertmanager")
    async def alertmanager(request: Request) -> dict:
        try:
            notices = parse_payload(await _read_body(request, MAX_BYTES))
        except PayloadError as exc:
            raise ApiError(400, "malformed_payload", f"Not an alert payload: {exc}.") from exc
        return {"processed": len(notices), "verdicts": await incidents.receive(notices)}

    @app.get("/correlations")
    def correlations(
        env: str | None = None,
        verdict: Literal["correlated", "no_correlated_change", "degraded"] | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict:
        return {"items": db.verdicts(env, verdict, limit)}

    @app.get("/correlations/{verdict_id}")
    def correlation(verdict_id: str) -> dict:
        found = db.verdict(verdict_id)
        if found is None:
            raise ApiError(404, "not_found", "There is no such verdict.")
        return found

    @app.get("/templates/new")
    def new_templates(
        env: str | None = None,
        service: str | None = None,
        status: Literal["new", "spiking"] | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict:
        return {"items": db.new_templates(env, service, status, limit)}

    # Last added is outermost: telemetry > metrics/logging > token > routes.
    app.add_middleware(TokenAuthMiddleware, token=settings.token)
    app.add_middleware(MetricsMiddleware, histogram=histogram)
    instrument(app, tracer_provider or build_tracer_provider(settings))
    return app
