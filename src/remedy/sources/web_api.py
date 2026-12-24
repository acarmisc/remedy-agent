"""Issues and rules read through the SonarQube Web API.

Listing never returns a partial result silently. SonarQube caps a query at 10000
results, so larger sets are split and every split is checked against the reported
total. Pagination that drifts while it is read is retried once, then refused.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping, Sequence
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any

from remedy.config.models import SelectConfig, SonarConfig
from remedy.core.models import SEVERITY_ORDER, Issue, RuleInfo, Severity
from remedy.sources.client import SonarClient, SonarError

log = logging.getLogger(__name__)

PAGE_SIZE = 500
MAX_RESULTS = 10_000
RULE_TEXT_LIMIT = 6000
STATUSES = "OPEN,CONFIRMED"
ALL_SEVERITIES = tuple(Severity)

# Legacy severities, used only when an issue has no impacts.
LEGACY_SEVERITY: dict[str, Severity] = {
    "BLOCKER": Severity.BLOCKER,
    "CRITICAL": Severity.HIGH,
    "MAJOR": Severity.MEDIUM,
    "MINOR": Severity.LOW,
    "INFO": Severity.INFO,
}

_BLOCK_TAGS = frozenset(
    {"p", "li", "br", "div", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}
)


def repo_path(path_prefix: str, relative: str) -> str | None:
    """Repository path of a file that a Sonar project reports, or None if unsafe."""
    if not relative or "\x00" in relative or "\\" in relative:
        return None
    rel = PurePosixPath(relative)
    if rel.is_absolute() or any(part == ".." for part in rel.parts):
        return None
    full = PurePosixPath(path_prefix) / rel if path_prefix else rel
    if full.is_absolute() or any(part == ".." for part in full.parts):
        return None
    text = full.as_posix()
    return text if text not in ("", ".") else None


def severity_of(raw: Mapping[str, Any]) -> Severity:
    """Most severe impact, else the legacy severity. Unknown values are an error."""
    impacts = raw.get("impacts")
    if isinstance(impacts, list) and impacts:
        values: list[Severity] = []
        for impact in impacts:
            if not isinstance(impact, dict):
                raise SonarError("issue impact has an unexpected shape")
            try:
                values.append(Severity(str(impact.get("severity"))))
            except ValueError:
                raise SonarError("issue has an unknown impact severity") from None
        return min(values, key=lambda s: SEVERITY_ORDER[s])
    legacy = LEGACY_SEVERITY.get(str(raw.get("severity")))
    if legacy is None:
        raise SonarError("issue has no known severity")
    return legacy


def _qualities(raw: Mapping[str, Any]) -> tuple[str, ...]:
    impacts = raw.get("impacts")
    if not isinstance(impacts, list):
        return ()
    found = {
        str(i["softwareQuality"])
        for i in impacts
        if isinstance(i, dict) and "softwareQuality" in i
    }
    return tuple(sorted(found))


def issue_from_json(
    raw: Mapping[str, Any], project: str, path_prefix: str
) -> Issue | None:
    """Map one issue. None when it is project-level or its file is outside the
    repository, because such an issue cannot be fixed or verified."""
    component = str(raw.get("component", ""))
    if not component.startswith(project + ":"):
        return None
    path = repo_path(path_prefix, component[len(project) + 1 :])
    if path is None:
        log.warning("dropped issue with an unsafe component path")
        return None

    text_range = raw.get("textRange")
    line = end_line = None
    if isinstance(text_range, dict):
        if isinstance(text_range.get("startLine"), int):
            line = text_range["startLine"]
        if isinstance(text_range.get("endLine"), int):
            end_line = text_range["endLine"]

    flow_paths: set[str] = set()
    for flow in raw.get("flows") or []:
        for location in (flow or {}).get("locations") or []:
            comp = str((location or {}).get("component", ""))
            if comp.startswith(project + ":"):
                mapped = repo_path(path_prefix, comp[len(project) + 1 :])
                if mapped is not None:
                    flow_paths.add(mapped)

    return Issue(
        key=str(raw["key"]),
        rule=str(raw["rule"]),
        severity=severity_of(raw),
        message=str(raw.get("message", "")),
        path=path,
        line=line,
        end_line=end_line,
        line_hash=str(raw.get("hash", "") or ""),
        qualities=_qualities(raw),
        flow_paths=tuple(sorted(flow_paths)),
    )


def rule_text(html: str) -> str:
    """Plain text of a rule description. Code blocks keep their line breaks."""
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    lines = [line.rstrip() for line in text.splitlines()]
    collapsed: list[str] = []
    for line in lines:
        if line or (collapsed and collapsed[-1]):
            collapsed.append(line)
    result = "\n".join(collapsed).strip()
    if len(result) > RULE_TEXT_LIMIT:
        result = result[:RULE_TEXT_LIMIT].rstrip() + "\n[truncated]"
    return result


class _HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._pre = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "pre":
            self._pre += 1
            self.parts.append("\n```\n")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "pre" and self._pre:
            self._pre -= 1
            self.parts.append("\n```\n")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._pre:
            self.parts.append(data)
        else:
            self.parts.append(re.sub(r"\s+", " ", data))


class WebApiSource:
    """Reads issues of one Sonar project. Implements IssueSource.

    With `unfiltered=True` no severity or rule filter is sent. The verifier uses that
    for the fresh scan, where a new issue of any kind counts.
    """

    def __init__(
        self,
        client: SonarClient,
        sonar: SonarConfig,
        select: SelectConfig,
        *,
        unfiltered: bool = False,
    ) -> None:
        self._client = client
        self._sonar = sonar
        self._select = select
        self._unfiltered = unfiltered
        self._rules: dict[str, RuleInfo] = {}

    # --- IssueSource -------------------------------------------------------

    def search(self) -> Sequence[Issue]:
        base = self._base_params()
        raws = self._collect_checked(base)
        issues: list[Issue] = []
        for raw in raws:
            issue = issue_from_json(raw, self._sonar.project, self._sonar.path_prefix)
            if issue is not None:
                issues.append(issue)
        return issues

    def rule(self, key: str) -> RuleInfo:
        cached = self._rules.get(key)
        if cached is not None:
            return cached
        data = self._client.get("/api/rules/show", {"key": key})
        rule = data.get("rule") if isinstance(data, dict) else None
        if not isinstance(rule, dict):
            raise SonarError("rule response has an unexpected shape", endpoint="rules")
        sections = rule.get("descriptionSections")
        if isinstance(sections, list) and sections:
            html = "\n".join(
                str(s.get("content", "")) for s in sections if isinstance(s, dict)
            )
        else:
            html = str(rule.get("htmlDesc", ""))
        info = RuleInfo(
            key=key,
            name=str(rule.get("name", key)),
            language=str(rule.get("lang", "")),
            description=rule_text(html),
        )
        self._rules[key] = info
        return info

    # --- listing -----------------------------------------------------------

    def _base_params(self) -> dict[str, str]:
        params: dict[str, str] = {
            "components": self._sonar.project,
            "issueStatuses": STATUSES,
        }
        if self._sonar.branch:
            params["branch"] = self._sonar.branch
        if not self._unfiltered:
            params["impactSeverities"] = ",".join(self._select.severities)
            allow = self._select.rules.allow
            if allow and not any("*" in rule for rule in allow):
                params["rules"] = ",".join(allow)
        return params

    def _collect_checked(self, base: Mapping[str, str]) -> list[dict[str, Any]]:
        """Retry once when the listing does not add up to the reported total."""
        for _ in range(2):
            total = self._total(base)
            raws = self._collect(base, total)
            unique = {str(r.get("key")): r for r in raws}
            if len(unique) == total:
                return list(unique.values())
            log.warning("issue listing drifted; retrying once")
        raise SonarError("issue listing did not stabilise; refusing a partial list")

    def _collect(self, base: Mapping[str, str], total: int) -> list[dict[str, Any]]:
        if total <= MAX_RESULTS:
            return self._leaf(base)
        requested = base.get("impactSeverities", ",".join(ALL_SEVERITIES)).split(",")
        if len(requested) > 1:
            out: list[dict[str, Any]] = []
            for severity in requested:
                sub = {**base, "impactSeverities": severity}
                out.extend(self._collect(sub, self._total(sub)))
            return out
        return self._partition_by_rule(base)

    def _partition_by_rule(self, base: Mapping[str, str]) -> list[dict[str, Any]]:
        data = self._get("/api/issues/search", {**base, "ps": 1, "facets": "rules"})
        rules = _rule_facet(data)
        if rules is None:
            raise SonarError("issue count exceeds the Sonar cap and has no rule facet")
        out: list[dict[str, Any]] = []
        for rule_key, count in rules:
            if count > MAX_RESULTS:
                raise SonarError("a single rule has more issues than the Sonar cap")
            out.extend(self._leaf({**base, "rules": rule_key}))
        return out

    def _total(self, params: Mapping[str, str]) -> int:
        data = self._get("/api/issues/search", {**params, "ps": 1})
        return _total_of(data)

    def _leaf(self, params: Mapping[str, str]) -> list[dict[str, Any]]:
        """A query whose result fits the cap. Checked against its own total."""
        for _ in range(2):
            first = self._get("/api/issues/search", {**params, "ps": PAGE_SIZE, "p": 1})
            total = _total_of(first)
            if total > MAX_RESULTS:
                raise SonarError("query exceeds the Sonar cap")
            collected: dict[str, dict[str, Any]] = {}
            drift = False
            page_data: Any = first
            pages = math.ceil(total / PAGE_SIZE)
            for page in range(1, pages + 1):
                if page > 1:
                    page_data = self._get(
                        "/api/issues/search",
                        {**params, "ps": PAGE_SIZE, "p": page},
                    )
                if _total_of(page_data) != total:
                    drift = True
                    break
                page_issues = _issues_of(page_data)
                if not page_issues and page < pages:
                    drift = True
                    break
                for raw in page_issues:
                    collected[str(raw.get("key"))] = raw
            if not drift and len(collected) == total:
                return list(collected.values())
            log.warning("issue page listing drifted; retrying once")
        raise SonarError("issue listing did not stabilise; refusing a partial list")

    def _get(self, endpoint: str, params: Mapping[str, str | int]) -> dict[str, Any]:
        data = self._client.get(endpoint, params)
        if not isinstance(data, dict):
            raise SonarError("unexpected response shape", endpoint=endpoint)
        return data


def _total_of(data: Mapping[str, Any]) -> int:
    paging = data.get("paging")
    if not isinstance(paging, dict) or not isinstance(paging.get("total"), int):
        raise SonarError("response has no paging.total")
    total = int(paging["total"])
    if total < 0:
        raise SonarError("negative paging.total")
    return total


def _issues_of(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues = data.get("issues")
    if not isinstance(issues, list):
        raise SonarError("response has no issues list")
    return [i for i in issues if isinstance(i, dict) and "key" in i]


def _rule_facet(data: Mapping[str, Any]) -> list[tuple[str, int]] | None:
    """Rule counts from the facet. None if the facet is missing or does not add up
    to the total, which means the list was truncated."""
    facets = data.get("facets")
    if not isinstance(facets, list):
        return None
    for facet in facets:
        if isinstance(facet, dict) and facet.get("property") == "rules":
            values = facet.get("values")
            if not isinstance(values, list):
                return None
            pairs = [(str(v["val"]), int(v["count"])) for v in values]
            if sum(c for _, c in pairs) != _total_of(data):
                return None
            return pairs
    return None
