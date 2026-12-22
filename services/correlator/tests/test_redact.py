"""T212 (FR-012, SC-004): no planted secret or personal value survives redaction.

Every value is fake and built from pieces, so no secret-shaped literal sits in the source (the
repository's secret scanners would rightly flag it)."""

import json
import time

import pytest

from app.redact import UnredactedTextError, assert_clean, redact

_ = "_"
VALUE = "FAKEvalue0123456789"
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiJmYWtlIn0" + "." + "ZmFrZXNpZ25hdHVyZQ"

# The 10 classes in spec.md: what is logged, and the part that must not survive.
PLANTED = {
    "webhook signing secret": ("whsec" + _ + VALUE, VALUE),
    "secret key": ("sk" + _ + "test" + _ + VALUE, VALUE),
    "restricted key": ("rk" + _ + "live" + _ + VALUE, VALUE),
    "publishable key": ("pk" + _ + "test" + _ + VALUE, VALUE),
    "client secret": ("pi" + _ + "3FAKEabc" + _ + "secret" + _ + VALUE, VALUE),
    "bearer token": ("Bear" + "er " + VALUE, VALUE),
    "jwt": (JWT, "ZmFrZXNpZ25hdHVyZQ"),
    "json password field": ('{"pass' + f'word": "{VALUE}"}}', VALUE),
    "token parameter": ("GET /callback?tok" + f"en={VALUE}&page=2", VALUE),
    "email address": ("fake.buyer" + "@" + "example.test", "fake.buyer"),
}

# The same classes in the awkward shapes real log lines have.
PW = "pass" + "word"
SHAPES = {
    "password with spaces": f'{{"{PW}": "correct horse {VALUE}"}}',
    "password with a comma": f'{{"{PW}":"ab,{VALUE}"}}',
    "password with an escaped quote": json.dumps({PW: f'ab"{VALUE}'}),
    "json inside json": json.dumps({"body": json.dumps({PW: f"a b {VALUE}"})}),
    "json inside json inside json": json.dumps(json.dumps(json.dumps({PW: f"a {VALUE}"}))),
    "python dict": f"{{'{PW}': 'a b {VALUE}'}}",
    "password on a line cut short": f'{{"{PW}": "a b {VALUE}',
    "password with a line break": f'{PW}="first\n{VALUE}"',
    "unquoted with a comma": f"{PW}=ab,{VALUE}",
    "upper case": f"{PW.upper()}={VALUE}",
    "basic authorization": f"Authorization: Basic {VALUE}==",
    "json bearer authorization": json.dumps({"authorization": f"Bearer {VALUE}"}),
    "access token": "access_tok" + f"en={VALUE}",
    "url-encoded token": "next=%2Fcallback%3Ftok" + f"en%3D{VALUE}",
    "api key header": f"x-api-key: {VALUE}",
    "key with underscores": "sk" + _ + "test" + _ + "51Ab" + _ + VALUE,
    "key after an underscore": "old" + _ + "sk" + _ + "test" + _ + VALUE,
    "setup intent secret": "seti" + _ + "3FAKE" + _ + "secret" + _ + VALUE,
    "jwt cut short": JWT[:30] + VALUE,
    "connection url": f"postgresql://orders:{VALUE}@localhost:5432/orders",
    "url-encoded email": f"email={VALUE}%40example.test",
    "email with a plus": f"buyer+{VALUE}@example.test",
}


@pytest.mark.parametrize("kind", PLANTED)
def test_each_of_the_10_classes_is_removed(kind):
    text, secret = PLANTED[kind]
    cleaned = redact(f"before {text} after")
    assert secret not in cleaned
    assert "[REDACTED" in cleaned
    assert cleaned.startswith("before ") and cleaned.endswith(" after")


def test_there_are_10_classes():
    assert len(PLANTED) == 10


@pytest.mark.parametrize("shape", SHAPES)
def test_awkward_shapes_do_not_leak(shape):
    cleaned = redact(SHAPES[shape])
    assert VALUE not in cleaned
    assert "[REDACTED" in cleaned


def test_all_classes_in_one_service_log_line():
    text = " ".join(logged for logged, _secret in PLANTED.values())
    line = json.dumps({"level": "ERROR", "message": text, "exception": f"Traceback\n{text}"})
    cleaned = redact(line)
    assert [kind for kind, (_text, secret) in PLANTED.items() if secret in cleaned] == []


@pytest.mark.parametrize("text", [t for t, _s in PLANTED.values()] + list(SHAPES.values()))
def test_assert_clean_refuses_raw_text_and_accepts_redacted_text(text):
    with pytest.raises(UnredactedTextError) as error:
        assert_clean(text)
    assert VALUE not in str(error.value)
    assert_clean(redact(text))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "ConnectError reaching http://payments/payments/intents: name not known",
        "order 0b7e9a52-3c1d-4e5f-8a9b-0c1d2e3f4a5b paid in 2.4 s",
        "payment event applied event_id=evt_1Abc type=payment_intent.succeeded",
        "token expired for this session",
        "password reset requested",
        "GET /items/42?page=2 200 12ms",
        "image ghcr.io/example/sv-orders@sha256:0123456789abcdef",
    ],
)
def test_ordinary_lines_are_unchanged(text):
    assert redact(text) == text


def test_the_rest_of_the_line_stays_readable():
    line = json.dumps({"user": "u1", PW: f"a b {VALUE}", "path": "/login", "status": 401})
    assert json.loads(redact(line)) == {
        "user": "u1",
        PW: "[REDACTED]",
        "path": "/login",
        "status": 401,
    }
    assert redact(PLANTED["token parameter"][0]).endswith("&page=2")


@pytest.mark.parametrize(
    "piece", ["a", "a.", f'{PW}: "', f"{PW}=", "://a:", "eyJ", "\\", "a@", "bearer "]
)
def test_a_huge_hostile_line_does_not_stall_the_miner(piece):
    line = piece * (200_000 // len(piece))
    started = time.perf_counter()
    redact(line)
    assert time.perf_counter() - started < 2
