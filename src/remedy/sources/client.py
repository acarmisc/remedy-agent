"""Bounded HTTP access to the SonarQube Web API.

The token is read on every request, so a rotated secret is picked up without a
restart. It travels only in the Authorization header and never reaches an error,
a log line or a URL.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import Any, Self

import httpx

from remedy.core.ports import RemedyError

log = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 32 * 1024 * 1024
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
GET_ATTEMPTS = 3
BACKOFF_SECONDS = (0.5, 1.0, 2.0)

# Indirection so that tests can skip real waiting.
_sleep: Callable[[float], None] = time.sleep


class SonarError(RemedyError):
    """A Sonar call failed. Carries the status and the path, never the body."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        endpoint: str = "",
        transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.endpoint = endpoint
        self.transient = transient


class SonarClient:
    def __init__(
        self,
        url: str,
        token_provider: Callable[[], str],
        timeout: float,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base = url.rstrip("/")
        self._token_provider = token_provider
        self._http = httpx.Client(
            timeout=timeout,
            # A redirect could send the bearer token to another host.
            follow_redirects=False,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def get(self, endpoint: str, params: Mapping[str, str | int] | None = None) -> Any:
        """GET with bounded retries. Only idempotent reads are retried."""
        for attempt in range(GET_ATTEMPTS):
            try:
                return self._send("GET", endpoint, params=params, data=None)
            except SonarError as exc:
                if not _retryable(exc) or attempt + 1 == GET_ATTEMPTS:
                    raise
                _sleep(BACKOFF_SECONDS[attempt])
        raise AssertionError("unreachable: the loop returns or raises")

    def post(self, endpoint: str, data: Mapping[str, str]) -> Any:
        """POST is never retried: a repeated create or delete is not safe."""
        return self._send("POST", endpoint, params=None, data=dict(data))

    def warn_if_admin(self, name: str) -> None:
        """Warns when the token called `name` can administer the server. Only advice:
        a server that does not answer is no reason to stop."""
        try:
            user = self.get("/api/users/current")
        except RemedyError:
            return
        permissions = user.get("permissions") if isinstance(user, dict) else None
        granted = permissions.get("global") if isinstance(permissions, dict) else None
        if isinstance(granted, list) and "admin" in granted:
            log.warning(
                "%s can administer the SonarQube server: use a token of a user with "
                "only the permissions listed in the README",
                name,
            )

    def _send(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, str | int] | None,
        data: dict[str, str] | None,
    ) -> Any:
        if not endpoint.startswith("/"):
            raise ValueError("endpoint must be an absolute API path")
        headers = {
            "Authorization": f"Bearer {self._token_provider()}",
            "Accept": "application/json",
        }
        try:
            response = self._http.request(
                method,
                self._base + endpoint,
                params=dict(params) if params else None,
                data=data,
                headers=headers,
            )
        except httpx.TransportError as exc:
            raise SonarError(
                f"SonarQube {method} {endpoint}: transport error "
                f"({type(exc).__name__})",
                endpoint=endpoint,
                transient=True,
            ) from None

        if 300 <= response.status_code < 400:
            raise SonarError(
                f"SonarQube {method} {endpoint}: redirect refused",
                status=response.status_code,
                endpoint=endpoint,
            )
        if response.status_code >= 400:
            raise SonarError(
                f"SonarQube {method} {endpoint} failed with HTTP "
                f"{response.status_code}",
                status=response.status_code,
                endpoint=endpoint,
            )
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise SonarError(
                f"SonarQube {method} {endpoint}: response too large",
                status=response.status_code,
                endpoint=endpoint,
            )
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise SonarError(
                f"SonarQube {method} {endpoint}: response is not JSON",
                status=response.status_code,
                endpoint=endpoint,
            ) from None


def _retryable(exc: SonarError) -> bool:
    return exc.transient or exc.status in RETRY_STATUSES
