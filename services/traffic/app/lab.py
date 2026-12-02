"""The marketplace as a browser sees it, from inside the cluster.

LabTransport and pinned_context are copied from services/seed/app/site.py (Sprint 2 spike
"In-cluster sign-in"): any *.sortedvtg.lan request goes to Traefik's in-cluster Service on 443 and
keeps its name for TLS (SNI, hostname check) and for the Host header, so Keycloak's issuer, the
BFF's redirects and the cookies all match a real browser. TLS trusts only the lab's certificate.

Browser wraps one httpx client (one cookie jar: one person) and reports every request to a
callback, which the locustfile turns into Locust's request events.
"""

import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from app import pages

LAB_SUFFIX = ".sortedvtg.lan"


class TrafficError(Exception):
    pass


class SignedOutError(TrafficError):
    """The BFF sent a signed-in step to /login: the session ran out and the person must sign in
    again. Browsing still works without a session, so nothing else shows it."""


def pinned_context(cert_file: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=cert_file)
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return ctx


class LabTransport(httpx.HTTPTransport):
    def __init__(self, traefik_host: str, resolve: Callable[[str], str] | None = None, **kw):
        super().__init__(**kw)
        self._traefik_host = traefik_host
        self._resolve = resolve or socket.gethostbyname

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if not host.endswith(LAB_SUFFIX):
            return super().handle_request(request)
        headers = httpx.Headers(request.headers)
        headers["host"] = host
        inner = httpx.Request(
            request.method,
            request.url.copy_with(host=self._resolve(self._traefik_host), port=443),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return super().handle_request(inner)


@dataclass(frozen=True)
class Sample:
    """One request as Locust records it."""

    method: str
    name: str  # grouped, e.g. "/items/[id]", so stats do not split per item
    ms: float
    length: int
    error: Exception | None


Report = Callable[[Sample], None]


class Browser:
    """One person's browser: cookies, the CSRF token once signed in, every request reported."""

    def __init__(self, site_url: str, client: httpx.Client, report: Report):
        self.site_url = site_url.rstrip("/")
        self.client = client
        self.report = report
        self.csrf = ""

    def go(self, method: str, url: str, name: str, ok=(200,), **kw) -> httpx.Response:
        url = urljoin(self.site_url + "/", url)
        return self.report_call(method, name, lambda: self.client.request(method, url, **kw), ok)

    def report_call(
        self, method: str, name: str, call: Callable[[], httpx.Response], ok=(200,)
    ) -> httpx.Response:
        """Time and report a request made outside this browser (Stripe's API)."""
        started = time.perf_counter()
        error: Exception | None = None
        r = None
        try:
            r = call()
            if r.status_code not in ok:
                error = TrafficError(f"{method} {name} answered {r.status_code}")
        except httpx.HTTPError as exc:
            error = exc
        ms = (time.perf_counter() - started) * 1000
        self.report(Sample(method, name, ms, len(r.content) if r is not None else 0, error))
        if error is not None:
            raise error if isinstance(error, TrafficError) else TrafficError(str(error))
        return r

    def _next(self, r: httpx.Response) -> str:
        return urljoin(str(r.request.url), r.headers["location"])

    def sign_in(self, username: str, password: str) -> None:
        r = self.go("GET", "/login?next=/sell", "/login", ok=(303,))
        r = self.go("GET", self._next(r), "keycloak: login form")
        action = pages.login_action(r.text)
        if not action:
            raise TrafficError("Keycloak did not show its login form")
        r = self.go(
            "POST",
            action,
            "keycloak: sign in",
            ok=(302, 303),
            data={"username": username, "password": password, "credentialId": ""},
        )
        r = self.go("GET", self._next(r), "/auth/callback", ok=(303,))
        if urlsplit(self._next(r)).path != "/sell":
            raise TrafficError(f"the BFF did not finish the sign-in for {username}")
        self.sell_page()

    def sell_page(self) -> str:
        r = self.go("GET", "/sell", "/sell")
        self.csrf = pages.csrf(r.text)
        if not self.csrf:
            raise TrafficError("the selling page has no form token (not signed in?)")
        return r.text
