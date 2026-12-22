"""T218, T239: when the symptom began, and whether a service got worse after a deploy."""

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.onset import Onset, estimate_onset, find_rises, rose_after_deploy
from app.sources import Prometheus

NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
SLI = "slo"


def at(minute: float) -> datetime:
    return NOON + timedelta(minutes=minute)


def steps(first: float, last: float, value: float) -> dict[float, float]:
    """One sample every 30 s from minute `first` to minute `last`, both included."""
    return {first + n / 2: value for n in range(int((last - first) * 2) + 1)}


def fake(series: dict, requests: list | None = None, broken: tuple = ()) -> Prometheus:
    """Answers with the samples that lie in the range asked for. `series` maps "slo", or a service
    and "errors" or "p95", to values by minute after noon. A name in `broken` answers HTTP 500."""

    def handler(request):
        params = request.url.params
        if requests is not None:
            requests.append(dict(params))
        query = params["query"]
        if query.startswith("slo:"):
            key = SLI
        else:
            service = re.search(r'service="([^"]+)"', query)[1]
            key = (service, "p95" if query.startswith("histogram_quantile") else "errors")
        if key in broken:
            return httpx.Response(500)
        start, end = float(params["start"]), float(params["end"])
        values = [
            [at(minute).timestamp(), str(value)]
            for minute, value in sorted(series.get(key, {}).items())
            if start <= at(minute).timestamp() <= end
        ]
        result = [{"metric": {}, "values": values}] if values else []
        return httpx.Response(200, json={"data": {"resultType": "matrix", "result": result}})

    return Prometheus("http://prometheus:9090", transport=httpx.MockTransport(handler))


async def onset(series: dict, sli="checkout_availability", **kwargs) -> Onset:
    """The onset of an alert that starts at noon."""
    return await estimate_onset(fake(series, **kwargs), "sv-dev", sli, NOON)


def warnings(caplog) -> list:
    """The onset's own: httpx logs every request once another test has set the level to INFO."""
    return [r for r in caplog.records if (r.name, r.levelname) == ("app.onset", "WARNING")]


# --- From the SLI ---


async def test_a_bad_deploy_whose_alert_fires_24_minutes_later():
    requests = []
    series = {SLI: steps(-90, -24.5, 0.0) | steps(-24, 0, 0.5)}
    assert await onset(series, requests=requests) == Onset(at(-24), "sli_rate5m")
    assert requests == [
        {
            "query": 'slo:checkout_availability:bad_ratio_rate5m{namespace="sv-dev"}',
            "start": str(at(-90).timestamp()),
            "end": str(NOON.timestamp()),
            "step": "30.0",
        }
    ]


async def test_an_earlier_separate_blip_is_not_the_onset():
    """One failed checkout keeps the 5-minute ratio high for 5 minutes."""
    series = steps(-90, 0, 0.0) | steps(-40, -35, 0.25) | steps(-20, 0, 0.5)
    assert await onset({SLI: series}) == Onset(at(-20), "sli_rate5m")


@pytest.mark.parametrize(
    ("next_bad", "began"),
    [(-17, -30), (-16.5, -16.5)],  # 3 minutes after the last bad sample at -20, and longer
)
@pytest.mark.parametrize("dip", [True, False])
async def test_a_dip_or_a_hole_of_up_to_3_minutes_is_bridged(next_bad, began, dip):
    series = steps(-90, 0, 0.0) if dip else {}
    series |= steps(-30, -20, 0.5) | steps(next_bad, 0, 0.5)
    assert await onset({SLI: series}) == Onset(at(began), "sli_rate5m")


async def test_the_bridge_is_the_same_when_the_alert_has_a_fraction_of_a_second():
    series = {SLI: {-30: 0.5, -27: 0.5} | steps(-24, -3, 0.5)}
    late = NOON + timedelta(microseconds=987_654)
    found = await estimate_onset(fake(series), "sv-dev", "checkout_availability", late)
    assert found == Onset(at(-30), "sli_rate5m")


async def test_a_run_that_began_before_the_window_starts_with_it():
    assert await onset({SLI: steps(-120, 0, 0.5)}) == Onset(at(-90), "sli_rate5m")


@pytest.mark.parametrize(
    ("sli", "threshold"),
    [
        ("browse_availability", 0.001),
        ("browse_latency", 0.01),
        ("checkout_availability", 0.01),
        ("checkout_latency", 0.05),
    ],
)
async def test_the_threshold_of_each_sli_must_be_exceeded(sli, threshold):
    at_threshold = await onset({SLI: steps(-10, 0, threshold)}, sli)
    above = await onset({SLI: steps(-10, 0, threshold * 1.01)}, sli)
    assert at_threshold.onset_source == "alert_starts_at"
    assert above == Onset(at(-10), "sli_rate5m")


# --- Fallbacks ---

# Good for a long time, then 30% errors for the 24 minutes before the alert.
FAULT = steps(-120, -24.5, 0.0) | steps(-24, 0, 0.3)


@pytest.mark.parametrize(
    "sli_samples",
    [
        {},
        steps(-90, 0, 0.0),
        {0: 0.5},  # one sample is not a run
        steps(-30, -3.5, 0.5),  # over before the alert
    ],
)
async def test_without_a_usable_sli_run_the_services_decide(sli_samples):
    """24 minutes is longer than half the baseline, so the baseline itself has become bad."""
    series = {SLI: sli_samples, ("payments", "errors"): FAULT}
    assert await onset(series) == Onset(at(-24), "service_red")


async def test_the_earliest_rise_that_leads_into_the_alert_counts():
    slow = steps(-120, -12.5, 0.05) | steps(-12, 0, 1.0)
    blip = steps(-120, 0, 0.0) | steps(-60, -55, 0.3)
    series = {
        ("bff", "errors"): blip,
        ("orders", "p95"): slow,
        ("payments", "errors"): steps(-120, -10.5, 0.0) | steps(-10, 0, 0.3),
    }
    assert await onset(series) == Onset(at(-12), "service_red")


async def test_a_service_outside_the_journey_does_not_count():
    series = {("payments", "errors"): FAULT}
    assert await onset(series, "browse_availability") == Onset(NOON, "alert_starts_at")


async def test_with_no_data_at_all_the_alert_is_the_onset(caplog):
    assert await onset({}) == Onset(NOON, "alert_starts_at")
    assert warnings(caplog) == []


async def test_an_unknown_sli_is_never_put_into_a_query(caplog):
    requests = []
    found = await onset({}, 'x"} or up{a="', requests=requests)
    assert found == Onset(NOON, "alert_starts_at")
    assert requests == []
    assert "no burn threshold" in caplog.text


async def test_a_label_value_cannot_change_the_query():
    requests = []
    prometheus = fake({}, requests=requests)
    await estimate_onset(prometheus, 'a"} or up{b="', "browse_latency", NOON)
    assert 'namespace="a\\"} or up{b=\\""' in requests[0]["query"]


async def test_a_source_failure_leads_to_the_next_fallback(caplog):
    series = {SLI: steps(-24, 0, 0.5), ("payments", "errors"): FAULT}
    found = await onset(series, broken=(SLI, ("orders", "p95")))
    assert found == Onset(at(-24), "service_red")
    assert len(warnings(caplog)) == 2
    assert all("HTTP 500" in record.cause for record in warnings(caplog))


async def test_when_every_query_fails_the_alert_is_the_onset():
    broken = Prometheus(
        "http://prometheus:9090", transport=httpx.MockTransport(lambda _r: httpx.Response(500))
    )
    found = await estimate_onset(broken, "sv-dev", "checkout_latency", NOON)
    assert found == Onset(NOON, "alert_starts_at")
    assert await rose_after_deploy(broken, "sv-dev", "payments", at(-20), NOON) is False


# --- What a rise is ---


def rises(samples: dict, floor=0.01, factor=3.0) -> list[float]:
    """The minutes at which a rise begins, looking from noon on."""
    points = [(at(minute).timestamp(), value) for minute, value in sorted(samples.items())]
    found = find_rises(points, NOON, floor, factor)
    return [(rise.began_at - NOON.timestamp()) / 60 for rise in found]


@pytest.mark.parametrize(
    ("before", "after", "began"),
    [
        (0.0, 0.01, [10]),  # the floor
        (0.0, 0.0099, []),
        (0.01, 0.03, [10]),  # 3x the baseline
        (0.01, 0.0299, []),
    ],
)
def test_a_rise_reaches_both_the_floor_and_the_multiple(before, after, began):
    assert rises(steps(-30, 9.5, before) | steps(10, 20, after)) == began


def test_a_rise_needs_2_samples_in_a_row():
    good = steps(-30, 20, 0.0)
    assert rises(good | {10: 0.5}) == []
    assert rises(good | {10: 0.5, 11: 0.5}) == []  # a good sample between them
    assert rises(good | {10: 0.5, 10.5: 0.5}) == [10]


def test_2_samples_with_a_hole_between_them_are_in_a_row_up_to_3_minutes():
    good = steps(-30, 9.5, 0.0)
    assert rises(good | {10: 0.5, 13: 0.5}) == [10]
    assert rises(good | {10: 0.5, 13.5: 0.5}) == []


def test_a_short_dip_does_not_start_a_second_rise():
    good = steps(-30, 25, 0.0)
    assert rises(good | steps(5, 8, 0.5) | steps(11, 14, 0.5)) == [5]
    assert rises(good | steps(5, 8, 0.5) | steps(11.5, 14, 0.5)) == [5, 11.5]


def test_the_baseline_is_the_median_of_the_30_minutes_before():
    """An hour of 20% errors that ended 31 minutes earlier is no longer part of it."""
    old = steps(-60, -21.5, 0.2)
    assert rises(old | steps(-21, 9.5, 0.0) | steps(10, 12, 0.1)) == [10]
    assert rises(steps(-60, 9.5, 0.2) | steps(10, 12, 0.1)) == []


def test_without_a_baseline_there_is_no_rise():
    assert rises(steps(0, 20, 0.5)) == []


# --- Whether a deploy was followed by a rise ---


async def rose(samples: dict, deployed=-30.0, signal="errors", service="payments", **kwargs):
    prometheus = fake({(service, signal): samples}, **kwargs)
    return await rose_after_deploy(prometheus, "sv-dev", service, at(deployed), NOON)


@pytest.mark.parametrize(
    ("began", "expected"),
    [(-31.5, False), (-31, True), (-30, True), (-15, True), (-14.5, False)],
)
async def test_a_rise_counts_from_60_s_before_the_deploy_to_15_min_after(began, expected):
    assert await rose(steps(-90, began - 0.5, 0.0) | steps(began, 0, 0.3)) is expected


async def test_a_rise_of_the_p95_counts():
    assert await rose(steps(-90, -28.5, 0.05) | steps(-28, 0, 0.25), signal="p95") is True
    assert await rose(steps(-90, -28.5, 0.2) | steps(-28, 0, 0.39), signal="p95") is False


@pytest.mark.parametrize("bad_since", [-80, -50, -44, -35, -32])
async def test_a_service_already_bad_before_the_deploy_has_not_risen(bad_since):
    samples = steps(-120, bad_since - 0.5, 0.0) | steps(bad_since, 0, 0.3)
    assert await rose(samples) is False
    # Nor when it recovers for a moment during the rollout.
    assert await rose(samples | steps(-29.5, -28, 0.0)) is False


async def test_a_bad_service_that_gets_3_times_worse_has_risen():
    assert await rose(steps(-120, -28.5, 0.02) | steps(-28, 0, 0.5)) is True


async def test_nothing_after_the_alert_is_read():
    requests = []
    samples = steps(-90, 0, 0.0) | steps(0.5, 20, 0.5)
    assert await rose(samples, deployed=-2, requests=requests) is False
    assert {r["end"] for r in requests} == {str(NOON.timestamp())}


async def test_no_data_is_no_rise():
    assert await rose({}, service="notifications") is False


async def test_the_service_queries():
    requests = []
    await rose({}, requests=requests)
    name = "http_server_request_duration_seconds"
    labels = 'namespace="sv-dev",service="payments",route!="/healthz"'
    total = f"sum(rate({name}_count{{{labels}}}[5m]))"
    failed = f'sum(rate({name}_count{{{labels},status=~"5.."}}[5m]))'
    assert [r["query"] for r in requests] == [
        f"({failed} or 0 * {total}) / {total}",
        f"histogram_quantile(0.95, sum by (le) (rate({name}_bucket{{{labels}}}[5m])))",
    ]
    # From 30 min of baseline and one bridge before the window, to one bridge after it.
    assert {r["start"] for r in requests} == {str(at(-64).timestamp())}
    assert {r["end"] for r in requests} == {str(at(-12).timestamp())}
