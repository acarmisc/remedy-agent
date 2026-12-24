from __future__ import annotations

import hmac
import os

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from remedy.config.secrets import Secret, read_secret
from remedy.core.ports import RemedyError


def server_token() -> str | None:
    """The bearer token callers must send, or None behind a platform authorizer."""
    token = read_secret(Secret.API_TOKEN)
    if token is not None:
        return token
    if os.environ.get("REMEDY_TRUST_PLATFORM_AUTH", "").lower() == "true":
        return None
    raise RemedyError(
        "set REMEDY_API_TOKEN_FILE, or REMEDY_TRUST_PLATFORM_AUTH=true when a platform "
        "such as AgentCore authenticates every caller"
    )


class BearerAuth:
    """Pure ASGI, so that streaming responses pass through untouched."""

    def __init__(
        self, app: ASGIApp, token: str | None, public: tuple[str, ...] = ()
    ) -> None:
        self._app = app
        self._token = token
        self._public = public

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            return
        if scope["type"] == "http" and not self._allowed(Request(scope)):
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)

    def _allowed(self, request: Request) -> bool:
        if self._token is None or request.url.path in self._public:
            return True
        expected = f"Bearer {self._token}".encode()
        given = request.headers.get("authorization", "").encode("latin-1", "replace")
        return hmac.compare_digest(given, expected)
