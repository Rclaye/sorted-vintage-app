"""One static bearer token for every route but /healthz and /metrics (T222).

The callers are Alertmanager and the owner's own scripts, inside the cluster. Neither can get a
Keycloak token, so the service has a secret of its own.
"""

from hmac import compare_digest

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.errors import error_response

PUBLIC_PATHS = ("/healthz", "/metrics")


class TokenAuthMiddleware:
    """`Authorization: Bearer <CORRELATOR_TOKEN>`, else 401: the same one whatever was wrong."""

    def __init__(self, app: ASGIApp, token: str):
        if not token:
            raise ValueError("A token is required.")
        self.app = app
        self._token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        app = self.app
        if (
            scope["type"] == "http"
            and scope["path"] not in PUBLIC_PATHS
            and not self._is_allowed(Request(scope))
        ):
            app = error_response(
                401,
                "unauthorized",
                "A valid bearer token is required.",
                {"WWW-Authenticate": "Bearer"},
            )
        await app(scope, receive, send)

    def _is_allowed(self, request: Request) -> bool:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        # Bytes: compare_digest refuses text that is not ASCII. Headers are read as Latin-1.
        given = token.strip().encode("latin-1")
        return compare_digest(given, self._token) and scheme.lower() == "bearer"
