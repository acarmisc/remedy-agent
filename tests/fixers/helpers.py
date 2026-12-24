"""Test doubles: a scripted strands Model, a fake workspace, request and runner."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from strands.models.model import Model
from strands.types.content import Messages
from strands.types.tools import ToolSpec

from remedy.core.models import CommandResult, Issue, IssueGroup, RuleInfo, Severity
from remedy.core.ports import FixRequest, Workspace


@dataclass(frozen=True)
class Turn:
    """One model reply: any number of tool calls, or text, with optional usage.

    A call's arguments may be a function of the request JSON the model has seen. That
    lets a test fetch an id that an earlier tool result showed.
    """

    calls: tuple[tuple[str, Any], ...] = ()
    text: str = "done"
    usage: dict[str, int] | None = None
    stop: str | None = None


def call(
    tool_name: str, usage: dict[str, int] | None = None, /, **arguments: Any
) -> Turn:
    return Turn(calls=((tool_name, arguments),), usage=usage)


def calls(
    *pairs: tuple[str, dict[str, Any]], usage: dict[str, int] | None = None
) -> Turn:
    """Several tool calls in one model reply, run in the order given."""
    return Turn(calls=tuple(pairs), usage=usage)


def say(
    text: str, usage: dict[str, int] | None = None, stop: str | None = None
) -> Turn:
    return Turn(text=text, usage=usage, stop=stop)


def _events(turn: Turn) -> Iterator[dict[str, Any]]:
    yield {"messageStart": {"role": "assistant"}}
    if turn.calls:
        for name, arguments in turn.calls:
            yield {
                "contentBlockStart": {
                    "start": {
                        "toolUse": {
                            "name": name,
                            "toolUseId": f"tu-{uuid.uuid4().hex[:8]}",
                        }
                    }
                }
            }
            yield {
                "contentBlockDelta": {
                    "delta": {"toolUse": {"input": json.dumps(arguments)}}
                }
            }
            yield {"contentBlockStop": {}}
        stop = turn.stop or "tool_use"
    else:
        yield {"contentBlockStart": {"start": {}}}
        yield {"contentBlockDelta": {"delta": {"text": turn.text}}}
        yield {"contentBlockStop": {}}
        stop = turn.stop or "end_turn"
    yield {"messageStop": {"stopReason": stop}}
    if turn.usage is not None:
        yield {"metadata": {"usage": turn.usage, "metrics": {"latencyMs": 0}}}


class ScriptedModel(Model):
    """Replays turns in order. Once the script runs out it ends with a text reply.

    `seen` receives a JSON snapshot of the messages sent at every call, so tests can
    check what the model was shown. `delay` pauses before each event, so that a
    deadline or cancellation can land during the run.
    """

    def __init__(
        self,
        turns: Sequence[Turn | Callable[[str], Turn]],
        *,
        delay: float = 0.0,
        fail_with: BaseException | None = None,
        seen: list[Any] | None = None,
        context_window_limit: int | None = 200_000,
        aux_usage: dict[str, int] | None = None,
        auto_usage: bool = False,
    ) -> None:
        self._turns = list(turns)
        self._auto_usage = auto_usage
        self._aux_usage = aux_usage
        self._index = 0
        self._delay = delay
        self._fail = fail_with
        self._window = context_window_limit
        self.seen: list[Any] = seen if seen is not None else []
        # Calls without tool specs are auxiliary calls, such as context summarisation.
        self.aux_calls: list[str] = []

    def format_chunk(self, event: Any) -> Any:
        return event

    def format_request(
        self,
        messages: Messages,
        tool_specs: list[ToolSpec] | None = None,
        system_prompt: str | None = None,
    ) -> Any:
        return None

    def get_config(self) -> Any:
        return {} if self._window is None else {"context_window_limit": self._window}

    def update_config(self, **model_config: Any) -> None:
        return None

    async def structured_output(
        self,
        output_model: type[BaseModel],
        prompt: Messages,
        system_prompt: str | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[Any, None]:
        raise NotImplementedError
        yield  # pragma: no cover

    async def stream(
        self,
        messages: Messages,
        tool_specs: list[ToolSpec] | None = None,
        system_prompt: str | None = None,
        tool_choice: Any | None = None,
        *,
        system_prompt_content: Any = None,
        **kwargs: Any,
    ) -> AsyncGenerator[Any, None]:
        request = json.dumps(messages, default=str)
        self.seen.append(json.loads(request))
        if self._fail is not None:
            raise self._fail
        if not tool_specs:
            self.aux_calls.append(request)
            turn = say("SUMMARY OF EARLIER MESSAGES", usage=self._aux_usage)
        elif self._index < len(self._turns):
            entry = self._turns[self._index]
            turn = entry(request) if callable(entry) else entry
            if self._auto_usage and turn.usage is None:
                # Input as roughly four characters per token, as a provider reports.
                tokens = len(request) // 4
                turn = dataclasses.replace(
                    turn,
                    usage={
                        "inputTokens": tokens,
                        "outputTokens": 20,
                        "totalTokens": tokens + 20,
                    },
                )
        else:
            turn = say("no more scripted turns")
        if tool_specs:
            self._index += 1
        for event in _events(turn):
            if self._delay:
                await asyncio.sleep(self._delay)
            yield event


def tree_files(root: Path) -> list[str]:
    """Links included, as git lists them."""
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if (p.is_symlink() or p.is_file()) and ".git" not in p.parts
    )


@dataclass
class FakeWorkspace:
    root: Path
    base_sha: str = "base"

    def reset(self) -> None:
        return None

    def diff(self) -> str:
        """A stand-in for the real diff: the content of every regular file."""
        parts: list[str] = []
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and ".git" not in path.parts:
                parts.append(
                    f"{path.relative_to(self.root)}\n{path.read_bytes().hex()}"
                )
        return "\n".join(parts)

    def changes(self) -> Sequence[Any]:
        return ()

    def is_ignored(self, path: str) -> bool:
        return False

    def files(self) -> Sequence[str]:
        return tree_files(self.root)

    def read_base(self, path: str) -> bytes | None:
        return None


def make_request(
    *, group: IssueGroup, workspace: Workspace, **changes: Any
) -> FixRequest:
    values: dict[str, Any] = {
        "group": group,
        "rules": (),
        "workspace": workspace,
        "attempt": 1,
        "feedback": "",
        "previous_diff": "",
        "model_id": None,
        "max_tokens": 100_000,
        "deadline": time.monotonic() + 60,
        "cancel": threading.Event(),
    }
    return FixRequest(**(values | changes))


@dataclass
class FakeRunner:
    results: list[CommandResult] = field(default_factory=list)
    calls: list[tuple[str, float]] = field(default_factory=list)
    on_run: Any = None

    def run(
        self,
        command: str,
        *,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> CommandResult:
        self.calls.append((command, timeout))
        if self.on_run is not None:
            self.on_run()
        if self.results:
            result = self.results.pop(0)
            return result.model_copy(update={"command": command})
        return CommandResult(command=command, exit_code=0, output="ok")


def make_issue(
    key: str = "AX1",
    rule: str = "python:S1481",
    path: str = "src/app.py",
    line: int | None = 2,
    message: str = "Remove this unused variable.",
    end_line: int | None = None,
) -> Issue:
    return Issue(
        key=key,
        rule=rule,
        severity=Severity.MEDIUM,
        message=message,
        path=path,
        line=line,
        end_line=end_line,
    )


def make_group(*issues: Issue) -> IssueGroup:
    selected = issues or (make_issue(),)
    return IssueGroup(
        id="0123456789ab",
        issues=tuple(selected),
        fingerprints=tuple(issue.key for issue in selected),
    )


def make_rule(key: str = "python:S1481") -> RuleInfo:
    return RuleInfo(
        key=key, name="Unused local variable", language="py", description="Remove it."
    )


def write_tree(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
