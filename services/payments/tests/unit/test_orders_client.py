"""Payments' call to Orders (app/orders_client.py): the token is timed by the wall clock, and a
401 is tried once more with a new token before the event waits for its next try."""

import uuid

import httpx
import pytest

import app.orders_client
from app.orders_client import Orders, OrdersUnavailableError

TOKEN_URL = "http://keycloak.keycloak/realms/sv-dev/protocol/openid-connect/token"
ORDERS = "http://orders"


def orders_with(handler) -> tuple[Orders, list[str]]:
    tokens: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            tokens.append(f"t{len(tokens) + 1}")
            return httpx.Response(200, json={"access_token": tokens[-1], "expires_in": 300})
        return handler(request)

    http = httpx.Client(transport=httpx.MockTransport(route))
    return Orders(http, ORDERS, TOKEN_URL, "payments", "s3cret"), tokens


def report(orders: Orders) -> str:
    return orders.payment_result(uuid.uuid4(), "pi_1", "succeeded", "evt_1")


def test_a_401_is_tried_once_more_with_a_new_token():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["authorization"] == "Bearer t1":
            return httpx.Response(401, json={"error": "token_expired"})
        return httpx.Response(200, json={"status": "paid"})

    orders, tokens = orders_with(handler)
    assert report(orders) == "paid"
    assert tokens == ["t1", "t2"]


def test_a_second_401_leaves_the_event_for_later():
    orders, tokens = orders_with(lambda _: httpx.Response(401, json={"error": "token_expired"}))
    with pytest.raises(OrdersUnavailableError):
        report(orders)
    assert tokens == ["t1", "t2"]


def test_the_token_is_timed_by_the_wall_clock(monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(app.orders_client.time, "time", lambda: now)
    orders, tokens = orders_with(lambda _: httpx.Response(200, json={"status": "paid"}))
    report(orders)
    now += 280  # the wall clock pulled forward: inside _EARLY of the 300 s lifetime
    report(orders)
    assert tokens == ["t1", "t2"]
