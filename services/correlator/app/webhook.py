"""What Alertmanager sends (contracts/correlator.openapi.yaml, AlertmanagerPayload).

Labels are free text from outside. Only the few that a verdict needs are taken, and only if they
are plain names without a secret in them; annotations are never read.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.bundle import PLATFORM, Alert, parse_time
from app.miner import safe_name
from app.onset import DEFAULT_ONSET
from app.topology import journey_of

MAX_BYTES = 1024 * 1024
MAX_ALERTS = 500
_STATUSES = ("firing", "resolved")
_EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)
_LATEST = datetime(2100, 1, 1, tzinfo=UTC)
_SLIS = dict(DEFAULT_ONSET.burn_thresholds)


class PayloadError(ValueError):
    """Not a payload Alertmanager would send. Names the place, and never quotes what is there."""


@dataclass(frozen=True)
class Notice:
    alert: Alert
    resolved: bool


def parse_payload(body: bytes) -> list[Notice]:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise PayloadError("the body is not JSON") from exc
    _expect(isinstance(payload, dict), "the body is not an object")
    _expect(isinstance(payload.get("version"), str), "version: expected a string")
    _expect(payload.get("status") in _STATUSES, "status: expected firing or resolved")
    alerts = payload.get("alerts")
    _expect(isinstance(alerts, list), "alerts: expected a list")
    _expect(len(alerts) <= MAX_ALERTS, f"alerts: more than {MAX_ALERTS}")
    return [_notice(alert, f"alerts[{n}]") for n, alert in enumerate(alerts)]


def _notice(body: Any, where: str) -> Notice:
    _expect(isinstance(body, dict), f"{where}: expected an object")
    _expect(body.get("status") in _STATUSES, f"{where}.status: expected firing or resolved")
    labels = body.get("labels")
    _expect(_is_text_map(labels), f"{where}.labels: expected an object of strings")
    _expect(
        _is_text_map(body.get("annotations", {})),
        f"{where}.annotations: expected an object of strings",
    )
    fingerprint = body.get("fingerprint", "")
    _expect(isinstance(fingerprint, str), f"{where}.fingerprint: expected a string")
    starts_at = _time(body.get("startsAt"), f"{where}.startsAt")
    _expect(_EARLIEST <= starts_at <= _LATEST, f"{where}.startsAt: out of range")

    resolved = body["status"] == "resolved"
    ends_at = None
    if "endsAt" in body:  # the year 1 while the alert fires
        ends_at = _time(body["endsAt"], f"{where}.endsAt")
    known_end = resolved and ends_at is not None and _EARLIEST <= ends_at <= _LATEST

    slo = labels.get("slo")
    slo = slo if slo in _SLIS else None
    return Notice(
        Alert(
            alert_name=safe_name(labels.get("alertname", "")),
            # Argo CD's alerts are about dest_namespace; their namespace is Argo CD's own.
            env=safe_name(labels.get("dest_namespace") or labels.get("namespace", "")),
            starts_at=starts_at,
            severity=safe_name(labels.get("severity", "")),
            journey=journey_of(slo) if slo else PLATFORM,
            slo=slo,
            fingerprint=safe_name(fingerprint),
            ends_at=ends_at if known_end else None,
        ),
        resolved,
    )


def _time(value: Any, where: str) -> datetime:
    try:
        return parse_time(value)
    except (ValueError, TypeError) as exc:
        raise PayloadError(f"{where}: expected a time") from exc


def _is_text_map(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise PayloadError(message)
