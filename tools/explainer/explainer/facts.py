"""Facts computed from the evidence (F items) and the prompt the model reads.

The model is only as good as what it is told is normal, so the facts compare the order with the
24 h baselines, find its longest silence and what happened inside it, say how Payments learned
the payment's outcome, when a service had no running pod, and when each deploy happened.
"""

import re

S = 10**9


def human(seconds: float) -> str:
    if seconds >= 60:
        return f"{int(seconds // 60)} min {int(seconds % 60)} s"
    return f"{seconds:.0f} s"


def field(text: str, name: str) -> str | None:
    m = re.search(rf"\b{name}=(\S+)", text)
    return m.group(1) if m else None


def _level(item: dict) -> str:
    return (field(item["text"], "level") or "").upper()


def down_intervals(evidence: list[dict]):
    """(stopped item, started item or None, service) for each time a service had no running pod.

    Per service, the pods alive start as one unknown pod; a start adds its pod and a stop removes
    it (or the unknown one). A rolling restart starts the new pod first, so it never empties."""
    out, alive, since = [], {}, {}
    starts_stops = sorted(
        (e for e in evidence if e["id"][0] == "S" and e.get("pod")),
        key=lambda e: e["ts"],
    )
    for e in starts_stops:
        svc, pod = e["service"], e["pod"]
        live = alive.setdefault(svc, {"?"})
        if "Application startup complete" in e["text"]:
            if not live and svc in since:
                out.append((since.pop(svc), e, svc))
            live.add(pod)
        elif "Shutting down" in e["text"]:
            live.discard(pod if pod in live else "?")
            if not live:
                since[svc] = e
    out += [(a, None, svc) for svc, a in since.items()]
    return sorted(out, key=lambda x: x[0]["ts"])


def facts(evidence: list[dict], base: dict) -> list[dict]:
    out = []
    own = sorted((e for e in evidence if e["id"][0] == "L"), key=lambda e: e["ts"])

    def first(service, *needles):
        return next(
            (e for e in own if e["service"] == service and all(n in e["text"] for n in needles)),
            None,
        )

    start = first("orders", "message=checkout started")
    paid = first("orders", "message=order closed", "status=paid")
    closed = first("orders", "message=order closed")
    mail = first("notifications", "message=email sent")
    b1, b2 = base.get("checkout_to_paid"), base.get("paid_to_email")

    if start and paid and b1:
        out.append(
            f"checkout started {start['time']} [{start['id']}], order closed paid {paid['time']} "
            f"[{paid['id']}]: took {human((paid['ts'] - start['ts']) / S)}. Normal (checkout to "
            f"paid, {b1['n']} dev orders, previous 24 h): median {b1['median_s']} s, "
            f"p95 {b1['p95_s']} s."
        )
    elif start and closed and not paid:
        out.append(
            f"checkout started {start['time']} [{start['id']}]; order closed "
            f"{field(closed['text'], 'status')} {closed['time']} [{closed['id']}], not paid."
        )
    elif start:
        out.append(
            f"checkout started {start['time']} [{start['id']}]; no line says the order was paid "
            "or closed."
        )
    else:
        out.append(
            "no 'checkout started' line for this order: checkout did not get as far as a payment."
        )

    if paid and b2:
        if mail:
            out.append(
                f"order paid {paid['time']} [{paid['id']}], first email sent {mail['time']} "
                f"[{mail['id']}]: took {human((mail['ts'] - paid['ts']) / S)}. Normal (paid to "
                f"first email, {b2['n']} orders, previous 24 h): median {b2['median_s']} s, "
                f"p95 {b2['p95_s']} s."
            )
        else:
            out.append(
                f"order paid {paid['time']} [{paid['id']}]; no 'email sent' line follows. "
                f"Normal: first email after a median {b2['median_s']} s."
            )

    for e in own:
        if e["service"] == "payments" and "message=payment event applied" in e["text"]:
            event_id, kind = (
                field(e["text"], "event_id") or "",
                field(e["text"], "type"),
            )
            how = (
                "from reconciliation (payments asked Stripe itself; no webhook had delivered it)"
                if event_id.startswith("recon:")
                else "from a Stripe webhook"
            )
            out.append(f"payments applied {kind} at {e['time']} [{e['id']}] {how}.")

    gaps = [(b["ts"] - a["ts"], a, b) for a, b in zip(own, own[1:], strict=False)]
    if gaps:
        gap, a, b = max(gaps, key=lambda x: x[0])
        if gap >= 60 * S:
            out.append(
                f"no log line for this order between {a['time']} [{a['id']}] and {b['time']} "
                f"[{b['id']}] ({human(gap / S)})."
            )
            during = [w for w in evidence if w["id"][0] in "WDS" and a["ts"] <= w["ts"] <= b["ts"]]
            listed = ", ".join(f"[{w['id']}] {w['time']} {w['service']}" for w in during)
            out.append(
                "warnings, deploys or service start/stop lines from the start of that gap to its "
                f"end: {listed or 'none'}."
            )

    for a, b, svc in down_intervals(evidence):
        until = (
            f"until {b['time']} [{b['id']}] ({human((b['ts'] - a['ts']) / S)})"
            if b
            else "until the end of the evidence"
        )
        out.append(f"service {svc} had no running pod from {a['time']} [{a['id']}] {until}.")

    if own:
        bad = next((e for e in own if _level(e) in ("WARNING", "ERROR")), None)
        ref, what = (
            (bad, "the order's first warning/error") if bad else (own[0], "the order's first line")
        )
        for d in (e for e in evidence if e["id"][0] == "D"):
            dt = (ref["ts"] - d["ts"]) / S
            rel = f"{human(abs(dt))} {'before' if dt >= 0 else 'after'} {what} [{ref['id']}]"
            out.append(
                f"deploy [{d['id']}] {d['time']}: app {field(d['text'], 'app')} (service "
                f"{field(d['text'], 'service')}) revision {field(d['text'], 'revision')}, {rel}."
            )

    return [
        {
            "id": f"F{i}",
            "time": "",
            "ts": 0,
            "service": "explainer",
            "text": t,
            "count": 1,
        }
        for i, t in enumerate(out, 1)
    ]


def render(item: dict) -> str:
    extra = f" (x{item['count']})" if item["count"] > 1 else ""
    if "seen_24h_before" in item:
        extra += f" (same warning seen {item['seen_24h_before']} times in the previous 24 h)"
    return f"[{item['id']}] {item['time']} {item['service']}: {item['text']}{extra}"


def build_prompt(order_id: str, evidence: list[dict], base: dict) -> tuple[list[dict], str]:
    computed = facts(evidence, base)
    timeline = sorted(evidence, key=lambda e: (e["ts"], "WDSLT".index(e["id"][0])))
    text = (
        f"Order {order_id}. What went wrong, and did it recover?\n\nFacts:\n"
        + "\n".join(f"[{f['id']}] {f['text']}" for f in computed)
        + "\n\nTimeline:\n"
        + "\n".join(render(e) for e in timeline)
    )
    return computed, text
