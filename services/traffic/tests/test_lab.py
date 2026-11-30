import importlib
import json
import sys

import httpx
import pytest
import respx

from app.lab import Browser, LabTransport, TrafficError

SITE = "https://dev.sortedvtg.lan:8443"
AUTH = "https://auth.sortedvtg.lan:8443"


@respx.mock
def test_lab_names_go_to_traefik_with_their_name_kept():
    route = respx.get("https://10.96.0.9/login").mock(return_value=httpx.Response(200))
    stripe = respx.post("https://api.stripe.com/v1/x").mock(return_value=httpx.Response(200))
    transport = LabTransport("traefik.traefik.svc", resolve=lambda _: "10.96.0.9")
    with httpx.Client(transport=transport) as client:
        client.get(f"{SITE}/login")
        client.post("https://api.stripe.com/v1/x")
    sent = route.calls.last.request
    assert sent.headers["host"] == "dev.sortedvtg.lan"
    assert sent.extensions["sni_hostname"] == "dev.sortedvtg.lan"
    assert stripe.called


def fake_site(accept: bool):
    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(f"{SITE}/login"):
            return httpx.Response(303, headers={"location": f"{AUTH}/realms/sv-dev/auth"})
        if url.startswith(f"{AUTH}/realms/sv-dev/auth"):
            return httpx.Response(
                200, text=f'<form action="{AUTH}/x/login-actions/authenticate?s=1&amp;t=2">'
            )
        if "login-actions/authenticate" in url:
            if not accept:
                return httpx.Response(200, text="<p>Invalid username or password.</p>")
            return httpx.Response(302, headers={"location": f"{SITE}/auth/callback?code=c"})
        if url.startswith(f"{SITE}/auth/callback"):
            return httpx.Response(303, headers={"location": "/sell"})
        if url == f"{SITE}/sell":
            return httpx.Response(200, text='<input name="csrf_token" value="tok">')
        return httpx.Response(404)

    return handle


def test_sign_in_follows_the_browser_path_and_keeps_the_token():
    samples = []
    b = Browser(SITE, httpx.Client(transport=httpx.MockTransport(fake_site(True))), samples.append)
    b.sign_in("synthetic-buyer-01", "pw")
    assert b.csrf == "tok"
    assert [s.name for s in samples] == [
        "/login",
        "keycloak: login form",
        "keycloak: sign in",
        "/auth/callback",
        "/sell",
    ]


def test_a_refused_sign_in_is_reported_and_raised():
    samples = []
    b = Browser(SITE, httpx.Client(transport=httpx.MockTransport(fake_site(False))), samples.append)
    with pytest.raises(TrafficError):
        b.sign_in("synthetic-buyer-01", "wrong")
    assert samples[-1].name == "keycloak: sign in" and samples[-1].error is not None


def test_a_connection_error_becomes_a_reported_failure():
    def down(request):
        raise httpx.ConnectError("refused", request=request)

    samples = []
    b = Browser(SITE, httpx.Client(transport=httpx.MockTransport(down)), samples.append)
    with pytest.raises(TrafficError):
        b.go("GET", "/", "/")
    assert samples[0].length == 0 and isinstance(samples[0].error, httpx.ConnectError)


def test_the_locustfile_loads_and_its_curve_keeps_the_restocker(tmp_path, monkeypatch):
    users = tmp_path / "users.json"
    users.write_text(
        json.dumps({"buyers": [], "sellers": [{"key": "demo-seller-1", "password": "p"}]})
    )
    monkeypatch.setenv("USERS_FILE", str(users))
    monkeypatch.setenv("BASE_RPS", "1")
    monkeypatch.setenv("PEAK_RPS", "1")
    sys.modules.pop("app.locustfile", None)
    lf = importlib.import_module("app.locustfile")
    curve = lf.DailyCurve()
    people, spawn = curve.tick()
    assert people == 1 + 5 and spawn == people
    assert lf.Restocker.fixed_count == 1
    assert {lf.Visitor.weight, lf.Buyer.weight} == {6, 3}
