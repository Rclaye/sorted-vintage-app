"""Offline tools. Run with: python -m app.cli mine-once --input FILE.

They use the same code as the service and make no network calls. The result is JSON on stdout.
"""

import argparse
import json
import sys
import tempfile
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any

from app.db import ChangeEvent, Database, from_ns
from app.miner import LEARNING, Mined, Miner, checkpoint_key, label, to_ns
from app.sources import CHECKPOINT, LogLine, parse_deploy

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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = args.run(args)
    except (InputError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
