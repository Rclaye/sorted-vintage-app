"""T222: every route but /healthz and /metrics needs the one token, and says nothing about it."""

from hmac import compare_digest

import pytest

from app import auth
from tests.conftest import TOKEN, bearer

PROTECTED = [
    ("POST", "/webhooks/alertmanager"),
    ("GET", "/correlations"),
    ("GET", "/correlations/some-id"),
    ("GET", "/templates/new"),
    ("GET", "/docs"),
    ("GET", "/openapi.json"),
    ("GET", "/healthz/"),
    ("GET", "/metrics/"),
    ("GET", "/nope"),
]
WRONG = {
    "none": {},
    "wrong": bearer("let-me-out"),
    "longer": bearer(TOKEN + "x"),
    "shorter": bearer(TOKEN[:-1]),
    "empty": {"Authorization": "Bearer "},
    "not ASCII": {"Authorization": "Bearer \u00fcber".encode("latin-1")},
    "other scheme": {"Authorization": f"Basic {TOKEN}"},
    "no scheme": {"Authorization": TOKEN},
}


def test_the_token_is_accepted(client):
    assert client.get("/ping", headers=bearer()).json() == {"pong": True}
    assert client.get("/ping", headers={"Authorization": f"bearer {TOKEN}"}).status_code == 200


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_every_other_route_is_401_with_one_and_the_same_answer(client, method, path):
    answers = [client.request(method, path, headers=headers) for headers in WRONG.values()]
    assert {a.status_code for a in answers} == {401}
    assert {a.headers["www-authenticate"] for a in answers} == {"Bearer"}
    assert {a.text for a in answers} == {
        '{"error":"unauthorized","message":"A valid bearer token is required."}'
    }


def test_no_route_is_missing_from_the_list(client):
    paths = {
        path
        for path in client.get("/openapi.json", headers=bearer()).json()["paths"]
        if path not in ("/ping", "/boom")
    }
    assert paths == {
        "/webhooks/alertmanager",
        "/correlations",
        "/correlations/{verdict_id}",
        "/templates/new",
    }


@pytest.mark.parametrize("path", ["/healthz", "/metrics"])
def test_public_paths_need_no_token(client, path):
    assert client.get(path).status_code == 200


def test_the_token_is_compared_in_constant_time(client, monkeypatch):
    compared = []

    def compare(a, b):
        compared.append((a, b))
        return compare_digest(a, b)

    monkeypatch.setattr(auth, "compare_digest", compare)
    client.get("/ping", headers=bearer("let-me-out"))
    client.get("/ping")
    assert compared == [(b"let-me-out", TOKEN.encode()), (b"", TOKEN.encode())]


def test_a_rejected_token_is_not_logged(client, log_lines):
    client.get("/ping", headers=bearer("let-me-out"))
    assert "let-me" not in str(log_lines())


def test_unknown_route_with_token_uses_error_body(client):
    response = client.get("/nope", headers=bearer())
    assert response.status_code == 404
    assert response.json() == {"error": "not_found", "message": "Not Found"}
