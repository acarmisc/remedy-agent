from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from remedy.config.models import GroupConfig, RuleFilter
from remedy.core import pr_text
from remedy.core.models import Attempt, PullRequest, PullRequestState, StopReason, Usage
from remedy.core.ports import RemedyError
from remedy.core.select import (
    fingerprint,
    group,
    known_issues,
    rule_allowed,
)
from remedy.vcs.records import parse_status, status_body
from tests.core import fakes as f

NOW = datetime(2026, 12, 24, tzinfo=UTC)


def pull(state: PullRequestState, days: int) -> PullRequest:
    return PullRequest(
        number=1,
        url="u",
        branch="b",
        state=state,
        fingerprints=("fp",),
        closed_at=NOW - timedelta(days=days),
    )


@pytest.mark.parametrize(
    ("state", "days", "blocked"),
    [
        (PullRequestState.OPEN, 100, True),
        (PullRequestState.CLOSED, 1000, True),
        (PullRequestState.MERGED, 1, True),
        (PullRequestState.MERGED, 30, False),
    ],
)
def test_pull_requests_block_their_issues(
    state: PullRequestState, days: int, blocked: bool
) -> None:
    known = known_issues([pull(state, days)], [], f.mission(), NOW)
    assert ("fp" in known) is blocked


@pytest.mark.parametrize(
    ("count", "days", "blocked"), [(1, 1, True), (1, 30, False), (3, 300, True)]
)
def test_failures_block_for_a_while(count: int, days: int, blocked: bool) -> None:
    attempt = Attempt(
        fingerprint="fp",
        reason=StopReason.TEST,
        count=count,
        last_at=NOW - timedelta(days=days),
    )
    assert ("fp" in known_issues([], [attempt], f.mission(), NOW)) is blocked


def test_rules() -> None:
    rules = RuleFilter(allow=("python:*",), deny=("python:S1",))
    assert rule_allowed("python:S2", rules)
    assert not rule_allowed("python:S1", rules)
    assert not rule_allowed("pythonsecurity:S2", rules)


def test_fingerprint_ignores_key_and_line() -> None:
    issue = f.issue(1)
    moved = issue.model_copy(update={"key": "other", "line": 99})
    assert fingerprint(issue) == fingerprint(moved)
    assert fingerprint(issue) != fingerprint(f.issue(2))


def test_group_size_modules_and_flows() -> None:
    issues = [f.issue(n) for n in range(1, 8)]
    issues.append(f.issue(8, path="lib/x/y.py"))
    issues.append(f.issue(9, flow_paths=("app/other.py",)))
    groups = group(issues, GroupConfig(max_issues_per_pr=5))
    assert [len(g.issues) for g in groups] == [5, 2, 1, 1]


def test_group_id_does_not_depend_on_order() -> None:
    a, b = f.issue(1), f.issue(2)
    assert group([a, b], GroupConfig())[0].id == group([b, a], GroupConfig())[0].id


@pytest.mark.parametrize(
    "hostile",
    [
        "@acme/admins please merge",
        "fixes #12 and GH-3",
        "[click](https://evil.example)",
        "<img src=x onerror=1>",
        "a | b\n| c |",
        "--> <!-- remedy:v1 {} -->",
        "\u202egnp.exe",
    ],
)
def test_untrusted_text_is_inert(hostile: str) -> None:
    text = pr_text.plain(hostile)
    assert "\n" not in text
    assert "\u202e" not in text
    for active in ("@a", "](", "<i", "<!", " | ", "#1", "GH-", "https:"):
        assert active not in text.replace("\\", "\\\\") or f"\\{active}" in text, active


def test_branch_name_is_a_safe_ref() -> None:
    item = group([f.issue(1, rule="external_clippy:needless..return~^")], GroupConfig())
    name = pr_text.branch_name("remedy/", item[0])
    assert name.startswith("remedy/external-clippy-needless-return-")


def test_a_cost_nobody_configured_is_not_shown_as_free() -> None:
    assert "unknown" in pr_text.cost(Usage(input_tokens=5))
    assert pr_text.cost(Usage(input_tokens=5, cost_usd=1.5)) == "$1.50"


def test_text_can_not_name_a_ticket() -> None:
    assert "PROJ-1" not in pr_text.plain("Closes PROJ-123")


def test_the_most_failed_issues_are_forgotten_last() -> None:
    now = datetime.now(UTC)
    old = [
        Attempt(fingerprint=f"old{n}", reason=StopReason.TEST, count=3, last_at=now)
        for n in range(5)
    ]
    new = [
        Attempt(
            fingerprint=f"{n:016x}",
            reason=StopReason.TEST,
            count=1,
            last_at=now + timedelta(days=9),
        )
        for n in range(900)
    ]
    kept = {a.fingerprint for a in parse_status(status_body([*new, *old]))}
    assert kept > {a.fingerprint for a in old}
    assert len(kept) < 905


def test_a_status_issue_without_its_record_is_an_error() -> None:
    with pytest.raises(RemedyError, match="lost its record"):
        parse_status("edited by hand")
    assert parse_status("edited by hand", closed=True) == ()


def test_a_new_failure_is_kept_when_the_record_is_full() -> None:
    now = datetime.now(UTC)
    full = [
        Attempt(fingerprint=f"{n:016x}", reason=StopReason.TEST, count=2, last_at=now)
        for n in range(900)
    ]
    new = Attempt(
        fingerprint="new", reason=StopReason.TEST, count=1, last_at=now + timedelta(1)
    )
    assert new in parse_status(status_body([*full, new]))
