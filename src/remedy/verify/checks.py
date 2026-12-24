"""Runs a check's commands in order, within one shared time limit. A missing command
list is SKIPPED, never PASSED."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Sequence

from remedy.core.models import CheckResult, CheckStatus, CommandResult
from remedy.core.ports import CommandRunner, RemedyError

DETAIL_LIMIT = 4000
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r")
_ERROR_LINE = re.compile(
    r"error|fail|traceback|exception|panic|fatal|assert|undefined|not found", re.I
)


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def excerpt(output: str, limit: int = DETAIL_LIMIT) -> str:
    """The end of the output, plus error lines from earlier, within `limit` characters.
    The earlier error lines keep their order and the tail is never dropped."""
    text = strip_ansi(output)
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    tail: list[str] = []
    used = 0
    budget_tail = limit // 2
    for index in range(len(lines) - 1, -1, -1):
        size = len(lines[index]) + 1
        if used + size > budget_tail:
            break
        tail.append(lines[index])
        used += size
    tail.reverse()
    keep_from = len(lines) - len(tail)
    chosen: list[int] = []
    budget = limit - used - len("\n[...]\n")
    for index in range(keep_from):
        if not _ERROR_LINE.search(lines[index]):
            continue
        size = len(lines[index]) + 1
        if size > budget:
            break
        chosen.append(index)
        budget -= size
    head = [lines[i] for i in chosen]
    body = "\n".join(head + (["[...]"] if head else []) + tail)
    return body[-limit:] if len(body) > limit else body


def _describe(command: str, result: CommandResult) -> str:
    reason = "timed out" if result.timed_out else f"exited {result.exit_code}"
    return f"`{command}` {reason}\n{excerpt(result.output)}".rstrip()


def run_commands(
    name: str,
    commands: Sequence[str],
    runner: CommandRunner,
    timeout: float,
    cancel: threading.Event | None = None,
) -> CheckResult:
    if not commands:
        return CheckResult(name=name, status=CheckStatus.SKIPPED, detail="no commands")
    started = time.monotonic()
    for command in commands:
        if cancel is not None and cancel.is_set():
            return CheckResult(
                name=name,
                status=CheckStatus.FAILED,
                detail="cancelled before the check finished",
                duration_seconds=time.monotonic() - started,
            )
        left = timeout - (time.monotonic() - started)
        if left <= 0:
            return CheckResult(
                name=name,
                status=CheckStatus.FAILED,
                detail=f"no time left for `{command}`",
                duration_seconds=time.monotonic() - started,
            )
        try:
            result = runner.run(command, timeout=left, cancel=cancel)
        except (RemedyError, OSError) as exc:
            return CheckResult(
                name=name,
                status=CheckStatus.FAILED,
                detail=f"`{command}` could not run: {exc}"[:DETAIL_LIMIT],
                duration_seconds=time.monotonic() - started,
            )
        if not result.ok:
            return CheckResult(
                name=name,
                status=CheckStatus.FAILED,
                detail=_describe(command, result),
                duration_seconds=time.monotonic() - started,
            )
    return CheckResult(
        name=name,
        status=CheckStatus.PASSED,
        detail="",
        duration_seconds=time.monotonic() - started,
    )
