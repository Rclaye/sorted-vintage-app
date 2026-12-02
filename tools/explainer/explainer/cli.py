"""python -m explainer explain <order_id>   (gather from the lab, then ask the model)
python -m explainer replay <snapshot.json>  (ask again from a saved snapshot, no lab needed)"""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from explainer import collect, model
from explainer.facts import build_prompt
from explainer.redact import assert_clean, redact
from explainer.sources import Http, Lab, NotAllowedError

S = 10**9


def _as_of(text: str | None) -> int:
    if not text:
        return int(datetime.now(UTC).timestamp()) * S
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp()) * S


def _report(order_id: str, evidence: list, computed: list, result: dict) -> str:
    answer, run = result["answer"], result["run"]
    by_id = {e["id"]: e for e in evidence + computed}
    lines = [
        f"Order {order_id}",
        f"Summary: {answer.get('summary', '')}",
        f"Likely cause: {answer.get('likely_cause', '')}",
        f"Recovered: {answer.get('recovered')}    Confidence: {answer.get('confidence')}",
        "",
        "Claims:",
    ]
    for claim in answer.get("claims", []):
        lines.append(f"- {claim.get('text', '')} [{', '.join(claim.get('evidence', []))}]")
    cited = sorted(
        {i for c in answer.get("claims", []) for i in c.get("evidence", []) if i in by_id},
        key=lambda i: (i[0], int(i[1:]) if i[1:].isdigit() else 0),
    )
    if cited:
        lines += ["", "Evidence cited:"]
        lines += [
            f"[{i}] "
            + " ".join(x for x in (by_id[i]["time"], by_id[i]["service"]) if x)
            + f": {by_id[i]['text']}"
            for i in cited
        ]
    lines += [
        "",
        f"Checks: {result['checks']['consistency']}; unknown citations: "
        f"{result['checks']['unknown_citations'] or 'none'}",
        f"Run: {run['model']}, {run['seconds']} s "
        f"(read {run['read_s']} s, write {run['write_s']} s), "
        f"{run['prompt_tokens']} prompt tokens, model memory {run['model_memory_gb']} GB",
    ]
    return "\n".join(lines)


def _answer(args, http: Http, order_id: str, evidence: list, base: dict) -> dict:
    computed, prompt = build_prompt(order_id, evidence, base)
    assert_clean(prompt)
    if args.prompt_only:
        print(prompt)
        return {}
    result = model.ask(http, args.ollama, args.model, prompt)
    ids = {e["id"] for e in evidence + computed}
    result["checks"] = {
        "consistency": model.consistency(result["answer"]),
        "unknown_citations": model.unknown_citations(result["answer"], ids),
    }
    snapshot = {"order_id": order_id, "evidence": evidence, "baselines": base, **result}
    if args.save:
        text = redact(json.dumps(snapshot, indent=1))
        assert_clean(text)
        path = Path(args.save) / f"explain-{order_id[:8]}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n")
        print(f"saved {path}", file=sys.stderr)
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        print(_report(order_id, evidence, computed, result))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="explainer", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("explain", "replay"):
        p = sub.add_parser(name)
        if name == "explain":
            p.add_argument("order_id")
            p.add_argument(
                "--as-of",
                help="gather as the lab looked then (UTC ISO time); default now",
            )
            p.add_argument("--namespace", default="sv-dev")
            p.add_argument("--loki", default="http://127.0.0.1:13100")
            p.add_argument("--tempo", default="http://127.0.0.1:13200")
        else:
            p.add_argument("snapshot", help="a file saved by `explain --save`")
        p.add_argument("--model", default=model.DEFAULT_MODEL)
        p.add_argument("--ollama", default="http://127.0.0.1:11434")
        p.add_argument("--save", metavar="DIR", help="save evidence, answer and timings here")
        p.add_argument("--json", action="store_true", help="print the answer as JSON")
        p.add_argument("--prompt-only", action="store_true", help="print the prompt, ask nothing")
    args = parser.parse_args(argv)

    http = Http()
    try:
        if args.command == "explain":
            lab = Lab(http, args.loki, args.tempo)
            evidence, base = collect.gather(lab, args.order_id, _as_of(args.as_of), args.namespace)
            order_id = args.order_id
        else:
            saved = json.loads(Path(args.snapshot).read_text())
            order_id, evidence, base = (
                saved["order_id"],
                saved["evidence"],
                saved["baselines"],
            )
        _answer(args, http, order_id, evidence, base)
    except (collect.NoEvidenceError, ValueError, NotAllowedError, TimeoutError) as exc:
        print(f"explainer: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(
            f"explainer: cannot reach the lab or the model ({exc}); is the tunnel open?",
            file=sys.stderr,
        )
        return 3
    return 0
