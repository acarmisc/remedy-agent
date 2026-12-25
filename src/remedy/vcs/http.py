"""Small REST client for the GitHub and GitLab APIs.

Only requests that are safe to repeat are retried, waits are capped, and pagination
follows only links to the API host. Error messages carry the host's `message` field,
never a request body.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from remedy.vcs.errors import NotFoundError, RateLimitedError, VcsError

API_VERSION: Final = "2022-11-28"
TIMEOUT_SECONDS: Final = 30.0
MAX_RETRIES: Final = 3
MAX_WAIT_SECONDS: Final = 120.0
MAX_PAGES: Final = 100
_BACKOFF_CAP: Final = 30.0
_MESSAGE_CHARS: Final = 200

log = logging.getLogger("remedy.vcs")


def as_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise VcsError("unexpected response shape from the VCS API")
    return {str(key): item for key, item in value.items()}


def as_list(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise VcsError("unexpected response shape from the VCS API")
    return list(value)


class Api:
    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        parts = urlsplit(base_url)
        if (
            parts.scheme != "https"
            or not parts.netloc
            or parts.username
            or parts.password
        ):
            raise VcsError("the API URL must be an https URL without credentials")
        self._base = base_url.rstrip("/")
        self._host = parts.netloc.lower()
        self._client = httpx.Client(
            transport=transport, timeout=TIMEOUT_SECONDS, follow_redirects=False
        )
        self._sleep = sleep
        self._clock = clock

    def request(
        self,
        method: str,
        target: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, Any] | None = None,
        body: Any = None,
    ) -> httpx.Response:
        url = self._url(target)
        repeatable = method in ("GET", "HEAD", "DELETE")
        attempt = 0
        while True:
            try:
                response = self._client.request(
                    method, url, headers=dict(headers), params=params, json=body
                )
            except httpx.HTTPError as exc:
                if not repeatable or attempt >= MAX_RETRIES:
                    raise VcsError(f"transport error: {type(exc).__name__}") from None
                self._sleep(self._backoff(attempt))
                attempt += 1
                continue
            wait = self._retry_wait(response, attempt)
            if wait is None:
                return self._check(method, url, response)
            # A 429 was refused before it did anything: even a POST can be repeated.
            again = repeatable or response.status_code == 429
            if not again or attempt >= MAX_RETRIES or wait > MAX_WAIT_SECONDS:
                raise self._error(method, url, response, wait)
            self._sleep(wait)
            attempt += 1

    def json_of(self, response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            raise VcsError("the VCS API returned invalid JSON") from None

    def pages(
        self,
        target: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, Any] | None = None,
    ) -> Iterator[Any]:
        url: str | None = self._url(target)
        query = params
        fetched = 0
        while url is not None:
            if fetched >= MAX_PAGES:
                raise VcsError("pagination limit reached")
            response = self.request("GET", url, headers=headers, params=query)
            fetched += 1
            yield from as_list(self.json_of(response))
            url = self._next(response)
            query = None

    def _url(self, target: str) -> str:
        if target.startswith("/"):
            return f"{self._base}{target}"
        parts = urlsplit(target)
        if parts.scheme != "https" or parts.netloc.lower() != self._host:
            raise VcsError("refusing to call a URL outside the API host")
        return target

    def _next(self, response: httpx.Response) -> str | None:
        link = response.links.get("next")
        if link is None:
            return None
        return self._url(str(link["url"]))

    def _retry_wait(self, response: httpx.Response, attempt: int) -> float | None:
        status = response.status_code
        if status >= 500:
            return self._backoff(attempt)
        if status == 429 or (status == 403 and _rate_limited(response)):
            explicit = _header_float(response, "retry-after")
            if explicit is not None:
                return explicit
            reset = _header_float(response, "x-ratelimit-reset")
            if reset is not None:
                return max(0.0, reset - self._clock())
            return self._backoff(attempt)
        return None

    def _backoff(self, attempt: int) -> float:
        return min(_BACKOFF_CAP, float(2**attempt))

    def _check(self, method: str, url: str, response: httpx.Response) -> httpx.Response:
        if response.status_code >= 300:
            raise self._error(method, url, response, None)
        return response

    def _error(
        self,
        method: str,
        url: str,
        response: httpx.Response,
        wait: float | None,
    ) -> VcsError:
        path = urlsplit(url).path
        status = response.status_code
        detail = _message(response)
        if status == 429 or (status == 403 and _rate_limited(response)):
            return RateLimitedError(
                f"rate limited: {method} {path}", retry_after=wait, status_code=status
            )
        if status == 404:
            return NotFoundError(f"not found: {method} {path}")
        suffix = f": {detail}" if detail else ""
        return VcsError(
            f"HTTP {status} from {method} {path}{suffix}", status_code=status
        )


def _rate_limited(response: httpx.Response) -> bool:
    if response.headers.get("retry-after") is not None:
        return True
    return bool(response.headers.get("x-ratelimit-remaining") == "0")


def _header_float(response: httpx.Response, name: str) -> float | None:
    raw = response.headers.get(name)
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        # GitLab also sends lists and objects here, or `error` instead.
        message = body.get("message") or body.get("error")
        if message:
            return str(message)[:_MESSAGE_CHARS]
    return ""
