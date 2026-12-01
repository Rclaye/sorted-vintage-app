"""T084: trace continuity of one purchase (SC-005, User Story 5).

Run on the lab host as bot, through `make test-trace ENV=dev` (only sv-dev). It writes to sv-dev
the way verify_sprint3.sh's purchase does: the verify seller lists one small item, the verify
buyer checks it out through the BFF like a browser, and the PaymentIntent is confirmed with
Stripe's test card pm_card_visa using the sandbox key (read from Secret stripe, never printed).

Once the order is paid and its two emails are sent, Tempo is asked for the order's traces by
`order_id` (T083 puts it on every span). The checkout's trace, the one that starts at the BFF's
`POST /checkout/{listing_id}`, must hold spans from the BFF, Listings, Orders, Payments and
Notifications, including the payment that Stripe reported (Payments' `<event> process` span,
which continues the checkout's context saved with the PaymentIntent) and Notifications' consume
span. It reuses the seed job's browser code (services/seed/app/site.py), so it needs only the
seed service's pinned libraries plus pytest.
"""

import base64
import json
import os
import re
import subprocess
import sys
import time
import uuid
from html import unescape
from pathlib import Path
from urllib.parse import quote

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "services" / "seed"))

import httpx
from app import photos
from app.site import LabTransport, Site, pinned_context

SITE = "https://dev.sortedvtg.lan:8443"
STRIPE = "https://api.stripe.com/v1"
NAMESPACE = "sv-dev"
TEMPO = "/api/v1/namespaces/monitoring/services/tempo:3200/proxy"
SERVICES = {"bff", "listings", "orders", "payments", "notifications"}

pytestmark = pytest.mark.skipif(
    os.environ.get("SV_E2E_ENV") != "dev",
    reason="writes to sv-dev; run on the lab host with `make test-trace ENV=dev`",
)


def kubectl(*args: str, namespace: str | None = NAMESPACE) -> str:
    scope = ["-n", namespace] if namespace else []
    return subprocess.run(
        ["kubectl", "--context", "kind-sorted-vintage", *scope, *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def secret(name: str, key: str) -> str:
    out = kubectl("get", "secret", name, "-o", f"jsonpath={{.data.{key}}}")
    return base64.b64decode(out).decode()


def order_status(order_id: str) -> str:
    return kubectl(
        "exec", "-i", "pg-1", "-c", "postgres", "--",
        "psql", "-U", "postgres", "-d", "orders", "-At",
        "-c", f"select status from orders where id = '{order_id}'",
    ).strip()  # fmt: skip


def emails_sent(order_id: str) -> int:
    """Mailpit's messages that mention the order, read from inside the cluster (the BFF pod has
    httpx); only the order id is put on the command line."""
    code = (
        "import httpx, sys; r = httpx.get('http://mailpit:8025/dev/api/v1/search', "
        "params={'query': '\\\"' + sys.argv[1] + '\\\"', 'limit': 10}, timeout=10); print(r.text)"
    )
    out = kubectl("exec", "-i", "deploy/bff", "--", "python", "-c", code, order_id)
    return len(json.loads(out).get("messages", []))


def tempo(path: str) -> dict:
    return json.loads(kubectl("get", "--raw", f"{TEMPO}{path}", namespace=None))


def wait_for(check, seconds: float):
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(2)


def spans_of(trace_id: str) -> list[tuple[str, str, str]]:
    """(service, span name, kind) for every span of a trace."""
    body = tempo(f"/api/v2/traces/{trace_id}")
    found = []
    for batch in body.get("trace", body).get("resourceSpans", []):
        attrs = {
            a["key"]: a["value"].get("stringValue")
            for a in batch["resource"]["attributes"]
        }
        service = attrs.get("service.name", "?")
        for scope in batch.get("scopeSpans", []):
            for span in scope.get("spans", []):
                found.append((service, span["name"], span.get("kind", "")))
    return found


def checkout_trace(order_id: str, since: int) -> tuple[str, list] | None:
    """The trace that starts at the BFF's checkout, with its spans, once Notifications' consume
    span has reached Tempo; None until then."""
    q = quote(f'{{ span.order_id = "{order_id}" }}')
    found = tempo(
        f"/api/search?q={q}&limit=20&start={since}&end={int(time.time()) + 60}"
    )
    for t in found.get("traces", []):
        if t.get("rootServiceName") == "bff" and "checkout" in t.get(
            "rootTraceName", ""
        ):
            spans = spans_of(t["traceID"])
            if any(s == "notifications" and "process" in n for s, n, _ in spans):
                return t["traceID"], spans
    return None


def list_item(seller: Site, run: str) -> str:
    listing_id = seller.create_listing(
        {
            "title": f"Trace check {run}",
            "brand": "Verify",
            "category": "accessories",
            "size": "OS",
            "condition": "good",
            "price": "5.00",
            "description": "Made by tests/e2e/test_trace.py (T084).",
        }
    )
    seller.add_photo(listing_id, "t084.png", photos.png(84, 48, 60))
    seller.publish(listing_id)
    return listing_id


def buy(buyer: Site, listing_id: str, stripe_key: str) -> str:
    r = buyer.client.post(
        f"{SITE}/checkout/{listing_id}",
        data={"csrf_token": buyer.csrf, "idempotency_key": str(uuid.uuid4())},
    )
    client_secret = re.search(r'data-client-secret="([^"]+)"', r.text)
    order = re.search(r'data-order-url="/orders/([0-9a-f-]+)"', r.text)
    assert r.status_code == 200 and client_secret and order, (
        "checkout did not reach the pay page"
    )
    payment_intent = unescape(client_secret.group(1)).split("_secret_")[0]
    paid = httpx.post(
        f"{STRIPE}/payment_intents/{payment_intent}/confirm",
        data={"payment_method": "pm_card_visa", "return_url": SITE},
        auth=(stripe_key, ""),
        timeout=60,
    )
    assert paid.status_code == 200, f"Stripe refused pm_card_visa: {paid.status_code}"
    return order.group(1)


def test_one_purchase_is_one_trace_across_every_service():
    ca = subprocess.run(
        ["mkcert", "-CAROOT"], capture_output=True, text=True, check=True
    )
    pinned = pinned_context(ca.stdout.strip() + "/rootCA.pem")
    since = int(time.time()) - 60

    def browser() -> httpx.Client:
        transport = LabTransport("127.0.0.1", resolve=lambda h: h, verify=pinned)
        return httpx.Client(transport=transport, timeout=60)

    with browser() as sc, browser() as bc:
        seller = Site(SITE, sc, lambda _: None)
        seller.sign_in(
            secret("verify-seller", "username"), secret("verify-seller", "password")
        )
        buyer = Site(SITE, bc, lambda _: None)
        buyer.sign_in(
            secret("verify-buyer", "username"), secret("verify-buyer", "password")
        )
        listing_id = list_item(seller, time.strftime("%m%d-%H%M%S"))
        order_id = buy(buyer, listing_id, secret("stripe", "secret-key"))

    assert wait_for(lambda: order_status(order_id) == "paid", 120), (
        f"order {order_id} not paid"
    )
    assert wait_for(lambda: emails_sent(order_id) >= 2, 60), (
        f"order {order_id}: no emails"
    )

    # Spans are batched before export, and Tempo needs a moment to make them searchable.
    found = wait_for(lambda: checkout_trace(order_id, since), 90)
    assert found, (
        f"order {order_id}: no checkout trace with Notifications' consume span in Tempo"
    )
    trace_id, spans = found
    services = {s for s, _, _ in spans}
    print(
        f"order {order_id}: trace {trace_id}, {len(spans)} spans from {sorted(services)}"
    )

    assert SERVICES <= services, f"trace {trace_id} lacks {sorted(SERVICES - services)}"
    assert any(
        s == "payments" and n == "payment_intent.succeeded process" for s, n, _ in spans
    ), f"trace {trace_id}: the payment Stripe reported is not in the checkout's trace"
    assert any(
        s == "notifications" and "process" in n and k == "SPAN_KIND_CONSUMER"
        for s, n, k in spans
    ), f"trace {trace_id}: Notifications' consume span is missing"
