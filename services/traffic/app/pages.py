"""What the generator reads from the BFF's HTML, in one place so the tests pin it."""

import re
from dataclasses import dataclass
from html import unescape

_ITEM = re.compile(r'href="/items/([0-9a-f-]{36})"')
_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')
_LOGIN = re.compile(r'action="([^"]*login-actions/authenticate[^"]*)"')
_PK = re.compile(r'data-publishable-key="([^"]+)"')
_SECRET = re.compile(r'data-client-secret="([^"]+)"')
_ORDER = re.compile(r'data-order-url="/orders/([0-9a-f-]{36})"')


def item_ids(html: str) -> list[str]:
    """Listing ids linked from a page, in order, without repeats."""
    return list(dict.fromkeys(_ITEM.findall(html)))


def csrf(html: str) -> str:
    m = _CSRF.search(html)
    return m.group(1) if m else ""


def login_action(html: str) -> str:
    m = _LOGIN.search(html)
    return unescape(m.group(1)) if m else ""


@dataclass(frozen=True)
class PayPage:
    publishable_key: str
    client_secret: str
    order_id: str

    @property
    def payment_intent(self) -> str:
        return self.client_secret.split("_secret_")[0]


def pay_page(html: str) -> PayPage | None:
    """The pay page carries what Stripe.js needs; the generator confirms with the same."""
    pk, secret, order = _PK.search(html), _SECRET.search(html), _ORDER.search(html)
    if not (pk and secret and order):
        return None
    return PayPage(unescape(pk.group(1)), unescape(secret.group(1)), order.group(1))


def for_sale_count(sell_html: str) -> int:
    """Cards under "For sale" on /sell (between that heading and the next one)."""
    _, found, rest = sell_html.partition("<h2>For sale</h2>")
    if not found:
        return 0
    section = rest.split("<h2>", 1)[0]
    return len(item_ids(section))
