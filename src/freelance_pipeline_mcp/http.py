"""Remote mode: Streamable HTTP behind a bearer token, optionally with OAuth for claude.ai.

The token is a long random secret set in FPM_API_TOKEN (Secret Manager on Cloud Run).
Every path except /health needs `Authorization: Bearer <token>`.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from .oauth import OwnerKeyProvider, login_routes
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

Scope = MutableMapping[str, Any]
ASGIApp = Callable[[Scope, Callable[[], Awaitable[Any]], Callable[[Any], Awaitable[None]]], Awaitable[None]]

MIN_TOKEN_LENGTH = 32
PUBLIC_PATHS = frozenset({"/health"})


class BearerAuth:
    """ASGI middleware. Lifespan events pass straight through, so the MCP session manager still starts."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"] not in PUBLIC_PATHS:
            given = dict(scope.get("headers") or []).get(b"authorization", b"")
            # Constant-time comparison: response timing does not reveal how much of the token matched.
            if not hmac.compare_digest(given, self._expected):
                body = json.dumps({"error": "unauthorized", "message": "Send Authorization: Bearer <token>"}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b'Bearer realm="freelance-pipeline"'),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def check_token(token: str) -> None:
    if len(token) < MIN_TOKEN_LENGTH:
        raise ValueError(f"FPM_API_TOKEN must be at least {MIN_TOKEN_LENGTH} characters")


def build_http_app(
    mcp: MCPServer, token: str, allowed_hosts: list[str] | None = None, oauth: OwnerKeyProvider | None = None
) -> ASGIApp:
    """Without oauth: only the static bearer token. With oauth (built into mcp by build_server):
    OAuth for claude.ai, and the static token still works as a bearer token."""
    check_token(token)

    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts, allowed_origins=[])
        if allowed_hosts
        else TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    # Stateless: any instance can answer any request, and a restart loses no session.
    if oauth is not None:
        mcp.custom_route("/oauth/login", methods=["GET", "POST"], include_in_schema=False)(login_routes(oauth))
    app: Starlette = mcp.streamable_http_app(stateless_http=True, transport_security=security, host="0.0.0.0")
    return app if oauth is not None else BearerAuth(app, token)
