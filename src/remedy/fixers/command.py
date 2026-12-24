"""Deterministic fixers: a trusted, permissively licensed tool replaces the model."""

from __future__ import annotations

import shlex
import time
from collections.abc import Sequence
from fnmatch import fnmatchcase
from typing import Final

from remedy.config.models import CommandFixer
from remedy.core.models import FixResult, IssueGroup, StopReason
from remedy.core.ports import CommandRunner, FixRequest

PLACEHOLDER: Final = "{paths}"
DEFAULT_TIMEOUT_SECONDS: Final = 600.0


class DeterministicFixer:
    name = "deterministic"

    def __init__(
        self,
        commands: Sequence[CommandFixer],
        runner: CommandRunner,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._commands = tuple(commands)
        self._runner = runner
        self._timeout = timeout_seconds

    def applies(self, group: IssueGroup) -> bool:
        return self._match(group) is not None

    def fix(self, request: FixRequest) -> FixResult:
        command = self._match(request.group)
        if command is None:
            return self._result(
                f"{self.name}:none", "no command covers these rules", StopReason.ERROR
            )
        paths = request.group.paths
        if not paths or not all(_safe_path(path) for path in paths):
            return self._result(
                f"{self.name}:{command.name}",
                "refused: a path is not repository-relative",
                StopReason.ERROR,
            )
        quoted = " ".join(shlex.quote(_as_argument(path)) for path in paths)
        line = command.command.replace(PLACEHOLDER, quoted)
        remaining = request.deadline - time.monotonic()
        if remaining <= 0:
            return self._result(
                f"{self.name}:{command.name}", "deadline passed", StopReason.TIME_BUDGET
            )
        before = request.workspace.diff()
        result = self._runner.run(
            line, timeout=min(self._timeout, remaining), cancel=request.cancel
        )
        changed = request.workspace.diff() != before
        label = f"{self.name}:{command.name}"
        if result.timed_out:
            return self._result(label, "command timed out", StopReason.ERROR)
        if result.exit_code != 0 and not changed:
            return self._result(
                label, f"exit {result.exit_code} and no change", StopReason.ERROR
            )
        if result.exit_code != 0:
            return self._result(
                label,
                f"exit {result.exit_code}; the tree changed and the verifier decides",
                None,
            )
        return self._result(label, "changed" if changed else "no change", None)

    def _match(self, group: IssueGroup) -> CommandFixer | None:
        rules = group.rules
        if not rules:
            return None
        for command in self._commands:
            if all(
                any(fnmatchcase(rule, pattern) for pattern in command.rules)
                for rule in rules
            ):
                return command
        return None

    def _result(self, label: str, summary: str, stop: StopReason | None) -> FixResult:
        return FixResult(fixer=label, summary=summary, stop=stop)


def _safe_path(path: str) -> bool:
    if not path or "\x00" in path or path.startswith("/"):
        return False
    return ".." not in path.split("/")


def _as_argument(path: str) -> str:
    return f"./{path}" if path.startswith("-") else path
