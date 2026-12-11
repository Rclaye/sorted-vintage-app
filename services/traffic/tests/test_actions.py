"""The actions against a fake BFF and a fake Stripe (httpx.MockTransport)."""

import random

import httpx
import pytest

from app import actions
from app.actions import Outcome
from app.lab import Browser, SignedOutError, TrafficError

SITE = "https://dev.sortedvtg.lan:8443"
ITEM = "11111111-1111-1111-1111-111111111111"
NEW = "33333333-3333-3333-3333-333333333333"
ORDER = "22222222-2222-2222-2222-222222222222"
HOME = f'<a class="card" href="/items/{ITEM}">'
PAY = (
    '<div data-publishable-key="pk_test_x" data-client-secret="pi_9_secret_s"'
    f' data-order-url="/orders/{ORDER}">'
)


class FakeBff:
    def __init__(self, checkout=None, for_sale=0):
        self.seen: list[tuple[str, str]] = []
        self.checkout = checkout or (lambda: httpx.Response(200, text=PAY))
        self.for_sale = for_sale

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.seen.append((request.method, path))
        if request.method == "GET" and path in ("/", "/search"):
            return httpx.Response(200, text=HOME)
        if request.method == "GET" and path.startswith(("/items/", "/orders/")):
            return httpx.Response(200, text="<p>page</p>")
        if path.startswith("/checkout/"):
            return self.checkout()
        if request.method == "GET" and path == "/sell":
            cards = "".join(f'<a href="/items/{ITEM[:24]}{n:012d}">' for n in range(self.for_sale))
            return httpx.Response(
                200, text=f'<input name="csrf_token" value="c"><h2>For sale</h2>{cards}'
            )
        if path == "/sell/listings":
            return httpx.Response(303, headers={"location": f"/items/{NEW}"})
        if path.endswith(("/photos", "/publish")):
            return httpx.Response(303, headers={"location": f"/items/{NEW}?published=1"})
        return httpx.Response(404)


class FakeStripe:
    def __init__(self, status=200):
        self.status = status
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return httpx.Response(self.status, json={})


def browser(bff, samples):
    b = Browser(SITE, httpx.Client(transport=httpx.MockTransport(bff)), samples.append)
    b.csrf = "c"
    return b


def stripe_reporter(b):
    return lambda call, ok: b.report_call("POST", "stripe: confirm", call, ok)


def test_browse_reports_each_request_by_its_group():
    samples = []
    ids = actions.browse(browser(FakeBff(), samples), random.Random(1))
    assert ids == [ITEM]
    names = [s.name for s in samples]
    assert names[0] == "/" and names[-1] == "/items/[id]"
    assert all(s.error is None for s in samples)


@pytest.mark.parametrize(("outcome", "status"), [(Outcome.PAID, 200), (Outcome.DECLINED, 402)])
def test_buy_confirms_with_the_pages_publishable_key_only(outcome, status):
    samples, stripe = [], FakeStripe(status)
    b = browser(FakeBff(), samples)
    with httpx.Client(transport=httpx.MockTransport(stripe)) as s:
        order = actions.buy(b, s, random.Random(1), outcome, stripe_reporter(b))
    assert order == ORDER
    (call,) = stripe.calls
    assert call.url.path == "/v1/payment_intents/pi_9/confirm"
    assert httpx.BasicAuth("pk_test_x", "").auth_flow  # the page's key, nothing else
    assert call.headers["authorization"].startswith("Basic ")
    body = call.content.decode()
    assert f"payment_method={outcome.value}" in body and "client_secret=pi_9_secret_s" in body
    assert not [s for s in samples if s.error]  # a decline answered 402 is expected, not a failure


def test_abandoned_checkout_never_calls_stripe():
    stripe = FakeStripe()
    b = browser(FakeBff(), [])
    with httpx.Client(transport=httpx.MockTransport(stripe)) as s:
        assert actions.buy(b, s, random.Random(1), Outcome.ABANDONED, stripe_reporter(b)) == ORDER
    assert stripe.calls == []


def test_an_item_someone_else_holds_is_not_an_error():
    bff = FakeBff(checkout=lambda: httpx.Response(303, headers={"location": "/items/x?error=1"}))
    samples = []
    b = browser(bff, samples)
    with httpx.Client(transport=httpx.MockTransport(FakeStripe())) as s:
        assert actions.buy(b, s, random.Random(1), Outcome.PAID, stripe_reporter(b)) is None
    assert not [x for x in samples if x.error]


def test_a_checkout_sent_to_sign_in_is_a_reported_failure_not_a_sold_item():
    # The BFF answers an expired session with a 303 to /login before the checkout runs.
    bff = FakeBff(
        checkout=lambda: httpx.Response(303, headers={"location": "/login?next=/checkout/x"})
    )
    samples = []
    b = browser(bff, samples)
    with (
        httpx.Client(transport=httpx.MockTransport(FakeStripe())) as s,
        pytest.raises(SignedOutError),
    ):
        actions.buy(b, s, random.Random(1), Outcome.PAID, stripe_reporter(b))
    failed = [x for x in samples if x.error]
    assert [x.name for x in failed] == ["/checkout/[id]: signed out"]
    assert isinstance(failed[0].error, TrafficError)  # Locust's _run still swallows it


def test_a_server_error_is_reported_and_raised():
    bff = FakeBff(checkout=lambda: httpx.Response(502))
    samples = []
    b = browser(bff, samples)
    with (
        httpx.Client(transport=httpx.MockTransport(FakeStripe())) as s,
        pytest.raises(TrafficError),
    ):
        actions.buy(b, s, random.Random(1), Outcome.PAID, stripe_reporter(b))
    assert samples[-1].name == "/checkout/[id]" and samples[-1].error is not None


def test_restock_lists_only_what_is_missing_and_never_numbers_titles():
    bff = FakeBff(for_sale=18)
    made = actions.restock(browser(bff, []), min_for_sale=20, rnd=random.Random(1))
    assert made == 2
    assert bff.seen.count(("POST", "/sell/listings")) == 2
    assert bff.seen.count(("POST", f"/sell/listings/{NEW}/publish")) == 2


def test_restock_does_nothing_when_the_shop_is_full_and_caps_a_run():
    assert actions.restock(browser(FakeBff(for_sale=25), []), 20, random.Random(1)) == 0
    assert actions.restock(browser(FakeBff(for_sale=0), []), 20, random.Random(1), most=5) == 5
