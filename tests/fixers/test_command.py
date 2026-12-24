"""Deterministic fixers: coverage, quoting, and the exit-code and no-change rules."""

from __future__ import annotations

import time
from pathlib import Path

from remedy.config.models import CommandFixer
from remedy.core.models import CommandResult, StopReason
from remedy.core.ports import FixRequest
from remedy.fixers.command import DeterministicFixer
from tests.fixers.helpers import (
    FakeRunner,
    FakeWorkspace,
    make_group,
    make_issue,
    make_request,
    write_tree,
)


def _ruff() -> CommandFixer:
    return CommandFixer(
        name="ruff",
        rules=("python:S1481", "python:S1128"),
        command="ruff check --fix {paths}",
    )


def _request(tmp_path: Path, *issues: object) -> FixRequest:
    workspace = FakeWorkspace(tmp_path)
    return make_request(
        group=make_group(*issues),  # type: ignore[arg-type]
        workspace=workspace,
        deadline=time.monotonic() + 60,
    )


def test_applies_only_when_every_rule_is_covered(tmp_path: Path) -> None:
    fixer = DeterministicFixer([_ruff()], FakeRunner())
    covered = make_group(
        make_issue(rule="python:S1481"), make_issue(key="B", rule="python:S1128")
    )
    partly = make_group(
        make_issue(rule="python:S1481"), make_issue(key="B", rule="python:S9999")
    )
    assert fixer.applies(covered)
    assert not fixer.applies(partly)


def test_wildcard_rule_patterns_cover_the_group(tmp_path: Path) -> None:
    fixer = DeterministicFixer(
        [CommandFixer(name="any", rules=("python:*",), command="ruff check {paths}")],
        FakeRunner(),
    )
    assert fixer.applies(make_group(make_issue(rule="python:S1481")))
    assert not fixer.applies(make_group(make_issue(rule="java:S1481")))


def test_paths_are_quoted_and_dash_paths_are_made_relative(tmp_path: Path) -> None:
    write_tree(tmp_path, {"src/a b.py": b"x\n", "-evil.py": b"y\n"})
    runner = FakeRunner()
    fixer = DeterministicFixer([_ruff()], runner)
    group_issues = [
        make_issue(key="A", path="src/a b.py", rule="python:S1481"),
        make_issue(key="B", path="-evil.py", rule="python:S1481"),
    ]
    request = _request(tmp_path, *group_issues)
    fixer.fix(request)
    command, timeout = runner.calls[0]
    assert command == "ruff check --fix ./-evil.py 'src/a b.py'"
    assert 0 < timeout <= 600


def test_unsafe_paths_are_refused_without_running(tmp_path: Path) -> None:
    runner = FakeRunner()
    fixer = DeterministicFixer([_ruff()], runner)
    request = _request(tmp_path, make_issue(path="../escape.py", rule="python:S1481"))
    result = fixer.fix(request)
    assert result.stop is StopReason.ERROR
    assert runner.calls == []


def test_nonzero_exit_with_a_change_is_reported_not_fatal(tmp_path: Path) -> None:
    write_tree(tmp_path, {"src/a.py": b"x = 1\n"})
    runner = FakeRunner(
        results=[CommandResult(command="", exit_code=1, output="leftover")]
    )

    def edit() -> None:
        (tmp_path / "src/a.py").write_bytes(b"x = 2\n")

    runner.on_run = edit
    fixer = DeterministicFixer([_ruff()], runner)
    result = fixer.fix(
        _request(tmp_path, make_issue(path="src/a.py", rule="python:S1481"))
    )
    assert result.stop is None
    assert "exit 1" in result.summary


def test_nonzero_exit_without_a_change_is_an_error(tmp_path: Path) -> None:
    write_tree(tmp_path, {"src/a.py": b"x = 1\n"})
    runner = FakeRunner(results=[CommandResult(command="", exit_code=2, output="boom")])
    fixer = DeterministicFixer([_ruff()], runner)
    result = fixer.fix(
        _request(tmp_path, make_issue(path="src/a.py", rule="python:S1481"))
    )
    assert result.stop is StopReason.ERROR
    assert "exit 2" in result.summary


def test_timeout_is_an_error(tmp_path: Path) -> None:
    write_tree(tmp_path, {"src/a.py": b"x = 1\n"})
    runner = FakeRunner(
        results=[CommandResult(command="", exit_code=-1, output="", timed_out=True)]
    )
    fixer = DeterministicFixer([_ruff()], runner)
    result = fixer.fix(
        _request(tmp_path, make_issue(path="src/a.py", rule="python:S1481"))
    )
    assert result.stop is StopReason.ERROR


def test_clean_success_without_change_reports_no_change(tmp_path: Path) -> None:
    write_tree(tmp_path, {"src/a.py": b"x = 1\n"})
    fixer = DeterministicFixer([_ruff()], FakeRunner())
    result = fixer.fix(
        _request(tmp_path, make_issue(path="src/a.py", rule="python:S1481"))
    )
    assert result.stop is None
    assert result.summary == "no change"


def test_fix_without_covering_command_is_an_error(tmp_path: Path) -> None:
    fixer = DeterministicFixer([_ruff()], FakeRunner())
    result = fixer.fix(_request(tmp_path, make_issue(rule="java:S1")))
    assert result.stop is StopReason.ERROR


def test_expired_deadline_is_time_budget_without_running(tmp_path: Path) -> None:
    runner = FakeRunner()
    fixer = DeterministicFixer([_ruff()], runner)
    request = _request(tmp_path, make_issue(path="src/a.py", rule="python:S1481"))
    request = make_request(
        group=request.group,
        workspace=request.workspace,
        deadline=time.monotonic() - 1,
    )
    result = fixer.fix(request)
    assert result.stop is StopReason.TIME_BUDGET
    assert runner.calls == []
