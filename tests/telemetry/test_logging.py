from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest

from remedy.telemetry import logging as tlog


@pytest.fixture(autouse=True)
def _clean_root() -> Iterator[None]:
    yield
    logging.getLogger().handlers.clear()


def _capture(capture_content: bool) -> io.StringIO:
    buf = io.StringIO()
    tlog.configure_logging(
        level="DEBUG",
        capture_content=capture_content,
        mission="m1",
        run_id="r1",
        stream=buf,
    )
    return buf


def test_json_fields_and_no_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    buf = _capture(False)
    logging.getLogger("remedy.test").info(
        "hello", extra={"outcome": "fixed", "secret_thing": "x"}
    )
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["msg"] == "hello"
    assert line["mission"] == "m1" and line["run_id"] == "r1"
    assert line["outcome"] == "fixed"
    assert "secret_thing" not in line
    assert capsys.readouterr().out == ""


def test_exception_without_message_unless_capture() -> None:
    buf = _capture(False)
    try:
        raise ValueError("issue text with password hunter2hunter2")
    except ValueError:
        logging.getLogger("remedy.test").exception("failed")
    text = buf.getvalue()
    assert "hunter2hunter2" not in text
    assert '"exc_type": "ValueError"' in text

    buf2 = _capture(True)
    try:
        raise ValueError("visible message")
    except ValueError:
        logging.getLogger("remedy.test").exception("failed")
    assert "visible message" in buf2.getvalue()


def test_registered_secret_and_patterns_are_redacted() -> None:
    buf = _capture(False)
    tlog.register_secret("s3cr3t-value-xyz")
    log = logging.getLogger("remedy.test")
    log.warning("value s3cr3t-value-xyz here")
    log.warning("token ghp_%s", "a" * 36)
    log.warning("auth Bearer abc.def.ghi")
    log.warning("key AKIA%s", "A" * 16)
    log.warning("sonar sqp_%s", "b" * 40)
    out = buf.getvalue()
    for raw in ("s3cr3t-value-xyz", "ghp_", "Bearer abc", "AKIA", "sqp_"):
        assert raw not in out


def test_a_secret_of_many_lines_is_redacted_in_an_exception() -> None:
    key = "-----BEGIN KEY-----\nabcdef123456\n-----END KEY-----"
    tlog.register_secret(key)
    buf = _capture(True)
    try:
        raise ValueError(f"bad key {key}")
    except ValueError:
        logging.getLogger("remedy.test").exception("failed")
    assert "abcdef123456" not in buf.getvalue()


@pytest.mark.parametrize("prefix", ["gho_", "ghu_", "ghr_", "ghs_", "ASIA"])
def test_every_kind_of_token_is_redacted(prefix: str) -> None:
    assert prefix not in tlog.redact("value " + prefix + "A" * 36)


def test_short_secrets_are_not_registered() -> None:
    tlog.register_secret("ab")
    assert tlog.redact("ab cd") == "ab cd"


def test_third_party_loggers_are_quiet() -> None:
    _capture(False)
    for name in ("httpx", "strands", "mcp"):
        assert logging.getLogger(name).level == logging.WARNING
