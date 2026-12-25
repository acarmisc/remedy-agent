"""Shared vocabulary. Every other package depends on this module, never the reverse."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Severity(StrEnum):
    BLOCKER = "BLOCKER"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"


SEVERITY_ORDER: dict[Severity, int] = {s: i for i, s in enumerate(Severity)}


class Issue(Frozen):
    key: str
    rule: str
    severity: Severity
    message: str
    path: str = Field(description="Path relative to the repository root, POSIX")
    line: int | None = None
    end_line: int | None = None
    line_hash: str = Field(default="", description="Sonar `hash` of the line")
    qualities: tuple[str, ...] = ()
    flow_paths: tuple[str, ...] = Field(
        default=(), description="Files touched by secondary locations or flows"
    )


class RuleInfo(Frozen):
    key: str
    name: str
    language: str = ""
    description: str = Field(default="", description="Plain text, HTML removed")


class IssueGroup(Frozen):
    id: str = Field(description="12 hex characters, stable for the same issues")
    issues: tuple[Issue, ...]
    fingerprints: tuple[str, ...]

    @property
    def rules(self) -> tuple[str, ...]:
        return tuple(sorted({i.rule for i in self.issues}))

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(sorted({i.path for i in self.issues}))


class Usage(Frozen):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    turns: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            **{k: getattr(self, k) + getattr(other, k) for k in Usage.model_fields}
        )

    @property
    def total_tokens(self) -> int:
        """Everything the provider processed: input, output and both cache kinds."""
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )


class CommandResult(Frozen):
    command: str
    exit_code: int
    output: str = Field(description="stdout and stderr interleaved, size-capped")
    duration_seconds: float = 0.0
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class StopReason(StrEnum):
    """Why a group did not end in a pull request, or why a run ended early."""

    POLICY = "policy"
    BUILD = "build"
    TEST = "test"
    SONAR = "sonar"
    NO_CHANGE = "no_change"
    DECLINED = "declined"
    STUCK = "stuck"
    TOKEN_BUDGET = "token_budget"  # noqa: S105
    COST_BUDGET = "cost_budget"
    TIME_BUDGET = "time_budget"
    PR_CAP = "pr_cap"
    ALREADY_CLAIMED = "already_claimed"
    CANCELLED = "cancelled"
    ERROR = "error"


class FixResult(Frozen):
    """What a fixer did to the working tree. The tree itself holds the change."""

    fixer: str
    summary: str = ""
    usage: Usage = Usage()
    stop: StopReason | None = Field(
        default=None, description="None when the fixer finished normally"
    )


class CheckStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


class CheckResult(Frozen):
    name: str
    status: CheckStatus
    detail: str = Field(default="", description="Shown to the model and in the PR")
    duration_seconds: float = 0.0


class Verification(Frozen):
    checks: tuple[CheckResult, ...] = ()
    resolved: tuple[str, ...] = Field(default=(), description="Issue keys now gone")
    remaining: tuple[str, ...] = Field(default=(), description="Target keys still open")
    introduced: tuple[str, ...] = Field(
        default=(), description="New issues as 'rule path:line message'"
    )
    sonar_verified: bool = False
    failure: StopReason | None = None

    @property
    def ok(self) -> bool:
        return self.failure is None

    @property
    def feedback(self) -> str:
        """What the next attempt needs to know."""
        return "\n\n".join(
            f"[{c.name}] {c.detail}"
            for c in self.checks
            if c.status is CheckStatus.FAILED
        )


class PullRequestState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


class PullRequest(Frozen):
    number: int
    url: str
    branch: str
    state: PullRequestState
    fingerprints: tuple[str, ...] = ()
    group_id: str = ""
    run_id: str = ""
    closed_at: datetime | None = None


class Attempt(Frozen):
    """One failed group, remembered so the next run does not repeat it at once."""

    fingerprint: str
    reason: StopReason
    count: int = 1
    last_at: datetime


class GroupOutcome(Frozen):
    group: IssueGroup
    status: str = Field(description="proposed | failed | skipped")
    reason: StopReason | None = None
    detail: str = ""
    attempts: int = 0
    usage: Usage = Usage()
    verification: Verification | None = None
    pull_request: PullRequest | None = None


class SkippedIssue(Frozen):
    key: str
    rule: str
    path: str
    reason: str


class RunResult(Frozen):
    run_id: str
    mission: str
    mode: str
    base_sha: str = ""
    started_at: datetime
    finished_at: datetime
    selected: int = 0
    skipped: tuple[SkippedIssue, ...] = ()
    groups: tuple[IssueGroup, ...] = ()
    outcomes: tuple[GroupOutcome, ...] = ()
    usage: Usage = Usage()
    stop: StopReason | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        """The run did its job. A group that could not be fixed is not a failure, but
        one that hit an error, such as a refused pull request, is."""
        broken = {StopReason.ERROR, StopReason.CANCELLED}
        reasons = {self.stop, *(o.reason for o in self.outcomes)}
        used_up = self.stop in {
            StopReason.TIME_BUDGET,
            StopReason.COST_BUDGET,
            StopReason.TOKEN_BUDGET,
        }
        # Otherwise a budget that is too small for one issue looks healthy for ever.
        starved = used_up and all(o.status != "proposed" for o in self.outcomes)
        return self.error == "" and not reasons & broken and not starved
