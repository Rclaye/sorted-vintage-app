"""Turns log lines into release-tagged templates, and marks the new and spiking ones (T214).

Each line is parsed, redacted, cut and only then given to Drain3, which groups lines of one shape
into a template. Counts are kept per template and release. A page of lines and the checkpoint
behind it are one transaction, so a crash neither loses nor double-counts lines.
"""

import asyncio
import hashlib
import json
import logging
import sqlite3
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from heapq import heappush, heappushpop
from itertools import pairwise

from drain3 import TemplateMiner
from drain3.drain import LogCluster
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

from app.db import Database, from_ns, utc_text
from app.redact import redact
from app.sources import NAME, LogLine, Loki, Prometheus, SourceError

log = logging.getLogger(__name__)
logging.getLogger("drain3").setLevel(logging.WARNING)  # it writes a line for every tree

SECOND_NS = 1_000_000_000
MAX_TEXT = 2000
UNKNOWN = "unknown"
# This service's own lines are not mined: each cycle would otherwise feed the next one.
OWN_SERVICE = "correlator"

# --- When a line is read, and which release it belongs to ---

# Argo CD sends its event only once the app is Healthy, 10-35 s after the new pods start logging.
RELEASE_LEAD = timedelta(seconds=60)
# Longer than RELEASE_LEAD, so that a line's deploy event is always stored before the line is
# mined. It also covers lines that reach Loki 1-2 s late.
READ_DELAY = timedelta(seconds=90)
FIRST_READ = timedelta(hours=1)
LONGEST_READ = timedelta(hours=24)

# --- What counts as new or spiking ---

LEARNING = timedelta(hours=1)
SPIKE_FACTOR = 5
SPIKE_MIN_EARLIER_RATE = 1.0  # lines an hour
SPIKE_MIN_LINES = 10
SPIKE_LEVELS = ("error", "warning")
MIN_OBSERVED = timedelta(minutes=10)
# No line from a whole namespace for this long: the lab was off, so nothing was observed.
SILENCE = timedelta(minutes=10)

# --- Drain3 ---

SIM_TH = 0.4
DEPTH = 4
MAX_CHILDREN = 100
MAX_CLUSTERS = 1024
MAX_CANDIDATES = 4 * MAX_CLUSTERS
PARAM = "<*>"
# Applied after redact(), in this order.
MASKS = (
    (
        r"(?<!\d)\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?"
        r"(?:Z| ?[+-]\d{2}:?\d{2})?(?!\d)",
        "ISO_TS",
    ),
    (
        r"(?<![A-Za-z0-9])[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?![A-Za-z0-9])",
        "UUID",
    ),
    # With at least one digit, so that a field name such as acct_status stays readable.
    (
        r"(?<![A-Za-z0-9])(?:pi|evt|acct|ch|cs|seti)_(?=[A-Za-z_]*\d)[A-Za-z0-9_]+",
        "STRIPE_ID",
    ),
    (r"(?<![A-Za-z0-9])[0-9a-fA-F]{16,64}(?![A-Za-z0-9])", "HEX"),
)

LEVELS = ("error", "warning", "info", UNKNOWN)
_LEVELS = {
    "critical": "error",
    "fatal": "error",
    "error": "error",
    "warning": "warning",
    "warn": "warning",
    "info": "info",
    "debug": "info",
    "trace": "info",
}

Window = tuple[datetime, datetime]
TreeKey = tuple[str, str, str]  # env, service, level
Release = tuple[str, str]  # service, version


@dataclass
class Mined:
    """What one page added, for the metrics. Counted only once the page is committed."""

    lines: Counter[str] = field(default_factory=Counter)  # by service
    new: Counter[tuple[str, str]] = field(default_factory=Counter)  # by (service, level)
    spiking: Counter[tuple[str, str]] = field(default_factory=Counter)


def to_ns(moment: datetime) -> int:
    since = moment - datetime(1970, 1, 1, tzinfo=UTC)
    return since // timedelta(microseconds=1) * 1000


def _span_ns(delta: timedelta) -> int:
    return delta // timedelta(microseconds=1) * 1000


def label(line: LogLine, name: str) -> str:
    return _safe_name(line.labels.get(name, ""))


@lru_cache(maxsize=1024)
def _safe_name(value: str) -> str:
    """Labels are stored and put in metrics too, so they may hold only a harmless name."""
    return value if NAME.fullmatch(value) and redact(value) == value else UNKNOWN


def read_line(line: LogLine) -> tuple[str, str]:
    """The line's level and its redacted text: the only place that touches raw text."""
    try:
        body = json.loads(line.raw)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        body = {}

    parts = []
    if isinstance(body.get("message"), str):
        parts.append(body["message"])
    for name in ("exception", "error"):
        if isinstance(body.get(name), str) and body[name].strip():
            # Redacted before the last line is taken: a secret can run over a line break.
            parts.append(redact(body[name]).strip().splitlines()[-1])
            break
    text = redact(" ".join(parts) if parts else line.raw)[:MAX_TEXT]
    # SQLite cannot store half a surrogate pair, and its text functions stop at a NUL.
    text = text.replace("\0", " ").encode("utf-8", "replace").decode()

    named = (body.get("level"), line.labels.get("level"))
    found = (_LEVELS.get(str(value).lower()) for value in named)
    return next((level for level in found if level), UNKNOWN), text


_MIN_OBSERVED_NS = _span_ns(MIN_OBSERVED)


class _Tree:
    """Drain3's clusters for one (env, service, level), and the stored template each belongs to."""

    def __init__(self, stored: Iterable[sqlite3.Row]):
        """`stored`: every template of this tree, oldest first. Drain3 gets the MAX_CLUSTERS that
        were seen last; the others are only indexed, so that one seen again is recognised."""
        config = TemplateMinerConfig()
        config.drain_sim_th = SIM_TH
        config.drain_depth = DEPTH
        config.drain_max_children = MAX_CHILDREN
        config.drain_max_clusters = MAX_CLUSTERS
        config.parametrize_numeric_tokens = True
        config.masking_instructions = [MaskingInstruction(p, name) for p, name in MASKS]
        self._miner = TemplateMiner(persistence_handler=None, config=config)
        self._drain = self._miner.drain
        self._template_ids: dict[int, str] = {}
        # Row numbers of the templates in each branch: by word count and first word, as Drain3 does.
        self._branches: dict[tuple[int, str], list[int]] = {}
        latest: list[tuple[str, int, sqlite3.Row]] = []
        for row in stored:
            self.index(row["n"], row["template_text"].split())
            item = (row["last_seen_at"], row["n"], row)
            (heappush if len(latest) < MAX_CLUSTERS else heappushpop)(latest, item)
        seen = []
        for _, _, row in sorted(latest, key=lambda item: item[1]):
            self._drain.clusters_counter += 1
            cluster = LogCluster(row["template_text"].split(), self._drain.clusters_counter)
            self._drain.id_to_cluster[cluster.cluster_id] = cluster
            self._drain.add_seq_to_prefix_tree(self._drain.root_node, cluster)
            self._template_ids[cluster.cluster_id] = row["template_id"]
            seen.append((row["last_seen_at"], cluster.cluster_id))
        for _, cluster_id in sorted(seen):
            _ = self._drain.id_to_cluster[cluster_id]  # a read marks it as recently used

    def add(self, text: str) -> tuple[LogCluster, str | None, bool]:
        """The line's cluster, its template (None if the cluster is new) and if its text changed."""
        result = self._miner.add_log_message(text)
        cluster = self._drain.id_to_cluster[result["cluster_id"]]
        changed = result["change_type"] == "cluster_template_changed"
        return cluster, self._template_ids.get(cluster.cluster_id), changed

    def index(self, row_number: int, tokens: Sequence[str]) -> None:
        rows = self._branches.setdefault(_branch(tokens), [])
        if row_number not in rows[-1:]:
            rows.append(row_number)

    def candidates(self, tokens: Sequence[str]) -> list[int]:
        """The templates that can fit these tokens, oldest first. Cut to the newest ones, so that
        a service whose every line is a template of its own cannot stall the miner."""
        size, first = _branch(tokens)
        branches = {(size, first), (size, PARAM)}
        return sorted({n for branch in branches for n in self._branches.get(branch, ())})[
            -MAX_CANDIDATES:
        ]

    def bind(self, cluster: LogCluster, template_id: str) -> None:
        if len(self._template_ids) > 2 * MAX_CLUSTERS:
            self._template_ids = self._live()
        self._template_ids[cluster.cluster_id] = template_id

    def live_templates(self) -> set[str]:
        return set(self._live().values())

    def _live(self) -> dict[int, str]:
        clusters = self._drain.id_to_cluster
        return {c: t for c, t in self._template_ids.items() if c in clusters}


def _template_id(key: TreeKey, text: str) -> str:
    return hashlib.sha256(json.dumps([*key, text]).encode()).hexdigest()


def _branch(tokens: Sequence[str]) -> tuple[int, str]:
    first = tokens[0] if tokens else ""
    return len(tokens), PARAM if any(map(str.isdigit, first)) else first


def _generalise(first: Sequence[str], second: Sequence[str]) -> tuple[str, ...]:
    return tuple(a if a == b else PARAM for a, b in zip(first, second, strict=True))


def _match(stored: Sequence[str], tokens: Sequence[str], in_tree: bool) -> tuple[int, int] | None:
    """How well a stored template fits the tokens of a line that Drain3 has no cluster for.

    A template that `max_clusters` evicted fits by Drain3's own rule: at least SIM_TH equal tokens.
    One still in the tree was refused by that rule, so it fits only if its text already covers the
    whole line (Drain3 looked in another branch).
    """
    if not tokens:
        return 0, 0
    params = stored.count(PARAM)
    same = sum(a == b != PARAM for a, b in zip(stored, tokens, strict=True))
    covers = same + params == len(tokens)
    if covers or (not in_tree and same / len(tokens) >= SIM_TH):
        return same, params
    return None


class _Releases:
    """Which version of a service was live when, from the stored deploy events of one env."""

    def __init__(self, conn: sqlite3.Connection, env: str):
        self._by_service: dict[str, list[tuple[int, str]]] = {}
        for row in conn.execute(
            "SELECT service, version, deployed_at FROM change_events WHERE env = ?"
            " ORDER BY deployed_at, rowid",
            (env,),
        ):
            start = datetime.fromisoformat(row["deployed_at"]) - RELEASE_LEAD
            self._by_service.setdefault(row["service"], [(0, UNKNOWN)]).append(
                (to_ns(start), row["version"])
            )

    def _of(self, service: str) -> list[tuple[int, str]]:
        return self._by_service.get(service, [(0, UNKNOWN)])

    def at(self, service: str, ts_ns: int) -> str:
        releases = self._of(service)
        return releases[max(bisect_right(releases, ts_ns, key=lambda r: r[0]) - 1, 0)][1]

    def between(self, service: str, start_ns: int, end_ns: int) -> Iterable[tuple[int, int, str]]:
        """(start, end, version) of each release live in the range, cut to the range."""
        releases = self._of(service)
        for (start, version), (end, _) in pairwise([*releases, (end_ns, "")]):
            start, end = max(start, start_ns), min(end, end_ns)
            if start < end:
                yield start, end, version

    def earlier(self, service: str, version: str, ts_ns: int) -> list[str]:
        """The versions before the latest time `version` went live, most recent first."""
        before = [v for start, v in self._of(service) if start <= ts_ns]
        while before and before[-1] != version:
            before.pop()
        return [v for v in reversed(before) if v != version]


def _observed(points: Sequence[int], windows: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """The time covered by the points, without long silences and without startup windows."""
    spans: list[tuple[int, int]] = []
    for start, end in pairwise(points):
        if end - start > _span_ns(SILENCE):
            continue
        if spans and spans[-1][1] == start:
            spans[-1] = spans[-1][0], end
        else:
            spans.append((start, end))
    for window_start, window_end in windows:
        spans = [
            (start, end)
            for a, b in spans
            for start, end in ((a, min(b, window_start)), (max(a, window_end), b))
            if start < end
        ]
    return spans


class Miner:
    """Use it from one thread at a time. Only the trees are kept in memory, and they can always be
    rebuilt from the database."""

    def __init__(self, db: Database, learning: timedelta = LEARNING):
        self.db = db
        self.learning_ns = _span_ns(learning)
        self._trees: dict[TreeKey, _Tree] = {}

    def mine_page(
        self,
        env: str,
        lines: Sequence[LogLine],
        read_to_ns: int,
        now: datetime,
        windows: Sequence[Window] = (),
    ) -> Mined:
        """Mines lines of one env, oldest first, that hold everything from the checkpoint up to and
        including `read_to_ns`, and moves the checkpoint there. All or nothing."""
        try:
            with self.db.connection() as conn:
                return _Page(self, conn, env, now, windows).mine(lines, read_to_ns)
        except BaseException:
            # The trees now hold clusters whose templates were rolled back.
            self._trees.clear()
            raise

    def tree(self, conn: sqlite3.Connection, key: TreeKey) -> _Tree:
        if key not in self._trees:
            rows = conn.execute(
                "SELECT rowid AS n, template_id, template_text, last_seen_at FROM log_templates"
                " WHERE env = ? AND service = ? AND level = ? ORDER BY n",
                key,
            )
            self._trees[key] = _Tree(rows)
        return self._trees[key]


class _Page:
    """One transaction."""

    def __init__(
        self,
        miner: Miner,
        conn: sqlite3.Connection,
        env: str,
        now: datetime,
        windows: Sequence[Window],
    ):
        self._miner = miner
        self._conn = conn
        self._env = env
        self._now = now
        self._windows = [(to_ns(start), to_ns(end)) for start, end in windows]
        self._releases = _Releases(conn, env)
        self._learned_at = {
            row["service"]: to_ns(datetime.fromisoformat(row["first"])) + miner.learning_ns
            for row in conn.execute(
                "SELECT service, min(first_seen_at) AS first FROM log_templates WHERE env = ?"
                " GROUP BY service",
                (env,),
            )
        }
        self._mined = Mined()
        # When each error or warning template was logged on each release, for _follow_rises.
        self._times: dict[Release, dict[str, list[int]]] = {}

    def mine(self, lines: Sequence[LogLine], read_to_ns: int) -> Mined:
        lines = [line for line in lines if label(line, "service") != OWN_SERVICE]
        counts: Counter[tuple[str, str]] = Counter()  # by (template, version)
        total: Counter[str] = Counter()
        last_seen: dict[str, int] = {}
        new: set[tuple[str, str]] = set()
        first_line: dict[Release, int] = {}

        for line in lines:
            service = label(line, "service")
            level, text = read_line(line)
            version = self._releases.at(service, line.ts_ns)
            starting_up = any(start <= line.ts_ns < end for start, end in self._windows)
            template_id, created = self._template((self._env, service, level), text, version, line)
            learned_at = self._learned_at.setdefault(service, line.ts_ns + self._miner.learning_ns)
            if created and not starting_up and line.ts_ns >= learned_at:
                new.add((template_id, version))
                self._mined.new[service, level] += 1
            # A startup line counts in the template's total, not in the release's count: that count
            # and the rate made from it decide what is spiking.
            counts[template_id, version] += not starting_up
            if not starting_up:
                first_line.setdefault((service, version), line.ts_ns)
                if level in SPIKE_LEVELS:
                    times = self._times.setdefault((service, version), {})
                    times.setdefault(template_id, []).append(line.ts_ns)
            total[template_id] += 1
            last_seen[template_id] = line.ts_ns
            self._mined.lines[service] += 1

        now = utc_text(self._now)
        self._conn.executemany(
            "UPDATE log_templates SET total_count = total_count + ?,"
            " last_seen_at = max(last_seen_at, ?) WHERE template_id = ?",
            [(n, utc_text(from_ns(last_seen[t])), t) for t, n in total.items()],
        )
        # The observed time is read before the new counts go in: it is stored as count / rate.
        observed = self._observed_ns()
        self._conn.executemany(
            "INSERT INTO template_release_counts"
            " (template_id, version, line_count, rate_per_hour, status, updated_at)"
            " VALUES (?, ?, ?, 0, ?, ?)"
            " ON CONFLICT DO UPDATE SET line_count = line_count + excluded.line_count,"
            " updated_at = excluded.updated_at",
            [
                (t, version, n, "new" if (t, version) in new else "known", now)
                for (t, version), n in counts.items()
            ],
        )
        self._update_rates(lines, read_to_ns, first_line, observed)
        self._miner.db.move_checkpoint(self._conn, checkpoint_key(self._env), read_to_ns, self._now)
        return self._mined

    def _template(self, key: TreeKey, text: str, version: str, line: LogLine) -> tuple[str, bool]:
        """The line's template id, and if this line is the first ever of that template."""
        tree = self._miner.tree(self._conn, key)
        cluster, template_id, changed = tree.add(text)
        if template_id is not None:
            if changed:
                self._generalise(tree, template_id, cluster.log_template_tokens)
            return template_id, False

        tokens = cluster.log_template_tokens
        template_id = self._stored(tree, key, tokens)
        created = template_id is None
        if created:
            template_text = cluster.get_template()
            template_id = _template_id(key, template_text)
            at = utc_text(from_ns(line.ts_ns))
            inserted = self._conn.execute(
                "INSERT INTO log_templates VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (template_id, *key, template_text, version, at, at),
            )
            tree.index(inserted.lastrowid, tokens)
        else:
            cluster.log_template_tokens = self._generalise(tree, template_id, tokens)
        tree.bind(cluster, template_id)
        return template_id, created

    def _stored(self, tree: _Tree, key: TreeKey, tokens: Sequence[str]) -> str | None:
        """The stored template that a cluster Drain3 just made really belongs to, if any."""
        same_id = _template_id(key, " ".join(tokens))
        if self._conn.execute(
            "SELECT 1 FROM log_templates WHERE template_id = ?", (same_id,)
        ).fetchone():
            return same_id
        candidates = tree.candidates(tokens)
        if not candidates:
            return None
        in_tree = tree.live_templates()
        best: tuple[tuple[int, int], str] | None = None
        for row in self._conn.execute(
            "SELECT template_id, template_text FROM log_templates"
            " WHERE rowid IN (SELECT value FROM json_each(?)) ORDER BY rowid",
            (json.dumps(candidates),),
        ):
            stored = row["template_text"].split()
            fit = _match(stored, tokens, in_tree=row["template_id"] in in_tree)
            if fit is not None and (best is None or fit > best[0]):
                best = fit, row["template_id"]
        return best[1] if best else None

    def _generalise(self, tree: _Tree, template_id: str, tokens: Sequence[str]) -> tuple[str, ...]:
        """Widens the stored text to cover the tokens. The id stays: it names the first text."""
        row = self._conn.execute(
            "SELECT rowid AS n, template_text FROM log_templates WHERE template_id = ?",
            (template_id,),
        ).fetchone()
        stored = tuple(row["template_text"].split())
        merged = _generalise(stored, tokens) if stored != tokens else stored
        if merged != stored:
            self._conn.execute(
                "UPDATE log_templates SET template_text = ? WHERE template_id = ?",
                (" ".join(merged), template_id),
            )
            if _branch(merged) != _branch(stored):
                tree.index(row["n"], merged)
        return merged

    def _observed_ns(self) -> dict[Release, int]:
        """How long each (service, version) was observed. Every template of a release has the same
        observed time, so any stored count and rate give it back."""
        return {
            (row["service"], row["version"]): round(row["hours"] * 3600 * SECOND_NS)
            for row in self._conn.execute(
                "SELECT service, version,"
                " coalesce(max(line_count / nullif(rate_per_hour, 0)), 0) AS hours"
                " FROM template_release_counts JOIN log_templates USING (template_id)"
                " WHERE env = ? AND line_count > 0 GROUP BY service, version",
                (self._env,),
            )
        }

    def _update_rates(
        self,
        lines: Sequence[LogLine],
        read_to_ns: int,
        first_line: dict[Release, int],
        observed: dict[Release, int],
    ) -> None:
        """Adds this page's time to every release that was live in it, with or without lines."""
        row = self._conn.execute(
            "SELECT last_ts_ns FROM miner_checkpoints WHERE stream_key = ?",
            (checkpoint_key(self._env),),
        ).fetchone()
        times = [line.ts_ns for line in lines]
        points = [*([int(row["last_ts_ns"])] if row else []), *times, read_to_ns]
        spans = _observed(points, self._windows)

        touched = set(first_line)
        before = dict(observed)
        live: dict[Release, list[tuple[int, int]]] = {}  # the time this page adds
        for service in {service for service, _ in [*observed, *first_line]}:
            for start, end in spans:
                for a, b, version in self._releases.between(service, start, end):
                    release = service, version
                    if release not in observed:
                        # A release is observed from its first line on.
                        if release not in first_line:
                            continue
                        a = max(a, first_line[release])
                    if a < b:
                        observed[release] = observed.get(release, 0) + b - a
                        live.setdefault(release, []).append((a, b))
                        touched.add(release)

        for service, version in sorted(touched):
            hours = observed.get((service, version), 0) / SECOND_NS / 3600
            if not hours:
                continue
            self._conn.execute(
                "UPDATE template_release_counts SET rate_per_hour = line_count / ?, updated_at = ?"
                " WHERE version = ? AND template_id IN"
                " (SELECT template_id FROM log_templates WHERE env = ? AND service = ?)",
                (hours, utc_text(self._now), version, self._env, service),
            )

        # Only now, so that the rate of the earlier release is up to date if it ends in this page.
        for service, version in sorted(touched):
            release = service, version
            earlier = self._earlier(service, version, read_to_ns, observed)
            if earlier is None:
                continue
            self._follow_rises(release, earlier, before.get(release, 0), live.get(release, []))
            if (
                read_to_ns >= self._learned_at[service]
                and observed.get(release, 0) >= _MIN_OBSERVED_NS
            ):
                self._mark_spikes(service, version, earlier)

    def _earlier(
        self, service: str, version: str, ts_ns: int, observed: dict[Release, int]
    ) -> str | None:
        """The release to compare with. One that was hardly observed says nothing about what is
        usual."""
        for earlier in self._releases.earlier(service, version, ts_ns):
            if observed.get((service, earlier), 0) >= _MIN_OBSERVED_NS:
                return earlier
        return None

    def _follow_rises(
        self, release: Release, earlier: str, observed: int, live: Sequence[tuple[int, int]]
    ) -> None:
        """Keeps, for each template that may spike, when it began to come faster than the limit.

        A spike is only marked once the release's whole count is over the limit, minutes after it
        began. So this follows how far the count is ahead of the limit: it falls while lines come
        slower than that and climbs while they come faster. The spike began where it was lowest.
        `observed` is how long the release was observed before this page, and `live` what the page
        adds to that.
        """
        for template_id, times in self._times.get(release, {}).items():
            row = self._conn.execute(
                "SELECT now.line_count, now.status, now.rise_low, now.rise_low_at,"
                " coalesce(before.rate_per_hour, 0) AS usual FROM template_release_counts AS now"
                " LEFT JOIN template_release_counts AS before"
                "   ON before.template_id = now.template_id AND before.version = ?"
                " WHERE now.template_id = ? AND now.version = ?",
                (earlier, template_id, release[1]),
            ).fetchone()
            if row["status"] != "known":
                continue
            limit = SPIKE_FACTOR * max(SPIKE_MIN_EARLIER_RATE, row["usual"]) / 3600 / SECOND_NS
            count = row["line_count"] - len(times)
            low, low_at = row["rise_low"], row["rise_low_at"]
            if low is None and count:
                low = 0.0  # its first lines were counted before this was followed: time unknown
            for ts_ns in times:
                so_far = observed + sum(max(0, min(end, ts_ns) - start) for start, end in live)
                ahead = count - limit * so_far
                if low is None or ahead <= low:
                    low, low_at = ahead, utc_text(from_ns(ts_ns))
                count += 1
            self._conn.execute(
                "UPDATE template_release_counts SET rise_low = ?, rise_low_at = ?"
                " WHERE template_id = ? AND version = ?",
                (low, low_at, template_id, release[1]),
            )

    def _mark_spikes(self, service: str, version: str, earlier: str) -> None:
        rows = self._conn.execute(
            "SELECT now.template_id, level FROM template_release_counts AS now"
            " JOIN log_templates USING (template_id)"
            " LEFT JOIN template_release_counts AS before"
            "   ON before.template_id = now.template_id AND before.version = ?"
            " WHERE env = ? AND service = ? AND level IN ('error', 'warning')"
            " AND now.version = ? AND now.status = 'known' AND now.line_count >= ?"
            " AND now.rate_per_hour >= ? * max(?, coalesce(before.rate_per_hour, 0))",
            (
                earlier,
                self._env,
                service,
                version,
                SPIKE_MIN_LINES,
                SPIKE_FACTOR,
                SPIKE_MIN_EARLIER_RATE,
            ),
        ).fetchall()
        for row in rows:
            self._conn.execute(
                "UPDATE template_release_counts"
                " SET status = 'spiking', spike_began_at = rise_low_at"
                " WHERE template_id = ? AND version = ?",
                (row["template_id"], version),
            )
            self._mined.spiking[service, row["level"]] += 1


# --- Reading Loki ---


def checkpoint_key(env: str) -> str:
    return f"app_logs:{env}"


async def _startup_windows(
    prometheus: Prometheus | None, start: datetime, end: datetime
) -> list[Window]:
    if prometheus is None:
        log.warning("startup windows unknown: Prometheus is not configured")
        return []
    try:
        return await prometheus.startup_windows(start, end)
    except SourceError as exc:
        log.warning("startup windows unknown", extra={"reason": str(exc)})
        return []


async def mine_namespace(
    loki: Loki,
    prometheus: Prometheus | None,
    miner: Miner,
    env: str,
    now: datetime,
    on_page: Callable[[str, Mined], None] = lambda _env, _mined: None,
) -> None:
    """Mines the lines of one namespace since the last call. Call it with the `now` that
    ingest_changes got: every deploy those lines can belong to is then stored."""
    end_ns = to_ns(now - READ_DELAY)
    seen_ns = await asyncio.to_thread(miner.db.checkpoint, checkpoint_key(env))
    if seen_ns is None:
        start_ns = to_ns(now - FIRST_READ)
    else:
        start_ns = seen_ns + 1
        oldest_ns = to_ns(now - LONGEST_READ)
        if start_ns < oldest_ns:
            log.warning(
                "log lines skipped after a long stop",
                extra={"namespace": env, "from": utc_text(from_ns(start_ns))},
            )
            start_ns = oldest_ns
    if start_ns >= end_ns:
        return

    windows = await _startup_windows(prometheus, from_ns(start_ns), from_ns(end_ns))
    query = f'{{namespace="{env}",service!="{OWN_SERVICE}"}}'
    async for lines in loki.pages(query, start_ns, end_ns):
        # A page holds every line up to its last one.
        read_to_ns = lines[-1].ts_ns
        on_page(env, await asyncio.to_thread(miner.mine_page, env, lines, read_to_ns, now, windows))
    # The quiet time after the last line was read too.
    on_page(env, await asyncio.to_thread(miner.mine_page, env, [], end_ns - 1, now, windows))
