"""Application factory. Run with: uvicorn app.main:create_app --factory."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, Response
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from app.auth import JWTAuthMiddleware, KeycloakKeys, KeyResolver
from app.config import Settings
from app.db import Database
from app.errors import error_response, install_error_handlers
from app.health import Check, checks_from_settings, failing
from app.logging_json import configure_logging
from app.metrics import MetricsMiddleware, MinerMetrics, make_histogram
from app.miner import Miner, mine_namespace
from app.sources import Loki, Prometheus, ingest_changes
from app.telemetry import build_tracer_provider, instrument

log = logging.getLogger(__name__)


async def mine_forever(
    loki: Loki,
    prometheus: Prometheus | None,
    miner: Miner,
    settings: Settings,
    metrics: MinerMetrics,
) -> None:
    """One cycle now and one after each interval. A failed cycle is retried at the next one."""
    while True:
        try:
            now = datetime.now(UTC)
            # First, and with the same `now`: a line's release has to be known before it is mined.
            await ingest_changes(loki, miner.db, now)
            for env in settings.miner_namespaces:
                await mine_namespace(loki, prometheus, miner, env, now, metrics.record)
            metrics.succeeded()
        except Exception:
            log.exception("miner cycle failed")
        await asyncio.sleep(settings.miner_interval_s)


def create_app(
    settings: Settings | None = None,
    *,
    keys: KeyResolver | None = None,
    checks: dict[str, Check] | None = None,
    tracer_provider: TracerProvider | None = None,
    loki: Loki | None = None,
    prometheus: Prometheus | None = None,
) -> FastAPI:
    """Tests pass fakes for everything after settings; production reads the environment."""
    settings = settings or Settings.from_env()
    settings.validate()
    configure_logging(settings.service_name, settings.env, settings.log_level)
    db = Database(settings.db_path)
    if checks is None:
        checks = checks_from_settings(settings.database_url, settings.amqp_url)
        checks["state"] = db.check
    if keys is None:
        if not settings.jwks_url:
            raise RuntimeError("JWKS_URL is not set: the service cannot verify tokens without it.")
        keys = KeycloakKeys(settings.jwks_url)
    db.migrate()
    if loki is None and settings.loki_url:
        loki = Loki(settings.loki_url)
    if prometheus is None and settings.prometheus_url:
        prometheus = Prometheus(settings.prometheus_url)

    registry = CollectorRegistry()
    histogram = make_histogram(registry)
    miner_metrics = MinerMetrics(registry)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = None
        if loki is not None:
            task = asyncio.create_task(
                mine_forever(loki, prometheus, Miner(db), settings, miner_metrics)
            )
        else:
            log.info("log miner off: LOKI_URL is not set")
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for source in (loki, prometheus):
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

    # Each route from here on needs a valid Keycloak token unless listed in PUBLIC_PATHS.

    @app.get("/templates/new")
    def new_templates(
        env: str | None = None,
        service: str | None = None,
        status: Literal["new", "spiking"] | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict:
        return {"items": db.new_templates(env, service, status, limit)}

    # Last added is outermost: telemetry > metrics/logging > JWT > routes.
    app.add_middleware(
        JWTAuthMiddleware,
        keys=keys,
        audience=settings.jwt_audience,
        authorized_party=settings.jwt_azp,
        issuer=settings.jwt_issuer,
        public_paths=settings.public_paths,
    )
    app.add_middleware(MetricsMiddleware, histogram=histogram)
    instrument(app, tracer_provider or build_tracer_provider(settings))
    return app
