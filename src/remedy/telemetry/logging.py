"""JSON logs on stderr. Stdout belongs to command output and to the MCP stdio transport.

Each record carries the run, mission, group and the current OpenTelemetry trace and
span. Exceptions show their type and frames but not their message, unless content
capture is on. Known secrets and token-shaped strings are replaced before output.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import traceback
from datetime import UTC, datetime
from typing import Any, TextIO

from opentelemetry import baggage, trace

from remedy.telemetry.scrub import GROUP_BAGGAGE

REDACTED = "[REDACTED]"
_MIN_SECRET_LENGTH = 4

_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"gh[opsru]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgl[a-z]{2,6}-[A-Za-z0-9_.-]{20,}"),
    re.compile(r"sq[apu]_[A-Za-z0-9]{20,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(r"A[KS]IA[0-9A-Z]{16}"),
)

# Only these extra keys are emitted; anything else passed via `extra` is dropped.
_EXTRA_KEYS = frozenset({"duration_seconds", "outcome", "stage", "reason", "attempt"})

_STANDARD = frozenset(vars(logging.makeLogRecord({})).keys()) | {"message", "asctime"}

_secrets_lock = threading.Lock()
_secrets: set[str] = set()


def register_secret(value: str) -> None:
    """Redact this value from every log line from now on. Short values are refused:
    redacting "a" would mangle ordinary output."""
    if len(value) < _MIN_SECRET_LENGTH:
        return
    with _secrets_lock:
        _secrets.add(value)


def redact(text: str) -> str:
    with _secrets_lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


class ContextFilter(logging.Filter):
    """Copies run and trace identifiers from OpenTelemetry context onto the record."""

    def __init__(self, mission: str, run_id: str) -> None:
        super().__init__()
        self._mission = mission
        self._run_id = run_id

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = trace.get_current_span().get_span_context()
        record.mission = self._mission
        record.run_id = self._run_id
        record.group_id = str(baggage.get_baggage(GROUP_BAGGAGE) or "")
        record.trace_id = f"{ctx.trace_id:032x}" if ctx.is_valid else ""
        record.span_id = f"{ctx.span_id:016x}" if ctx.is_valid else ""
        return True


def _exception_text(exc_info: Any) -> str:
    """Type and frames only. The message is what may carry issue text or secrets."""
    exc_type, _exc, tb = exc_info
    frames = traceback.extract_tb(tb)
    lines = [f'  File "{f.filename}", line {f.lineno}, in {f.name}' for f in frames]
    name = getattr(exc_type, "__qualname__", "Exception")
    return "Traceback (frames only)\n" + "\n".join(lines) + f"\n{name}"


class JsonFormatter(logging.Formatter):
    def __init__(self, *, capture_content: bool) -> None:
        super().__init__()
        self._capture_content = capture_content

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "mission": getattr(record, "mission", ""),
            "run_id": getattr(record, "run_id", ""),
            "group_id": getattr(record, "group_id", ""),
            "trace_id": getattr(record, "trace_id", ""),
            "span_id": getattr(record, "span_id", ""),
        }
        for key, value in vars(record).items():
            if key in _EXTRA_KEYS and key not in _STANDARD:
                payload[key] = value
        if record.exc_info:
            exc_type = record.exc_info[0]
            payload["exc_type"] = getattr(exc_type, "__qualname__", "Exception")
            payload["exc"] = _exception_text(record.exc_info)
            if self._capture_content and record.exc_info[1] is not None:
                # Before JSON escapes the line breaks of a private key.
                payload["exc_message"] = redact(str(record.exc_info[1]))
        out = redact(json.dumps(payload, ensure_ascii=False, default=str))
        return out


def configure_logging(
    *,
    level: str = "INFO",
    capture_content: bool = False,
    mission: str = "",
    run_id: str = "",
    stream: TextIO | None = None,
) -> None:
    """Replace the root handlers with one JSON handler on stderr."""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter(capture_content=capture_content))
    handler.addFilter(ContextFilter(mission, run_id))
    handler.addFilter(RedactionFilter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())
    for noisy in ("httpx", "httpcore", "strands", "mcp", "urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
