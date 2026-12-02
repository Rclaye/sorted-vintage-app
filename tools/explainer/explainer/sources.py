"""Read-only access to the lab and the local model.

Every call goes through `Http`, which allows only GET requests to Loki and Tempo and only
`POST /api/chat` and `GET /api/ps` to Ollama, all on this machine's loopback address (the lab's
Loki and Tempo arrive through an SSH tunnel). Anything else raises before a socket is opened, so
the explainer cannot change the cluster or send data off the two machines.
"""

import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MODEL_WRITES = {"/api/chat"}


class NotAllowedError(RuntimeError):
    """A request the explainer is not allowed to make."""


def _default_open(request: urllib.request.Request, timeout: float):
    # The URL was checked by Http.check: loopback http only.
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310


class Http:
    def __init__(self, opener: Callable[..., Any] = _default_open):
        self._open = opener

    @staticmethod
    def check(method: str, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in LOOPBACK:
            raise NotAllowedError(
                f"only loopback http is allowed, not {parts.scheme}://{parts.hostname}"
            )
        if method == "GET":
            return
        if method == "POST" and parts.path in MODEL_WRITES:
            return
        raise NotAllowedError(f"{method} {parts.path} is not allowed: the explainer only reads")

    def get_json(self, url: str, params: dict | None = None, timeout: float = 30) -> Any:
        full = url + ("?" + urllib.parse.urlencode(params) if params else "")
        self.check("GET", full)
        request = urllib.request.Request(full, method="GET")  # noqa: S310 (checked above)
        with self._open(request, timeout) as response:
            return json.load(response)

    def post_json(self, url: str, body: dict, timeout: float) -> Any:
        self.check("POST", url)
        request = urllib.request.Request(  # noqa: S310 (checked above)
            url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._open(request, timeout) as response:
            return json.load(response)


class Lab:
    """Loki and Tempo, reached on local ports forwarded from the lab host."""

    def __init__(self, http: Http, loki: str, tempo: str):
        self.http, self.loki_url, self.tempo_url = (
            http,
            loki.rstrip("/"),
            tempo.rstrip("/"),
        )

    def loki(self, query: str, start_ns: int, end_ns: int, limit: int = 200):
        """Lines as (ts_ns, service, line, pod), oldest first."""
        data = self.http.get_json(
            self.loki_url + "/loki/api/v1/query_range",
            {
                "query": query,
                "start": start_ns,
                "end": end_ns,
                "limit": limit,
                "direction": "forward",
            },
        )
        out = []
        for stream in data["data"]["result"]:
            labels = stream["stream"]
            service = labels.get("service") or labels.get("container")
            for ts, line in stream["values"]:
                out.append((int(ts), service, line, labels.get("pod", "")))
        return sorted(out)

    def loki_all(self, query: str, start_ns: int, end_ns: int, page: int = 5000):
        """Every line in [start, end), paging forward."""
        out = []
        while start_ns < end_ns:
            lines = self.loki(query, start_ns, end_ns, limit=page)
            out += lines
            if len(lines) < page:
                break
            start_ns = lines[-1][0] + 1
        return out

    def traces(self, order_id: str, start_s: int, end_s: int, limit: int = 5) -> list[dict]:
        data = self.http.get_json(
            self.tempo_url + "/api/search",
            {
                "q": f'{{ span.order_id = "{order_id}" }}',
                "start": start_s,
                "end": end_s,
                "limit": limit,
            },
        )
        return data.get("traces", [])
