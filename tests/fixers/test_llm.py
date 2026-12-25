"""The LLM fixer driven by scripted models through both engines."""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from remedy.config.models import BudgetConfig, FixConfig, ModelConfig, Price
from remedy.config.secrets import Secret
from remedy.core.models import CommandResult, StopReason
from remedy.core.ports import FixRequest, RemedyError
from remedy.fixers import llm as llm_module
from remedy.fixers.engine import make_model
from remedy.fixers.llm import LlmFixer, _Record, _usage
from tests.fixers.helpers import (
    FakeRunner,
    FakeWorkspace,
    ScriptedModel,
    Turn,
    call,
    make_group,
    make_issue,
    make_request,
    make_rule,
    say,
    write_tree,
)

ENGINES = ["harness", "sdk"]
PRICES = {
    "m-default": Price(input=1.0, output=2.0, cache_read=0.5, cache_write=1.25),
    "m-esc": Price(input=3.0, output=6.0),
}


class Harness:
    """Wires an LlmFixer to a scripted model and records each model it built."""

    def __init__(
        self,
        tmp_path: Path,
        engine: str,
        script: list[Turn] | None = None,
        *,
        delay: float = 0.0,
        fail_with: BaseException | None = None,
        turns: int = 40,
        checks: dict[str, str] | None = None,
        factory: Callable[[str, tuple[str, ...]], Any] | None = None,
    ) -> None:
        self.root = tmp_path / "ws"
        self.root.mkdir()
        self.script = script or []
        self.models: list[ScriptedModel] = []
        self.model_ids: list[str] = []
        self.runner = FakeRunner()
        self.cfg = ModelConfig(
            provider="openai_compatible",
            base_url="http://127.0.0.1:9/v1",
            default="m-default",
            escalation="m-esc",
            engine=engine,  # type: ignore[arg-type]
            prices=PRICES,
        )

        def default_factory(model_id: str, tags: tuple[str, ...]) -> ScriptedModel:
            self.model_ids.append(model_id)
            model = ScriptedModel(self.script, delay=delay, fail_with=fail_with)
            self.models.append(model)
            return model

        self.fixer = LlmFixer(
            "demo",
            self.cfg,
            FixConfig(),
            BudgetConfig(turns_per_attempt=turns),
            self.runner,
            checks or {"build": "make build", "test": "make test"},
            lambda rel: "protected" if rel.startswith("ci/") else None,
            {"mission": "demo"},
            model_factory=factory or default_factory,
        )

    def request(self, **overrides: Any) -> FixRequest:
        values: dict[str, Any] = {
            "group": make_group(make_issue()),
            "workspace": FakeWorkspace(self.root),
            "rules": [make_rule()],
        }
        values.update(overrides)
        return make_request(**values)


def _write_source(root: Path) -> None:
    write_tree(root, {"src/app.py": b"def f():\n    x = 1\n    return 0\n"})


# --- happy path and accounting -------------------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
def test_happy_edit_then_check_then_end(tmp_path: Path, engine: str) -> None:
    usage = {
        "inputTokens": 100,
        "outputTokens": 10,
        "totalTokens": 110,
        "cacheReadInputTokens": 40,
    }
    script = [
        call("read_file", usage, path="src/app.py", start=1, end=3),
        call(
            "edit_file",
            usage,
            path="src/app.py",
            old="    x = 1\n",
            new="",
        ),
        call("run_check", usage, name="test"),
        say("removed the unused variable", usage),
    ]
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is None
    assert result.fixer == "llm"
    assert (h.root / "src/app.py").read_text(
        encoding="utf-8"
    ) == "def f():\n    return 0\n"
    assert [command for command, _ in h.runner.calls] == ["make test"]
    assert result.usage.turns == 4
    assert result.usage.input_tokens == (100 - 40) * 4
    assert result.usage.output_tokens == 40
    assert result.usage.cache_read_tokens == 40 * 4
    assert result.usage.cost_usd == pytest.approx(
        (240 * 1.0 + 40 * 2.0 + 160 * 0.5) / 1e6
    )


@pytest.mark.parametrize("engine", ENGINES)
def test_tool_results_reach_the_model_wrapped_as_untrusted(
    tmp_path: Path, engine: str
) -> None:
    script = [call("read_file", path="src/app.py", start=1, end=1), say("ok")]
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    h.fixer.fix(h.request())
    shown = json.dumps(h.models[0].seen[1])
    assert "<untrusted id=" in shown
    assert "def f()" in shown


def test_run_check_runs_only_named_commands(tmp_path: Path) -> None:
    script = [call("run_check", name="make build; rm -rf ."), say("ok")]
    h = Harness(tmp_path, "sdk", script)
    _write_source(h.root)
    h.fixer.fix(h.request())
    assert "unknown check" in json.dumps(h.models[0].seen[1])
    assert h.runner.calls == []


def test_run_check_passes_the_configured_command(tmp_path: Path) -> None:
    script = [call("run_check", name="test"), say("ok")]
    h = Harness(tmp_path, "sdk", script)
    _write_source(h.root)
    h.runner.results.append(CommandResult(command="x", exit_code=0, output="all green"))
    h.fixer.fix(h.request())
    assert h.runner.calls[0][0] == "make test"
    assert "all green" in json.dumps(h.models[0].seen[1])


# --- guards -------------------------------------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
def test_unknown_tool_is_refused_and_the_model_is_told(
    tmp_path: Path, engine: str
) -> None:
    script = [call("shell", command="id"), say("ok")]
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is None
    assert "not available" in json.dumps(h.models[0].seen[1])
    assert (h.root / "src/app.py").read_text(encoding="utf-8").startswith("def f()")


@pytest.mark.parametrize("engine", ENGINES)
def test_repeated_identical_call_is_stuck(tmp_path: Path, engine: str) -> None:
    script = [call("read_file", path="src/app.py", start=1, end=1)] * 6
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.STUCK
    assert "repeated" in result.summary


@pytest.mark.parametrize("engine", ENGINES)
def test_eight_failing_calls_in_a_row_are_stuck(tmp_path: Path, engine: str) -> None:
    script = [call("read_file", path=f"missing/{i}.py") for i in range(12)]
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.STUCK
    assert "8 consecutive" in result.summary


@pytest.mark.parametrize("engine", ENGINES)
def test_token_limit_stops_the_attempt(tmp_path: Path, engine: str) -> None:
    usage = {"inputTokens": 90, "outputTokens": 30, "totalTokens": 120}
    script = [
        call("list_files", usage, glob="**/*"),
        call("list_files", usage, glob="src/*"),
    ]
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    result = h.fixer.fix(h.request(max_tokens=100))
    assert result.stop is StopReason.TOKEN_BUDGET
    assert result.usage.turns >= 1


@pytest.mark.parametrize("engine", ENGINES)
def test_turn_limit_is_reported_as_stuck(tmp_path: Path, engine: str) -> None:
    script = [call("read_file", path="src/app.py", start=i, end=i) for i in range(1, 6)]
    h = Harness(tmp_path, engine, script, turns=2)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.STUCK
    assert "turn budget" in result.summary
    assert result.usage.turns == 2


def test_one_reply_that_is_cut_does_not_end_the_group(tmp_path: Path) -> None:
    script = [
        Turn(
            text="cut off",
            stop="max_tokens",
            usage={"inputTokens": 5, "outputTokens": 5, "totalTokens": 10},
        )
    ]
    h = Harness(tmp_path, "sdk", script)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.STUCK


@pytest.mark.parametrize("engine", ENGINES)
def test_deadline_stops_the_attempt_and_usage_is_kept(
    tmp_path: Path, engine: str
) -> None:
    script = [
        call("read_file", path="src/app.py", start=i, end=i) for i in range(1, 300)
    ]
    h = Harness(tmp_path, engine, script, delay=0.02)
    _write_source(h.root)
    started = time.monotonic()
    result = h.fixer.fix(h.request(deadline=time.monotonic() + 0.5))
    assert result.stop is StopReason.TIME_BUDGET
    assert time.monotonic() - started < 10
    assert result.usage.turns >= 1


def test_deadline_already_passed_makes_no_model_call(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk", [say("never")])
    _write_source(h.root)
    result = h.fixer.fix(h.request(deadline=time.monotonic() - 1))
    assert result.stop is StopReason.TIME_BUDGET
    assert h.models == []


@pytest.mark.parametrize("engine", ENGINES)
def test_external_cancel_during_the_run_is_cancelled(
    tmp_path: Path, engine: str
) -> None:
    script = [
        call("read_file", path="src/app.py", start=i, end=i) for i in range(1, 300)
    ]
    h = Harness(tmp_path, engine, script, delay=0.02)
    _write_source(h.root)
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    try:
        result = h.fixer.fix(h.request(cancel=cancel, deadline=time.monotonic() + 30))
    finally:
        timer.cancel()
    assert result.stop is StopReason.CANCELLED


def test_cancel_before_start_makes_no_model_call(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk", [say("never")])
    _write_source(h.root)
    cancel = threading.Event()
    cancel.set()
    result = h.fixer.fix(h.request(cancel=cancel))
    assert result.stop is StopReason.CANCELLED
    assert h.models == []


@pytest.mark.parametrize("engine", ENGINES)
def test_decline_is_reported_with_its_reason(tmp_path: Path, engine: str) -> None:
    script = [call("decline", reason="needs a design decision about the API")]
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.DECLINED
    assert result.summary == "needs a design decision about the API"


@pytest.mark.parametrize("engine", ENGINES)
def test_protected_path_edit_is_refused_by_the_policy(
    tmp_path: Path, engine: str
) -> None:
    script = [
        call("create_file", path="ci/pipeline.yml", content="x: 1\n"),
        say("ok"),
    ]
    h = Harness(tmp_path, engine, script)
    _write_source(h.root)
    h.fixer.fix(h.request())
    assert "edit refused: protected" in json.dumps(h.models[0].seen[1])
    assert not (h.root / "ci" / "pipeline.yml").exists()


# --- errors, secrets and escalation ---------------------------------------------


def test_exception_becomes_error_and_key_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "sk-" + "Q" * 30
    monkeypatch.setenv(f"REMEDY_{Secret.LLM_API_KEY.value}", key)
    h = Harness(
        tmp_path, "sdk", fail_with=RuntimeError(f"bad key {key} for the gateway")
    )
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.ERROR
    assert result.summary.startswith("RuntimeError: ")
    assert key not in result.summary
    assert "[redacted]" in result.summary


def test_missing_secret_is_an_error_without_leaking_the_prompt(tmp_path: Path) -> None:
    def factory(model_id: str, tags: tuple[str, ...]) -> Any:
        raise RemedyError("set REMEDY_LLM_API_KEY_FILE or REMEDY_LLM_API_KEY")

    h = Harness(tmp_path, "sdk", factory=factory)
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.ERROR
    assert (
        result.summary
        == "RemedyError: set REMEDY_LLM_API_KEY_FILE or REMEDY_LLM_API_KEY"
    )


def test_long_error_text_is_cut(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk", fail_with=RuntimeError("x " * 500))
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert len(result.summary) <= len("RuntimeError: ") + 160


def test_the_run_decides_which_model_an_attempt_uses(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk", [say("ok")])
    _write_source(h.root)
    h.fixer.fix(h.request(attempt=1))
    h.fixer.fix(h.request(attempt=2, model_id="m-esc"))
    assert h.model_ids == ["m-default", "m-esc"]


def test_each_attempt_gets_a_fresh_agent(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk", [say("ok")])
    _write_source(h.root)
    h.fixer.fix(h.request())
    h.fixer.fix(h.request())
    assert len(h.models) == 2
    assert h.models[0].seen[0] != [] and h.models[1].seen[0] != []


def test_large_token_budget_lets_a_short_run_finish(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk", [say("ok")])
    _write_source(h.root)
    result = h.fixer.fix(h.request(max_tokens=5_000))
    assert result.stop is None


def test_usage_is_reported_when_the_model_call_fails(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk", fail_with=ValueError("boom"))
    _write_source(h.root)
    result = h.fixer.fix(h.request())
    assert result.stop is StopReason.ERROR
    assert result.usage.total_tokens == 0


# --- usage normalisation ---------------------------------------------------------


def _metrics(usage: dict[str, int], cycles: int = 1) -> Any:
    return SimpleNamespace(
        event_loop_metrics=SimpleNamespace(accumulated_usage=usage, cycle_count=cycles)
    )


def _usage_of(agent: Any, model_id: str) -> Any:
    """The usage of an attempt whose agent has metrics but no result, as on failure."""
    return _usage(_Record(model_id=model_id, agent=agent), PRICES)


def test_openai_style_usage_counts_cache_inside_input() -> None:
    # OpenAI: prompt_tokens includes cached tokens, so input + output == total.
    agent = _metrics(
        {
            "inputTokens": 100,
            "outputTokens": 5,
            "totalTokens": 105,
            "cacheReadInputTokens": 60,
        }
    )
    usage = _usage_of(agent, "m-default")
    assert usage.input_tokens == 40
    assert usage.cache_read_tokens == 60
    assert usage.total_tokens == 105


def test_bedrock_style_usage_counts_cache_beside_input() -> None:
    # Bedrock: inputTokens excludes cache, totalTokens includes it.
    agent = _metrics(
        {
            "inputTokens": 40,
            "outputTokens": 5,
            "totalTokens": 105,
            "cacheReadInputTokens": 60,
        }
    )
    usage = _usage_of(agent, "m-default")
    assert usage.input_tokens == 40
    assert usage.cache_read_tokens == 60
    assert usage.total_tokens == 105


def test_unpriced_model_has_zero_cost() -> None:
    usage = _usage_of(
        _metrics({"inputTokens": 1000, "outputTokens": 1000, "totalTokens": 2000}),
        "unknown",
    )
    assert usage.cost_usd == 0.0


def test_cache_write_is_priced_separately() -> None:
    agent = _metrics(
        {
            "inputTokens": 30,
            "outputTokens": 0,
            "totalTokens": 50,
            "cacheWriteInputTokens": 20,
        }
    )
    usage = _usage_of(agent, "m-default")
    assert usage.cache_write_tokens == 20
    assert usage.cost_usd == pytest.approx((30 * 1.0 + 20 * 1.25) / 1e6)


def test_fixer_name_and_applicability(tmp_path: Path) -> None:
    h = Harness(tmp_path, "sdk")
    assert h.fixer.name == "llm"
    assert h.fixer.applies(make_group(make_issue()))
    assert h.fixer.prompt_version
    assert isinstance(h.fixer.prompt_version, str)


def test_model_factory_receives_mission_tags(tmp_path: Path) -> None:
    seen: list[tuple[str, tuple[str, ...]]] = []

    def factory(model_id: str, tags: tuple[str, ...]) -> ScriptedModel:
        seen.append((model_id, tags))
        return ScriptedModel([say("ok")])

    h = Harness(tmp_path, "sdk", factory=factory)
    _write_source(h.root)
    h.fixer.fix(h.request())
    assert seen == [("m-default", ("mission:demo", "agent:remedy"))]


def test_cached_tokens_are_never_free_by_omission() -> None:
    price = Price(input=3.0, output=6.0)
    assert price.cost(0, 0, 600_000, 400_000) == pytest.approx(3.0)
    assert Price(input=3.0, output=6.0, cache_read=0).cost(0, 0, 10**6, 0) == 0


def test_keep_alives_do_not_hold_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled gateway that sends comments resets the read timeout for ever."""
    monkeypatch.setenv("REMEDY_LLM_API_KEY", "k")
    monkeypatch.setattr(llm_module, "_STOP_SECONDS", 0.2)
    closed = threading.Event()

    def gateway(server: socket.socket) -> None:
        connection, _ = server.accept()
        connection.recv(65536)
        connection.sendall(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n"
        )
        with contextlib.suppress(OSError):
            while True:
                connection.sendall(b": keep-alive\n\n")
                time.sleep(0.05)
        closed.set()

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=gateway, args=(server,), daemon=True).start()
        url = f"http://127.0.0.1:{server.getsockname()[1]}/v1"
        config = ModelConfig(base_url=url, default="m")
        h = Harness(tmp_path, "sdk", [])
        h.fixer._factory = lambda model_id, tags: make_model(config, model_id, tags)
        _write_source(h.root)
        started = time.monotonic()
        result = h.fixer.fix(h.request(deadline=started + 0.5))
        assert closed.wait(5), "the call must be closed, not left behind"
    assert result.stop is StopReason.TIME_BUDGET
    assert time.monotonic() - started < 6
