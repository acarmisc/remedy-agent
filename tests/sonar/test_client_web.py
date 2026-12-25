from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from remedy.config.models import RuleFilter, SelectConfig, SonarConfig
from remedy.core.models import Severity
from remedy.core.ports import RemedyError
from remedy.sources import client as client_module
from remedy.sources.client import SonarClient, SonarError
from remedy.sources.web_api import (
    WebApiSource,
    issue_from_json,
    repo_path,
    rule_text,
)

TOKEN = "tok-SECRET-123"
URL = "https://sonar.example.test"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_sleep", lambda _s: None)


def make_client(handler: Any) -> SonarClient:
    return SonarClient(URL, lambda: TOKEN, 5, transport=httpx.MockTransport(handler))


def sonar_config(**extra: Any) -> SonarConfig:
    return SonarConfig(url=URL, project="proj", **extra)


# --- client ----------------------------------------------------------------


def test_bearer_header_and_no_redirects() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"location": "https://evil.example/x"})

    with make_client(handler) as client, pytest.raises(SonarError) as info:
        client.get("/api/x")
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert info.value.status == 302
    assert "evil" not in str(info.value)
    assert len(seen) == 1


def test_get_retries_transient_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    with make_client(handler) as client:
        assert client.get("/api/x") == {"ok": True}
    assert calls["n"] == 3


@pytest.mark.parametrize(
    ("status", "user", "warned"),
    [
        (200, {"permissions": {"global": ["admin", "scan"]}}, True),
        (200, {"permissions": {"global": ["provisioning", "scan"]}}, False),
        (200, {"isLoggedIn": False}, False),
        (403, {}, False),
    ],
)
def test_an_administrator_token_is_reported_and_never_blocks(
    caplog: pytest.LogCaptureFixture, status: int, user: dict[str, Any], warned: bool
) -> None:
    with make_client(lambda _: httpx.Response(status, json=user)) as client:
        client.warn_if_admin("SONAR_TOKEN")
    assert ("SONAR_TOKEN can administer" in caplog.text) is warned
    assert TOKEN not in caplog.text


def test_post_is_never_retried() -> None:
    calls = {"n": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503)

    with make_client(handler) as client, pytest.raises(SonarError):
        client.post("/api/projects/create", {"project": "x"})
    assert calls["n"] == 1


def test_errors_carry_status_and_path_never_token_or_body() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text=f"echo {TOKEN}")

    with make_client(handler) as client, pytest.raises(SonarError) as info:
        client.get("/api/issues/search")
    message = str(info.value)
    assert TOKEN not in message
    assert "echo" not in message
    assert info.value.status == 400
    assert info.value.endpoint == "/api/issues/search"
    assert isinstance(info.value, RemedyError)


def test_transport_error_is_wrapped_without_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {request.headers.get('Authorization')}")

    with make_client(handler) as client, pytest.raises(SonarError) as info:
        client.get("/api/x")
    assert TOKEN not in str(info.value)
    assert info.value.__cause__ is None


def test_oversized_response_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "MAX_RESPONSE_BYTES", 10)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"padding": "x" * 100})

    with make_client(handler) as client, pytest.raises(SonarError, match="too large"):
        client.get("/api/x")


# --- web api ---------------------------------------------------------------


def issue(
    i: int, *, rule: str = "r:A", severity: str = "HIGH", path: str = "a.py"
) -> dict[str, Any]:
    return {
        "key": f"k{i}",
        "rule": rule,
        "component": f"proj:{path}",
        "hash": "h",
        "message": f"m{i}",
        "textRange": {"startLine": i, "endLine": i},
        "impacts": [{"softwareQuality": "MAINTAINABILITY", "severity": severity}],
    }


class FakeSearch:
    """Answers api/issues/search from a list, with the filters and paging that
    SonarQube applies. `drift` changes the reported total on one request."""

    def __init__(
        self, issues: list[dict[str, Any]], *, drift_on_call: int | None = None
    ):
        self.issues = issues
        self.drift_on_call = drift_on_call
        self.calls = 0
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/api/rules/show":
            return httpx.Response(
                200,
                json={
                    "rule": {
                        "name": "Rule",
                        "lang": "py",
                        "descriptionSections": [
                            {"key": "root", "content": "<p>Fix <code>x</code></p>"},
                            {
                                "key": "more",
                                "content": "<pre>if a:\n    b()</pre><p>done</p>",
                            },
                        ],
                    }
                },
            )
        params = request.url.params
        selected = list(self.issues)
        if "impactSeverities" in params:
            selected = [
                i
                for i in selected
                if i["impacts"][0]["severity"] in params["impactSeverities"].split(",")
            ]
        if "rules" in params:
            selected = [i for i in selected if i["rule"] == params["rules"]]
        self.calls += 1
        total = len(selected)
        if self.drift_on_call is not None and self.calls == self.drift_on_call:
            total += 1
        if "facets" in params:
            counts: dict[str, int] = {}
            for i in selected:
                counts[i["rule"]] = counts.get(i["rule"], 0) + 1
            facet = {
                "property": "rules",
                "values": [{"val": k, "count": v} for k, v in counts.items()],
            }
            return httpx.Response(
                200, json={"paging": {"total": total}, "issues": [], "facets": [facet]}
            )
        page = int(params.get("p", "1"))
        size = int(params.get("ps", "100"))
        chunk = selected[(page - 1) * size : page * size]
        return httpx.Response(
            200,
            json={
                "paging": {"pageIndex": page, "pageSize": size, "total": total},
                "issues": chunk,
            },
        )


def source(fake: FakeSearch, **kwargs: Any) -> WebApiSource:
    client = SonarClient(URL, lambda: TOKEN, 5, transport=httpx.MockTransport(fake))
    return WebApiSource(client, sonar_config(), SelectConfig(), **kwargs)


def test_listing_pages_through_all_issues() -> None:
    fake = FakeSearch([issue(i) for i in range(1200)])
    found = source(fake).search()
    assert len(found) == 1200
    assert {i.key for i in found} == {f"k{i}" for i in range(1200)}


def test_pagination_drift_is_retried_then_refused() -> None:
    fake = FakeSearch([issue(i) for i in range(600)], drift_on_call=2)
    assert len(source(fake).search()) == 600  # the retry sees a stable total
    always = FakeSearch([issue(i) for i in range(600)])

    def drifting(request: httpx.Request) -> httpx.Response:
        response = always(request)
        if request.url.path == "/api/issues/search" and "p" in request.url.params:
            body = json.loads(response.content)
            body["paging"]["total"] += 1
            return httpx.Response(200, json=body)
        return response

    client = SonarClient(URL, lambda: TOKEN, 5, transport=httpx.MockTransport(drifting))
    with pytest.raises(SonarError, match="did not stabilise"):
        WebApiSource(client, sonar_config(), SelectConfig()).search()


def test_duplicate_keys_never_yield_a_partial_list() -> None:
    dup = [issue(0), issue(0), issue(1)]
    fake = FakeSearch(dup)

    def dedupe_breaking(request: httpx.Request) -> httpx.Response:
        response = fake(request)
        body = json.loads(response.content)
        if body.get("issues"):
            body["paging"]["total"] = 3
        return httpx.Response(200, json=body)

    client = SonarClient(
        URL, lambda: TOKEN, 5, transport=httpx.MockTransport(dedupe_breaking)
    )
    with pytest.raises(SonarError, match="did not stabilise"):
        WebApiSource(client, sonar_config(), SelectConfig()).search()


def test_more_than_the_cap_is_split_by_severity_then_rule() -> None:
    issues = [issue(i, rule="r:A") for i in range(6000)] + [
        issue(10_000 + i, rule="r:B") for i in range(4001)
    ]
    fake = FakeSearch(issues)
    found = source(fake).search()
    assert len(found) == 10_001
    severities = {
        str(r.url.params.get("impactSeverities"))
        for r in fake.requests
        if "impactSeverities" in r.url.params
    }
    assert "HIGH" in severities


def test_more_than_the_cap_without_a_rule_facet_is_refused() -> None:
    issues = [issue(i) for i in range(10_001)]
    fake = FakeSearch(issues)

    def no_facet(request: httpx.Request) -> httpx.Response:
        response = fake(request)
        if "facets" in request.url.params:
            return httpx.Response(200, json={"paging": {"total": 10_001}, "issues": []})
        return response

    client = SonarClient(URL, lambda: TOKEN, 5, transport=httpx.MockTransport(no_facet))
    with pytest.raises(SonarError, match="cap"):
        WebApiSource(client, sonar_config(), SelectConfig()).search()


def test_unfiltered_sends_no_severity_or_rule_filter() -> None:
    fake = FakeSearch([issue(1, severity="LOW")])
    client = SonarClient(URL, lambda: TOKEN, 5, transport=httpx.MockTransport(fake))
    select = SelectConfig(rules=RuleFilter(allow=("r:A",)))
    WebApiSource(client, sonar_config(), select, unfiltered=True).search()
    for request in fake.requests:
        assert "impactSeverities" not in request.url.params
        assert "rules" not in request.url.params
        assert request.url.params["issueStatuses"] == "OPEN,CONFIRMED"


def test_project_level_and_unsafe_paths_are_dropped() -> None:
    project_level = {**issue(1), "component": "proj"}
    traversal = {**issue(2), "component": "proj:../etc/passwd"}
    absolute = {**issue(3), "component": "proj:/etc/passwd"}
    fine = issue(4)
    found = [
        issue_from_json(i, "proj", "svc")
        for i in (project_level, traversal, absolute, fine)
    ]
    assert found[:3] == [None, None, None]
    result = found[3]
    assert result is not None and result.path == "svc/a.py"


def test_repo_path_rejects_escapes() -> None:
    assert repo_path("", "a/b.py") == "a/b.py"
    assert repo_path("svc", "a.py") == "svc/a.py"
    for bad in ("../x", "/abs", "a/../../x", "a\\b", "x\x00y", ""):
        assert repo_path("", bad) is None


def test_severity_uses_max_impact_then_legacy() -> None:
    both = {
        "key": "k",
        "rule": "r:A",
        "component": "proj:a.py",
        "message": "m",
        "impacts": [
            {"softwareQuality": "SECURITY", "severity": "LOW"},
            {"softwareQuality": "RELIABILITY", "severity": "BLOCKER"},
        ],
    }
    assert issue_from_json(both, "proj", "").severity is Severity.BLOCKER  # type: ignore[union-attr]
    legacy = {
        "key": "k",
        "rule": "r",
        "component": "proj:a.py",
        "message": "m",
        "severity": "CRITICAL",
    }
    assert issue_from_json(legacy, "proj", "").severity is Severity.HIGH  # type: ignore[union-attr]
    unknown = {
        "key": "k",
        "rule": "r",
        "component": "proj:a.py",
        "message": "m",
        "severity": "WAT",
    }
    with pytest.raises(SonarError):
        issue_from_json(unknown, "proj", "")


def test_rule_text_keeps_code_and_is_capped() -> None:
    text = rule_text("<p>Use <b>safe</b> calls.</p><pre>x = 1\n    y()</pre>")
    assert "Use safe calls." in text
    assert "```" in text and "    y()" in text
    long = rule_text("<p>" + "a" * 10_000 + "</p>")
    assert len(long) <= 6000 + len("\n[truncated]")
    assert long.endswith("[truncated]")


def test_rule_is_cached_and_plain_text() -> None:
    fake = FakeSearch([])
    src = source(fake)
    first = src.rule("python:S1")
    second = src.rule("python:S1")
    assert first is second
    assert "Fix x" in first.description
    assert "<" not in first.description
    assert sum(1 for r in fake.requests if r.url.path == "/api/rules/show") == 1


def test_web_listing_refuses_non_json_errors_without_token() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="x")

    client = SonarClient(URL, lambda: TOKEN, 5, transport=httpx.MockTransport(handler))
    with pytest.raises(SonarError) as info:
        WebApiSource(client, sonar_config(), SelectConfig()).search()
    assert TOKEN not in str(info.value)
