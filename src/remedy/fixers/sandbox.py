"""A sandbox that runs nothing.

Strands falls back to running commands and file operations on the host when no sandbox
is given. The fixer agents must never reach that path, so each agent gets this sandbox.
Every operation raises, and it vends no tools.
"""

from __future__ import annotations

import threading
from collections.abc import AsyncGenerator
from typing import Any

from strands.sandbox import Sandbox
from strands.sandbox.types import ExecutionResult, FileInfo, StreamChunk
from strands.types.tools import AgentTool


class SandboxDenied(RuntimeError):
    """Raised for every operation of the deny-all sandbox."""


def _denied() -> SandboxDenied:
    return SandboxDenied("this agent has no sandbox: execution and file access are off")


class DenySandbox(Sandbox):
    async def execute_streaming(
        self,
        command: str,
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        cancel_signal: threading.Event | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamChunk | ExecutionResult, None]:
        raise _denied()
        yield  # pragma: no cover  # makes this an async generator

    async def execute_code_streaming(
        self,
        code: str,
        language: str,
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        cancel_signal: threading.Event | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamChunk | ExecutionResult, None]:
        raise _denied()
        yield  # pragma: no cover  # makes this an async generator

    async def read_file(self, path: str, **kwargs: Any) -> bytes:
        raise _denied()

    async def write_file(self, path: str, content: bytes, **kwargs: Any) -> None:
        raise _denied()

    async def remove_file(self, path: str, **kwargs: Any) -> None:
        raise _denied()

    async def list_files(self, path: str, **kwargs: Any) -> list[FileInfo]:
        raise _denied()

    def get_tools(self) -> list[AgentTool]:
        return []
