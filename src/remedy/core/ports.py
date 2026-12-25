"""Interfaces between the orchestrator and the outside world.

Trust boundary: a ``Workspace`` directory holds untrusted repository content and is
writable by build processes. Nothing privileged may execute code or follow
configuration found there. Git metadata and credentials live outside it.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from remedy.core.models import (
    Attempt,
    CommandResult,
    FixResult,
    Issue,
    IssueGroup,
    PullRequest,
    RuleInfo,
    Usage,
    Verification,
)


class RemedyError(Exception):
    """Base for expected failures. Messages must never contain credentials."""

    @property
    def refused(self) -> bool:
        """The other side understood the request and will refuse it again."""
        return False


class BranchExistsError(RemedyError):
    """Another run already claimed this branch."""


class VerifierUnavailableError(RemedyError):
    """A scan could not run: the scanner or the server failed, which says
    nothing about the change. Twice in a row ends the run."""


class UnmeteredError(RemedyError):
    """The model works but reports no usage: no budget would ever end. Ends the run."""


class SandboxLostError(RemedyError):
    """The sandbox does not answer as it should. No later result can be trusted, so the
    run ends."""


class IssueSource(Protocol):
    """Read side of SonarQube."""

    def search(self) -> Sequence[Issue]:
        """Open issues of the mission's project, already filtered server-side where
        possible. Must raise rather than return a silently truncated list."""
        ...

    def rule(self, key: str) -> RuleInfo: ...


class CommandRunner(Protocol):
    """Runs repository-controlled code. Never sees credentials."""

    def run(
        self,
        command: str,
        *,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> CommandResult:
        """Run a mission-declared shell command at the workspace root. Never raises
        for a failing command; the whole process group is dead on return."""
        ...


@dataclass(frozen=True)
class Change:
    path: str
    status: str
    """added | modified | deleted | symlink (any link or submodule change)"""
    added: int
    removed: int
    executable: bool


class Workspace(Protocol):
    """A checkout whose git metadata is private to the agent."""

    @property
    def root(self) -> Path: ...

    @property
    def base_sha(self) -> str: ...

    def reset(self) -> None:
        """Back to base_sha, untracked files included; ignored files survive so that
        dependency and build caches are reused."""
        ...

    def diff(self) -> str:
        """Unified diff against base_sha, new files included."""
        ...

    def changes(self) -> Sequence[Change]: ...

    def files(self) -> Sequence[str]:
        """Tracked files and new ones that git does not ignore."""
        ...

    def read_base(self, path: str) -> bytes | None: ...

    def is_ignored(self, path: str) -> bool:
        """Untracked and ignored by git: visible to checks, absent from the commit."""
        ...


@dataclass(frozen=True)
class FixRequest:
    group: IssueGroup
    rules: Sequence[RuleInfo]
    workspace: Workspace
    attempt: int
    """1 for the first attempt. The tree is at base at every attempt."""
    feedback: str
    previous_diff: str
    model_id: str | None
    """Decided by the run, which also prices it. None without a model."""
    max_tokens: int
    deadline: float
    """time.monotonic() value after which the fixer must have returned."""
    cancel: threading.Event


class Fixer(Protocol):
    @property
    def name(self) -> str: ...

    def applies(self, group: IssueGroup) -> bool: ...

    def fix(self, request: FixRequest) -> FixResult:
        """Edit the workspace. Report usage even when stopping early."""
        ...


class SonarVerifier(Protocol):
    def prepare(self, *, timeout: float) -> None:
        """Scan base_sha. Called before any model call, so that a broken scanner
        costs no tokens. Raises RemedyError when verification is impossible."""
        ...

    def provable(self, issues: Sequence[Issue]) -> Sequence[Issue]:
        """Those that the scan of base_sha found too. No fix of another one can ever be
        verified: it is fixed already, or this scan does not see it."""
        ...

    def verify(
        self, group: IssueGroup, workspace: Workspace, *, timeout: float
    ) -> Verification:
        """Compare a scan of the tree with a scan of base_sha."""
        ...

    def close(self) -> None:
        """Delete temporary projects or branches. Safe to call twice."""
        ...


class CodeHost(Protocol):
    def base_sha(self) -> str: ...

    def checkout(self, sha: str) -> AbstractContextManager[Workspace]: ...

    def pull_requests(self) -> Sequence[PullRequest]:
        """PRs this agent opened, any state. Only same-repository branches with the
        agent's prefix count: a PR body alone proves nothing."""
        ...

    def branch_exists(self, branch: str) -> bool: ...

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
        """Commit the tree on a new branch and open a PR. The implementation appends
        the machine-readable marker (group id, run id, fingerprints) to the body.

        `approved_diff` is what the policy and the checks saw. The tree is read once
        more here, so raise if it no longer yields the same diff.

        Creating the branch is the lock between concurrent runs: raise
        BranchExistsError if it exists. If the PR cannot be opened, delete the branch
        that this call created."""
        ...

    def load_attempts(self) -> Sequence[Attempt]: ...

    def save_attempts(self, attempts: Sequence[Attempt]) -> None: ...


class Telemetry(Protocol):
    """Keep identifiers in spans and logs; metric labels stay low-cardinality."""

    def span(
        self, name: str, **attributes: str | int | float | bool
    ) -> AbstractContextManager[None]: ...

    def issues(self, outcome: str, count: int = 1) -> None: ...
    def pull_request_opened(self) -> None: ...
    def pull_request_totals(self, totals: Mapping[str, int]) -> None:
        """Current number of the agent's PRs by state: a gauge, not a counter."""
        ...

    def stopped(self, reason: str) -> None: ...
    def usage(self, model: str, usage: Usage) -> None: ...
    def verification(self, stage: str, seconds: float) -> None: ...
    def run_finished(self, ok: bool, seconds: float) -> None: ...
    def flush(self) -> None: ...
