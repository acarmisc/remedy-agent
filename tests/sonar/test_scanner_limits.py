"""The scanner against broken files, cut logs and answers that prove nothing."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from remedy.verify import scanner as scanner_module
from remedy.verify.scanner import (
    ScanError,
    allowed_repo_properties,
    await_task,
    read_repo_properties,
)
from tests.sonar.test_tracking_scanner import FakeTasks, make_scanner, request_for


@pytest.fixture
def base(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    tree.mkdir()
    return tree


def test_a_cut_log_is_refused_when_it_has_fewer_characters_than_bytes(
    tmp_path: Path, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scanner_module, "MAX_OUTPUT_BYTES", 200)
    code = (
        "import sys; sys.stdout.buffer.write("
        "b'Unable to parse file a.py\\n' + '\\u00e9'.encode() * 150)"
    )
    scanner = make_scanner(tmp_path)
    scanner._argv = (sys.executable, "-c", code)
    with pytest.raises(ScanError, match="too much"):
        scanner.scan(request_for(base), timeout=60)


def test_cancel_stops_the_scanner(tmp_path: Path, base: Path) -> None:
    scanner = make_scanner(tmp_path, mode="sleep")
    scanner._cancel = threading.Event()
    scanner._cancel.set()
    with pytest.raises(ScanError, match="was cancelled"):
        scanner.scan(request_for(base), timeout=60)
    with pytest.raises(ScanError, match="cancelled while waiting"):
        scanner.await_task(FakeTasks(["PENDING"]), "t", timeout=60)


def test_an_analysis_that_never_ends_is_refused() -> None:
    with pytest.raises(ScanError, match="timed out waiting"):
        await_task(FakeTasks(["PENDING"]), "t", timeout=0)


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (None, "no metadata"),
        ("projectKey=other\nceTaskId=task-1\n", "another project"),
        ("projectKey=mine\n", "no valid analysis task id"),
    ],
)
def test_untrustworthy_metadata_is_refused(
    tmp_path: Path, text: str | None, match: str
) -> None:
    metadata = tmp_path / "report-task.txt"
    if text is not None:
        metadata.write_text(text, encoding="utf-8")
    with pytest.raises(ScanError, match=match):
        scanner_module._read_task_id(metadata, project_key="mine")


@pytest.mark.parametrize(
    ("data", "match"),
    [
        (b"#" * (scanner_module.MAX_PROPERTIES_BYTES + 1), "too large"),
        (b"sonar.sources=\xff\n", "not UTF-8"),
    ],
    ids=["large", "binary"],
)
def test_unreadable_repository_properties_are_refused(
    tmp_path: Path, data: bytes, match: str
) -> None:
    (tmp_path / "sonar-project.properties").write_bytes(data)
    with pytest.raises(ScanError, match=match):
        read_repo_properties(tmp_path)


@pytest.mark.parametrize(
    ("key", "value", "match"),
    [
        ("sonar.sources", "\ud800", "not valid text"),
        ("sonar.python.version", "3;x", "invalid value"),
    ],
    ids=["surrogate", "scalar"],
)
def test_bad_repository_values_are_errors(key: str, value: str, match: str) -> None:
    with pytest.raises(ScanError, match=match):
        allowed_repo_properties({key: value})
