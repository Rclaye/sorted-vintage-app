"""The local model call (Ollama on this machine) and the checks on its answer."""

import json
import time

from explainer.redact import assert_clean
from explainer.sources import Http

SYSTEM = """You explain incidents in a small online marketplace (services: bff, listings, orders, payments, notifications; Stripe in test mode sends payment events to payments through a webhook, via a forwarder; payments also reconciles open payments with Stripe every few minutes; notifications emails buyer and seller after an order is paid).
You get computed facts (F) and one timeline in time order: L = the order's own log lines, W = warnings/errors in the same namespace (they may lack the order id), D = deploy events (which app and service changed), S = service start/stop/connect lines, T = traces.
Answer two questions: what went wrong for this order, and did it recover (when, and how)?
Rules:
- Use only the evidence. Every claim cites evidence ids like [L3], [W1] or [F1].
- Compare the order with the normal values in the facts. An order whose steps took far longer than normal had a problem, even if it ended well.
- A deploy is a likely cause only if it came before the first error and changed a service involved in the failure. A deploy after the problem started may be the recovery.
- A warning seen many times in the previous 24 h is routine background unless it involves this order.
- If no evidence shows a cause, likely_cause is "not enough evidence".
- Write the claims first, then the likely cause that follows from them, then the summary.
- Be brief. Answer only with JSON: {"claims": [{"text": "...", "evidence": ["L1"]}], "likely_cause": "...", "recovered": "yes|no|unknown", "summary": "...", "confidence": "low|medium|high"}"""

# Field order is enforced: claims first, so the conclusion follows from them.
SCHEMA = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["text", "evidence"],
            },
        },
        "likely_cause": {"type": "string"},
        "recovered": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "summary": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["claims", "likely_cause", "recovered", "summary", "confidence"],
}

DEFAULT_MODEL = "qwen3.5:4b"
LIMIT_S = 120


def consistency(answer: dict) -> str:
    """Flags an answer whose cause field gives up while its own summary names a cause."""
    gave_up = "not enough evidence" in answer.get("likely_cause", "").lower()
    summary = answer.get("summary", "").lower()
    names_cause = any(w in summary for w in ("due to", "caused by", "because"))
    if gave_up and names_cause:
        return "inconsistent: likely_cause gives up but the summary names a cause"
    return "consistent"


def unknown_citations(answer: dict, ids: set[str]) -> list[str]:
    cited = {i for c in answer.get("claims", []) for i in c.get("evidence", [])}
    return sorted(cited - ids)


def ask(http: Http, ollama: str, model: str, prompt: str, limit_s: float = LIMIT_S) -> dict:
    """The model's answer plus timing and memory. Raises TimeoutError past the hard limit."""
    assert_clean(prompt)
    body = {
        "model": model,
        "stream": False,
        "format": SCHEMA,
        "think": False,
        "keep_alive": "10m",
        "options": {"temperature": 0, "num_ctx": 8192},
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
    }
    t0 = time.monotonic()
    try:
        r = http.post_json(ollama.rstrip("/") + "/api/chat", body, timeout=limit_s)
    except TimeoutError as exc:
        raise TimeoutError(f"no answer within {limit_s:.0f} s") from exc
    seconds = time.monotonic() - t0
    memory_gb = None
    try:
        for m in http.get_json(ollama.rstrip("/") + "/api/ps", timeout=10).get("models", []):
            if m.get("name") == model:
                memory_gb = round(m.get("size_vram") or m.get("size", 0), 0) / 1e9
    except (OSError, ValueError):
        pass
    return {
        "answer": json.loads(r["message"]["content"]),
        "run": {
            "model": model,
            "seconds": round(seconds, 1),
            "read_s": round(r.get("prompt_eval_duration", 0) / 1e9, 1),
            "write_s": round(r.get("eval_duration", 0) / 1e9, 1),
            "prompt_tokens": r.get("prompt_eval_count"),
            "model_memory_gb": round(memory_gb, 2) if memory_gb else None,
        },
    }
