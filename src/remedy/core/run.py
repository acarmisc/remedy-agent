"""One run of one mission, from issues to pull requests."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from remedy.config.models import Mission, Mode
from remedy.core import pr_text
from remedy.core.budget import RunBudget
from remedy.core.checks import run_commands
from remedy.core.models import (
    Attempt,
    CheckResult,
    CheckStatus,
    FixResult,
    Issue,
    IssueGroup,
    PullRequest,
    PullRequestState,
    RuleInfo,
    RunResult,
    SkippedIssue,
    StopReason,
    Usage,
    Verification,
)
from remedy.core.models import GroupOutcome as Outcome
from remedy.core.ports import (
    BranchExistsError,
    CodeHost,
    CommandRunner,
    Fixer,
    FixRequest,
    IssueSource,
    RemedyError,
    SandboxLostError,
    SonarVerifier,
    Telemetry,
    UnmeteredError,
    VerifierUnavailableError,
    Workspace,
)
from remedy.core.select import fingerprint, group, known_issues, select

log = logging.getLogger(__name__)

_ENDS_RUN = {StopReason.CANCELLED, StopReason.TIME_BUDGET, StopReason.COST_BUDGET}
_ENDS_GROUP = _ENDS_RUN | {StopReason.DECLINED, StopReason.TOKEN_BUDGET}
_CUT_CALL = {StopReason.ERROR, StopReason.TIME_BUDGET, StopReason.CANCELLED}
_USED_UP = {StopReason.TIME_BUDGET, StopReason.COST_BUDGET, StopReason.TOKEN_BUDGET}
_NOT_THE_ISSUES_FAULT = _ENDS_RUN | {
    StopReason.TOKEN_BUDGET,
    StopReason.PR_CAP,
    StopReason.ALREADY_CLAIMED,
    StopReason.ERROR,
}


def _worth_remembering(reason: StopReason | None, budget: RunBudget) -> bool:
    """A group that used up its own tokens would do it again every night, and keep the
    issues behind it from ever being selected."""
    if reason in _USED_UP:
        return budget.group_had_its_share()
    return reason not in _NOT_THE_ISSUES_FAULT


@dataclass(frozen=True)
class Tools:
    """What propose mode needs once the tree is checked out."""

    runner: CommandRunner
    check_policy: Callable[[IssueGroup, Workspace], CheckResult]
    deterministic: Sequence[Fixer]
    llm: Fixer | None
    sonar: SonarVerifier | None


@dataclass
class Run:
    mission: Mission
    run_id: str
    source: IssueSource
    host: CodeHost | None
    telemetry: Telemetry
    make_tools: Callable[[Mission, Workspace], Tools]
    narrow: Callable[[Mission, str], Mission | None] = lambda mission, _sha: mission
    cancel: threading.Event = field(default_factory=threading.Event)
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def execute(self) -> RunResult:
        started, clock = self.now(), time.monotonic()
        state = _State(RunBudget(self.mission.budget, self.mission.model))
        with self.telemetry.span("run", mode=self.mission.mode.value):
            try:
                self._execute(state)
            except RemedyError as exc:
                # Details can quote repository output; they belong in the result only.
                log.error("run failed: %s", str(exc).partition("\n")[0])
                late = state.budget.seconds_left() <= 0
                hint = "budget.minutes_per_run is used up: " if late else ""
                state.fail(f"{hint}{exc}")
            except Exception as exc:
                log.exception("run failed unexpectedly")
                state.fail(f"unexpected {type(exc).__name__}")
        result = RunResult(
            run_id=self.run_id,
            mission=self.mission.mission,
            mode=self.mission.mode.value,
            base_sha=state.base_sha,
            started_at=started,
            finished_at=self.now(),
            selected=state.selected,
            skipped=tuple(state.skipped),
            groups=tuple(state.groups),
            outcomes=tuple(state.outcomes),
            usage=state.budget.used,
            stop=state.stop,
            error=state.error,
        )
        self.telemetry.run_finished(result.ok, time.monotonic() - clock)
        return result

    def _execute(self, state: _State) -> None:
        pull_requests: Sequence[PullRequest] = ()
        attempts: Sequence[Attempt] = ()
        if self.host is not None:
            state.base_sha = self.host.base_sha()
            narrowed = self.narrow(self.mission, state.base_sha)
            if narrowed is None:
                log.info("the repository turned this mission off")
                return
            self.mission = narrowed
            pull_requests = self.host.pull_requests()
            attempts = self.host.load_attempts()
            self._report_totals(pull_requests)
        with self.telemetry.span("select"):
            state.known = known_issues(
                pull_requests, attempts, self.mission, self.now()
            )
            self._choose(state, self.source.search())
        self.telemetry.issues("selected", state.selected)
        self.telemetry.issues("skipped", len(state.skipped))
        if self.mission.mode is Mode.REPORT or not state.groups:
            return
        if self.host is None:
            raise RemedyError("propose mode needs credentials for the code host")
        self._propose_all(self.host, state, pull_requests)

    def _choose(self, state: _State, issues: Sequence[Issue]) -> None:
        state.issues = issues
        selected, state.skipped = select(issues, self.mission, state.known)
        state.selected = len(selected)
        state.groups = group(selected, self.mission.group)

    def _report_totals(self, pull_requests: Sequence[PullRequest]) -> None:
        totals = dict.fromkeys((s.value for s in PullRequestState), 0)
        for pr in pull_requests:
            totals[pr.state.value] += 1
        self.telemetry.pull_request_totals(totals)

    def _propose_all(
        self,
        host: CodeHost,
        state: _State,
        pull_requests: Sequence[PullRequest],
    ) -> None:
        open_now = sum(p.state is PullRequestState.OPEN for p in pull_requests)
        slots = self.mission.delivery.max_open_prs - open_now
        if slots <= 0:
            for item in state.groups:
                self._finish(state, _skipped(item, StopReason.PR_CAP))
            state.stop = StopReason.PR_CAP
            return
        with host.checkout(state.base_sha) as workspace:
            # The mission may have been narrowed since the run was set up.
            tools = self.make_tools(self.mission, workspace)
            try:
                self._prepare(tools, workspace, state.budget)
                self._drop_unprovable(tools, state)
                self._drop_claimed(host, state)
                for item in state.groups:
                    outcome = self._next(host, state, tools, workspace, item, slots)
                    self._finish(state, outcome)
                    slots -= outcome.status == "proposed"
                    if outcome.status == "failed" and _worth_remembering(
                        outcome.reason, state.budget
                    ):
                        state.failures.append(outcome)
                if state.unverified is not None and state.stop is None:
                    state.fail(state.unverified.detail)
            finally:
                if tools.sonar is not None:
                    tools.sonar.close()
                self._remember(host, state.failures)

    def _drop_unprovable(self, tools: Tools, state: _State) -> None:
        if tools.sonar is None:
            return
        chosen = [issue for item in state.groups for issue in item.issues]
        found = tools.sonar.provable(state.issues)
        kept = {issue.key for issue in found}
        lost = [issue for issue in chosen if issue.key not in kept]
        if not lost:
            state.issues = found
            return
        # Choose again, or these would take the places of the others every night.
        self._choose(state, found)
        if not state.groups:
            raise RemedyError(
                "the scan of the base branch finds none of the selected issues: the "
                "analysis of the project is old, or its settings are different"
            )
        state.skipped += [
            SkippedIssue(
                key=issue.key,
                rule=issue.rule,
                path=issue.path,
                reason="not in the scan of the base branch",
            )
            for issue in lost
        ]

    def _drop_claimed(self, host: CodeHost, state: _State) -> None:
        """Find branches without a pull request before the model is paid."""
        left: list[str] = []
        free: set[str] = set()
        while True:
            taken = []
            for item in state.groups:
                branch = pr_text.branch_name(self.mission.delivery.branch_prefix, item)
                if branch not in free and host.branch_exists(branch):
                    taken.append((item, branch))
                free.add(branch)
            if not taken:
                break
            for item, branch in taken:
                log.warning("branch %s has no open pull request: delete it", branch)
                left.append(branch)
                state.known.update(
                    dict.fromkeys(item.fingerprints, _branch_left(branch))
                )
            already = state.skipped
            self._choose(state, state.issues)
            state.skipped += [s for s in already if s not in state.skipped]
        if left and not state.groups:
            raise RemedyError(
                "nothing left to fix: these branches have no open pull request, "
                "delete them: " + ", ".join(sorted(left))
            )

    def _next(
        self,
        host: CodeHost,
        state: _State,
        tools: Tools,
        workspace: Workspace,
        item: IssueGroup,
        slots: int,
    ) -> Outcome:
        if state.stop is None:
            state.stop = (
                StopReason.CANCELLED
                if self.cancel.is_set()
                else state.budget.run_exhausted()
            )
        if state.stop is not None:
            return _skipped(item, state.stop)
        if slots <= 0:
            return _skipped(item, StopReason.PR_CAP)
        if state.tried & set(item.fingerprints):
            return _skipped(item, StopReason.ALREADY_CLAIMED)
        state.tried |= set(item.fingerprints)
        with self.telemetry.span("group", group_id=item.id, rule=item.rules[0]):
            try:
                outcome = self._group(host, state.budget, tools, workspace, item)
            except RemedyError as exc:
                reason = StopReason.ERROR
                unavailable = isinstance(exc, VerifierUnavailableError)
                if unavailable:
                    reason = self._why(reason, state.budget)
                log.warning("group %s failed: %s", item.id, str(exc).partition("\n")[0])
                outcome = Outcome(
                    group=item,
                    status="failed",
                    reason=reason,
                    detail=str(exc),
                    usage=state.budget.group_usage,
                )
                broken = unavailable and reason is StopReason.ERROR
                if isinstance(exc, SandboxLostError | UnmeteredError):
                    state.fail(str(exc))
                elif broken:
                    if state.unverified is not None:
                        state.fail(str(exc))
                    state.unverified = outcome
                if broken or exc.refused or isinstance(exc, SandboxLostError):
                    # The change may be the cause. It must not come first every night.
                    state.failures.append(outcome)
            except Exception as exc:
                log.exception("group %s failed unexpectedly", item.id)
                outcome = Outcome(
                    group=item,
                    status="failed",
                    reason=StopReason.ERROR,
                    detail=f"unexpected {type(exc).__name__}",
                    usage=state.budget.group_usage,
                )
        if outcome.reason in _ENDS_RUN or (
            # The run had too little left for a whole group. The next ones get less.
            outcome.reason is StopReason.TOKEN_BUDGET
            and not state.budget.group_had_its_share()
        ):
            state.stop = outcome.reason
        if (
            state.unverified is not None
            and outcome.verification is not None
            and outcome.verification.sonar_verified
        ):
            state.unverified = None
        return outcome

    def _finish(self, state: _State, outcome: Outcome) -> None:
        state.outcomes.append(outcome)
        count = len(outcome.group.issues)
        self.telemetry.issues(
            {"proposed": "fixed", "failed": "failed"}.get(outcome.status, "deferred"),
            count,
        )
        if outcome.reason is not None:
            self.telemetry.stopped(outcome.reason.value)
        log.info(
            "group %s: %s%s",
            outcome.group.id,
            outcome.status,
            f" ({outcome.reason.value})" if outcome.reason else "",
        )

    def _prepare(self, tools: Tools, workspace: Workspace, budget: RunBudget) -> None:
        """Prove that the base is healthy before paying for a single token."""
        verify = self.mission.verify
        for name, commands in (
            ("setup", verify.setup),
            ("build", verify.build),
            ("test", verify.test),
            ("reports", verify.reports),
        ):
            check = self._commands(name, commands, tools.runner, budget)
            if check.status is CheckStatus.FAILED:
                raise RemedyError(
                    f"{name} fails on the untouched base branch: {check.detail}"
                )
        dirty = [c.path for c in workspace.changes()]
        if dirty:
            raise RemedyError(
                "the configured commands change files that git does not ignore: "
                + ", ".join(sorted(dirty)[:10])
            )
        if tools.sonar is not None:
            with self.telemetry.span("scan_base"):
                tools.sonar.prepare(timeout=self._scan_timeout(budget))

    def _group(
        self,
        host: CodeHost,
        budget: RunBudget,
        tools: Tools,
        workspace: Workspace,
        item: IssueGroup,
    ) -> Outcome:
        budget.start_group()
        rules = {key: self.source.rule(key) for key in item.rules}
        reason, detail, feedback, previous = StopReason.NO_CHANGE, "", "", ""
        verification: Verification | None = None
        attempt = 0
        for fixer, number in self._plan(tools, item):
            model_id = self._model_for(number)
            stop = (
                StopReason.CANCELLED
                if self.cancel.is_set()
                else budget.exhausted(model_id)
            )
            if stop is not None:
                reason, detail = stop, "no budget for another attempt"
                break
            workspace.reset()
            attempt += 1
            with self.telemetry.span("fix", fixer=fixer.name, attempt=attempt):
                fixed = fixer.fix(
                    FixRequest(
                        group=item,
                        rules=tuple(rules.values()),
                        workspace=workspace,
                        attempt=max(number, 1),
                        feedback=feedback,
                        previous_diff=previous,
                        model_id=model_id,
                        max_tokens=budget.attempt_tokens(model_id) if model_id else 0,
                        deadline=budget.deadline,
                        cancel=self.cancel,
                    )
                )
            budget.spend(fixed.usage)
            if model_id:
                self.telemetry.usage(model_id, fixed.usage)
                # A call that failed or was cut counts as a turn, and has no tokens.
                answered = fixed.usage.turns > (fixed.stop in _CUT_CALL)
                if answered and not fixed.usage.total_tokens:
                    raise UnmeteredError(
                        "the model endpoint does not report token usage, so the "
                        "budget cannot limit it"
                    )
            if fixed.stop is not None:
                reason, detail = fixed.stop, fixed.summary
                if fixed.stop in _ENDS_GROUP:
                    break
                feedback, previous = f"[attempt] {fixed.summary}", ""
                continue
            candidate = workspace.diff()
            verification = self._verify(tools, workspace, item, budget, candidate)
            if verification.failure is None:
                return self._propose(
                    host,
                    budget,
                    workspace,
                    item,
                    rules,
                    fixed,
                    verification,
                    attempt,
                    candidate,
                )
            reason, detail = verification.failure, verification.feedback
            if reason in _ENDS_GROUP:
                break
            feedback, previous = verification.feedback, candidate
        return Outcome(
            group=item,
            status="failed",
            reason=reason,
            detail=detail,
            attempts=attempt,
            usage=budget.group_usage,
            verification=verification,
        )

    def _plan(self, tools: Tools, item: IssueGroup) -> list[tuple[Fixer, int]]:
        """Fixers in order. Number 0 marks a deterministic one, which uses no tokens."""
        plan = [(f, 0) for f in tools.deterministic if f.applies(item)]
        if tools.llm is not None:
            plan += [(tools.llm, n + 1) for n in range(self.mission.fix.max_attempts)]
        return plan

    def _model_for(self, number: int) -> str | None:
        model = self.mission.model
        if number == 0 or model is None:
            return None
        return model.default if number == 1 else model.escalation or model.default

    def _verify(
        self,
        tools: Tools,
        workspace: Workspace,
        item: IssueGroup,
        budget: RunBudget,
        candidate: str,
    ) -> Verification:
        if not workspace.changes():
            check = CheckResult(
                name="change", status=CheckStatus.FAILED, detail="No file was changed."
            )
            return Verification(checks=(check,), failure=StopReason.NO_CHANGE)
        checks = [tools.check_policy(item, workspace)]
        if checks[0].status is not CheckStatus.PASSED:
            return Verification(checks=tuple(checks), failure=StopReason.POLICY)
        verify = self.mission.verify
        for name, commands, failure in (
            ("build", verify.build, StopReason.BUILD),
            ("test", verify.test, StopReason.TEST),
            ("reports", verify.reports, StopReason.BUILD),
        ):
            checks.append(self._commands(name, commands, tools.runner, budget))
            if checks[-1].status is CheckStatus.FAILED:
                return Verification(
                    checks=tuple(checks), failure=self._why(failure, budget)
                )
        # What gets committed must be what the policy approved.
        if workspace.diff() != candidate:
            checks.append(
                CheckResult(
                    name="unchanged by checks",
                    status=CheckStatus.FAILED,
                    detail="Build or tests modified the change under review.",
                )
            )
            return Verification(checks=tuple(checks), failure=StopReason.POLICY)
        if tools.sonar is None:
            checks.append(CheckResult(name="sonar", status=CheckStatus.SKIPPED))
            chosen = self.mission.verify.sonar == "none"
            return Verification(
                checks=tuple(checks), failure=None if chosen else StopReason.SONAR
            )
        with self.telemetry.span("scan"):
            clock = time.monotonic()
            scan = tools.sonar.verify(
                item, workspace, timeout=self._scan_timeout(budget)
            )
            self.telemetry.verification("sonar", time.monotonic() - clock)
        failure_reason = scan.failure
        if failure_reason is None and not scan.sonar_verified:
            failure_reason = StopReason.SONAR
        return scan.model_copy(
            update={"checks": (*checks, *scan.checks), "failure": failure_reason}
        )

    def _why(self, failure: StopReason, budget: RunBudget) -> StopReason:
        if self.cancel.is_set():
            return StopReason.CANCELLED
        return StopReason.TIME_BUDGET if budget.seconds_left() <= 0 else failure

    def _commands(
        self,
        name: str,
        commands: Sequence[str],
        runner: CommandRunner,
        budget: RunBudget,
    ) -> CheckResult:
        timeout = min(
            self.mission.verify.command_timeout_seconds, budget.seconds_left()
        )
        with self.telemetry.span(name):
            check = run_commands(
                name, commands, runner, timeout=timeout, cancel=self.cancel
            )
        if check.status is not CheckStatus.SKIPPED:
            self.telemetry.verification(name, check.duration_seconds)
        return check

    def _scan_timeout(self, budget: RunBudget) -> float:
        return min(self.mission.verify.scan_timeout_seconds, budget.seconds_left())

    def _propose(
        self,
        host: CodeHost,
        budget: RunBudget,
        workspace: Workspace,
        item: IssueGroup,
        rules: dict[str, RuleInfo],
        fixed: FixResult,
        verification: Verification,
        attempts: int,
        approved_diff: str,
    ) -> Outcome:
        outcome = Outcome(
            group=item,
            status="skipped",
            reason=StopReason.ALREADY_CLAIMED,
            attempts=attempts,
            usage=budget.group_usage,
            verification=verification,
        )
        # A concurrent run may have grouped the same issues differently.
        claimed = {
            f
            for pr in host.pull_requests()
            if pr.state is PullRequestState.OPEN
            for f in pr.fingerprints
        }
        if claimed & set(item.fingerprints):
            return outcome
        delivery = self.mission.delivery
        branch = pr_text.branch_name(delivery.branch_prefix, item)
        try:
            with self.telemetry.span("propose"):
                pull_request = host.propose(
                    workspace,
                    group=item,
                    branch=branch,
                    title=pr_text.title(item, rules),
                    body=pr_text.body(
                        item,
                        rules,
                        verification,
                        summary=fixed.summary,
                        usage=budget.group_usage,
                        fixer=fixed.fixer,
                        run_id=self.run_id,
                        sonar_url=self.mission.sonar.url,
                        project=self.mission.sonar.project,
                    ),
                    commit_message=pr_text.commit_message(
                        item, rules, self.run_id, self.mission.mission
                    ),
                    approved_diff=approved_diff,
                )
        except BranchExistsError:
            return outcome.model_copy(update={"detail": _branch_left(branch)})
        self.telemetry.pull_request_opened()
        return outcome.model_copy(
            update={"status": "proposed", "reason": None, "pull_request": pull_request}
        )

    def _remember(self, host: CodeHost, failures: Sequence[Outcome]) -> None:
        if not failures:
            return
        try:
            # Read again: another mission may have written since this run started.
            known = {a.fingerprint: a for a in host.load_attempts()}
        except RemedyError as exc:
            log.warning("could not save failed attempts: %s", exc)
            return
        for outcome in failures:
            for print_ in _at_fault(outcome):
                before = known.get(print_)
                known[print_] = Attempt(
                    fingerprint=print_,
                    reason=outcome.reason or StopReason.ERROR,
                    count=(before.count if before else 0) + 1,
                    last_at=self.now(),
                )
        try:
            host.save_attempts(list(known.values()))
        except RemedyError as exc:
            log.warning("could not save failed attempts: %s", exc)


@dataclass
class _State:
    budget: RunBudget
    base_sha: str = ""
    issues: Sequence[Issue] = ()
    known: dict[str, str] = field(default_factory=dict)
    selected: int = 0
    skipped: list[SkippedIssue] = field(default_factory=list)
    groups: list[IssueGroup] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)
    stop: StopReason | None = None
    error: str = ""
    failures: list[Outcome] = field(default_factory=list)
    """To remember: they are not tried again for some days."""
    unverified: Outcome | None = None
    """The last group whose scan could not run, until another one's does."""
    tried: set[str] = field(default_factory=set)
    """Identical lines have one fingerprint, and can fill more than one group."""

    def fail(self, message: str) -> None:
        self.stop, self.error = StopReason.ERROR, message


def _at_fault(outcome: Outcome) -> set[str]:
    """Only the issues that stayed open, so that the next run can fix the others."""
    done = outcome.verification
    if outcome.reason is StopReason.SONAR and done is not None and not done.introduced:
        left = {fingerprint(i) for i in outcome.group.issues if i.key in done.remaining}
        if left:
            return left
    return set(outcome.group.fingerprints)


def _branch_left(branch: str) -> str:
    return f"branch {branch} exists; delete it if no run is active"


def _skipped(item: IssueGroup, reason: StopReason) -> Outcome:
    return Outcome(group=item, status="skipped", reason=reason, usage=Usage())
