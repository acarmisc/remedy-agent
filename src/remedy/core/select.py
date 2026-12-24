"""Which issues to work on, and how to split them into pull requests."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from remedy.config.models import GroupConfig, Mission, RuleFilter
from remedy.core.models import (
    SEVERITY_ORDER,
    Attempt,
    Issue,
    IssueGroup,
    PullRequest,
    PullRequestState,
    SkippedIssue,
)

GlobMatch = Callable[[str, Iterable[str]], bool]


def fingerprint(issue: Issue) -> str:
    """Survives moved lines and new Sonar keys; changes when the code changes."""
    parts = (issue.rule, issue.path, issue.line_hash, issue.message)
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def rule_allowed(rule: str, rules: RuleFilter) -> bool:
    return _listed(rule, rules.allow) and not _listed(rule, rules.deny)


def _listed(rule: str, patterns: Sequence[str]) -> bool:
    repository = rule.split(":", 1)[0]
    return any(p in (rule, f"{repository}:*") for p in patterns)


def known_issues(
    pull_requests: Sequence[PullRequest],
    attempts: Sequence[Attempt],
    mission: Mission,
    now: datetime,
) -> dict[str, str]:
    """Fingerprints to leave alone, with the reason."""
    known: dict[str, str] = {}
    delivery = mission.delivery
    retry_before = now - timedelta(days=delivery.retry_after_days)
    for attempt in attempts:
        if attempt.count >= delivery.max_failures:
            known[attempt.fingerprint] = f"failed {attempt.count} times"
        elif attempt.last_at > retry_before:
            known[attempt.fingerprint] = "failed recently"
    merged_after = now - timedelta(days=delivery.merged_cooldown_days)
    for pr in pull_requests:
        if pr.state is PullRequestState.OPEN:
            reason = f"open pull request #{pr.number}"
        elif pr.state is PullRequestState.CLOSED:
            reason = f"pull request #{pr.number} was closed without merging"
        elif pr.closed_at is None or pr.closed_at > merged_after:
            reason = f"pull request #{pr.number} was merged recently"
        else:
            continue
        known.update(dict.fromkeys(pr.fingerprints, reason))
    return known


def select(
    issues: Sequence[Issue],
    mission: Mission,
    known: dict[str, str],
    matches: GlobMatch,
) -> tuple[list[Issue], list[SkippedIssue]]:
    selected: list[Issue] = []
    skipped: list[SkippedIssue] = []
    for issue in sorted(issues, key=_priority):
        reason = _skip_reason(issue, mission, known, matches)
        if reason is None and len(selected) >= mission.select.max_issues_per_run:
            reason = "over max_issues_per_run"
        if reason is None:
            selected.append(issue)
        else:
            skipped.append(
                SkippedIssue(
                    key=issue.key, rule=issue.rule, path=issue.path, reason=reason
                )
            )
    return selected, skipped


def _priority(issue: Issue) -> tuple[int, str, str, int, str]:
    return (
        SEVERITY_ORDER[issue.severity],
        issue.rule,
        issue.path,
        issue.line or 0,
        issue.key,
    )


def _skip_reason(
    issue: Issue, mission: Mission, known: dict[str, str], matches: GlobMatch
) -> str | None:
    config = mission.select
    if issue.severity not in config.severities:
        return "severity not selected"
    if not rule_allowed(issue.rule, config.rules):
        return "rule not allowed"
    if not matches(issue.path, config.paths.allow) or matches(
        issue.path, config.paths.deny
    ):
        return "path not allowed"
    return known.get(fingerprint(issue))


def group(issues: Sequence[Issue], config: GroupConfig) -> list[IssueGroup]:
    """Split in priority order. An issue whose flow crosses files stands alone: its
    fix is rarely local and must not hold back the simple ones."""
    buckets: dict[tuple[str, ...], list[Issue]] = {}
    for issue in issues:
        crosses_files = any(p != issue.path for p in issue.flow_paths)
        key = ("flow", issue.key) if crosses_files else _bucket(issue, config)
        buckets.setdefault(key, []).append(issue)
    size = config.max_issues_per_pr
    return [
        _make_group(members[i : i + size])
        for members in buckets.values()
        for i in range(0, len(members), size)
    ]


def _bucket(issue: Issue, config: GroupConfig) -> tuple[str, ...]:
    if config.by == "rule":
        return (issue.rule,)
    if config.by == "file":
        return (issue.path,)
    module = PurePosixPath(issue.path).parent.parts[: config.module_depth]
    return (issue.rule, "/".join(module))


def _make_group(issues: Sequence[Issue]) -> IssueGroup:
    prints = tuple(sorted({fingerprint(i) for i in issues}))
    digest = hashlib.sha256("\0".join(prints).encode()).hexdigest()[:12]
    return IssueGroup(id=digest, issues=tuple(issues), fingerprints=prints)
