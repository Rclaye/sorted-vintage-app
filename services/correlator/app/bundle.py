"""The evidence for one verdict, and its saved form: one JSON file (T223, T236, FR-009).

The live service and the offline replay judge the same Evidence, so a saved bundle gives the same
verdict. A file is checked against evidence-bundle.schema.json before it is used. That is a copy of
infra specs/002-change-correlation/contracts/evidence-bundle.schema.json: change it there first.

Fields the schema allows but does not name: `slo` on the alert, `app_name` on a change event, and
`spike_began_at` on a log template (null: not known).
"""

import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.db import ChangeEvent, utc_text
from app.onset import Samples, ServiceRed
from app.topology import Edge

SCHEMA_VERSION = "1.0"
SCHEMA_FILE = Path(__file__).with_name("evidence-bundle.schema.json")
PLATFORM = "platform"  # the journey of an alert without an SLO

RUNTIME, STATIC = "runtime_graph", "static_fallback"

_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})")


class BundleError(ValueError):
    """A bundle or label that cannot be used. Names the place, and never quotes what is there."""


@dataclass(frozen=True)
class Alert:
    alert_name: str
    env: str
    starts_at: datetime
    severity: str
    journey: str = PLATFORM
    slo: str | None = None  # such as "checkout_availability"
    fingerprint: str = ""
    ends_at: datetime | None = None


@dataclass(frozen=True)
class SavedEvent(ChangeEvent):
    """Keeps the id it was saved with."""

    saved_id: str

    @property
    def event_id(self) -> str:
        return self.saved_id


@dataclass(frozen=True)
class RecordedChange:
    event: SavedEvent
    change_type: str
    prior_version: str | None = None


@dataclass(frozen=True)
class SliSeries:
    metric: str
    # For the reader. The verdict uses the threshold in OnsetConfig, which the freeze covers.
    threshold_1x: float
    samples: Samples


@dataclass(frozen=True)
class LogTemplate:
    template_id: str
    service: str
    level: str
    template_text: str
    version: str
    status: str
    first_seen_at: datetime
    line_count: int = 0
    rate_per_hour: float = 0.0
    spike_began_at: datetime | None = None


@dataclass(frozen=True)
class Evidence:
    """Everything a verdict is made from. All of it is about the alert's environment."""

    alert: Alert | None  # None: a run in which no alert fired
    changes: tuple[RecordedChange, ...] = ()
    sli_series: tuple[SliSeries, ...] = ()
    red_series: dict[str, Samples] = field(default_factory=dict)
    edges: tuple[tuple[Edge, str], ...] = ()  # with RUNTIME or STATIC
    templates: tuple[LogTemplate, ...] = ()

    def red(self, service: str) -> ServiceRed:
        keys = red_keys(service)
        return ServiceRed(*(self.red_series.get(key, []) for key in keys))


@dataclass(frozen=True)
class Bundle:
    label: dict[str, Any]
    captured_at: datetime
    evidence: Evidence


def red_keys(service: str) -> tuple[str, str]:
    """The names of a service's two series, in the order of ServiceRed."""
    return f"{service}:error_ratio", f"{service}:p95_s"


def parse_time(text: str) -> datetime:
    """An RFC 3339 time as UTC. ValueError for anything else, such as one without an offset."""
    if not _TIME.fullmatch(text):
        raise ValueError("not a time with an offset")
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("a time out of range") from exc


# --- Loading ---


def load(path: Path) -> Bundle:
    return parse(read_json(path))


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_constant=_refuse)
    except (ValueError, RecursionError) as exc:
        raise BundleError(f"{path}: not JSON") from exc


def _refuse(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def parse(body: Any) -> Bundle:
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    check(body, schema, "bundle")
    return Bundle(
        label=body["label"],
        captured_at=parse_time(body["captured_at"]),
        evidence=Evidence(
            alert=_alert(body["alert"]) if body["alert"] is not None else None,
            changes=tuple(_change(c, n) for n, c in enumerate(body["change_events"])),
            sli_series=tuple(
                SliSeries(s["metric"], s["threshold_1x"], _samples(s["samples"]))
                for s in body["sli_series"]
            ),
            red_series={k: _samples(v) for k, v in body["service_red_series"].items()},
            edges=tuple(
                (
                    Edge(e["source_service"], e["target_service"], e["transport"] == "async"),
                    e["source"],
                )
                for e in body["topology_edges"]
            ),
            templates=tuple(_template(t, n) for n, t in enumerate(body["log_templates"])),
        ),
    )


def check_label(label: Any) -> None:
    """The label alone, before anything is captured for it."""
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    check(label, schema["properties"]["label"], "label")


def _alert(body: dict[str, Any]) -> Alert:
    slo = _extra_text(body, "slo", "bundle.alert")
    return Alert(
        alert_name=body["alert_name"],
        env=body["env"],
        starts_at=parse_time(body["starts_at"]),
        severity=body["severity"],
        journey=body.get("journey") or PLATFORM,
        slo=slo,
        fingerprint=body.get("fingerprint", ""),
        ends_at=parse_time(body["ends_at"]) if body.get("ends_at") else None,
    )


def _change(body: dict[str, Any], n: int) -> RecordedChange:
    event = SavedEvent(
        env=body["env"],
        app_name=_extra_text(body, "app_name", f"bundle.change_events[{n}]") or "",
        service=body["service"],
        version=body["version"],
        revision=body["revision"],
        deployed_at=parse_time(body["deployed_at"]),
        saved_id=body["event_id"],
    )
    return RecordedChange(event, body["change_type"], body.get("prior_version"))


def _template(body: dict[str, Any], n: int) -> LogTemplate:
    where = f"bundle.log_templates[{n}]"
    began = _extra_text(body, "spike_began_at", where)
    try:
        began_at = parse_time(began) if began else None
    except ValueError as exc:
        raise BundleError(f"{where}.spike_began_at: not a date-time") from exc
    return LogTemplate(
        template_id=body["template_id"],
        service=body["service"],
        level=body["level"],
        template_text=body["template_text"],
        version=body["version"],
        status=body["status"],
        first_seen_at=parse_time(body["first_seen_at"]),
        line_count=body.get("line_count", 0),
        rate_per_hour=body.get("rate_per_hour", 0.0),
        spike_began_at=began_at,
    )


def _extra_text(body: dict[str, Any], name: str, where: str) -> str | None:
    """A field the schema does not name, so does not check either."""
    value = body.get(name)
    if value is not None and not isinstance(value, str):
        raise BundleError(f"{where}.{name}: expected string or null")
    return value


def _samples(rows: list[list[float]]) -> Samples:
    return sorted((float(ts), float(value)) for ts, value in rows)


# --- Saving ---


def to_json(bundle: Bundle) -> dict[str, Any]:
    evidence = bundle.evidence
    alert = evidence.alert
    return {
        "schema_version": SCHEMA_VERSION,
        "captured_at": utc_text(bundle.captured_at),
        "label": bundle.label,
        "alert": alert
        and {
            "alert_name": alert.alert_name,
            "env": alert.env,
            "journey": alert.journey,
            "slo": alert.slo,
            "severity": alert.severity,
            "fingerprint": alert.fingerprint,
            "starts_at": utc_text(alert.starts_at),
            "ends_at": alert.ends_at and utc_text(alert.ends_at),
        },
        "change_events": [
            {
                "event_id": change.event.event_id,
                "env": change.event.env,
                "app_name": change.event.app_name,
                "service": change.event.service,
                "version": change.event.version,
                "revision": change.event.revision,
                "change_type": change.change_type,
                "deployed_at": utc_text(change.event.deployed_at),
                "prior_version": change.prior_version,
            }
            for change in evidence.changes
        ],
        "sli_series": [
            {
                "metric": series.metric,
                "threshold_1x": series.threshold_1x,
                "samples": [list(sample) for sample in series.samples],
            }
            for series in evidence.sli_series
        ],
        "service_red_series": {
            key: [list(sample) for sample in samples]
            for key, samples in sorted(evidence.red_series.items())
        },
        "topology_edges": [
            {
                "source_service": edge.client,
                "target_service": edge.server,
                "transport": "async" if edge.asynchronous else "sync",
                "source": source,
            }
            for edge, source in evidence.edges
        ],
        "log_templates": [
            {
                "template_id": template.template_id,
                "service": template.service,
                "level": template.level,
                "template_text": template.template_text,
                "version": template.version,
                "status": template.status,
                "line_count": template.line_count,
                "rate_per_hour": template.rate_per_hour,
                "first_seen_at": utc_text(template.first_seen_at),
                "spike_began_at": template.spike_began_at and utc_text(template.spike_began_at),
            }
            for template in evidence.templates
        ],
    }


# --- The part of JSON Schema that the contract uses ---

_NOTES = {"$schema", "$id", "title", "description"}


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "number": _is_number,
    "integer": lambda v: _is_number(v) and v == int(v),
    "null": lambda v: v is None,
}


def check(value: Any, schema: dict[str, Any], where: str) -> None:
    """Raises BundleError at the first thing that the schema does not allow. A keyword it does not
    know raises too: a rule that is not checked must not look as if it were."""
    rules = {name: rule for name, rule in schema.items() if name not in _NOTES}

    kinds = rules.pop("type", None)
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not any(_TYPES[kind](value) for kind in kinds):
            raise BundleError(f"{where}: expected {' or '.join(kinds)}")
    if "const" in rules and value != rules.pop("const"):
        raise BundleError(f"{where}: not the expected value")
    if "enum" in rules and value not in rules.pop("enum"):
        raise BundleError(f"{where}: not one of the allowed values")

    # The other rules each apply to one type only.
    pattern, form = rules.pop("pattern", None), rules.pop("format", None)
    shortest = rules.pop("minLength", 0)
    if form not in (None, "date-time"):
        raise NotImplementedError(f"format {form}")
    if isinstance(value, str):
        if pattern is not None and not re.search(pattern, value):
            raise BundleError(f"{where}: not in the expected form")
        if len(value) < shortest:
            raise BundleError(f"{where}: shorter than {shortest} characters")
        if form is not None:
            try:
                parse_time(value)
            except ValueError as exc:
                raise BundleError(f"{where}: not a date-time") from exc

    minimum = rules.pop("minimum", -math.inf)
    if _is_number(value) and value < minimum:
        raise BundleError(f"{where}: less than {minimum}")

    required, properties = rules.pop("required", []), rules.pop("properties", {})
    others = rules.pop("additionalProperties", True)
    if isinstance(value, dict):
        for name in required:
            if name not in value:
                raise BundleError(f"{where}.{name}: missing")
        for name, item in value.items():
            if name in properties:
                check(item, properties[name], f"{where}.{name}")
            elif others is False:
                raise BundleError(f"{where}: a field that is not allowed")
            elif others is not True:
                check(item, others, f"{where}, a series")

    first, rest = rules.pop("prefixItems", []), rules.pop("items", {})
    fewest, most = rules.pop("minItems", 0), rules.pop("maxItems", math.inf)
    if isinstance(value, list):
        if not fewest <= len(value) <= most:
            raise BundleError(f"{where}: {len(value)} items")
        for n, item in enumerate(value):
            check(item, first[n] if n < len(first) else rest, f"{where}[{n}]")

    if rules:
        raise NotImplementedError(f"schema keyword {min(rules)}")
