"""The end of the log: in a cluster it is all that stays of a run."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from remedy.core.models import GroupOutcome, RunResult, StopReason
from remedy.entrypoints.cli import _print_summary
from remedy.telemetry.logging import register_secret
from tests.fixers.helpers import make_group


def test_a_failed_group_shows_why(capsys: pytest.CaptureFixture[str]) -> None:
    register_secret("very-secret-value")
    group = make_group()
    detail = "[test] FAILED test_x\n" + "more\n" * 500
    detail += "key very-secret-value\x1b[2J\nthe real reason"
    now = datetime.now(UTC)
    outcome = GroupOutcome(
        group=group, status="failed", reason=StopReason.TEST, detail=detail
    )
    _print_summary(
        RunResult(
            run_id="r",
            mission="m",
            mode="propose",
            started_at=now,
            finished_at=now,
            groups=(group,),
            outcomes=(outcome,),
        )
    )
    text = capsys.readouterr().out
    assert (
        "FAILED test_x" in text and "the real reason" in text and "src/app.py" in text
    )
    assert "very-secret-value" not in text and "\x1b" not in text
    assert text.count("more") < 10
