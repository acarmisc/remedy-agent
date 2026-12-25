"""Cancellation of a scan process and of CE task polling."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from remedy.verify import scanner as scanner_module
from remedy.verify.scanner import ScanError, ScanRequest, SonarScanner

FAKE = Path(__file__).with_name("fake_scanner.py")
TOKEN = "tok-CANCEL-42"


def make_scanner(tmp_path: Path, cancel: threading.Event, mode: str) -> SonarScanner:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    cfg = tmp_path / "cancel-config.json"
    cfg.write_text(
        json.dumps(
            {"log": str(tmp_path / "cancel.json"), "expect_token": TOKEN, "mode": mode}
        ),
        encoding="utf-8",
    )
    return SonarScanner(
        [sys.executable, str(FAKE), str(cfg)],
        work_root=work,
        token_provider=lambda: TOKEN,
        cancel=cancel,
    )


def request_for(base: Path) -> ScanRequest:
    return ScanRequest(
        project_key="tmp-remedy-cancel",
        base_dir=base,
        host_url="https://sonar.example.test",
        repo_properties={},
    )


def test_cancel_stops_a_running_scanner_process(tmp_path: Path) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    cancel = threading.Event()
    scanner = make_scanner(tmp_path, cancel, mode="sleep")
    timer = threading.Timer(0.5, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(ScanError, match="cancelled"):
            scanner.scan(request_for(base), timeout=60)
    finally:
        timer.cancel()
    # The fake sleeps for 60 seconds: returning early proves the group was killed.
    assert time.monotonic() - started < 30
    assert not any(
        p.name.startswith("remedy-scan-") for p in (tmp_path / "work").iterdir()
    )


def test_cancel_set_before_scan_kills_immediately(tmp_path: Path) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    with pytest.raises(ScanError, match="cancelled"):
        make_scanner(tmp_path, cancel, mode="sleep").scan(request_for(base), timeout=60)
    assert time.monotonic() - started < 30


class PendingTasks:
    """Always reports PENDING and counts how often it was asked."""

    def __init__(self) -> None:
        self.polls = 0

    def get(self, endpoint: str, params: Any = None) -> dict[str, Any]:
        self.polls += 1
        return {"task": {"status": "IN_PROGRESS"}}

    def post(self, endpoint: str, data: Any) -> Any:
        raise AssertionError("polling never posts")


def test_cancel_during_task_polling_stops_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancel = threading.Event()
    scanner = make_scanner(tmp_path, cancel, mode="ok")
    api = PendingTasks()
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            cancel.set()

    monkeypatch.setattr(scanner_module, "_sleep", fake_sleep)
    with pytest.raises(ScanError, match="cancelled"):
        scanner.await_task(api, "task-1", timeout=600)
    assert api.polls == 4  # three waits, then the cancel is seen on the next poll


def test_cancel_before_polling_stops_after_one_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancel = threading.Event()
    cancel.set()
    api = PendingTasks()
    monkeypatch.setattr(scanner_module, "_sleep", lambda _s: None)
    with pytest.raises(ScanError, match="cancelled"):
        make_scanner(tmp_path, cancel, mode="ok").await_task(api, "task-1", timeout=600)
    assert api.polls == 1  # the status is read once, then the cancel is honoured
