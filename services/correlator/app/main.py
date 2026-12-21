"""Application factory. Run with: uvicorn app.main:create_app --factory."""

import logging

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from app.auth import JWTAuthMiddleware, KeycloakKeys, KeyResolver
from app.config import Settings
from app.db import Database
from app.errors import error_response, install_error_handlers
from app.health import Check, checks_from_settings, failing
from app.logging_json import configure_logging
from app.metrics import MetricsMiddleware, make_histogram
from app.telemetry import build_tracer_provider, instrument

log = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    keys: KeyResolver | None = None,
    checks: dict[str, Check] | None = None,
    tracer_provider: TracerProvider | None = None,
) -> FastAPI:
    """Tests pass fakes for keys, checks and tracer_provider; production reads the environment."""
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

    app = FastAPI(
        title=settings.service_name,
        description="Links SLO alerts to the deploys and config changes that likely caused them",  # noqa: E501
    )
    app.state.settings = settings
    app.state.db = db
    install_error_handlers(app)

    registry = CollectorRegistry()
    histogram = make_histogram(registry)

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

    # Add your routes here. Each one needs a valid Keycloak token unless listed in PUBLIC_PATHS.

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
