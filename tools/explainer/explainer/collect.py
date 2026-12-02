"""Gathers one order's evidence from the lab, redacted, as numbered items.

Item kinds: L the order's own log lines, W warnings/errors nearby (with how often each was seen
in the 24 h before), D Argo CD deploy events, S service start/stop/connect lines (with their pod),
T traces. Also two 24 h baselines: checkout to paid, and paid to the first email.
"""

import json
import re
import statistics
from datetime import UTC, datetime

from explainer.redact import redact
from explainer.sources import Lab

S, MIN = 10**9, 60 * 10**9
DAY = 24 * 3600 * S
ORDER_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
DROP = {"timestamp", "env", "trace_id", "span_id", "color_message", "logger"}
LIFECYCLE = (
    r"Started server process|Application startup complete|Shutting down|Finished server process"
    r"|consuming|connection .* lost|reconnect|Ready!"
)
# Argo CD's notifications controller marked every app at once while it started (2026-12-01):
# not deploys, so ignored.
DEPLOY_NOISE = (
    datetime(2026, 12, 1, 3, 12, tzinfo=UTC),
    datetime(2026, 12, 1, 3, 37, tzinfo=UTC),
)


class NoEvidenceError(LookupError):
    pass


def short(line: str, service: str | None = None) -> str:
    """One log line as `level=… message=… key=value…`, without fields that are only noise."""
    try:
        d = json.loads(line)
    except ValueError:
        return line.strip()[:300]
    if not isinstance(d, dict):
        return line.strip()[:300]
    head = [f"level={d['level']}"] if "level" in d else []
    head += [f"message={d['message']}"] if "message" in d else []
    rest = [
        f"{k}={v}"
        for k, v in d.items()
        if k not in DROP | {"level", "message"}
        and not (k == "service" and v == service)
        and v not in (None, "", [], {})
    ]
    return " ".join(head + rest)[:400]


def norm(text: str) -> str:
    return re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27,}|\d+", "#", text)


def baselines(lab: Lab, namespace: str, before: int, exclude: str) -> dict:
    """Checkout to paid, and paid to the first email, for the other orders in the 24 h before."""
    query = f'{{namespace="{namespace}"}} |~ "checkout started|order closed|email sent"'
    started, paid, mailed = {}, {}, {}
    for ts, svc, line, _ in lab.loki_all(query, before - DAY, before):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        order = d.get("order_id")
        if not order or order == exclude:
            continue
        message = d.get("message")
        if svc == "orders" and message == "checkout started":
            started.setdefault(order, ts)
        elif svc == "orders" and message == "order closed" and d.get("status") == "paid":
            paid[order] = ts
        elif svc == "notifications" and message == "email sent":
            mailed.setdefault(order, ts)

    def summary(values):
        xs = sorted(values)
        if len(xs) < 10:
            return None
        p95 = xs[min(len(xs) - 1, round(0.95 * (len(xs) - 1)))]
        return {
            "n": len(xs),
            "median_s": round(statistics.median(xs), 1),
            "p95_s": round(p95, 1),
            "window_hours": 24,
        }

    return {
        "checkout_to_paid": summary(
            (paid[o] - started[o]) / S for o in paid if o in started and paid[o] > started[o]
        ),
        "paid_to_email": summary(
            (mailed[o] - paid[o]) / S for o in mailed if o in paid and mailed[o] >= paid[o]
        ),
    }


def gather(lab: Lab, order_id: str, as_of: int, namespace: str = "sv-dev"):
    """(evidence items, baselines) for one order, as the lab looked at `as_of` (ns since epoch)."""
    if not ORDER_ID.match(order_id):
        raise ValueError("order_id must be a lowercase UUID")
    own_query = f'{{namespace="{namespace}"}} | order_id="{order_id}"'
    order_lines = lab.loki(own_query, as_of - DAY, as_of, limit=500)
    if not order_lines:
        raise NoEvidenceError(f"no log lines for order {order_id} in the 24 h before then")
    first, last = order_lines[0][0], order_lines[-1][0]
    window = (first - 10 * MIN, min(max(last, first) + 15 * MIN, as_of))
    marker = f'"order_id": "{order_id}"'

    warn_query = f'{{namespace="{namespace}", level=~"(?i)error|warning|warn"}}'
    nearby = lab.loki(warn_query, *window, limit=300)
    deploys = [
        d
        for d in lab.loki(
            '{service="argocd-notifications"}', first - 60 * MIN, window[1], limit=100
        )
        if not (DEPLOY_NOISE[0] <= datetime.fromtimestamp(d[0] / 1e9, UTC) <= DEPLOY_NOISE[1])
    ]
    lifecycle = [
        x
        for x in lab.loki(f'{{namespace="{namespace}"}} |~ "{LIFECYCLE}"', *window, limit=300)
        if marker not in x[2]
    ]
    traces = lab.traces(order_id, first // S - 600, window[1] // S)

    seen_before: dict = {}
    for _, svc, line, _ in lab.loki_all(warn_query, window[0] - DAY, window[0]):
        key = (svc, norm(short(line, svc)))
        seen_before[key] = seen_before.get(key, 0) + 1

    evidence: list[dict] = []
    seen: dict = {}

    def add(prefix, ts, svc, text, **extra):
        text = redact(text)
        # Repeated L/W/T lines fold into one item with a count; S and D items keep their own times.
        key = (prefix, svc, norm(text)) if prefix not in "SD" else (prefix, ts, svc, text)
        if key in seen:
            seen[key]["count"] += 1
            return
        item = {
            "id": f"{prefix}{sum(1 for e in evidence if e['id'][0] == prefix) + 1}",
            "time": datetime.fromtimestamp(ts / 1e9, UTC).strftime("%H:%M:%S"),
            "ts": ts,
            "service": svc,
            "text": text,
            "count": 1,
            **extra,
        }
        seen[key] = item
        evidence.append(item)

    for ts, svc, line, _ in order_lines:
        add("L", ts, svc, short(line, svc))
    for ts, svc, line, _ in nearby:
        if marker in line:
            continue  # already an L item
        text = short(line, svc)
        add("W", ts, svc, text, seen_24h_before=seen_before.get((svc, norm(text)), 0))
    for ts, svc, line, _ in deploys:
        add("D", ts, svc, short(line, svc))
    for ts, svc, line, pod in lifecycle:
        add("S", ts, svc, short(line, svc), pod=pod)
    for t in traces[:3]:
        add(
            "T",
            int(t["startTimeUnixNano"]),
            t.get("rootServiceName"),
            f'trace {t["traceID"][:12]} root="{t.get("rootTraceName")}" '
            f"duration_ms={t.get('durationMs')}",
        )
    return evidence, baselines(lab, namespace, first, order_id)
