"""Issues and rules read through the official SonarQube MCP server.

The server is reached over streamable HTTP with the Bearer token in the header.
Its response shapes are not documented publicly, so this adapter accepts only the
shapes it can check and raises on anything else. Pages are counted and checked
against paging.total when the server reports it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from remedy.config.models import SelectConfig, SonarConfig
from remedy.core.models import Issue, RuleInfo
from remedy.core.ports import RemedyError
from remedy.sources.client import SonarError
from remedy.sources.web_api import issue_from_json, rule_text, severity_of

PAGE_SIZE = 100
MAX_PAGES = 100  # 10000 issues, the same cap as the Web API
STATUSES = ["OPEN", "CONFIRMED"]
RULE_TEXT_LIMIT = 6000

T = TypeVar("T")


class McpError(RemedyError):
    """The MCP server failed or answered in an unexpected shape. No secrets."""


class McpSource:
    """Implements IssueSource over the SonarQube MCP server."""

    def __init__(
        self,
        sonar: SonarConfig,
        select: SelectConfig,
        token_provider: Callable[[], str],
        *,
        mcp_url: str | None = None,
    ) -> None:
        del select  # Filtering happens in the orchestrator; the server call is broad.
        self._sonar = sonar
        self._token_provider = token_provider
        self._url = mcp_url or sonar.mcp_url or f"{sonar.url.rstrip('/')}/mcp"
        self._timeout = sonar.timeout_seconds
        self._rules: dict[str, RuleInfo] = {}

    # --- IssueSource -------------------------------------------------------

    def search(self) -> list[Issue]:
        raws = self._run(self._search_all)
        issues: list[Issue] = []
        project = self._sonar.project
        for raw in raws:
            component = str(raw.get("component", ""))
            if component == project:
                continue  # project-level, no file
            if not component.startswith(project + ":"):
                raise McpError("MCP issue belongs to another component")
            issue = issue_from_json(raw, project, self._sonar.path_prefix)
            if issue is not None:
                issues.append(issue)
        return issues

    def rule(self, key: str) -> RuleInfo:
        cached = self._rules.get(key)
        if cached is not None:
            return cached
        payload = self._run(lambda c: self._call(c, "show_rule", {"key": key}))
        rule = _rule_object(payload)
        html = _rule_html(rule)
        info = RuleInfo(
            key=key,
            name=str(rule.get("name", key)),
            language=str(rule.get("lang", rule.get("language", ""))),
            description=rule_text(html)[:RULE_TEXT_LIMIT],
        )
        self._rules[key] = info
        return info

    # --- MCP calls ---------------------------------------------------------

    async def _search_all(self, client: Client) -> list[dict[str, Any]]:
        collected: dict[str, dict[str, Any]] = {}
        expected: int | None = None
        for page in range(1, MAX_PAGES + 1):
            args: dict[str, Any] = {
                "projectKeys": [self._sonar.project],
                "issueStatuses": STATUSES,
                "pageIndex": page,
                "pageSize": PAGE_SIZE,
            }
            if self._sonar.branch:
                args["branch"] = self._sonar.branch
            payload = await self._call(client, "search_sonar_issues_in_projects", args)
            items = _issue_list(payload)
            total = _reported_total(payload)
            if total is not None:
                if expected is not None and total != expected:
                    raise McpError("MCP issue total changed while paging")
                expected = total
            for item in items:
                key = str(item.get("key", ""))
                if not key:
                    raise McpError("MCP issue without a key")
                collected[key] = item
            if expected is not None:
                if len(collected) >= expected or not items:
                    break
            elif len(items) < PAGE_SIZE:
                break
        else:
            raise McpError("MCP issue listing exceeds the cap; refusing a partial list")
        if expected is not None and len(collected) != expected:
            raise McpError("MCP issue listing does not match the reported total")
        return list(collected.values())

    async def _call(
        self, client: Client, name: str, arguments: Mapping[str, Any]
    ) -> Any:
        try:
            result = await asyncio.wait_for(
                client.call_tool(name, dict(arguments)), timeout=self._timeout
            )
        except Exception as exc:
            raise McpError(f"MCP tool {name} failed ({type(exc).__name__})") from None
        if result.is_error:
            raise McpError(f"MCP tool {name} returned an error")
        if isinstance(result.structured_content, dict):
            return result.structured_content
        return _json_from_text(result, name)

    def _run(self, make: Callable[[Client], Awaitable[T]]) -> T:
        """Sync facade. The loop runs in a worker thread, so a caller that already
        has a running loop is also safe."""

        async def session() -> T:
            token = self._token_provider()
            http = httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"},
                timeout=httpx2.Timeout(self._timeout),
                follow_redirects=False,
            )
            try:
                async with (
                    http,
                    Client(
                        streamable_http_client(self._url, http_client=http)
                    ) as client,
                ):
                    return await make(client)
            except McpError:
                raise
            except Exception as exc:
                raise McpError(f"MCP session failed ({type(exc).__name__})") from None

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, session()).result()


def _json_from_text(result: Any, name: str) -> Any:
    texts = [
        str(block.text)
        for block in result.content
        if getattr(block, "type", None) == "text"
    ]
    if not texts:
        raise McpError(f"MCP tool {name} returned no parsable content")
    try:
        return json.loads("".join(texts))
    except ValueError:
        raise McpError(f"MCP tool {name} returned text that is not JSON") from None


def _issue_list(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("issues"), list):
        raise McpError("MCP issue response has no issues list")
    issues = payload["issues"]
    if not all(isinstance(i, dict) for i in issues):
        raise McpError("MCP issue response contains a non-object")
    for issue in issues:
        for field in ("key", "rule", "component", "message"):
            if field not in issue:
                raise McpError(f"MCP issue lacks {field}")
        try:
            severity_of(issue)
        except SonarError:
            raise McpError("MCP issue has an unknown severity") from None
    return list(issues)


def _reported_total(payload: Any) -> int | None:
    paging = payload.get("paging") if isinstance(payload, dict) else None
    if isinstance(paging, dict) and isinstance(paging.get("total"), int):
        return int(paging["total"])
    return None


def _rule_object(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict) and isinstance(payload.get("rule"), dict):
        rule: dict[str, Any] = payload["rule"]
        return rule
    if isinstance(payload, dict) and ("name" in payload or "htmlDesc" in payload):
        return payload
    raise McpError("MCP rule response has an unexpected shape")


def _rule_html(rule: Mapping[str, Any]) -> str:
    sections = rule.get("descriptionSections")
    if isinstance(sections, list) and sections:
        return "\n".join(
            str(s.get("content", "")) for s in sections if isinstance(s, dict)
        )
    html = rule.get("htmlDesc", rule.get("description"))
    if not isinstance(html, str):
        raise McpError("MCP rule response has no description")
    return html
