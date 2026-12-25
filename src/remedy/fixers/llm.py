"""The model-driven fixer: a fresh agent per attempt, bounded by turns, tokens, time."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from strands import Agent
from strands.agent.agent_result import AgentResult
from strands.models.model import Model
from strands.types.agent import Limits
from strands.types.content import Message
from strands.types.event_loop import StopReason as StrandsStopReason
from strands.types.exceptions import MaxTokensReachedException

from remedy.config.models import BudgetConfig, FixConfig, ModelConfig, Price
from remedy.core.models import FixResult, IssueGroup, StopReason, Usage
from remedy.core.ports import CommandRunner, FixRequest
from remedy.fixers._fs import Root
from remedy.fixers.engine import (
    Engine,
    allowed_tool_names,
    build_agent,
    make_model,
    secret_values,
)
from remedy.fixers.playbook import check_dirs
from remedy.fixers.prompt import PROMPT_VERSION, render_task, system_prompt
from remedy.fixers.tools import ToolGuard, ToolState, build_tools

ModelFactory = Callable[[str, tuple[str, ...]], Model]
_POLL_SECONDS: Final = 0.05
_STOP_SECONDS: Final = 10.0
_CHECK_CAP_SECONDS: Final = 600.0
_TOKEN_STOPS: Final = frozenset({"limit_total_tokens", "limit_output_tokens"})
_DONE_STOPS: Final = frozenset({"end_turn", "stop_sequence"})
# Long tokens with both letters and digits look like keys. Plain identifiers do not.
_SECRET_LIKE: Final = re.compile(r"(?=\S*\d)(?=\S*[A-Za-z])[A-Za-z0-9_\-./+=]{20,}")
_MAX_SUMMARY: Final = 160
_MAX_ACCOUNT: Final = 4000


@dataclass
class _Record:
    """What one attempt left behind. Kept even when the attempt raises."""

    model_id: str = ""
    agent: Agent | None = None
    result: AgentResult | None = None


class LlmFixer:
    name = "llm"

    def __init__(
        self,
        mission_name: str,
        model: ModelConfig,
        fix: FixConfig,
        budget: BudgetConfig,
        runner: CommandRunner,
        checks: Mapping[str, str],
        can_edit: Callable[[str], str | None],
        trace_attributes: Mapping[str, str | int | float | bool],
        model_factory: ModelFactory | None = None,
    ) -> None:
        self._model = model
        self._budget = budget
        self._runner = runner
        self._checks = dict(checks)
        self._can_edit = can_edit
        self._trace = dict(trace_attributes)
        check_dirs(fix.playbooks)
        self._playbooks = fix.playbooks
        self._system = system_prompt()
        self._tags = (f"mission:{mission_name}", "agent:remedy")
        self._factory: ModelFactory = model_factory or (
            lambda model_id, tags: make_model(model, model_id, tags)
        )
        self.prompt_version = PROMPT_VERSION

    def applies(self, group: IssueGroup) -> bool:
        return True

    def fix(self, request: FixRequest) -> FixResult:
        record = _Record()
        try:
            stop, summary = self._execute(request, record)
        except Exception as exc:
            stop, summary = StopReason.ERROR, _error_summary(exc, _secrets())
        usage = _usage(record, self._model.prices)
        return FixResult(fixer=self.name, summary=summary, usage=usage, stop=stop)

    def _execute(
        self, request: FixRequest, record: _Record
    ) -> tuple[StopReason | None, str]:
        if request.cancel.is_set():
            return StopReason.CANCELLED, "cancelled before the attempt started"
        now = time.monotonic()
        if now >= request.deadline:
            return StopReason.TIME_BUDGET, "deadline passed before the attempt started"
        if request.max_tokens < 1:
            return StopReason.TOKEN_BUDGET, "no token budget left for this group"
        record.model_id = request.model_id or self._model.default
        stop_event = threading.Event()
        root = Root(Path(request.workspace.root))
        state = ToolState(
            root=root,
            files=request.workspace.files,
            runner=self._runner,
            checks=self._checks,
            can_edit=self._can_edit,
            stop=stop_event,
            check_timeout=max(1.0, min(_CHECK_CAP_SECONDS, request.deadline - now)),
        )
        guard = ToolGuard(allowed_tool_names(self._engine()), stop_event)
        model = self._factory(record.model_id, self._tags)
        agent = build_agent(
            engine=self._engine(),
            model=model,
            tools=build_tools(state),
            hooks=[guard],
            system_prompt=self._system,
            trace_attributes=self._trace,
        )
        record.agent = agent
        prompt = render_task(
            group=request.group,
            rules=list(request.rules),
            attempt=request.attempt,
            feedback=request.feedback,
            previous_diff=request.previous_diff,
            checks=list(self._checks),
            root=root,
            playbooks=self._playbooks,
        )
        limits: Limits = {
            "turns": self._budget.turns_per_attempt,
            "total_tokens": request.max_tokens,
        }
        watchdog = _Watchdog(request, stop_event)
        watchdog.start()
        try:
            result = asyncio.run(_invoke(agent, prompt, limits, stop_event))
            record.result = result
            raw = result.stop_reason if result is not None else "cancelled"
        except MaxTokensReachedException:
            result, raw = None, "max_tokens"
        finally:
            watchdog.stop()
        stop, summary = _classify(raw, state, guard, watchdog.reason)
        if stop is None and result is not None:
            # The model's own account goes to the reviewer. It is untrusted text; the
            # pull request renders it inert.
            summary = _final_text(result.message) or summary
        return stop, summary

    def _engine(self) -> Engine:
        return self._model.engine


async def _invoke(
    agent: Agent, prompt: str, limits: Limits, stop: threading.Event
) -> AgentResult | None:
    """Run the agent, or None when it does not stop by itself after `stop` is set.

    The agent looks at the signal between chunks only. A gateway that keeps a stalled
    call alive with comments sends none, and would hold the run for as long as it likes.
    """
    call = asyncio.ensure_future(
        agent.invoke_async(prompt, limits=limits, cancel_signal=stop)
    )
    while not stop.is_set():
        if (await asyncio.wait({call}, timeout=_POLL_SECONDS))[0]:
            return call.result()
    if not (await asyncio.wait({call}, timeout=_STOP_SECONDS))[0]:
        call.cancel()
        await asyncio.wait({call})
    return None if call.cancelled() else call.result()


class _Watchdog:
    """Sets the agent's stop event at the deadline, or when the caller cancels."""

    def __init__(self, request: FixRequest, stop: threading.Event) -> None:
        self._request = request
        self._stop = stop
        self._done = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="remedy-fix-watchdog", daemon=True
        )
        self.reason: StopReason | None = None

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._done.wait(_POLL_SECONDS):
            if self._request.cancel.is_set():
                self.reason = StopReason.CANCELLED
            elif time.monotonic() >= self._request.deadline:
                self.reason = StopReason.TIME_BUDGET
            else:
                continue
            self._stop.set()
            return


def _classify(
    raw: StrandsStopReason,
    state: ToolState,
    guard: ToolGuard,
    watchdog: StopReason | None,
) -> tuple[StopReason | None, str]:
    if state.declined is not None:
        return StopReason.DECLINED, state.declined
    if guard.stuck is not None:
        return StopReason.STUCK, guard.stuck
    if watchdog is StopReason.TIME_BUDGET:
        return watchdog, "deadline reached; the attempt was stopped"
    if watchdog is StopReason.CANCELLED:
        return watchdog, "cancelled by the caller"
    if raw in _DONE_STOPS:
        return None, f"{len(state.edited)} file(s) changed in {state.edits} edit(s)"
    if raw == "cancelled":
        return StopReason.CANCELLED, "the agent was cancelled"
    if raw == "max_tokens":
        return StopReason.STUCK, "one reply was cut at model.max_output_tokens"
    if raw in _TOKEN_STOPS:
        return StopReason.TOKEN_BUDGET, f"token limit reached ({raw})"
    if raw == "limit_turns":
        return StopReason.STUCK, "turn budget exhausted before the fix was finished"
    return StopReason.ERROR, f"the model stopped with {raw}"


def _final_text(message: Message) -> str:
    texts = [block["text"] for block in message["content"] if "text" in block]
    return "\n".join(texts).strip()[:_MAX_ACCOUNT]


def _usage(record: _Record, prices: Mapping[str, Price]) -> Usage:
    """All usage of the attempt, including auxiliary calls such as context summaries.

    With a result, the invocation context holds every model call of the request, split
    by model. Without one (the attempt raised or hit the output limit), only this
    agent's own calls are known, so auxiliary calls made before the failure are missed.
    """
    context = record.result.invocation_context if record.result is not None else None
    if context is not None:
        total = Usage()
        for entry in context.usage_by_model:
            part = _normalise(entry.usage, entry.model_id or record.model_id, prices, 0)
            total = total + part
        return total.model_copy(update={"turns": int(context.usage["turns_taken"])})
    if record.agent is None:
        return Usage()
    metrics = record.agent.event_loop_metrics
    return _normalise(
        metrics.accumulated_usage, record.model_id, prices, metrics.cycle_count
    )


def _normalise(
    acc: Mapping[str, object], model_id: str, prices: Mapping[str, Price], turns: int
) -> Usage:
    """Usage with cache tokens kept apart from input_tokens.

    Strands defines inputTokens as including cache tokens exactly when inputTokens plus
    outputTokens equals totalTokens. OpenAI-style models report it that way. Bedrock
    reports cache tokens beside inputTokens, so its totalTokens is larger.
    """
    reported_input = _count(acc, "inputTokens")
    output = _count(acc, "outputTokens")
    total = _count(acc, "totalTokens")
    cache_read = _count(acc, "cacheReadInputTokens")
    cache_write = _count(acc, "cacheWriteInputTokens")
    if reported_input + output == total:
        uncached = max(reported_input - cache_read - cache_write, 0)
    else:
        uncached = reported_input
    cost = 0.0
    price = prices.get(model_id)
    if price is not None:
        cost = price.cost(uncached, output, cache_read, cache_write)
    return Usage(
        input_tokens=uncached,
        output_tokens=output,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        cost_usd=cost,
        turns=turns,
    )


def _count(acc: Mapping[str, object], key: str) -> int:
    value = acc.get(key, 0)
    return value if isinstance(value, int) else 0


def _error_summary(exc: BaseException, secrets: list[str]) -> str:
    message = " ".join(str(exc).split())
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[redacted]")
    message = _SECRET_LIKE.sub("[redacted]", message)[:_MAX_SUMMARY]
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _secrets() -> list[str]:
    try:
        return secret_values()
    except Exception:
        return []
