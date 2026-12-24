"""Context management, auxiliary accounting, sequencing and cancellation, end to end."""

from __future__ import annotations

import json
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from strands.tools.executors import SequentialToolExecutor

from remedy.config.models import BudgetConfig, FixConfig, ModelConfig, Price
from remedy.core.models import CommandResult, StopReason
from remedy.core.ports import FixRequest
from remedy.fixers.engine import allowed_tool_names, build_agent, make_model
from remedy.fixers.llm import LlmFixer
from remedy.fixers.prompt import system_prompt
from remedy.fixers.tools import ToolGuard
from tests.fixers.helpers import (
    FakeRunner,
    FakeWorkspace,
    ScriptedModel,
    call,
    calls,
    make_group,
    make_issue,
    make_request,
    make_rule,
    say,
    tree_files,
    write_tree,
)

PRICES = {"m-default": Price(input=1.0, output=2.0)}
BIG_LINE = "x" * 45


def _big_file(root: Path) -> None:
    lines = "".join(f"line {n:5d} {BIG_LINE}\n" for n in range(1, 1201))
    write_tree(root, {"big.txt": lines.encode("utf-8")})


def _first_ref(request: str) -> str:
    match = re.search(r"\[ref: ([^\]\s]+)\]", request)
    assert match is not None, "no offload reference in the conversation"
    return match.group(1)


def _fixer(
    root: Path,
    turns: list[Any],
    *,
    engine: str = "harness",
    window: int | None = None,
    aux_usage: dict[str, int] | None = None,
    runner: Any = None,
    max_tokens: int = 10_000_000,
    holder: list[ScriptedModel] | None = None,
) -> tuple[LlmFixer, FixRequest]:
    models = holder if holder is not None else []

    def factory(model_id: str, tags: tuple[str, ...]) -> ScriptedModel:
        model = ScriptedModel(
            turns,
            context_window_limit=window or 200_000,
            aux_usage=aux_usage,
            auto_usage=True,
        )
        models.append(model)
        return model

    fixer = LlmFixer(
        "demo",
        ModelConfig(
            provider="openai_compatible",
            base_url="http://127.0.0.1:9/v1",
            default="m-default",
            engine=engine,  # type: ignore[arg-type]
            prices=PRICES,
        ),
        FixConfig(),
        BudgetConfig(turns_per_attempt=60),
        runner or FakeRunner(),
        {"test": "make test"},
        lambda rel: None,
        {},
        model_factory=factory,
    )
    request = make_request(
        group=make_group(make_issue(path="big.txt", line=1)),
        workspace=FakeWorkspace(root),
        rules=[make_rule()],
        max_tokens=max_tokens,
    )
    return fixer, request


def _reads() -> list[Any]:
    return [
        call("read_file", path="big.txt", start=1, end=400),
        call("read_file", path="big.txt", start=401, end=800),
        call("read_file", path="big.txt", start=801, end=1200),
    ]


# --- offloading ---------------------------------------------------------------


def test_offloaded_result_is_retrievable_and_still_untrusted(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    holder: list[ScriptedModel] = []
    script: list[Any] = [
        *_reads(),
        lambda req: call("retrieve_context", reference=_first_ref(req)),
        say("done"),
    ]
    fixer, request = _fixer(ws, script, holder=holder)
    result = fixer.fix(request)
    assert result.stop is None
    model = holder[0]
    before_retrieve = json.dumps(model.seen[3])
    assert "[ref: " in before_retrieve
    # Line 200 sits in the first read's original result, not in its preview.
    assert "   200| " not in before_retrieve
    after_retrieve = json.dumps(model.seen[4])
    assert "   200| " in after_retrieve
    # Content that comes back is still inside an untrusted wrapper.
    assert "<untrusted id=" in after_retrieve


def test_offloading_keeps_the_conversation_below_its_size(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    holder: list[ScriptedModel] = []
    fixer, request = _fixer(ws, [*_reads(), say("done")], holder=holder)
    fixer.fix(request)
    final = json.dumps(holder[0].seen[-1])
    assert len(final) < 3 * 24_000 * 1.2


# --- auxiliary calls --------------------------------------------------------------


def test_summarisation_calls_are_counted_in_usage(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    holder: list[ScriptedModel] = []
    # Distinct numbers, so that any counted auxiliary usage is unmistakable.
    aux = {"inputTokens": 123_457, "outputTokens": 7_777, "totalTokens": 131_234}
    script = [
        call("read_file", path="big.txt", start=i * 20 + 1, end=i * 20 + 20)
        for i in range(25)
    ]
    fixer, request = _fixer(
        ws, [*script, say("done")], window=3_000, aux_usage=aux, holder=holder
    )
    result = fixer.fix(request)
    assert holder[0].aux_calls, "expected a summarisation call at this window size"
    aux_calls = len(holder[0].aux_calls)
    assert result.usage.input_tokens >= 123_457 * aux_calls
    assert result.usage.output_tokens >= 7_777 * aux_calls


def test_auxiliary_usage_counts_toward_the_run_limit_without_stopping_the_summary(
    tmp_path: Path,
) -> None:
    """A summary call is not stopped by the limit, so it can finish over the budget.

    The overrun is then visible in usage, and the loop stops at its next turn boundary.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    holder: list[ScriptedModel] = []
    aux = {"inputTokens": 1_000_000, "outputTokens": 1_000, "totalTokens": 1_001_000}
    script = [
        call("read_file", path="big.txt", start=i * 20 + 1, end=i * 20 + 20)
        for i in range(25)
    ]
    fixer, request = _fixer(
        ws,
        [*script, say("done")],
        window=3_000,
        aux_usage=aux,
        max_tokens=1_100_000,
        holder=holder,
    )
    result = fixer.fix(request)
    assert holder[0].aux_calls, "expected a summarisation call at this window size"
    assert result.usage.total_tokens >= 1_000_000
    assert result.stop is StopReason.TOKEN_BUDGET


# --- filesystem silence ------------------------------------------------------------


@pytest.mark.parametrize("engine", ["harness", "sdk"])
def test_nothing_is_written_to_cwd_home_or_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    work, home, temp = tmp_path / "cwd", tmp_path / "home", tmp_path / "tmp"
    for directory in (work, home, temp):
        directory.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    aux = {"inputTokens": 5, "outputTokens": 5, "totalTokens": 10}
    fixer, request = _fixer(
        ws, [*_reads(), say("done")], engine=engine, window=3_000, aux_usage=aux
    )
    fixer.fix(request)
    assert list(work.iterdir()) == []
    assert list(home.iterdir()) == []
    assert list(temp.iterdir()) == []


# --- caching ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "flag", "expect_points"),
    [
        ("litellm", True, True),
        ("litellm", False, False),
        ("openai_compatible", True, False),
    ],
)
def test_cache_points_only_for_litellm_with_the_flag(
    monkeypatch: pytest.MonkeyPatch, provider: str, flag: bool, expect_points: bool
) -> None:
    monkeypatch.setenv("REMEDY_LLM_API_KEY", "k" + "1" * 24)
    cfg = ModelConfig(
        provider=provider,  # type: ignore[arg-type]
        base_url="http://127.0.0.1:9/v1",
        default="m",
        prompt_caching=flag,
    )
    model = make_model(cfg, "m", ("mission:x", "agent:remedy"))
    params = model.get_config()["params"]
    extra = params.get("extra_body", {})
    assert ("cache_control_injection_points" in extra) is expect_points
    assert params["max_tokens"] == cfg.max_output_tokens
    assert "temperature" not in params


def test_litellm_metadata_tags_are_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMEDY_LLM_API_KEY", "k" + "1" * 24)
    cfg = ModelConfig(provider="litellm", base_url="http://127.0.0.1:9/v1", default="m")
    model = make_model(cfg, "m", ("mission:x", "agent:remedy"))
    tags = model.get_config()["params"]["extra_body"]["metadata"]["tags"]
    assert tags == ["mission:x", "agent:remedy"]


# --- sequencing, summary and cancellation -------------------------------------------


class _TimedRunner:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.spans: list[tuple[str, float, float]] = []

    def run(
        self, command: str, *, timeout: float, cancel: threading.Event | None = None
    ) -> CommandResult:
        start = time.monotonic()
        time.sleep(self.delay)
        self.spans.append((command, start, time.monotonic()))
        return CommandResult(command=command, exit_code=0, output="ok")


@pytest.mark.parametrize("engine", ["harness", "sdk"])
def test_two_calls_in_one_turn_run_one_after_the_other(
    tmp_path: Path, engine: str
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    runner = _TimedRunner(delay=0.2)
    script = [
        calls(("run_check", {"name": "test"}), ("run_check", {"name": "test"})),
        say("ok"),
    ]
    fixer, request = _fixer(ws, script, engine=engine, runner=runner)
    result = fixer.fix(request)
    assert result.stop is None
    assert len(runner.spans) == 2
    first, second = runner.spans
    assert second[1] >= first[2]


def test_sequential_executor_is_configured_for_both_engines(tmp_path: Path) -> None:
    from remedy.fixers._fs import Root
    from remedy.fixers.tools import ToolState, build_tools

    state = ToolState(
        root=Root(tmp_path),
        runner=FakeRunner(),
        checks={},
        can_edit=lambda rel: None,
        files=lambda: tree_files(tmp_path),
        stop=threading.Event(),
    )
    for engine in ("harness", "sdk"):
        agent = build_agent(
            engine=engine,
            model=ScriptedModel([]),
            tools=build_tools(state),
            hooks=[ToolGuard(allowed_tool_names(engine), threading.Event())],
            system_prompt=system_prompt(),
            trace_attributes={},
        )
        assert isinstance(agent.tool_executor, SequentialToolExecutor)


@pytest.mark.parametrize("engine", ["harness", "sdk"])
def test_final_text_becomes_the_summary(tmp_path: Path, engine: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    fixer, request = _fixer(
        ws, [say("Removed the unused variable in app.py.")], engine=engine
    )
    result = fixer.fix(request)
    assert result.stop is None
    assert result.summary == "Removed the unused variable in app.py."


def test_final_text_is_capped(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)
    fixer, request = _fixer(ws, [say("s" * 9000)])
    result = fixer.fix(request)
    assert len(result.summary) == 4000


def test_cancel_during_a_blocking_tool_returns_within_two_seconds(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _big_file(ws)

    class BlockingRunner:
        def run(
            self, command: str, *, timeout: float, cancel: threading.Event | None = None
        ) -> CommandResult:
            assert cancel is not None
            cancel.wait(30)
            return CommandResult(
                command=command, exit_code=-1, output="", timed_out=False
            )

    fixer, request = _fixer(
        ws, [call("run_check", name="test"), say("never")], runner=BlockingRunner()
    )
    external = threading.Event()
    request = make_request(
        group=request.group,
        workspace=request.workspace,
        rules=request.rules,
        cancel=external,
        deadline=time.monotonic() + 60,
    )
    cancelled_at: list[float] = []

    def cancel() -> None:
        cancelled_at.append(time.monotonic())
        external.set()

    timer = threading.Timer(0.3, cancel)
    timer.start()
    try:
        result = fixer.fix(request)
    finally:
        timer.cancel()
    returned = time.monotonic()
    assert result.stop is StopReason.CANCELLED
    assert cancelled_at, "the cancel timer never fired"
    assert returned - cancelled_at[0] < 2.0
