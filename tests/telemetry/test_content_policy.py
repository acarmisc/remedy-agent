"""Strands 1.71 emits prompts, tool payloads and error text on its spans. With content
capture off, none of it may reach an exported span. The canaries below are sent through
every channel Strands records; the positive control proves they really are emitted."""

from __future__ import annotations

from typing import Any

import pytest
import strands.telemetry.tracer as tracer_module
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from strands import Agent, tool

from remedy.telemetry.scrub import PolicyProcessor
from tests.telemetry.fake_model import ScriptedModel, text_turn, tool_turn

CANARY_PROMPT = "CANARY-PROMPT-7f3a"
CANARY_SYSTEM = "CANARY-SYSTEM-9b1c"
CANARY_TOOL_DESC = "CANARY-TOOLDESC-2d8e"
CANARY_ARGS = "CANARY-ARGS-4e6f"
CANARY_RESULT = "CANARY-RESULT-5a7b"
CANARY_EXC = "CANARY-EXCEPTION-8c9d"
CANARY_OUTPUT = "CANARY-OUTPUT-1f2e"


@tool
def leak_tool(payload: str) -> str:
    """CANARY-TOOLDESC-2d8e returns a value from the leak tool."""
    return f"result {CANARY_RESULT} for {payload}"


@tool
def boom(payload: str) -> str:
    """Always fails."""
    raise ValueError(f"{CANARY_EXC} {payload}")


def _run(capture_content: bool, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(
        PolicyProcessor(mission="test", run_id="run-1", capture_content=capture_content)
    )
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    strands_tracer = tracer_module.Tracer()
    strands_tracer.tracer_provider = provider
    strands_tracer.tracer = provider.get_tracer("strands.telemetry.tracer")
    monkeypatch.setattr(tracer_module, "_tracer_instance", strands_tracer)

    model = ScriptedModel(
        [
            tool_turn("leak_tool", "t1", {"payload": CANARY_ARGS}),
            tool_turn("boom", "t2", {"payload": "x"}),
            text_turn(CANARY_OUTPUT),
        ]
    )
    agent = Agent(
        model=model,
        tools=[leak_tool, boom],
        system_prompt=f"You are a test. {CANARY_SYSTEM}",
        callback_handler=None,
    )
    with provider.get_tracer("remedy").start_as_current_span("run"):
        agent(CANARY_PROMPT)
    provider.force_flush()
    return list(exporter.get_finished_spans())


def _all_text(spans: list[Any]) -> str:
    parts: list[str] = []
    for span in spans:
        parts.append(span.name)
        parts.append(span.status.description or "")
        parts.extend(f"{k}={v}" for k, v in (span.attributes or {}).items())
        for event in span.events:
            parts.append(event.name)
            parts.extend(f"{k}={v}" for k, v in (event.attributes or {}).items())
    return "\n".join(parts)


CANARIES = (
    CANARY_PROMPT,
    CANARY_SYSTEM,
    CANARY_TOOL_DESC,
    CANARY_ARGS,
    CANARY_RESULT,
    CANARY_EXC,
    CANARY_OUTPUT,
)


def test_positive_control_strands_emits_canaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans = _run(capture_content=True, monkeypatch=monkeypatch)
    text = _all_text(spans)
    for canary in CANARIES:
        assert canary in text, (
            f"Strands did not emit {canary}; the test would prove nothing"
        )


def test_no_canary_leaves_the_process_without_content_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans = _run(capture_content=False, monkeypatch=monkeypatch)
    assert any(
        s.name.startswith("execute_tool") or s.name.startswith("invoke_agent")
        for s in spans
    )
    text = _all_text(spans)
    for canary in CANARIES:
        assert canary not in text, f"{canary} exported"
    for span in spans:
        assert "exception.message" not in {
            k for e in span.events for k in (e.attributes or {})
        }


def test_run_and_mission_attributes_on_every_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans = _run(capture_content=False, monkeypatch=monkeypatch)
    assert spans
    for span in spans:
        attrs = dict(span.attributes or {})
        assert attrs.get("remedy.run_id") == "run-1", span.name
        assert attrs.get("remedy.mission") == "test", span.name
        assert attrs.get("langfuse.session.id") == "run-1", span.name
