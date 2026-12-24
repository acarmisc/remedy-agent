from __future__ import annotations

import threading

from remedy.core.models import CheckStatus, CommandResult
from remedy.core.ports import RemedyError
from remedy.verify.checks import DETAIL_LIMIT, excerpt, run_commands, strip_ansi


class ScriptedRunner:
    def __init__(self, results: dict[str, CommandResult | Exception]) -> None:
        self.results = results
        self.calls: list[str] = []

    def run(
        self,
        command: str,
        *,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> CommandResult:
        self.calls.append(command)
        outcome = self.results.get(
            command, CommandResult(command=command, exit_code=0, output="")
        )
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _res(
    command: str, code: int = 0, output: str = "", timed_out: bool = False
) -> CommandResult:
    return CommandResult(
        command=command, exit_code=code, output=output, timed_out=timed_out
    )


def test_empty_command_list_is_skipped_never_passed() -> None:
    runner = ScriptedRunner({})
    result = run_commands("build", [], runner, timeout=5)
    assert result.status is CheckStatus.SKIPPED
    assert runner.calls == []


def test_all_passing_commands_pass() -> None:
    runner = ScriptedRunner({})
    result = run_commands("test", ["a", "b"], runner, timeout=5)
    assert result.status is CheckStatus.PASSED
    assert runner.calls == ["a", "b"]


def test_stops_at_first_failure() -> None:
    runner = ScriptedRunner({"b": _res("b", code=2, output="boom")})
    result = run_commands("test", ["a", "b", "c"], runner, timeout=5)
    assert result.status is CheckStatus.FAILED
    assert runner.calls == ["a", "b"]
    assert "`b` exited 2" in result.detail
    assert "boom" in result.detail


def test_timeout_is_reported_as_failure() -> None:
    runner = ScriptedRunner({"a": _res("a", code=124, timed_out=True)})
    result = run_commands("test", ["a"], runner, timeout=5)
    assert result.status is CheckStatus.FAILED
    assert "timed out" in result.detail


def test_runner_error_is_failed_not_raised() -> None:
    runner = ScriptedRunner({"a": RemedyError("pipe broke")})
    result = run_commands("test", ["a"], runner, timeout=5)
    assert result.status is CheckStatus.FAILED
    assert "pipe broke" in result.detail


def test_os_error_is_failed_not_raised() -> None:
    runner = ScriptedRunner({"a": OSError(2, "missing")})
    assert run_commands("test", ["a"], runner, timeout=5).status is CheckStatus.FAILED


def test_cancel_before_start_is_failed() -> None:
    cancel = threading.Event()
    cancel.set()
    runner = ScriptedRunner({})
    result = run_commands("test", ["a"], runner, timeout=5, cancel=cancel)
    assert result.status is CheckStatus.FAILED
    assert runner.calls == []


def test_ansi_is_stripped() -> None:
    assert strip_ansi("\x1b[31mred\x1b[0m\r") == "red"
    assert strip_ansi("\x1b]0;title\x07text") == "text"


def test_detail_is_bounded_and_keeps_error_lines_and_tail() -> None:
    noise = [f"ok line {i}" for i in range(5000)]
    noise[10] = "ERROR: first real failure"
    noise[2000] = "AssertionError: middle failure"
    noise[-1] = "FAILED tests/test_x.py::test_last - final"
    text = "\x1b[1m" + "\n".join(noise)
    detail = excerpt(text)
    assert len(detail) <= DETAIL_LIMIT
    assert "ERROR: first real failure" in detail
    assert "AssertionError: middle failure" in detail
    assert detail.endswith("FAILED tests/test_x.py::test_last - final")
    assert "\x1b" not in detail


def test_short_output_is_returned_whole() -> None:
    assert excerpt("one\ntwo\n") == "one\ntwo\n"


def test_failure_detail_is_bounded() -> None:
    output = "\n".join(f"error {i} " + "x" * 100 for i in range(2000))
    runner = ScriptedRunner({"a": _res("a", code=1, output=output)})
    result = run_commands("build", ["a"], runner, timeout=5)
    assert result.status is CheckStatus.FAILED
    assert len(result.detail) <= DETAIL_LIMIT + 200
