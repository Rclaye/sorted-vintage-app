"""T223: evidence bundles are checked against the contract before they are used."""

import copy
import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from app import bundle
from app.bundle import (
    RUNTIME,
    STATIC,
    Alert,
    Bundle,
    BundleError,
    Evidence,
    LogTemplate,
    RecordedChange,
    SavedEvent,
    SliSeries,
)
from app.topology import Edge

NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
LABEL = {
    "scenario_id": "payments-bad-image-1",
    "split": "tuning",
    "category": "direct_bad_image",
    "registered_at": "2026-12-22T11:00:00Z",
    "fault_started_at": "2026-12-22T11:40:00Z",
    "fault_reverted_at": None,
    "expected_alert": "CheckoutAvailabilityFastBurn",
    "expected_verdict": "correlated",
    "expected_culprit_service": "payments",
    "expected_culprit_version": "b" * 40,
    "expected_change_type": "image_deploy",
    "rubric": "payments is named first",
}


def steps(first: float, last: float, value: float) -> list[tuple[float, float]]:
    count = int((last - first) * 2) + 1
    return [((NOON + timedelta(minutes=first + n / 2)).timestamp(), value) for n in range(count)]


def change(minute: float, service: str, version: str, kind="image_deploy") -> RecordedChange:
    at = NOON + timedelta(minutes=minute)
    event_id = f"{service}@{minute}"
    event = SavedEvent("sv-dev", f"{service}-dev", service, version, version[:7], at, event_id)
    return RecordedChange(event, kind, "a" * 40)


@pytest.fixture
def evidence() -> Evidence:
    """A bad payments release at -20, whose errors begin at -18."""
    template = LogTemplate(
        *("t1", "payments", "error", "order <*> was refused", "b" * 40, "new"),
        first_seen_at=NOON - timedelta(minutes=18),
        line_count=18,
        rate_per_hour=60.0,
    )
    return Evidence(
        alert=Alert(
            alert_name="CheckoutAvailabilityFastBurn",
            env="sv-dev",
            starts_at=NOON,
            severity="critical",
            journey="checkout",
            slo="checkout_availability",
            fingerprint="1234",
        ),
        changes=(change(-20, "payments", "b" * 40), change(-3, "notifications", "c" * 40)),
        sli_series=(
            SliSeries(
                "slo:checkout_availability:bad_ratio_rate5m",
                0.01,
                steps(-60, -18.5, 0.0) + steps(-18, 0, 0.5),
            ),
        ),
        red_series={
            "payments:error_ratio": steps(-60, -18.5, 0.0) + steps(-18, 0, 0.5),
            "payments:p95_s": steps(-60, 0, 0.05),
        },
        edges=((Edge("bff", "orders"), STATIC), (Edge("bff", "orders"), RUNTIME)),
        templates=(
            template,
            dataclasses.replace(
                template, template_id="t2", status="spiking", spike_began_at=NOON, level="warning"
            ),
        ),
    )


@pytest.fixture
def body(evidence) -> dict:
    return copy.deepcopy(bundle.to_json(Bundle(LABEL, NOON, evidence)))


def test_a_saved_bundle_is_read_back_as_it_was(evidence, tmp_path):
    saved = Bundle(LABEL, NOON, evidence)
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle.to_json(saved)))
    assert bundle.load(path) == saved


def test_no_alert(evidence):
    saved = Bundle(LABEL, NOON, dataclasses.replace(evidence, alert=None))
    assert bundle.to_json(saved)["alert"] is None
    assert bundle.parse(bundle.to_json(saved)) == saved


def set_at(body: dict, path: str, value) -> None:
    *parents, last = [int(p) if p.isdigit() else p for p in path.split("/")]
    for parent in parents:
        body = body[parent]
    if value is KeyError:
        del body[last]
    else:
        body[last] = value


BAD = [
    ("schema_version", "2.0"),
    ("schema_version", KeyError),
    ("captured_at", "noon"),
    ("captured_at", "2026-12-22T12:00:00"),
    ("captured_at", "2026-13-22T12:00:00Z"),
    ("extra", 1),
    ("alert", KeyError),
    ("alert", []),
    ("alert/env", KeyError),
    ("alert/env", None),
    ("alert/slo", 5),
    ("alert/ends_at", "later"),
    ("label/scenario_id", "Not Lower Case"),
    ("label/split", "test"),
    ("label/category", KeyError),
    ("label/rubric", "too few"),
    ("label/note", "x"),
    ("label/expected_change_type", "initial_baseline"),
    ("change_events", {}),
    ("change_events/0/change_type", "guess"),
    ("change_events/0/deployed_at", 5),
    ("change_events/0/app_name", 5),
    ("change_events/1/event_id", KeyError),
    ("sli_series/0/threshold_1x", -1),
    ("sli_series/0/threshold_1x", True),
    ("sli_series/0/samples/0", [1]),
    ("sli_series/0/samples/0", [1, 2, 3]),
    ("sli_series/0/samples/0", [1, "2"]),
    ("sli_series/0/samples/0", [1, None]),
    ("service_red_series/payments:p95_s", {}),
    ("service_red_series/payments:p95_s/0/1", "0.5s"),
    ("topology_edges/0/transport", "slow"),
    ("topology_edges/0/source", "merged"),
    ("log_templates/0/status", "odd"),
    ("log_templates/0/line_count", 1.5),
    ("log_templates/0/line_count", -1),
    ("log_templates/0/spike_began_at", "then"),
    ("log_templates/0/spike_began_at", 5),
]


@pytest.mark.parametrize(("path", "value"), BAD)
def test_what_the_contract_does_not_allow_is_refused_and_not_quoted(body, path, value):
    set_at(body, path, value)
    with pytest.raises(BundleError) as error:
        bundle.parse(body)
    assert str(error.value).startswith("bundle")
    assert not isinstance(value, str) or value not in str(error.value)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("alert/anything", {"more": 1}),
        ("alert/journey", None),
        ("alert/fingerprint", KeyError),
        ("captured_at", "2026-12-22T13:00:00.123456789+01:00"),
        ("label/expected_change_type", KeyError),
        ("change_events", []),
        ("change_events/0/app_name", KeyError),
        ("change_events/0/prior_version", KeyError),
        ("service_red_series", {}),
        ("log_templates/0/line_count", 40.0),
        ("log_templates/0/rate_per_hour", KeyError),
        ("log_templates/1/spike_began_at", KeyError),
    ],
)
def test_what_the_contract_allows_is_accepted(body, path, value):
    set_at(body, path, value)
    bundle.parse(body)


@pytest.mark.parametrize("text", ["", "{", '{"a": NaN}', "[" * 100_000, "\xff"])
def test_a_file_that_is_not_json(tmp_path, text):
    path = tmp_path / "bundle.json"
    path.write_bytes(text.encode("latin-1"))
    with pytest.raises(BundleError, match="not JSON"):
        bundle.load(path)


def test_a_rule_that_the_checker_does_not_know_is_an_error():
    with pytest.raises(NotImplementedError, match="maxLength"):
        bundle.check("x", {"type": "string", "maxLength": 1}, "x")
    with pytest.raises(NotImplementedError, match="uri"):
        bundle.check("x", {"format": "uri"}, "x")


def test_the_checker_leaves_the_schema_as_it_is():
    schema = json.loads(bundle.SCHEMA_FILE.read_text())
    before = copy.deepcopy(schema)
    with pytest.raises(BundleError):
        bundle.check({}, schema, "x")
    assert schema == before
