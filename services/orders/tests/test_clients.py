"""Orders' client-credentials token (app/clients.py): timed by the wall clock, and a call the
other side refuses with 401 is tried once more with a new token."""

import json
import uuid
from decimal import Decimal

import httpx

import app.clients
from app.clients import Payments, RefusedError, ServiceToken

TOKEN_URL = "http://keycloak.keycloak/realms/sv-dev/protocol/openid-connect/token"
PAYMENTS = "http://payments"
INTENT = {"payment_intent_id": "pi_1", "client_secret": "pi_1_secret_x"}


def payments_with(handler) -> tuple[Payments, list[str]]:
    tokens: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            tokens.append(f"t{len(tokens) + 1}")
            return httpx.Response(200, json={"access_token": tokens[-1], "expires_in": 300})
        return handler(request)

    http = httpx.Client(transport=httpx.MockTransport(route))
    token = ServiceToken(http, TOKEN_URL, "orders", "s3cret")
    return Payments(http, PAYMENTS, token), tokens


def create(payments: Payments):
    return payments.create_intent(uuid.uuid4(), 2500, Decimal("10"), uuid.uuid4())


def test_a_401_is_tried_once_more_with_a_new_token():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer t1":
            return httpx.Response(401, json={"error": "token_expired"})
        return httpx.Response(201, json=INTENT)

    payments, tokens = payments_with(handler)
    assert create(payments).payment_intent_id == "pi_1"
    assert tokens == ["t1", "t2"] and seen == ["Bearer t1", "Bearer t2"]


def test_a_second_401_is_a_refusal():
    payments, tokens = payments_with(lambda _: httpx.Response(401, json={"error": "token_expired"}))
    try:
        create(payments)
    except RefusedError as exc:
        assert exc.status_code == 401 and exc.error == "token_expired"
    else:
        raise AssertionError("expected a refusal")
    assert tokens == ["t1", "t2"]


def test_other_refusals_are_not_retried():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["order_id"])
        return httpx.Response(409, json={"error": "seller_not_ready"})

    payments, tokens = payments_with(handler)
    try:
        create(payments)
    except RefusedError as exc:
        assert exc.error == "seller_not_ready"
    assert len(calls) == 1 and tokens == ["t1"]


def test_the_token_is_timed_by_the_wall_clock(monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(app.clients.time, "time", lambda: now)
    payments, tokens = payments_with(lambda _: httpx.Response(201, json=INTENT))
    create(payments)
    now += 200
    create(payments)
    assert tokens == ["t1"]
    now += 80  # the wall clock pulled forward: inside _EARLY of the 300 s lifetime
    create(payments)
    assert tokens == ["t1", "t2"]


def test_payments_calls_wait_longer_than_payments_waits_for_stripe():
    # Payments waits up to ~17 s for Stripe (8 s a try, one retry): a 5 s read timeout here
    # failed checkouts that Payments then finished (sv-dev, 2026-12-02).
    timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"payment_intent_id": "pi_1", "canceled": True})
        return httpx.Response(201, json=INTENT)

    payments, _ = payments_with(handler)
    create(payments)
    payments.cancel_intent("pi_1")

    assert [t["read"] for t in timeouts] == [20.0, 20.0]
    assert all(t["connect"] == 2.0 for t in timeouts)
