"""Fakes for the tests: a token, in-memory spans, and stub dependencies."""

import io
import json
import logging

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.config import Settings
from app.logging_json import JsonFormatter
from app.main import create_app

# Not a secret: made up for the tests.
TOKEN = "let-me-in"


def bearer(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def settings(tmp_path) -> Settings:
    db_path = str(tmp_path / "correlator.db")
    return Settings(env="test", token=TOKEN, log_level="INFO", db_path=db_path)


@pytest.fixture
def checks() -> dict:
    """Healthy by default; tests replace entries with failing ones."""

    async def up() -> None:
        return None

    return {"database": up, "queue": up}


@pytest.fixture
def spans() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture
def client(settings, checks, spans) -> TestClient:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    app = create_app(
        settings,
        checks=checks,
        tracer_provider=provider,
    )

    @app.get("/ping")
    async def ping() -> dict:
        return {"pong": True}

    @app.get("/boom")
    async def boom() -> dict:
        raise RuntimeError("kaboom")

    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def log_lines(client, settings):
    """JSON log lines written from now on, parsed. Call it to read them."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(settings.service_name, settings.env))
    logging.getLogger().addHandler(handler)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    logging.getLogger().removeHandler(handler)
