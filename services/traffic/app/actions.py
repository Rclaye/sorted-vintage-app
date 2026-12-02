"""What a person does on the marketplace, without Locust, so it is tested on its own."""

import random
import uuid
from enum import Enum

import httpx

from app import pages, photos
from app.lab import Browser, Sample, SignedOutError, TrafficError

STRIPE = "https://api.stripe.com/v1"
SEARCHES = ["levi", "carhartt", "boots", "scarf", "jacket", "shirt", "dress", "jeans", "M", "L"]
NEW_ITEMS = [
    ("tops", "Patagonia", "Fleece pullover", "M"),
    ("outerwear", "L.L.Bean", "Barn coat", "L"),
    ("bottoms", "Lee", "Carpenter jeans", "33"),
    ("shoes", "Clarks", "Desert boots", "10"),
    ("accessories", "Pendleton", "Wool blanket scarf", "OS"),
    ("dresses", "Gunne Sax", "Prairie dress", "8"),
]


class Outcome(Enum):
    PAID = "pm_card_visa"
    DECLINED = "pm_card_chargeDeclined"
    ABANDONED = "abandoned"


def pick_outcome(roll: float, decline_share: float, abandon_share: float) -> Outcome:
    """roll in [0, 1): the first slice is declined, the next abandoned, the rest paid."""
    if roll < decline_share:
        return Outcome.DECLINED
    if roll < decline_share + abandon_share:
        return Outcome.ABANDONED
    return Outcome.PAID


def browse(b: Browser, rnd: random.Random) -> list[str]:
    """The home page, sometimes a search, then one item page. Returns the item ids seen."""
    ids = pages.item_ids(b.go("GET", "/", "/").text)
    if rnd.random() < 0.5:
        term = rnd.choice(SEARCHES)
        ids = pages.item_ids(b.go("GET", f"/search?q={term}", "/search").text) or ids
    if ids:
        b.go("GET", f"/items/{rnd.choice(ids)}", "/items/[id]")
    return ids


def buy(
    b: Browser, stripe: httpx.Client, rnd: random.Random, outcome: Outcome, report_stripe
) -> str | None:
    """Check out an item from the home page and pay (or not) as `outcome` says.

    Returns the order id, or None when nothing was for sale or someone else got there first.
    Payment is confirmed the way Stripe.js does it, with the page's publishable key and the
    PaymentIntent's client secret; the generator holds no Stripe secret.
    """
    ids = pages.item_ids(b.go("GET", "/", "/").text)
    if not ids:
        return None
    item = rnd.choice(ids)
    b.go("GET", f"/items/{item}", "/items/[id]")
    r = b.go(
        "POST",
        f"/checkout/{item}",
        "/checkout/[id]",
        ok=(200, 303),
        data={"csrf_token": b.csrf, "idempotency_key": str(uuid.uuid4())},
    )
    if r.status_code == 303 and httpx.URL(r.headers.get("location", "")).path == "/login":
        # Not "sold": the session ran out. Count it as a failure so it shows in the stats.
        error = SignedOutError("checkout was sent to sign in: the session ran out")
        b.report(Sample("POST", "/checkout/[id]: signed out", 0.0, 0, error))
        raise error
    page = pages.pay_page(r.text) if r.status_code == 200 else None
    if page is None:
        return None  # sold or held by someone else: what a real buyer sees too
    if outcome is not Outcome.ABANDONED:
        report_stripe(
            lambda: stripe.post(
                f"{STRIPE}/payment_intents/{page.payment_intent}/confirm",
                data={
                    "client_secret": page.client_secret,
                    "payment_method": outcome.value,
                    "return_url": b.site_url,
                },
                auth=(page.publishable_key, ""),
            ),
            ok=(200,) if outcome is Outcome.PAID else (402,),
        )
    b.go("GET", f"/orders/{page.order_id}", "/orders/[id]")
    return page.order_id


def restock(b: Browser, min_for_sale: int, rnd: random.Random, most: int = 5) -> int:
    """As a signed-in demo seller: list new items until `min_for_sale` are for sale (at most
    `most` a run). Titles never end in "#NN", which the seed job reads as its own numbering."""
    short = min_for_sale - pages.for_sale_count(b.sell_page())
    made = 0
    for _ in range(max(0, min(short, most))):
        category, brand, item, size = rnd.choice(NEW_ITEMS)
        tag = uuid.uuid4().hex[:6]
        r = b.go(
            "POST",
            "/sell/listings",
            "/sell/listings",
            ok=(303,),
            data={
                "csrf_token": b.csrf,
                "title": f"{brand} {item} ({tag})",
                "brand": brand,
                "category": category,
                "size": size,
                "condition": rnd.choice(["good", "like_new", "new_with_tags"]),
                "price": f"{rnd.randint(12, 95)}.00",
                "description": "Listed by the traffic generator (dev only).",
            },
        )
        path = httpx.URL(r.headers["location"]).path
        if not path.startswith("/items/"):
            raise TrafficError(f"the listing was refused: {r.headers['location']}")
        listing = path.removeprefix("/items/")
        b.go(
            "POST",
            f"/sell/listings/{listing}/photos",
            "/sell/listings/[id]/photos",
            ok=(303,),
            data={"csrf_token": b.csrf},
            files={"file": (f"t-{tag}.png", photos.png(rnd.randint(0, 99), 96, 120), "image/png")},
        )
        b.go(
            "POST",
            f"/sell/listings/{listing}/publish",
            "/sell/listings/[id]/publish",
            ok=(303,),
            data={"csrf_token": b.csrf},
        )
        made += 1
    return made
