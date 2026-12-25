"""What the sandboxes refuse, and whom a sweep kills. Needs neither Linux nor root."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import pytest

from remedy.core.ports import RemedyError
from remedy.fixers.sandbox import DenySandbox, SandboxDenied
from remedy.sandbox import local
from remedy.sandbox.local import LocalRunner


def test_linked_directories_are_refused(tmp_path: Path) -> None:
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    link.symlink_to(real)
    with pytest.raises(RemedyError, match="real directory"):
        LocalRunner(link, tmp_path / "home")
    with pytest.raises(RemedyError, match="must not be a symlink"):
        LocalRunner(real, link)


@pytest.mark.parametrize(
    ("command", "timeout"), [("", 1.0), ("a\x00b", 1.0), ("true", 0.0)]
)
def test_unusable_requests_are_refused(
    tmp_path: Path, command: str, timeout: float
) -> None:
    with pytest.raises(RemedyError):
        LocalRunner(tmp_path, tmp_path / "home").run(command, timeout=timeout)


def test_a_process_that_survives_makes_the_sandbox_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill = local._kill_tree

    def survivor(pid: int, marker: str, before: frozenset[int]) -> bool:
        kill(pid, marker, before)
        return False

    monkeypatch.setattr(local, "_kill_tree", survivor)
    with pytest.raises(RemedyError, match="the sandbox is unsafe"):
        LocalRunner(tmp_path, tmp_path / "home").run("true", timeout=10)


def test_a_sweep_finds_descendants_orphans_and_marked_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    me = os.getpid()
    processes = {
        me: (1, "S", True),  # never the agent itself
        1001: (me, "Z", False),  # the shell, already dead
        1002: (1001, "S", False),  # its child
        1003: (me, "S", False),  # an orphan that the agent adopted
        1004: (1003, "S", False),  # and its child
        1005: (1, "S", True),  # detached, but it carries the marker
        1006: (me, "S", False),  # a child from before the run
        1007: (1, "S", False),  # somebody else
    }
    monkeypatch.setattr(local, "_scan", lambda _marker: processes)
    assert local._own_children() == {1001, 1003, 1006}
    found = local._victims(1001, "run", frozenset({1006}))
    assert found == {1002, 1003, 1004, 1005}


def test_the_sandbox_of_the_model_denies_everything() -> None:
    sandbox = DenySandbox()

    async def command() -> None:
        async for _ in sandbox.execute_streaming("id"):
            pass

    async def code() -> None:
        async for _ in sandbox.execute_code_streaming("1", "python"):
            pass

    calls: list[Callable[[], Awaitable[object]]] = [
        command,
        code,
        lambda: sandbox.read_file("a"),
        lambda: sandbox.write_file("a", b""),
        lambda: sandbox.remove_file("a"),
        lambda: sandbox.list_files("."),
    ]

    async def scenario() -> None:
        for call in calls:
            with pytest.raises(SandboxDenied):
                await call()

    anyio.run(scenario)
    assert sandbox.get_tools() == []
