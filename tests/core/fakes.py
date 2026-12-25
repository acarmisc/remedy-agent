from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from remedy.config.models import Mission
from remedy.core.models import (
    Attempt,
    CheckResult,
    CheckStatus,
    CommandResult,
    FixResult,
    Issue,
    IssueGroup,
    PullRequest,
    PullRequestState,
    RuleInfo,
    Severity,
    StopReason,
    Usage,
    Verification,
)
from remedy.core.ports import (
    BranchExistsError,
    Change,
    CommandRunner,
    FixRequest,
    RemedyError,
    Workspace,
)


def mission(**overrides: Any) -> Mission:
    data: dict[str, Any] = {
        "mission": "demo",
        "mode": "propose",
        "sonar": {"url": "https://sonar.example", "project": "demo"},
        "repo": {"slug": "acme/demo"},
        "select": {"rules": {"allow": ["python:*"]}},
        "verify": {"build": ["build"], "test": ["test"]},
        "model": {
            "base_url": "http://llm",
            "default": "small",
            "escalation": "big",
            "prices": {
                "small": {"input": 1, "output": 5},
                "big": {"input": 5, "output": 25},
            },
        },
    }
    for key, value in overrides.items():
        data[key] = {**data.get(key, {}), **value} if isinstance(value, dict) else value
    return Mission.model_validate(data)


def issue(n: int = 1, **overrides: Any) -> Issue:
    data: dict[str, Any] = {
        "key": f"k{n}",
        "rule": "python:S1481",
        "severity": Severity.HIGH,
        "message": f"unused {n}",
        "path": f"app/core/m{n}.py",
        "line": n,
        "line_hash": f"h{n}",
    }
    return Issue(**{**data, **overrides})


class Source:
    def __init__(self, issues: Sequence[Issue]) -> None:
        self.issues = issues

    def search(self) -> Sequence[Issue]:
        return self.issues

    def rule(self, key: str) -> RuleInfo:
        return RuleInfo(key=key, name="Unused variables")


def change(path: str) -> Change:
    return Change(path, "modified", added=1, removed=1, executable=False)


class Tree:
    root = Path("/nowhere")
    base_sha = "abc"

    def __init__(self) -> None:
        self.content = ""

    def reset(self) -> None:
        self.content = ""

    def diff(self) -> str:
        return self.content

    def changes(self) -> Sequence[Change]:
        return [change("app/core/m1.py")] if self.content else []

    def is_ignored(self, path: str) -> bool:
        return False

    def files(self) -> Sequence[str]:
        return sorted(
            p.relative_to(self.root).as_posix()
            for p in Path(self.root).rglob("*")
            if p.is_file()
        )

    def read_base(self, path: str) -> bytes | None:
        return None


class Host:
    def __init__(self, existing: Sequence[PullRequest] = ()) -> None:
        self.existing = list(existing)
        self.tree = Tree()
        self.bodies: list[str] = []
        self.attempts: list[Attempt] = []
        self.branches: set[str] = set()

    def base_sha(self) -> str:
        return "abc"

    @contextmanager
    def checkout(self, sha: str) -> Iterator[Workspace]:
        self.tree.reset()
        yield self.tree

    def pull_requests(self) -> Sequence[PullRequest]:
        return list(self.existing)

    def branch_exists(self, branch: str) -> bool:
        return branch in self.branches

    def propose(
        self,
        workspace: Workspace,
        *,
        group: IssueGroup,
        branch: str,
        title: str,
        body: str,
        commit_message: str,
        approved_diff: str,
    ) -> PullRequest:
        assert workspace.diff() == approved_diff
        if branch in self.branches:
            raise BranchExistsError(branch)
        self.branches.add(branch)
        self.bodies.append(body)
        pr = PullRequest(
            number=len(self.existing) + 1,
            url="u",
            branch=branch,
            state=PullRequestState.OPEN,
            fingerprints=group.fingerprints,
        )
        self.existing.append(pr)
        return pr

    def load_attempts(self) -> Sequence[Attempt]:
        return self.attempts

    def save_attempts(self, attempts: Sequence[Attempt]) -> None:
        self.attempts = list(attempts)


Behaviour = Callable[[FixRequest], FixResult]


def edits(text: str = "fix", tokens: int = 1000, cost: float = 0.01) -> Behaviour:
    def act(request: FixRequest) -> FixResult:
        assert isinstance(request.workspace, Tree)
        request.workspace.content = text
        return FixResult(
            fixer="llm",
            summary="done",
            usage=Usage(input_tokens=tokens, cost_usd=cost),
        )

    return act


def stops(reason: StopReason, tokens: int = 10) -> Behaviour:
    return lambda _r: FixResult(
        fixer="llm", summary="why", usage=Usage(input_tokens=tokens), stop=reason
    )


class ScriptedFixer:
    def __init__(self, *script: Behaviour, name: str = "llm") -> None:
        self.name = name
        self.script = list(script)
        self.requests: list[FixRequest] = []

    def applies(self, group: IssueGroup) -> bool:
        return True

    def fix(self, request: FixRequest) -> FixResult:
        self.requests.append(request)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return step(request)


@dataclass
class Sonar:
    script: list[Verification | Exception] = field(default_factory=list)
    prepare_error: str = ""
    closed: int = 0
    scans: int = 0
    unknown: set[str] = field(default_factory=set)

    def provable(self, issues: Sequence[Issue]) -> Sequence[Issue]:
        return [i for i in issues if i.key not in self.unknown]

    def prepare(self, *, timeout: float) -> None:
        if self.prepare_error:
            raise RemedyError(self.prepare_error)

    def verify(
        self, group: IssueGroup, workspace: Workspace, *, timeout: float
    ) -> Verification:
        self.scans += 1
        step = self.script.pop(0) if self.script else good()
        if isinstance(step, Exception):
            raise step
        return step

    def close(self) -> None:
        self.closed += 1


def good() -> Verification:
    check = CheckResult(name="sonar", status=CheckStatus.PASSED)
    return Verification(checks=(check,), sonar_verified=True)


def bad() -> Verification:
    check = CheckResult(name="sonar", status=CheckStatus.FAILED, detail="still there")
    return Verification(checks=(check,), sonar_verified=True, failure=StopReason.SONAR)


class Runner:
    def run(
        self,
        command: str,
        *,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> CommandResult:
        return CommandResult(command=command, exit_code=0, output="")


class Commands:
    """Fails a named stage from its nth call on. The first call checks the base."""

    def __init__(self, fail: Mapping[str, int] | None = None) -> None:
        self.fail = dict(fail or {})
        self.calls: list[str] = []
        self.after: Callable[[str], None] = lambda _name: None

    def __call__(
        self,
        name: str,
        commands: Sequence[str],
        runner: CommandRunner,
        *,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> CheckResult:
        self.calls.append(name)
        self.after(name)
        if not commands:
            return CheckResult(name=name, status=CheckStatus.SKIPPED)
        failing = self.calls.count(name) >= self.fail.get(name, 10**6)
        return CheckResult(
            name=name,
            status=CheckStatus.FAILED if failing else CheckStatus.PASSED,
            detail=f"{name} broke" if failing else "",
        )


class Quiet:
    def __init__(self) -> None:
        self.stops: list[str] = []
        self.counts: dict[str, int] = {}
        self.totals: Mapping[str, int] = {}

    @contextmanager
    def span(self, name: str, **attributes: str | int | float | bool) -> Iterator[None]:
        yield

    def issues(self, outcome: str, count: int = 1) -> None:
        self.counts[outcome] = self.counts.get(outcome, 0) + count

    def pull_request_opened(self) -> None: ...
    def pull_request_totals(self, totals: Mapping[str, int]) -> None:
        self.totals = totals

    def stopped(self, reason: str) -> None:
        self.stops.append(reason)

    def usage(self, model: str, usage: Usage) -> None: ...
    def verification(self, stage: str, seconds: float) -> None: ...
    def run_finished(self, ok: bool, seconds: float) -> None: ...
    def flush(self) -> None: ...
