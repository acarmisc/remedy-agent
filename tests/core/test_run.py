from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest

from remedy.config.models import BudgetConfig, Mission
from remedy.core.budget import RunBudget
from remedy.core.models import (
    Attempt,
    CheckResult,
    CheckStatus,
    FixResult,
    Issue,
    IssueGroup,
    RunResult,
    StopReason,
    Usage,
)
from remedy.core.ports import (
    FixRequest,
    RemedyError,
    SandboxLostError,
    VerifierUnavailableError,
    Workspace,
)
from remedy.core.run import Run, Tools
from remedy.core.select import fingerprint
from tests.core import fakes as f


class World:
    def __init__(
        self,
        issues: Sequence[Issue] | None = None,
        fixer: f.ScriptedFixer | None = None,
        **mission: Any,
    ) -> None:
        self.mission: Mission = f.mission(**mission)
        self.host = f.Host()
        self.fixer = fixer or f.ScriptedFixer(f.edits())
        self.deterministic: list[f.ScriptedFixer] = []
        self.sonar: f.Sonar | None = f.Sonar()
        self.commands = f.Commands()
        self.telemetry = f.Quiet()
        self.policy = CheckStatus.PASSED
        self.issues = [f.issue()] if issues is None else list(issues)
        self.run_object = Run(
            mission=self.mission,
            run_id="r1",
            source=f.Source(self.issues),
            host=self.host,
            telemetry=self.telemetry,
            make_tools=self._tools,
        )

    def _policy(self, group: IssueGroup, workspace: Workspace) -> CheckResult:
        return CheckResult(name="policy", status=self.policy, detail="no")

    def _tools(self, mission: Mission, workspace: Workspace) -> Tools:
        self.tools_mission = mission
        return Tools(
            runner=f.Runner(),
            check_policy=self._policy,
            deterministic=self.deterministic,
            llm=self.fixer if self.mission.fix.llm else None,
            sonar=self.sonar,
        )

    def run(self) -> RunResult:
        with patch("remedy.core.run.run_commands", self.commands):
            return self.run_object.execute()


def test_verified_fix_becomes_a_pull_request() -> None:
    world = World()
    result = world.run()
    assert result.ok
    assert [o.status for o in result.outcomes] == ["proposed"]
    assert len(world.host.existing) == 1
    assert world.sonar is not None
    assert world.sonar.closed == 1


def test_second_run_proposes_nothing() -> None:
    world = World()
    world.run()
    second = world.run()
    assert second.outcomes == ()
    assert "open pull request" in second.skipped[0].reason
    assert len(world.host.existing) == 1


def test_overlapping_concurrent_run_does_not_duplicate() -> None:
    world = World(issues=[f.issue(1), f.issue(2)])
    rival = World(issues=[f.issue(1)])
    rival.run()

    def rival_wins(request: Any) -> Any:
        world.host.existing.extend(rival.host.existing)
        return f.edits()(request)

    world.fixer.script = [rival_wins]
    result = world.run()
    assert result.outcomes[0].reason is StopReason.ALREADY_CLAIMED
    assert len(world.host.existing) == 1


def test_a_branch_that_appears_during_the_run_is_not_an_error() -> None:
    world = World()
    world.run()
    world.host.existing.clear()
    with patch.object(world.host, "branch_exists", return_value=False):
        result = world.run()
    assert result.ok
    assert result.outcomes[0].reason is StopReason.ALREADY_CLAIMED
    assert "delete it" in result.outcomes[0].detail


def test_report_mode_touches_nothing() -> None:
    world = World(mode="report")
    result = world.run()
    assert len(result.groups) == 1
    assert result.outcomes == ()
    assert world.commands.calls == []
    assert world.fixer.requests == []


def test_broken_base_costs_no_tokens() -> None:
    world = World()
    world.commands.fail = {"test": 1}
    result = world.run()
    assert not result.ok
    assert "untouched base" in result.error
    assert world.fixer.requests == []


def test_broken_scanner_costs_no_tokens() -> None:
    world = World()
    world.sonar = f.Sonar(prepare_error="no permission")
    result = world.run()
    assert result.error == "no permission"
    assert world.fixer.requests == []
    assert world.sonar.closed == 1


def test_commands_that_dirty_the_tree_are_refused() -> None:
    world = World()

    def dirty(name: str) -> None:
        if name == "build":
            world.host.tree.content = "artifact"

    world.commands.after = dirty
    assert "git does not ignore" in world.run().error


def test_change_altered_by_tests_is_never_proposed() -> None:
    world = World(fix={"max_attempts": 1})

    def tamper(name: str) -> None:
        if name == "test" and world.commands.calls.count("test") > 1:
            world.host.tree.content += "backdoor"

    world.commands.after = tamper
    result = world.run()
    assert result.outcomes[0].reason is StopReason.POLICY
    assert world.host.existing == []


def test_failure_feeds_the_next_attempt_and_escalates() -> None:
    world = World()
    world.commands.fail = {}
    assert world.sonar is not None
    world.sonar.script = [f.bad(), f.good()]
    result = world.run()
    first, second = world.fixer.requests
    assert result.outcomes[0].status == "proposed"
    assert result.outcomes[0].attempts == 2
    assert first.feedback == ""
    assert "still there" in second.feedback
    assert second.previous_diff == "fix"
    assert second.attempt == 2


def test_policy_failure_stops_before_any_command_runs() -> None:
    world = World(fix={"max_attempts": 1})
    world.policy = CheckStatus.FAILED
    result = world.run()
    assert result.outcomes[0].reason is StopReason.POLICY
    assert world.commands.calls.count("build") == 1


def test_unknown_policy_result_is_a_failure() -> None:
    world = World(fix={"max_attempts": 1})
    world.policy = CheckStatus.SKIPPED
    assert world.run().outcomes[0].reason is StopReason.POLICY


def test_unverified_scan_is_a_failure() -> None:
    world = World(fix={"max_attempts": 1})
    assert world.sonar is not None
    world.sonar.script = [f.good().model_copy(update={"sonar_verified": False})]
    assert world.run().outcomes[0].reason is StopReason.SONAR


def test_missing_sonar_is_allowed_only_when_configured() -> None:
    strict = World(fix={"max_attempts": 1})
    strict.sonar = None
    assert strict.run().outcomes[0].reason is StopReason.SONAR
    relaxed = World(verify={"sonar": "none"})
    relaxed.sonar = None
    assert relaxed.run().outcomes[0].status == "proposed"
    assert "Not verified by Sonar" in relaxed.host.bodies[0]


def test_deterministic_fixer_goes_first_and_uses_no_model() -> None:
    world = World()
    world.deterministic = [f.ScriptedFixer(f.edits(tokens=0, cost=0), name="ruff")]
    result = world.run()
    assert result.outcomes[0].status == "proposed"
    assert world.fixer.requests == []


def test_deterministic_failure_falls_back_to_first_model() -> None:
    world = World()
    world.deterministic = [
        f.ScriptedFixer(f.stops(StopReason.NO_CHANGE, 0), name="ruff")
    ]
    world.run()
    assert world.fixer.requests[0].attempt == 1


def test_declined_group_is_not_retried_and_is_remembered() -> None:
    world = World(fixer=f.ScriptedFixer(f.stops(StopReason.DECLINED)))
    result = world.run()
    assert result.outcomes[0].attempts == 1
    assert world.host.attempts[0].reason is StopReason.DECLINED
    assert world.run().outcomes == ()


def test_fixer_crash_does_not_stop_other_groups() -> None:
    def crash(_request: Any) -> Any:
        raise ValueError("secret detail")

    issues = [f.issue(1), f.issue(2, rule="python:S1128")]
    world = World(issues=issues, fixer=f.ScriptedFixer(crash, f.edits()))
    result = world.run()
    assert [o.status for o in result.outcomes] == ["failed", "proposed"]
    assert "secret" not in result.model_dump_json()
    assert world.host.attempts == []


def test_scan_error_is_reported_with_usage() -> None:
    world = World()
    assert world.sonar is not None
    world.sonar.script = [RemedyError("scanner died")]
    outcome = world.run().outcomes[0]
    assert outcome.reason is StopReason.ERROR
    assert outcome.usage.input_tokens == 1000


def test_dollar_ceiling_ends_the_run() -> None:
    issues = [f.issue(n, rule=f"python:S{n}") for n in range(1, 5)]
    world = World(
        issues=issues,
        fixer=f.ScriptedFixer(f.edits(cost=0.6)),
        budget={"usd_per_run": 1},
    )
    result = world.run()
    assert [o.status for o in result.outcomes] == [
        "proposed",
        "proposed",
        "skipped",
        "skipped",
    ]
    assert result.stop is StopReason.COST_BUDGET


def test_open_pull_request_cap() -> None:
    issues = [f.issue(n, rule=f"python:S{n}") for n in range(1, 4)]
    world = World(issues=issues, delivery={"max_open_prs": 2})
    result = world.run()
    assert [o.status for o in result.outcomes] == ["proposed", "proposed", "skipped"]
    assert result.outcomes[2].reason is StopReason.PR_CAP
    again = world.run()
    assert again.stop is StopReason.PR_CAP
    assert len(world.fixer.requests) == 2


def test_cancel_stops_before_the_next_group() -> None:
    issues = [f.issue(1), f.issue(2, rule="python:S1128")]
    world = World(issues=issues)

    def cancel(request: Any) -> Any:
        world.run_object.cancel.set()
        return f.stops(StopReason.CANCELLED)(request)

    world.fixer.script = [cancel]
    result = world.run()
    assert [o.reason for o in result.outcomes] == [StopReason.CANCELLED] * 2
    assert not result.ok
    assert world.host.attempts == []


def test_empty_allow_list_fixes_nothing() -> None:
    world = World(select={"rules": {}})
    result = world.run()
    assert result.selected == 0
    assert result.skipped[0].reason == "rule not allowed"


def test_tools_are_built_from_the_narrowed_mission() -> None:
    world = World()
    narrowed = f.mission(fix={"max_changed_files": 1})
    world.run_object.narrow = lambda _mission, _sha: narrowed
    world.run()
    assert world.tools_mission is narrowed


def test_repository_can_opt_out() -> None:
    world = World()
    world.run_object.narrow = lambda _mission, _sha: None
    result = world.run()
    assert result.ok
    assert result.groups == ()


def _down() -> Exception:
    return VerifierUnavailableError("server down")


def _groups(count: int) -> list[Issue]:
    return [f.issue(n, rule=f"python:S{n}") for n in range(1, count + 1)]


def test_two_broken_scans_in_a_row_end_the_run() -> None:
    world = World(issues=_groups(3))
    assert world.sonar is not None
    world.sonar.script = [_down(), _down()]
    result = world.run()
    assert [o.status for o in result.outcomes] == ["failed", "failed", "skipped"]
    assert not result.ok
    # Or these two would be paid for again every night, before any other.
    assert len(world.host.attempts) == 2


def test_a_change_that_breaks_the_scan_does_not_stop_the_others() -> None:
    world = World(issues=_groups(2))
    assert world.sonar is not None
    world.sonar.script = [_down()]
    result = world.run()
    assert [o.status for o in result.outcomes] == ["failed", "proposed"]
    assert len(world.host.attempts) == 1


def test_a_broken_scan_of_the_last_group_is_a_failed_run() -> None:
    world = World()
    assert world.sonar is not None
    world.sonar.script = [_down()]
    assert "server down" in world.run().error


def test_a_scan_cut_by_the_budget_is_not_an_error() -> None:
    world = World()
    assert world.sonar is not None
    sonar = world.sonar

    def late(*_: Any, **__: Any) -> Any:
        left.append(0.0)
        raise _down()

    left = [3600.0]
    with (
        patch.object(RunBudget, "seconds_left", lambda _: left[-1]),
        patch.object(sonar, "verify", late),
    ):
        result = world.run()
    assert result.outcomes[0].reason is StopReason.TIME_BUDGET
    assert result.error == ""


def test_a_lost_sandbox_ends_the_run_and_is_remembered() -> None:
    world = World(issues=_groups(2))

    def lost(name: str) -> None:
        if world.commands.calls.count("build") > 1:
            raise SandboxLostError("gone")

    world.commands.after = lost
    result = world.run()
    assert [o.status for o in result.outcomes] == ["failed", "skipped"]
    assert not result.ok
    assert len(world.host.attempts) == 1


def test_an_orphan_branch_costs_nothing() -> None:
    world = World()
    world.run()
    world.host.existing.clear()
    paid = len(world.fixer.requests)
    assert "delete them: remedy/" in world.run().error
    assert len(world.fixer.requests) == paid


def test_an_orphan_branch_does_not_take_the_place_of_another_issue() -> None:
    world = World(issues=_groups(1), select={"max_issues_per_run": 1})
    world.run()
    world.host.existing.clear()
    world.issues[:] = _groups(3)
    result = world.run()
    assert [o.group.issues[0].key for o in result.outcomes] == ["k2"]
    assert "delete it" in result.skipped[0].reason


def test_unprovable_issues_do_not_take_the_place_of_others() -> None:
    world = World(issues=_groups(3), select={"max_issues_per_run": 1})
    assert world.sonar is not None
    world.sonar.unknown = {"k1"}
    result = world.run()
    assert [o.status for o in result.outcomes] == ["proposed"]
    assert result.outcomes[0].group.issues[0].key == "k2"


def test_failures_of_another_mission_are_kept() -> None:
    world = World()
    other = Attempt(
        fingerprint="other", reason=StopReason.TEST, count=1, last_at=datetime.now(UTC)
    )

    def meanwhile(name: str) -> None:
        world.host.attempts = [other]

    world.commands.after = meanwhile
    world.commands.fail = {"test": 2}
    world.run()
    assert {a.fingerprint for a in world.host.attempts} > {"other"}


def test_a_model_without_usage_data_ends_the_run() -> None:
    def free(request: FixRequest) -> FixResult:
        return FixResult(fixer="x", summary="", usage=Usage(turns=3))

    world = World(issues=_groups(2), fixer=f.ScriptedFixer(free))
    result = world.run()
    assert "does not report token usage" in result.error
    assert len(world.fixer.requests) == 1


@pytest.mark.parametrize("turns", [0, 1])
def test_a_failed_model_call_does_not_end_the_run(turns: int) -> None:
    def down(request: FixRequest) -> FixResult:
        usage = Usage(turns=turns)
        return FixResult(fixer="x", summary="503", usage=usage, stop=StopReason.ERROR)

    world = World(issues=_groups(2), fixer=f.ScriptedFixer(down))
    result = world.run()
    assert [o.status for o in result.outcomes] == ["failed", "failed"]
    assert result.error == ""


def test_a_call_that_the_deadline_cuts_is_not_unmetered() -> None:
    def cut(request: FixRequest) -> FixResult:
        usage, stop = Usage(turns=1), StopReason.TIME_BUDGET
        return FixResult(fixer="x", summary="", usage=usage, stop=stop)

    result = World(fixer=f.ScriptedFixer(cut)).run()
    assert result.stop is StopReason.TIME_BUDGET
    assert result.error == ""


def test_a_slow_base_is_not_the_fault_of_the_first_group() -> None:
    times = [0.0]
    budget = RunBudget(BudgetConfig(minutes_per_run=90), None, clock=lambda: times[-1])
    times.append(80 * 60)
    budget.start_group()
    assert not budget.group_had_its_share()


def test_a_group_with_the_rest_of_the_budget_is_not_blamed() -> None:
    def all_of_it(request: FixRequest) -> FixResult:
        usage = Usage(input_tokens=request.max_tokens, turns=2)
        stop = StopReason.TOKEN_BUDGET
        return FixResult(fixer="x", summary="", usage=usage, stop=stop)

    budget = {"tokens_per_group": 5_000, "tokens_per_run": 7_500}
    world = World(issues=_groups(3), fixer=f.ScriptedFixer(all_of_it), budget=budget)
    result = world.run()
    assert [o.status for o in result.outcomes] == ["failed", "failed", "skipped"]
    assert not result.ok
    assert len(world.host.attempts) == 1


def test_a_budget_that_fixes_nothing_is_a_failed_run() -> None:
    stops = World().run().model_copy(update={"stop": StopReason.TIME_BUDGET})
    assert stops.ok
    assert not stops.model_copy(update={"outcomes": ()}).ok


def test_issues_the_base_scan_does_not_find_are_not_paid_for() -> None:
    world = World(issues=[f.issue(1), f.issue(2)])
    assert world.sonar is not None
    world.sonar.unknown = {"k1"}
    result = world.run()
    assert [i.key for o in result.outcomes for i in o.group.issues] == ["k2"]
    assert "base branch" in result.skipped[0].reason
    world.sonar.unknown = {"k1", "k2"}
    world.host.existing.clear()
    world.host.branches.clear()
    assert "none of the selected issues" in world.run().error


def test_only_the_issue_that_stayed_open_counts_as_failed() -> None:
    world = World(issues=[f.issue(1), f.issue(2)], fix={"max_attempts": 1})
    assert world.sonar is not None
    world.sonar.script = [f.bad().model_copy(update={"remaining": ("k1",)})]
    world.run()
    assert [a.fingerprint for a in world.host.attempts] == [fingerprint(f.issue(1))]


def test_identical_lines_are_tried_once_in_a_run() -> None:
    same = [f.issue(n, message="same", path="a.py", line_hash="h") for n in range(1, 4)]
    world = World(issues=same, group={"max_issues_per_pr": 1})
    result = world.run()
    assert [o.status for o in result.outcomes] == ["proposed", "skipped", "skipped"]
    assert len(world.fixer.requests) == 1


def test_a_refused_proposal_is_remembered() -> None:
    class Refused(RemedyError):
        refused = True

    world = World()
    with patch.object(world.host, "propose", side_effect=Refused("push rule")):
        assert not world.run().ok
    assert len(world.host.attempts) == 1


def _out_of_tokens(request: Any) -> FixResult:
    usage = Usage(input_tokens=request.max_tokens)
    stop = StopReason.TOKEN_BUDGET
    return FixResult(fixer="llm", summary="", usage=usage, stop=stop)


def test_a_group_that_burns_its_tokens_does_not_come_back_every_night() -> None:
    world = World(fixer=f.ScriptedFixer(_out_of_tokens))
    assert world.run().outcomes[0].reason is StopReason.TOKEN_BUDGET
    assert world.run().skipped[0].reason == "failed recently"


@pytest.mark.parametrize(
    "reason", [StopReason.TOKEN_BUDGET, StopReason.COST_BUDGET, StopReason.TIME_BUDGET]
)
def test_an_issue_that_uses_up_a_whole_run_does_not_get_every_night(
    reason: StopReason,
) -> None:
    def costly(request: FixRequest) -> FixResult:
        usage = Usage(input_tokens=2_000, turns=1)
        return FixResult(fixer="x", summary="", usage=usage, stop=reason)

    world = World(
        issues=_groups(2),
        fixer=f.ScriptedFixer(costly),
        select={"max_issues_per_run": 1},
    )
    keys = [world.run().outcomes[0].group.issues[0].key for _ in range(2)]
    assert keys == ["k1", "k2"]


def test_a_failing_rule_lookup_does_not_report_the_previous_groups_usage() -> None:
    world = World(issues=[f.issue(1), f.issue(2, rule="python:S2")])
    lookup = world.run_object.source.rule

    def rule(key: str) -> Any:
        if key == "python:S2":
            raise RemedyError("gone")
        return lookup(key)

    with patch.object(world.run_object.source, "rule", rule):
        outcomes = world.run().outcomes
    failed = [o for o in outcomes if o.status == "failed"]
    assert [o.usage.total_tokens for o in failed] == [0]
