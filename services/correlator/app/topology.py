"""How far each service is from the entry point of the journey an alert is about (T219).

The static map decides which services a journey uses. The runtime service graph mixes the calls of
every journey, so it can only confirm an edge of that map: it never shortens a distance and never
adds a service. What else it shows is returned for information, so that a stale map is visible.
"""

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.sources import Prometheus, SourceError

log = logging.getLogger(__name__)

# connection_type on the runtime graph. An ordinary call has none; anything else, such as
# "database" and "virtual_node", is not a call between two services.
_ASYNC_BY_TYPE = {"": False, "messaging_system": True}


@dataclass(frozen=True, order=True)
class Edge:
    client: str
    server: str
    asynchronous: bool = False


@dataclass(frozen=True)
class TopologyConfig:
    """Part of RankerConfig, so part of the freeze fingerprint."""

    entry_service: str = "bff"
    runtime_window: str = "24h"
    journeys: tuple[tuple[str, tuple[Edge, ...]], ...] = (
        ("browse", (Edge("bff", "listings"),)),
        (
            "checkout",
            (
                Edge("bff", "orders"),
                Edge("orders", "listings"),
                Edge("orders", "payments"),
                Edge("orders", "notifications", asynchronous=True),
            ),
        ),
    )


DEFAULT_TOPOLOGY = TopologyConfig()


@dataclass(frozen=True)
class Reach:
    """Where a service is in a journey: calls from the entry service, which is 0."""

    distance: int
    # Every path to it has an asynchronous edge, so its failure does not fail the journey's request.
    asynchronous: bool = False


@dataclass(frozen=True)
class Topology:
    journey: str
    source: str  # "merged" or "static_fallback"
    services: dict[str, Reach]
    confirmed: tuple[Edge, ...] = ()
    other_runtime_edges: tuple[Edge, ...] = ()


def journey_of(sli: str) -> str:
    return sli.partition("_")[0]


def journey_services(journey: str, config: TopologyConfig = DEFAULT_TOPOLOGY) -> dict[str, Reach]:
    """Every service of the journey by the static map. Empty for a journey it does not know."""
    edges = dict(config.journeys).get(journey)
    if edges is None:
        return {}
    synchronous = _distances(config.entry_service, [e for e in edges if not e.asynchronous])
    return {
        service: Reach(synchronous.get(service, distance), service not in synchronous)
        for service, distance in _distances(config.entry_service, edges).items()
    }


def _distances(entry: str, edges: Sequence[Edge]) -> dict[str, int]:
    distances = {entry: 0}
    queue = [entry]
    for client in queue:  # grows while it is read: breadth first
        for edge in edges:
            if edge.client == client and edge.server not in distances:
                distances[edge.server] = distances[client] + 1
                queue.append(edge.server)
    return distances


def confirm(
    journey: str, runtime: Collection[Edge], config: TopologyConfig = DEFAULT_TOPOLOGY
) -> Topology:
    """The journey's static map, and what the edges of the runtime graph say about it."""
    static = set(dict(config.journeys).get(journey, ()))
    confirmed = static & set(runtime)
    return Topology(
        journey=journey,
        source="merged" if confirmed else "static_fallback",
        services=journey_services(journey, config),
        confirmed=tuple(sorted(confirmed)),
        other_runtime_edges=tuple(sorted(set(runtime) - static)),
    )


async def load_topology(
    prometheus: Prometheus, sli: str, at: datetime, config: TopologyConfig = DEFAULT_TOPOLOGY
) -> Topology:
    """The journey of this SLI, and what the runtime graph up to `at` says about its edges."""
    runtime: set[Edge] = set()
    cause = "no runtime edge confirms it"
    try:
        runtime = await runtime_edges(prometheus, at, config)
    except SourceError as exc:
        cause = str(exc)
    topology = confirm(journey_of(sli), runtime, config)
    if topology.source == "static_fallback":
        log.warning(
            "static service map used alone", extra={"journey": topology.journey, "cause": cause}
        )
    return topology


async def runtime_edges(prometheus: Prometheus, at: datetime, config: TopologyConfig) -> set[Edge]:
    series = await prometheus.query(
        "sum by (client, server, connection_type)"
        f" (increase(traces_service_graph_request_total[{config.runtime_window}]))",
        at,
    )
    edges = set()
    for s in series:
        asynchronous = _ASYNC_BY_TYPE.get(s.labels.get("connection_type", ""))
        # A series that did not increase is an edge nobody used in the window.
        if asynchronous is not None and any(value > 0 for _, value in s.samples):
            client, server = s.labels.get("client", ""), s.labels.get("server", "")
            edges.add(Edge(client, server, asynchronous))
    return edges
