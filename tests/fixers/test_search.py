"""Search runs in a child process, so a pathological regex is killed, not waited for."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from remedy.fixers._fs import MAX_FILE_BYTES, FsError, Root
from remedy.fixers.tools import MAX_REGEX_CHARS, ToolState, build_tools
from tests.fixers.helpers import FakeRunner, tree_files, write_tree


def _search_tool(root: Path, timeout: float = 3.0) -> Any:
    state = ToolState(
        root=Root(root),
        runner=FakeRunner(),
        checks={},
        can_edit=lambda rel: None,
        files=lambda: tree_files(root),
        stop=threading.Event(),
        search_timeout=timeout,
    )
    return next(fn for fn in build_tools(state) if fn.tool_name == "search")


def test_search_finds_matching_lines_with_locations(tmp_path: Path) -> None:
    write_tree(tmp_path, {"a/x.py": b"one\nneedle here\n", "b.txt": b"needle too\n"})
    out = str(_search_tool(tmp_path)(regex="needle", glob="**/*.py"))
    assert "a/x.py:2: needle here" in out
    assert "b.txt" not in out


def test_search_reports_no_matches(tmp_path: Path) -> None:
    write_tree(tmp_path, {"a.py": b"hello\n"})
    assert "(no matches)" in str(_search_tool(tmp_path)(regex="absent"))


def test_search_skips_binary_and_oversized_files(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {"bin.dat": b"\x00needle\n", "big.txt": b"needle " + b"x" * MAX_FILE_BYTES},
    )
    assert "(no matches)" in str(_search_tool(tmp_path)(regex="needle"))


def test_invalid_regex_is_a_refusal_not_a_crash(tmp_path: Path) -> None:
    with pytest.raises(FsError, match="invalid regex"):
        _search_tool(tmp_path)(regex="(unclosed")


def test_overlong_regex_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FsError, match="regex must be"):
        _search_tool(tmp_path)(regex="a" * (MAX_REGEX_CHARS + 1))


def test_regex_bomb_is_killed_at_the_timeout(tmp_path: Path) -> None:
    """The pattern (a+)+$ is exponential on a long run of a's ending in "!".

    The search must give up at its time cap instead of hanging the fixer.
    """
    write_tree(tmp_path, {"bomb.txt": b"a" * 60 + b"!\n"})
    started = time.monotonic()
    with pytest.raises(FsError, match="timed out"):
        _search_tool(tmp_path, timeout=0.5)(regex="(a+)+$")
    assert time.monotonic() - started < 5.0


def test_search_worker_does_not_follow_symlinks(tmp_path: Path) -> None:
    import os

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.txt").write_text("needle\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    os.symlink(outside, ws / "link")
    assert "(no matches)" in str(_search_tool(ws)(regex="needle"))
