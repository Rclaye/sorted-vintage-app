"""A fake lab (Loki, Tempo) and a fake Ollama behind the explainer's Http, recording every request.

The log lines carry planted secrets of every kind the explainer redacts, so tests can prove none
of them reaches the prompt, the answer or a saved file."""

import io
import json
import urllib.parse

ORDER = "0b7e9a52-3c1d-4e5f-8a9b-0c1d2e3f4a5b"
OTHER = "9f8e7d6c-5b4a-4321-8fed-cba987654321"
S = 10**9
T0 = 1_780_000_000 * S  # checkout time of the order

# One of each kind of secret the explainer must remove. All fake, and built from pieces so no
# secret-shaped literal sits in the source (the repository's secret scanners would rightly flag it).
_U = "_"
PLANTED = {
    "webhook secret": "whsec" + _U + "FAKEfake0123456789abcdef",
    "stripe secret key": "sk" + _U + "test" + _U + "FAKE51Habcdefghijklmnop",
    "restricted key": "rk" + _U + "live" + _U + "FAKE51Habcdefghijklmnop",
    "publishable key": "pk" + _U + "test" + _U + "FAKE51Habcdefghijklmnop",
    "client secret": "pi" + _U + "3FAKEabc" + _U + "secret" + _U + "FAKExyz789",
    "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiJmYWtlIn0" + "." + "ZmFrZXNpZ25hdHVyZQ",
    "bearer token": "Bear" + "er " + "FAKEopaqueTOKENvalue123",
    "password field": '"pass' + 'word": "FAKE-hunter2"',
    "token field": "tok" + "en=" + "FAKEtokenVALUE987",
    "email": "fake.buyer" + "@" + "example.test",
}
# The parts that must not survive (a redacted field keeps its name, not its value).
SECRET_VALUES = [
    PLANTED["webhook secret"],
    PLANTED["stripe secret key"],
    PLANTED["restricted key"],
    PLANTED["publishable key"],
    PLANTED["client secret"],
    PLANTED["jwt"],
    "FAKEopaqueTOKENvalue123",
    "FAKE-hunter2",
    "FAKEtokenVALUE987",
    PLANTED["email"],
]


def _line(seconds: float, message: str, **fields) -> tuple[int, str]:
    body = {
        "timestamp": "x",
        "level": fields.pop("level", "INFO"),
        "env": "dev",
        "trace_id": "t",
        "span_id": "s",
        "message": message,
        **fields,
    }
    return T0 + int(seconds * S), json.dumps(body)


# (service, pod, ts, line) in the lab's namespace.
LINES = [
    (
        "orders",
        "orders-a",
        *_line(0, "checkout started", order_id=ORDER, payment_intent="pi_1"),
    ),
    (
        "payments",
        "payments-a",
        *_line(
            1,
            "PaymentIntent created",
            order_id=ORDER,
            note=f"client {PLANTED['client secret']}",
        ),
    ),
    (
        "payments",
        "payments-a",
        *_line(
            2,
            "webhook refused",
            level="WARNING",
            reason=f"SignatureVerificationError {PLANTED['webhook secret']}",
        ),
    ),
    ("payments", "payments-a", *_line(3, "Shutting down")),
    ("payments", "payments-b", *_line(5, "Application startup complete.")),
    (
        "payments",
        "payments-a",
        *_line(
            400,
            "payment event applied",
            order_id=ORDER,
            event_id="recon:pi_1:succeeded",
            type="payment_intent.succeeded",
            result="sale_recorded",
            debug=" ".join(
                PLANTED[k] for k in ("stripe secret key", "restricted key", "publishable key")
            ),
        ),
    ),
    (
        "orders",
        "orders-a",
        *_line(
            401,
            "order closed",
            order_id=ORDER,
            status="paid",
            auth=f"{PLANTED['bearer token']} {PLANTED['jwt']}",
        ),
    ),
    (
        "notifications",
        "notifications-a",
        *_line(
            402,
            "email sent",
            order_id=ORDER,
            template="order_confirmation_buyer",
            to=PLANTED["email"],
        ),
    ),
    (
        "orders",
        "orders-a",
        *_line(
            -30,
            "settings",
            extra=f"{PLANTED['password field']} {PLANTED['token field']}",
            level="WARNING",
        ),
    ),
]
DEPLOY = (
    T0 - 120 * S,
    json.dumps(
        {
            "message": "deployed",
            "app": "payments-dev",
            "service": "payments",
            "version": "abc",
            "revision": "1234567",
            "env": "sv-dev",
        }
    ),
)
# Earlier orders for the baselines: checkout -> paid 2 s, paid -> email 1 s.
HISTORY = []
for n in range(12):
    oid = f"00000000-0000-4000-8000-{n:012d}"
    base = T0 - 3600 * S + n * 60 * S
    HISTORY += [
        (
            "orders",
            "orders-a",
            base,
            json.dumps({"message": "checkout started", "order_id": oid}),
        ),
        (
            "orders",
            "orders-a",
            base + 2 * S,
            json.dumps({"message": "order closed", "order_id": oid, "status": "paid"}),
        ),
        (
            "notifications",
            "n-a",
            base + 3 * S,
            json.dumps({"message": "email sent", "order_id": oid}),
        ),
    ]


def _streams(rows):
    streams = {}
    for svc, pod, ts, line in rows:
        streams.setdefault((svc, pod), []).append([str(ts), line])
    return {
        "status": "success",
        "data": {
            "result": [
                {
                    "stream": {"service": svc, "pod": pod, "namespace": "sv-dev"},
                    "values": v,
                }
                for (svc, pod), v in streams.items()
            ]
        },
    }


class FakeLab:
    """Callable like urllib's opener: (request, timeout) -> response."""

    def __init__(self, answer: dict | None = None):
        self.requests: list[tuple[str, str, bytes | None]] = []
        self.prompts: list[str] = []
        self.answer = answer or {
            "claims": [
                {"text": "Payments refused the webhook", "evidence": ["W1"]},
                {
                    "text": f"leaked {PLANTED['webhook secret']} back",
                    "evidence": ["L1"],
                },
            ],
            "likely_cause": "webhook signature failure",
            "recovered": "yes",
            "summary": "paid late by reconciliation",
            "confidence": "high",
        }

    def __call__(self, request, timeout):
        url, method, data = request.full_url, request.get_method(), request.data
        self.requests.append((method, url, data))
        parts = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parts.query))
        if parts.path == "/loki/api/v1/query_range":
            return io.BytesIO(json.dumps(self._loki(q)).encode())
        if parts.path == "/api/search":
            return io.BytesIO(
                json.dumps(
                    {
                        "traces": [
                            {
                                "traceID": "abcdef0123456789",
                                "rootServiceName": "bff",
                                "rootTraceName": "POST /checkout",
                                "durationMs": 400,
                                "startTimeUnixNano": str(T0),
                            }
                        ]
                    }
                ).encode()
            )
        if parts.path == "/api/chat":
            body = json.loads(data)
            self.prompts.append(body["messages"][1]["content"])
            return io.BytesIO(
                json.dumps(
                    {
                        "message": {"content": json.dumps(self.answer)},
                        "prompt_eval_count": 100,
                        "prompt_eval_duration": 1e9,
                        "eval_duration": 2e9,
                    }
                ).encode()
            )
        if parts.path == "/api/ps":
            return io.BytesIO(
                json.dumps({"models": [{"name": "qwen3.5:4b", "size_vram": 4.3e9}]}).encode()
            )
        raise AssertionError(f"unexpected request {method} {url}")

    def _loki(self, q):
        query, start, end = q["query"], int(q["start"]), int(q["end"])
        if query.startswith('{service="argocd-notifications"}'):
            rows = [("argocd-notifications", "", *DEPLOY)]
        elif "order_id=" in query:
            wanted = query.split('order_id="')[1].split('"')[0]
            rows = [r for r in LINES if f'"order_id": "{wanted}"' in r[3]]
        elif "level=~" in query:
            rows = [r for r in LINES if '"level": "WARNING"' in r[3]]
        elif "Shutting down" in query:
            rows = [
                r for r in LINES if any(k in r[3] for k in ("Shutting down", "startup complete"))
            ]
        elif "checkout started|order closed|email sent" in query:
            rows = HISTORY
        else:
            rows = []
        return _streams([r for r in rows if start <= r[2] < end])
