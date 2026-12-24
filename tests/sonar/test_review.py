"""Defects found in review; each of these failed before its fix."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult, TextContent

from remedy.config.models import SelectConfig, SonarConfig
from remedy.core.models import Issue, Severity
from remedy.sources.client import SonarClient
from remedy.sources.mcp import McpError, McpSource
from remedy.sources.web_api import WebApiSource
from remedy.verify.scanner import _read_task_id
from remedy.verify.tracking import compare_detailed

COUNTS = {"BLOCKER": 4000, "HIGH": 4000, "MEDIUM": 4000, "LOW": 4000, "INFO": 0}
SONAR = SonarConfig(url="https://sonar", project="p")


def _search(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    asked = params.get("impactSeverities")
    names = asked.split(",") if asked else list(COUNTS)
    size, page = int(params["ps"]), int(params.get("p", 1))
    keys = [f"{n}-{i}" for n in names for i in range(COUNTS[n])]
    issues = [
        {
            "key": key,
            "rule": "python:S1",
            "component": "p:a.py",
            "impacts": [{"softwareQuality": "SECURITY", "severity": key.split("-")[0]}],
        }
        for key in keys[(page - 1) * size : page * size]
    ]
    body = {"paging": {"total": len(keys)}, "issues": issues}
    return httpx.Response(200, json=body)


def compare(
    target: Sequence[Issue], before: Sequence[Issue], after: Sequence[Issue]
) -> tuple[tuple[Issue, ...], tuple[Issue, ...], tuple[Issue, ...]]:
    r = compare_detailed(target, before, after)
    return r.resolved, r.remaining, r.introduced


@pytest.mark.parametrize(("unfiltered", "expected"), [(False, 12_000), (True, 16_000)])
def test_more_issues_than_one_query_can_return(unfiltered: bool, expected: int) -> None:
    client = SonarClient(
        "https://sonar", lambda: "t", 5, transport=httpx.MockTransport(_search)
    )
    source = WebApiSource(client, SONAR, SelectConfig(), unfiltered=unfiltered)
    assert len(source.search()) == expected


class _Client:
    def __init__(self, result: CallToolResult) -> None:
        self.result = result

    async def call_tool(self, _name: str, _arguments: Any) -> CallToolResult:
        return self.result


def _call(result: CallToolResult) -> Any:
    import anyio

    source = McpSource(SONAR, SelectConfig(), lambda: "t")
    client: Any = _Client(result)
    return anyio.run(source._call, client, "show_rule", {})


def test_mcp_tool_errors_are_not_ignored() -> None:
    text = TextContent(type="text", text='{"issues": []}')
    with pytest.raises(McpError):
        _call(CallToolResult(content=[text], is_error=True))


def test_mcp_structured_content_is_read() -> None:
    result = CallToolResult(content=[], structured_content={"issues": []})
    assert _call(result) == {"issues": []}


def test_public_server_url_may_differ(tmp_path: Path) -> None:
    report = tmp_path / "report-task.txt"
    report.write_text("projectKey=p\nserverUrl=https://public\nceTaskId=abc\n")
    assert _read_task_id(report, project_key="p") == "abc"


def _issue(key: str, line: int) -> Issue:
    return Issue(
        key=key,
        rule="r:1",
        severity=Severity.HIGH,
        message="same",
        path="a.py",
        line=line,
        line_hash="same",
    )


def test_the_right_twin_is_reported_as_fixed() -> None:
    before = [_issue("b1", 10), _issue("b2", 20)]
    resolved, remaining, introduced = compare([_issue("t", 20)], before, before[:1])
    assert [i.key for i in resolved] == ["t"]
    assert (remaining, introduced) == ((), ())
