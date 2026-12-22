"""T219, T239: the static map decides the journey; the runtime graph can only confirm it."""

from datetime import UTC, datetime

import httpx
import pytest

from app.sources import Prometheus
from app.topology import Edge, Reach, TopologyConfig, journey_of, journey_services, load_topology

NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)

BROWSE = {"bff": Reach(0), "listings": Reach(1)}
CHECKOUT = {
    "bff": Reach(0),
    "orders": Reach(1),
    "listings": Reach(2),
    "payments": Reach(2),
    "notifications": Reach(2, asynchronous=True),
}
# As the live lab has them: the calls of every journey together.
LIVE = [
    ("bff", "listings", "", "120"),
    ("bff", "orders", "", "47"),
    ("bff", "payments", "", "12"),
    ("orders", "listings", "", "47"),
    ("orders", "payments", "", "47"),
    ("orders", "notifications", "messaging_system", "40"),
    ("listings", "payments", "", "5"),
    ("payments", "orders", "", "40"),
    ("notifications", "listings", "", "8"),
    ("orders", "orders-db", "database", "900"),
    ("user", "bff", "virtual_node", "900"),
]


def graph(edges: list[tuple], requests: list | None = None) -> Prometheus:
    def handler(request):
        if requests is not None:
            requests.append(dict(request.url.params))
        result = []
        for client, server, kind, value in edges:
            metric = {"client": client, "server": server}
            if kind:  # Prometheus leaves out an empty label
                metric["connection_type"] = kind
            result.append({"metric": metric, "value": [NOON.timestamp(), value]})
        return httpx.Response(200, json={"data": {"resultType": "vector", "result": result}})

    return Prometheus("http://prometheus:9090", transport=httpx.MockTransport(handler))


def test_the_journey_is_the_sli_up_to_the_underscore():
    assert journey_of("checkout_availability") == "checkout"
    assert journey_of("browse_latency") == "browse"


def test_the_static_map():
    assert journey_services("browse") == BROWSE
    assert journey_services("checkout") == CHECKOUT
    assert journey_services("platform") == {}


def test_a_service_also_reached_by_calls_is_not_asynchronous():
    edges = (Edge("bff", "a"), Edge("bff", "b", True), Edge("a", "b"), Edge("b", "c"))
    services = journey_services("x", TopologyConfig(journeys=(("x", edges),)))
    assert services == {"bff": Reach(0), "a": Reach(1), "b": Reach(2), "c": Reach(3)}


async def test_live_edges_of_other_journeys_change_nothing_for_checkout():
    found = await load_topology(graph(LIVE), "checkout_availability", NOON)
    assert found.source == "merged"
    assert found.services == CHECKOUT  # payments stays at 2, though bff -> payments exists
    assert found.confirmed == (
        Edge("bff", "orders"),
        Edge("orders", "listings"),
        Edge("orders", "notifications", asynchronous=True),
        Edge("orders", "payments"),
    )
    assert found.other_runtime_edges == (
        Edge("bff", "listings"),
        Edge("bff", "payments"),
        Edge("listings", "payments"),
        Edge("notifications", "listings"),
        Edge("payments", "orders"),
    )


async def test_live_edges_of_other_journeys_add_nothing_to_browse():
    found = await load_topology(graph(LIVE), "browse_availability", NOON)
    assert (found.journey, found.source, found.services) == ("browse", "merged", BROWSE)
    assert found.confirmed == (Edge("bff", "listings"),)


async def test_the_query():
    requests = []
    await load_topology(graph(LIVE, requests), "browse_latency", NOON)
    assert requests == [
        {
            "query": "sum by (client, server, connection_type)"
            " (increase(traces_service_graph_request_total[24h]))",
            "time": str(NOON.timestamp()),
        }
    ]


@pytest.mark.parametrize(
    "edges",
    [
        [],
        [("bff", "payments", "", "12")],  # only another journey
        [("bff", "orders", "", "0")],  # not used in the last 24 h
        [("bff", "orders", "", "NaN")],
        [("bff", "orders", "database", "5")],
        [("orders", "notifications", "", "5")],  # the map says this one is asynchronous
    ],
)
async def test_nothing_confirmed_is_a_static_fallback(edges, caplog):
    found = await load_topology(graph(edges), "checkout_latency", NOON)
    assert (found.source, found.services, found.confirmed) == ("static_fallback", CHECKOUT, ())
    assert "static service map used alone" in caplog.text


async def test_a_source_failure_is_a_static_fallback(caplog):
    broken = Prometheus(
        "http://prometheus:9090", transport=httpx.MockTransport(lambda _r: httpx.Response(503))
    )
    found = await load_topology(broken, "checkout_availability", NOON)
    assert (found.source, found.services) == ("static_fallback", CHECKOUT)
    assert found.other_runtime_edges == ()
    [record] = [r for r in caplog.records if r.name == "app.topology"]
    assert record.levelname == "WARNING"
    assert "HTTP 503" in record.cause


async def test_a_journey_the_map_does_not_know_has_no_services():
    found = await load_topology(graph(LIVE), "platform_health", NOON)
    assert (found.source, found.services) == ("static_fallback", {})
