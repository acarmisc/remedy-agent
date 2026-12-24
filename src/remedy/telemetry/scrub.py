"""Span processor that enforces the content policy and adds run identifiers.

It runs first in the processor chain and mutates a span in ``on_end``, before any
exporter reads it. Spans from Strands (scope ``strands.*``) pass an allow-list; spans
from this package pass a deny-list, because we control what they contain.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from opentelemetry import baggage
from opentelemetry.attributes import BoundedAttributes
from opentelemetry.context import Context, get_current
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor
from opentelemetry.trace import Status, StatusCode

GROUP_BAGGAGE = "remedy.group_id"
LANGFUSE_TRACE_NAME = "langfuse.trace.name"
LANGFUSE_TAGS = "langfuse.trace.tags"
LANGFUSE_SESSION = "langfuse.session.id"

# Keys whose values are prompts, completions, tool payloads or error text.
_CONTENT_PREFIXES = (
    "gen_ai.input.",
    "gen_ai.output.",
    "gen_ai.system_instructions",
    "gen_ai.system.message",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "gen_ai.tool.definitions",
    "gen_ai.tool.description",
    "gen_ai.agent.tools",
    "gen_ai.agent.description",
    "gen_ai.prompt",
    "gen_ai.completion",
    "exception.message",
    "exception.stacktrace",
    "memory.content",
    "memory.query",
)

# Everything else from third-party instrumentation is dropped unless listed here.
_ALLOWED_EXACT = frozenset(
    {
        "error.type",
        "gen_ai.agent.name",
        "gen_ai.agent.id",
        "gen_ai.conversation.id",
        "gen_ai.operation.name",
        "gen_ai.provider.name",
        "gen_ai.system",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.response.finish_reasons",
        "gen_ai.tool.name",
        "gen_ai.tool.call.id",
        "gen_ai.tool.status",
        "gen_ai.event.start_time",
        "gen_ai.event.end_time",
        "strands.cancellation.type",
        "exception.type",
    }
)
_ALLOWED_PREFIXES = ("gen_ai.usage.", "gen_ai.server.", "remedy.", "langfuse.", "otel.")
_EVENT_KEEP = frozenset({"exception"})
_EXCEPTION_KEEP = frozenset({"exception.type"})


def _is_content_key(key: str) -> bool:
    return key.startswith(_CONTENT_PREFIXES)


def _allowed_third_party(key: str) -> bool:
    return key in _ALLOWED_EXACT or key.startswith(_ALLOWED_PREFIXES)


def _is_own_scope(span: ReadableSpan) -> bool:
    scope = span.instrumentation_scope
    return scope is not None and scope.name.startswith("remedy")


class PolicyProcessor(SpanProcessor):
    """Adds run identifiers on start; removes content on end unless it may be kept."""

    def __init__(
        self,
        *,
        mission: str,
        run_id: str,
        capture_content: bool,
    ) -> None:
        self._mission = mission
        self._run_id = run_id
        self._capture_content = capture_content

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        # The SDK passes None when the span starts in the current context.
        context = parent_context if parent_context is not None else get_current()
        group_id = baggage.get_baggage(GROUP_BAGGAGE, context)
        attrs: dict[str, Any] = {
            "remedy.mission": self._mission,
            "remedy.run_id": self._run_id,
            LANGFUSE_SESSION: self._run_id,
            LANGFUSE_TRACE_NAME: "remedy-group" if group_id else "remedy-run",
            LANGFUSE_TAGS: (f"mission:{self._mission}",),
        }
        if group_id:
            attrs["remedy.group_id"] = str(group_id)
        span.set_attributes(attrs)

    def on_end(self, span: ReadableSpan) -> None:
        if self._capture_content:
            return
        _scrub(span)

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def _scrub(span: ReadableSpan) -> None:
    """Edit the span in place. Uses SDK attributes that are not public API; the
    tests fail if an SDK upgrade changes them."""
    own = _is_own_scope(span)
    current = span._attributes or {}
    kept_attrs = {
        key: value
        for key, value in current.items()
        if not _is_content_key(key) and (own or _allowed_third_party(key))
    }
    # BoundedAttributes is immutable once on a ReadableSpan; swap the whole mapping.
    span._attributes = BoundedAttributes(attributes=kept_attrs)

    kept: list[Any] = []
    for event in span._events:
        if event.name not in _EVENT_KEEP:
            continue
        event_attrs = {
            k: v for k, v in (event.attributes or {}).items() if k in _EXCEPTION_KEEP
        }
        kept.append(
            Event(event.name, attributes=event_attrs, timestamp=event.timestamp)
        )
    span._events = deque(kept)

    status = span._status
    if status.status_code is StatusCode.ERROR:
        error_type = str(kept_attrs.get("error.type", "") or "")
        span._status = Status(StatusCode.ERROR, error_type)
