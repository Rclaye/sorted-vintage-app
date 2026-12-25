"""Offline tools. Run with: python -m app.cli COMMAND.

They use the same code as the service. The result is JSON on stdout (`score` can print Markdown).
"""

import argparse
import asyncio
import dataclasses
import json
import os
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any

from app import bundle
from app.collect import Collected, collect
from app.commits import GitError, add_commits
from app.db import SUMMARY, ChangeEvent, Database, from_ns, utc_text
from app.emit import SLO_ALERTS
from app.evaluate import ScoringError, to_json
from app.miner import LEARNING, Mined, Miner, checkpoint_key, label, to_ns
from app.ranker import DEFAULT_CONFIG, ranker_config_hash
from app.redact import UnredactedTextError, assert_clean, redact
from app.scenarios import markdown, replay, score_folders
from app.sources import CHECKPOINT, LogLine, Prometheus, parse_deploy
from app.topology import journey_of

PAGE = 1000  # lines, as in Loki.pages


class InputError(ValueError):
    """An input file that cannot be used. Names the line, and never quotes it."""


def _read[T](path: Path, parse: Callable[[dict[str, Any]], T]) -> Iterator[T]:
    with path.open(encoding="utf-8") as file:
        for number, text in enumerate(file, start=1):
            if not text.strip():
                continue
            try:
                yield parse(json.loads(text))
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                raise InputError(f"{path}, line {number}: not usable") from exc


def _log_line(body: dict[str, Any]) -> LogLine:
    ts_ns, labels, raw = body["ts_ns"], body["labels"], body["raw"]
    if type(ts_ns) is not int or not isinstance(raw, str):
        raise TypeError
    from_ns(ts_ns)  # raises if it is not a date
    return LogLine(ts_ns, {str(k): str(v) for k, v in labels.items()}, raw)


def _change(body: dict[str, Any]) -> ChangeEvent:
    """A deploy event as Loki holds it ({"ts_ns", "labels", "raw"}), or as its own fields with
    `deployed_at`, such as a row of change_events."""
    if "raw" in body:
        line = _log_line(body)
    else:
        deployed_at = datetime.fromisoformat(body["deployed_at"])
        fields = {"app": body.get("app_name"), **body}
        line = LogLine(to_ns(deployed_at), {}, json.dumps(fields))
    event = parse_deploy(line)
    if event is None:
        raise ValueError
    return event


def mine_once(args: argparse.Namespace) -> dict[str, Any]:
    lines = sorted(_read(args.input, _log_line), key=lambda line: line.ts_ns)
    changes = list(_read(args.changes, _change)) if args.changes else []
    with tempfile.TemporaryDirectory() as folder:
        db = Database(str(args.db or Path(folder) / "replay.db"))
        db.migrate()
        return _replay(db, lines, changes, timedelta(minutes=args.learn_minutes))


def _replay(
    db: Database, lines: list[LogLine], changes: list[ChangeEvent], learning: timedelta
) -> dict[str, Any]:
    if changes:
        # The clock is never read: the same input has to give the same answer.
        latest = max(event.deployed_at for event in changes)
        db.record_changes(changes, CHECKPOINT, to_ns(latest), latest)

    miner = Miner(db, learning)
    done = Mined()
    by_env: dict[str, list[LogLine]] = {}
    for line in lines:
        by_env.setdefault(label(line, "namespace"), []).append(line)
    for env, env_lines in sorted(by_env.items()):
        # As in the service: with --db, lines that were mined before are not counted again.
        seen_ns = db.checkpoint(checkpoint_key(env))
        fresh = [line for line in env_lines if seen_ns is None or line.ts_ns > seen_ns]
        for page in batched(fresh, PAGE):
            read_to_ns = page[-1].ts_ns
            mined = miner.mine_page(env, page, read_to_ns, from_ns(read_to_ns))
            done.lines += mined.lines
            done.new += mined.new
            done.spiking += mined.spiking

    with db.connection() as conn:
        templates = conn.execute(
            "SELECT template_id, env, service, level, template_text, version, status, line_count,"
            " rate_per_hour, total_count, first_seen_release, first_seen_at, last_seen_at"
            " FROM template_release_counts JOIN log_templates USING (template_id)"
            " ORDER BY env, service, first_seen_at, template_id, version"
        ).fetchall()
    return {
        "lines_mined": done.lines.total(),
        "templates_new": done.new.total(),
        "templates_spiking": done.spiking.total(),
        "templates": [dict(row) for row in templates],
    }


def correlate(args: argparse.Namespace) -> dict[str, Any]:
    """The verdict on a saved bundle: always the same bytes for the same bundle."""
    saved = bundle.load(args.input)
    verdict = replay(saved)
    if verdict is None:
        return dict.fromkeys(SUMMARY) | {
            "verdict": "no_alert",
            "abstention_threshold": DEFAULT_CONFIG.theta,
            "ranker_config_hash": ranker_config_hash(),
            "latency_ms": 0,
            "created_at": utc_text(saved.captured_at),
            "candidates": [],
        }
    if args.git_repo:
        add_commits(verdict["candidates"], args.git_repo)
    return verdict


def score(args: argparse.Namespace) -> str:
    scorecard = score_folders(args.scenarios, args.expected_hash)
    return markdown(scorecard) if args.markdown else to_json(scorecard)


# --- capture ---


class CaptureError(RuntimeError):
    """The run cannot be saved as it was, so nothing is."""


def capture(args: argparse.Namespace) -> dict[str, Any]:
    if args.output.exists():
        raise FileExistsError(f"{args.output} exists: a bundle is never overwritten")
    label = bundle.read_json(args.label)
    bundle.check_label(label)
    alert = _alert(args)
    now = datetime.now(UTC)
    db = Database(str(args.db), read_only=True)
    try:
        asyncio.run(db.check())
        until = _until(alert, label, db, args.env, now)
    except (sqlite3.Error, RuntimeError) as exc:
        raise CaptureError(f"{args.db}: not a state file that can be read ({exc})") from exc
    if until > now:
        raise CaptureError("the alert or the end of the fault is in the future")

    collected = asyncio.run(_collect(args.prometheus_url, db, args.env, until, alert))
    if collected.unread:
        causes = "; ".join(f"{name}: {why}" for name, why in sorted(collected.unread.items()))
        raise CaptureError(f"not everything could be read. {causes}")
    if collected.mined_to is not None and collected.mined_to < until:
        raise CaptureError(
            f"the log lines are only read up to {utc_text(collected.mined_to)} yet:"
            f" try again once the service has read up to {utc_text(until)}"
        )
    body = bundle.to_json(bundle.Bundle(label, now, _redacted(collected.evidence)))
    for text in _texts(body):
        assert_clean(text)
    bundle.parse(body)  # the file has to be one that `correlate` takes
    with args.output.open("x", encoding="utf-8") as file:
        file.write(json.dumps(body, separators=(",", ":")) + "\n")
    counts = ("change_events", "log_templates", "sli_series", "service_red_series")
    return {
        "output": str(args.output),
        "scenario_id": label["scenario_id"],
        "alert": body["alert"],
        "until": utc_text(until),
        **{name: len(body[name]) for name in counts},
    }


def _alert(args: argparse.Namespace) -> bundle.Alert | None:
    """The same alert as the webhook makes of its labels."""
    if (args.alert_name is None) != (args.starts_at is None):
        raise CaptureError("give both --alert-name and --starts-at, or neither if no alert fired")
    if args.alert_name is None:
        return None
    slo = SLO_ALERTS.get(args.alert_name)
    severity = "unknown"
    if slo:
        severity = "critical" if args.alert_name.endswith("FastBurn") else "warning"
    return bundle.Alert(
        alert_name=args.alert_name,
        env=args.env,
        starts_at=args.starts_at,
        severity=severity,
        journey=journey_of(slo) if slo else bundle.PLATFORM,
        slo=slo,
    )


def _until(
    alert: bundle.Alert | None, label: dict[str, Any], db: Database, env: str, now: datetime
) -> datetime:
    """The alert, else the end of the fault, else as far as the logs were read."""
    if alert is not None:
        return alert.starts_at
    if label["fault_reverted_at"] is not None:
        return bundle.parse_time(label["fault_reverted_at"])
    seen_ns = db.checkpoint(checkpoint_key(env))
    return now if seen_ns is None else from_ns(seen_ns)


async def _collect(
    url: str, db: Database, env: str, until: datetime, alert: bundle.Alert | None
) -> Collected:
    prometheus = Prometheus(url) if url else None
    try:
        return await collect(db, prometheus, env, until, alert)
    finally:
        if prometheus is not None:
            await prometheus.aclose()


def _redacted(evidence: bundle.Evidence) -> bundle.Evidence:
    """The texts are redacted before they are stored. Once more, in case the rules have grown."""
    templates = tuple(
        dataclasses.replace(t, template_text=redact(t.template_text)) for t in evidence.templates
    )
    return dataclasses.replace(evidence, templates=templates)


def _texts(value: Any) -> Iterator[str]:
    """Each text on its own: in one long text, the end of one can look like the start of a secret
    that runs into the next."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield name
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def _minutes(text: str) -> int:
    value = int(text)
    if value < 0:
        raise ValueError
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description=__doc__)
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    mine = commands.add_parser("mine-once", help="mine a saved log file and print its templates")
    mine.add_argument(
        "--input",
        type=Path,
        required=True,
        help='JSON Lines of {"ts_ns": int, "labels": {...}, "raw": "..."}',
    )
    mine.add_argument("--changes", type=Path, help="JSON Lines of deploy events")
    mine.add_argument("--db", type=Path, help="state file to use and keep (default: a temporary)")
    mine.add_argument(
        "--learn-minutes",
        type=_minutes,
        default=LEARNING // timedelta(minutes=1),
        help="how long after a service's first line nothing is new (default: %(default)s)",
    )
    mine.set_defaults(run=mine_once)

    verdict = commands.add_parser("correlate", help="print the verdict on a saved evidence bundle")
    verdict.add_argument("--input", type=Path, required=True, help="the bundle, a JSON file")
    verdict.add_argument(
        "--git-repo",
        type=Path,
        help="a local clone, to show the commit behind each candidate; it changes no score",
    )
    verdict.set_defaults(run=correlate)

    marks = commands.add_parser("score", help="print the scorecard of saved Failure Lab runs")
    marks.add_argument(
        "--scenarios",
        type=Path,
        nargs="+",
        required=True,
        metavar="FOLDER",
        help="folders of evidence bundles (app/scenarios.py names the files)",
    )
    marks.add_argument(
        "--expected-hash",
        help="the ranker_config_hash of the freeze; required if there are held-out runs",
    )
    marks.add_argument("--markdown", action="store_true", help="to read, instead of JSON")
    marks.set_defaults(run=score)

    save = commands.add_parser(
        "capture",
        help="save the evidence of one incident as a bundle; reads the state file and Prometheus",
    )
    save.add_argument("--label", type=Path, required=True, help="the scenario's label, a JSON file")
    save.add_argument("--env", required=True, help="the namespace, such as sv-dev")
    save.add_argument("--alert-name", help="leave it out, with --starts-at, if no alert fired")
    save.add_argument(
        "--starts-at", type=bundle.parse_time, help="the alert's startsAt, exactly as sent"
    )
    save.add_argument("--output", type=Path, required=True, help="the new file")
    save.add_argument(
        "--db",
        type=Path,
        default=os.environ.get("DB_PATH") or None,
        required=not os.environ.get("DB_PATH"),
        help="the service's state file, opened read-only (default: DB_PATH)",
    )
    save.add_argument(
        "--prometheus-url",
        default=os.environ.get("PROMETHEUS_URL", ""),
        help="default: PROMETHEUS_URL",
    )
    save.set_defaults(run=capture)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = args.run(args)
    except (
        InputError,
        bundle.BundleError,
        CaptureError,
        GitError,
        ScoringError,
        UnredactedTextError,
        OSError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if isinstance(result, str):
        sys.stdout.write(result)
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
