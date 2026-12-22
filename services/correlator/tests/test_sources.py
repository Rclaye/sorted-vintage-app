"""T213, T239: the Prometheus and Loki clients can only read, and read completely."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.sources import (
    Loki,
    NotAllowedError,
    Prometheus,
    ReadOnlyTransport,
    SourceError,
)

PROMETHEUS = "http://prometheus.monitoring:9090"
LOKI = "http://loki.monitoring:3100"
NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def answer(result_type: str, result: list) -> httpx.Response:
    return httpx.Response(
        200, json={"status": "success", "data": {"resultType": result_type, "result": result}}
    )


def matrix(*samples) -> httpx.Response:
    return answer("matrix", [{"metric": {"job": "a"}, "values": [list(s) for s in samples]}])


# --- Read-only ---


@pytest.mark.parametrize("client_class", [Prometheus, Loki])
@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", "{base}{path}"),
        ("PUT", "{base}{path}"),
        ("DELETE", "{base}{path}"),
        ("HEAD", "{base}{path}"),
        ("GET", "{base}/loki/api/v1/push"),
        ("POST", "{base}/loki/api/v1/push"),
        ("POST", "{base}/loki/api/v1/delete"),
        ("POST", "{base}/api/v1/admin/tsdb/delete_series"),
        ("GET", "{base}/api/v1/admin/tsdb/snapshot"),
        ("GET", "{base}{path}/../../../-/reload"),
        ("GET", "http://elsewhere.example{path}"),
        ("GET", "http://127.0.0.1:1{path}"),
    ],
)
async def test_anything_but_a_query_is_refused_before_a_connection_opens(client_class, method, url):
    sent = []
    base = PROMETHEUS if client_class is Prometheus else LOKI
    source = client_class(
        base, transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
    )
    target = url.format(base=base, path=min(client_class.paths))
    with pytest.raises(NotAllowedError):
        await source._http.request(method, target)
    assert sent == []


async def test_the_real_transport_is_wrapped_too():
    source = Loki(LOKI)
    assert isinstance(source._http._transport, ReadOnlyTransport)
    assert source._http._mounts == {}  # no proxy goes round the check
    with pytest.raises(NotAllowedError):
        await source._http.post("/loki/api/v1/push", json={})
    await source.aclose()


async def test_every_query_is_a_get():
    sent = []

    def handler(request):
        sent.append((request.method, request.url.path))
        if request.url.path == "/api/v1/query":
            return answer("vector", [])
        return answer("streams" if "loki" in request.url.path else "matrix", [])

    transport = httpx.MockTransport(handler)
    prometheus, loki = (
        Prometheus(PROMETHEUS, transport=transport),
        Loki(LOKI, transport=transport),
    )
    await prometheus.query("up", NOON)
    await prometheus.query_range("up", NOON, NOON + MINUTE, MINUTE)
    await prometheus.startup_windows(NOON, NOON + MINUTE)
    assert [p async for p in loki.pages("{a='b'}", 0, 10)] == []
    assert {method for method, _ in sent} == {"GET"}
    assert len(sent) == 4


# --- Failures ---


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="query=private"),
        httpx.Response(302, headers={"location": "http://elsewhere.example/"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"status": "success"}),
        answer("streams", []),
    ],
)
async def test_a_bad_answer_is_a_source_error_without_the_query(response):
    source = Prometheus(PROMETHEUS, transport=httpx.MockTransport(lambda _r: response))
    with pytest.raises(SourceError) as error:
        await source.query("private", NOON)
    assert "private" not in str(error.value)


async def test_an_unreachable_server_is_a_source_error():
    def refuse(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(SourceError, match="ConnectError"):
        await Loki(LOKI, transport=httpx.MockTransport(refuse)).pages("{}", 0, 1).__anext__()


async def test_a_server_that_never_answers_is_given_up_on():
    async def hang(_request):
        await asyncio.sleep(30)

    source = Prometheus(PROMETHEUS, transport=httpx.MockTransport(hang), timeout_s=0.05)
    with pytest.raises(SourceError, match="no answer"):
        await source.query("up", NOON)


# --- Prometheus ---


async def test_samples_without_a_number_are_left_out():
    source = Prometheus(
        PROMETHEUS,
        transport=httpx.MockTransport(lambda _r: matrix((1, "0.5"), (2, "NaN"), (3, "+Inf"))),
    )
    [series] = await source.query_range("x", NOON, NOON + MINUTE, MINUTE)
    assert series.labels == {"job": "a"}
    assert series.samples == [(1.0, 0.5)]


def scraped(*minutes: int) -> Prometheus:
    """A Prometheus whose targets were last scraped at these minutes after noon."""
    times = [NOON.timestamp() + m * 60 for m in minutes]

    def handler(request):
        params = request.url.params
        assert params["query"] == "max(timestamp(up))"
        start, end = float(params["start"]), float(params["end"])
        return matrix(*((t, str(t)) for t in times if start <= t <= end))

    return Prometheus(PROMETHEUS, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("minutes", "woke_at"),
    [
        (range(-14, 61), []),  # on all the time
        ([*range(-14, 10), *range(30, 61)], [30]),  # off for 21 minutes inside the range
        ([*range(-14, 5), *range(20, 25), *range(50, 61)], [20, 50]),  # off twice
        (range(-2, 61), [-2]),  # woke just before the range, still settling when it starts
        (range(-9, 61), []),  # woke well before the range
        (range(5, 61), [5]),  # nothing before: off since before the range
        ([], []),  # no samples at all: nothing woke
    ],
)
async def test_startup_windows(minutes, woke_at):
    windows = await scraped(*minutes).startup_windows(NOON, NOON + 60 * MINUTE)
    assert windows == [(NOON + m * MINUTE, NOON + (m + 3) * MINUTE) for m in woke_at]


async def test_a_gap_must_be_longer_than_10_minutes():
    ten = scraped(*range(-14, 11), *range(20, 61))
    eleven = scraped(*range(-14, 10), *range(20, 61))
    assert await ten.startup_windows(NOON, NOON + 60 * MINUTE) == []
    assert len(await eleven.startup_windows(NOON, NOON + 60 * MINUTE)) == 1


# --- Loki ---


def fake_loki(lines: list[tuple[int, str, str]], requests: list | None = None) -> Loki:
    """Answers like Loki: lines in [start, end), grouped by stream. At the limit it stops in the
    order the lines arrived (the order of `lines`), not in time order, as the real one does."""

    def handler(request):
        params = request.url.params
        if requests is not None:
            requests.append(dict(params))
        start, end, limit = (int(params[k]) for k in ("start", "end", "limit"))
        assert start < end
        streams: dict[str, list] = {}
        for ts, service, raw in [x for x in lines if start <= x[0] < end][:limit]:
            streams.setdefault(service, []).append([str(ts), raw])
        result = [{"stream": {"service": s}, "values": v} for s, v in streams.items()]
        return answer("streams", result)

    return Loki(LOKI, transport=httpx.MockTransport(handler))


async def read(loki: Loki, start: int, end: int, page: int) -> list[tuple[int, str, str]]:
    return [
        (line.ts_ns, line.labels["service"], line.raw)
        async for lines in loki.pages("{}", start, end, page=page)
        for line in lines
    ]


@pytest.mark.parametrize("page", [4, 5, 7, 100])
async def test_every_line_is_read_once_in_time_order(page):
    lines = [(ts, service, f"{service} {ts}") for ts in range(1, 60) for service in "ab"]
    lines.append((5, "a", "third at 5"))
    got = await read(fake_loki(lines), 1, 59, page)
    assert sorted(got) == sorted(x for x in lines if x[0] < 59)
    assert [ts for ts, _, _ in got] == sorted(ts for ts, _, _ in got)


@pytest.mark.parametrize("page", [4, 7, 20])
async def test_a_line_that_arrived_out_of_order_is_not_lost(page):
    """Found on the live lab (T213): 1 to 3 of 19,906 lines were lost when each page started where
    the last one ended, because a page cut at the limit can lack a line from before its end."""
    lines = [(ts, "bff", str(ts)) for ts in range(100) if ts not in (17, 40)]
    lines.insert(30, (17, "bff", "late"))
    lines.insert(60, (40, "notifications", "late"))
    assert sorted(await read(fake_loki(lines), 0, 100, page)) == sorted(lines)


async def test_more_lines_at_one_timestamp_than_fit_a_page_do_not_loop_for_ever(caplog):
    lines = [(5, "a", str(n)) for n in range(10)] + [(6, "a", "next")]
    got = await read(fake_loki(lines), 0, 10, 4)
    assert len(got) == 5
    assert got[-1] == (6, "a", "next")
    assert "share one timestamp" in caplog.text


async def test_a_quiet_stream_takes_one_request():
    requests = []
    week = 7 * 24 * 3600 * 10**9
    assert await read(fake_loki([(5, "a", "x")], requests), 0, week, 100) == [(5, "a", "x")]
    assert len(requests) == 1
    assert requests[0]["limit"] == "100"


async def test_a_burst_after_a_quiet_time_takes_few_requests():
    requests = []
    hour = 3600 * 10**9
    lines = [(23 * hour + n * 10**7, "a", str(n)) for n in range(5000)]
    assert len(await read(fake_loki(lines, requests), 0, 24 * hour, 1000)) == 5000
    assert len(requests) < 60  # about 5 pages of lines, the rest is halving 24 h down to 10 s
