from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from remedy.config.models import Mission
from remedy.core.models import (
    CheckResult,
    CheckStatus,
    Issue,
    IssueGroup,
    RunResult,
    StopReason,
)
from remedy.core.ports import RemedyError, VerifierUnavailableError, Workspace
from remedy.core.run import Run, Tools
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
            matches=lambda path, patterns: "**" in patterns,
            run_commands=self.commands,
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


def test_existing_branch_is_not_an_error() -> None:
    world = World()
    world.run()
    world.host.existing.clear()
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
    relaxed = World(
        verify={"sonar": "none"}, delivery={"require_sonar_verification": False}
    )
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


def test_broken_scans_end_the_run() -> None:
    issues = [f.issue(1), f.issue(2, rule="python:S1128")]
    world = World(issues=issues)
    assert world.sonar is not None
    world.sonar.script = [VerifierUnavailableError("server down")]
    result = world.run()
    assert [o.status for o in result.outcomes] == ["failed", "skipped"]
    assert not result.ok
    assert len(world.fixer.requests) == 1
