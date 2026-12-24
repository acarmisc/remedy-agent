"""Both engines expose exactly the allowed tools, use no sandbox, and touch no cwd."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from remedy.core.ports import RemedyError
from remedy.fixers._fs import Root
from remedy.fixers.engine import allowed_tool_names, build_agent
from remedy.fixers.prompt import system_prompt
from remedy.fixers.sandbox import DenySandbox, SandboxDenied
from remedy.fixers.tools import TOOL_NAMES, ToolGuard, ToolState, build_tools
from tests.fixers.helpers import FakeRunner, ScriptedModel, tree_files

ENGINES = ["harness", "sdk"]


def expected_tools(engine: str) -> set[str]:
    names = set(TOOL_NAMES)
    if engine == "harness":
        names.add("retrieve_context")
    return names


def _agent(engine: str, tmp_path: Path) -> object:
    state = ToolState(
        root=Root(tmp_path),
        runner=FakeRunner(),
        checks={"test": "pytest"},
        can_edit=lambda rel: None,
        files=lambda: tree_files(tmp_path),
        stop=threading.Event(),
    )
    return build_agent(
        engine=engine,  # type: ignore[arg-type]
        model=ScriptedModel([]),
        tools=build_tools(state),
        hooks=[
            ToolGuard(allowed_tool_names(engine), threading.Event())  # type: ignore[arg-type]
        ],
        system_prompt=system_prompt(),
        trace_attributes={},
    )


@pytest.mark.parametrize("engine", ENGINES)
def test_tool_names_are_exactly_the_allowed_set(engine: str, tmp_path: Path) -> None:
    agent = _agent(engine, tmp_path)
    assert set(agent.tool_names) == expected_tools(engine)  # type: ignore[attr-defined]


@pytest.mark.parametrize("engine", ENGINES)
def test_host_tools_are_absent(engine: str, tmp_path: Path) -> None:
    names = set(_agent(engine, tmp_path).tool_names)  # type: ignore[attr-defined]
    forbidden = (
        "shell",
        "write",
        "edit",
        "web_fetch",
        "web_search",
        "subagent",
        "todo_write",
        "programmatic_tool_caller",
        "environment",
    )
    assert not names & set(forbidden)


@pytest.mark.parametrize("engine", ENGINES)
def test_mismatched_tool_set_is_refused(engine: str, tmp_path: Path) -> None:
    state = ToolState(
        root=Root(tmp_path),
        runner=FakeRunner(),
        checks={},
        can_edit=lambda rel: None,
        files=lambda: tree_files(tmp_path),
        stop=threading.Event(),
    )
    tools = build_tools(state)[:-1]  # decline is missing
    with pytest.raises(RemedyError, match="differ from the allowed set"):
        build_agent(
            engine=engine,  # type: ignore[arg-type]
            model=ScriptedModel([]),
            tools=tools,
            hooks=[],
            system_prompt=system_prompt(),
            trace_attributes={},
        )


@pytest.mark.parametrize("engine", ENGINES)
def test_system_prompt_is_ours_and_mentions_no_absent_tool(
    engine: str, tmp_path: Path
) -> None:
    agent = _agent(engine, tmp_path)
    prompt = agent.system_prompt  # type: ignore[attr-defined]
    assert prompt.startswith("You fix one group of SonarQube issues")
    assert "AGENTS.md" not in prompt
    assert "retrieve_context" not in prompt
    assert "Context management" not in prompt


@pytest.mark.parametrize("engine", ENGINES)
def test_sandbox_is_deny_all(engine: str, tmp_path: Path) -> None:
    agent = _agent(engine, tmp_path)
    sandbox = agent.sandbox  # type: ignore[attr-defined]
    assert isinstance(sandbox, DenySandbox)
    assert sandbox.get_tools() == []
    with pytest.raises(SandboxDenied):
        asyncio.run(sandbox.read_file("/etc/passwd"))


@pytest.mark.parametrize("engine", ENGINES)
def test_building_an_agent_does_not_touch_cwd_or_write_files(
    engine: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(home))
    before = Path.cwd()
    ws = tmp_path / "ws"
    ws.mkdir()
    _agent(engine, ws)
    assert Path.cwd() == before
    assert list(work.iterdir()) == []
    assert list(home.iterdir()) == []
    assert list(ws.iterdir()) == []
