"""The REST client against hostile, broken and unusual answers."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from remedy.vcs import http as vcs_http
from remedy.vcs.errors import RateLimitedError, VcsError
from remedy.vcs.http import Api

HEADERS = {"Authorization": "Bearer SECRET-TOKEN"}
Handler = Callable[[httpx.Request], httpx.Response]


def _api(handler: Handler, waits: list[float] | None = None) -> Api:
    return Api(
        "https://api.example.com",
        transport=httpx.MockTransport(handler),
        sleep=(waits if waits is not None else []).append,
        clock=lambda: 1000.0,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com",
        "https://",
        "https://u@api.example.com",
        "https://u:p@h",
    ],
)
def test_only_plain_https_addresses_are_used(url: str) -> None:
    with pytest.raises(VcsError, match="https URL"):
        Api(url)


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "DELETE"])
def test_a_redirect_is_never_a_success(method: str) -> None:
    calls: list[str] = []

    def moved(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            301,
            headers={"Location": "https://evil.example/x"},
            json={"message": "Moved"},
        )

    with pytest.raises(VcsError, match="HTTP 301") as info:
        _api(moved).request(method, "/repos/a/b", headers=HEADERS)
    assert calls == ["https://api.example.com/repos/a/b"]
    assert info.value.status_code == 301


@pytest.mark.parametrize(("method", "sent"), [("GET", 4), ("POST", 1)])
def test_only_repeatable_requests_are_sent_again(method: str, sent: int) -> None:
    calls: list[int] = []

    def broken(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("SECRET-TOKEN in a low level message")

    with pytest.raises(VcsError, match="ConnectError") as info:
        _api(broken).request(method, "/x", headers=HEADERS)
    assert len(calls) == sent
    assert "SECRET-TOKEN" not in str(info.value)
    assert info.value.outcome_unknown


@pytest.mark.parametrize(
    ("headers", "wait"),
    [
        ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1005"}, 5.0),
        ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "soon"}, 1.0),
        ({"retry-after": "7"}, 7.0),
    ],
)
def test_a_rate_limit_waits_as_long_as_the_host_says(
    headers: dict[str, str], wait: float
) -> None:
    waits: list[float] = []

    def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if waits else 403, headers=headers, json={})

    _api(limited, waits).request("GET", "/x", headers=HEADERS)
    assert waits == [wait]


def test_a_plain_refusal_is_not_a_rate_limit() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"not json")

    with pytest.raises(VcsError) as info:
        _api(refused).request("GET", "/x", headers=HEADERS)
    assert not isinstance(info.value, RateLimitedError)


def test_endless_pages_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vcs_http, "MAX_PAGES", 3)

    def endless(request: httpx.Request) -> httpx.Response:
        link = '<https://api.example.com/x?page=2>; rel="next"'
        return httpx.Response(200, json=[1], headers={"Link": link})

    with pytest.raises(VcsError, match="pagination limit"):
        list(_api(endless).pages("/x", headers=HEADERS))


@pytest.mark.parametrize("content", [b"<html>", b'{"a": 1}'])
def test_a_page_that_is_not_a_list_is_refused(content: bytes) -> None:
    def odd(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content)

    with pytest.raises(VcsError, match=r"invalid JSON|unexpected response"):
        list(_api(odd).pages("/x", headers=HEADERS))
