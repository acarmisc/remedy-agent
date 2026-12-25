"""Workspace confinement: links, traversal, line endings, modes and size limits."""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from remedy.fixers._fs import MAX_FILE_BYTES, FsError, Root, check_glob
from remedy.fixers.tools import ToolState, build_tools
from tests.fixers.helpers import FakeRunner, tree_files, write_tree


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    secret = tmp_path / "outside"
    secret.mkdir()
    (secret / "secret.txt").write_text("TOP SECRET\n", encoding="utf-8")
    return secret


def _tools(
    root: Path, can_edit: Callable[[str], str | None] = lambda rel: None
) -> dict[str, Any]:
    state = ToolState(
        root=Root(root),
        runner=FakeRunner(),
        checks={},
        can_edit=can_edit,
        files=lambda: tree_files(root),
        stop=threading.Event(),
    )
    return {fn.tool_name: fn for fn in build_tools(state)}


def _run(tool: Any, **kwargs: Any) -> str:
    return str(tool(**kwargs))


# --- symlinks ---------------------------------------------------------------


def test_file_symlink_to_outside_is_refused_for_read_and_edit(
    workspace: Path, outside: Path
) -> None:
    os.symlink(outside / "secret.txt", workspace / "link.txt")
    tools = _tools(workspace)
    with pytest.raises(FsError, match="symbolic links are not followed"):
        Root(workspace).read_text("link.txt")
    with pytest.raises(FsError, match="symbolic links are not followed"):
        _run(tools["edit_file"], path="link.txt", old="TOP", new="X")
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "TOP SECRET\n"


def test_directory_symlink_is_not_followed(workspace: Path, outside: Path) -> None:
    os.symlink(outside, workspace / "escape")
    root = Root(workspace)
    with pytest.raises(FsError, match="symbolic links are not followed"):
        root.read_text("escape/secret.txt")
    with pytest.raises(FsError, match="symbolic links are not followed"):
        root.create_text("escape/new.txt", "pwned\n")
    assert not (outside / "new.txt").exists()


def test_search_never_reads_through_a_link(workspace: Path, outside: Path) -> None:
    write_tree(workspace, {"src/a.py": b"needle = 1\n"})
    os.symlink(outside, workspace / "escape")
    os.symlink(outside / "secret.txt", workspace / "src" / "leak.txt")
    tools = _tools(workspace)
    listing = _run(tools["list_files"], glob="**/*")
    assert "src/a.py" in listing
    found = _run(tools["search"], regex="TOP SECRET", glob="**/*")
    assert "(no matches)" in found


def test_file_swapped_for_symlink_after_read_is_refused(
    workspace: Path, outside: Path
) -> None:
    target = workspace / "a.txt"
    target.write_text("one\n", encoding="utf-8")
    root = Root(workspace)
    first = root.read_text("a.txt")
    target.unlink()
    os.symlink(outside / "secret.txt", target)
    with pytest.raises(FsError, match="symbolic links are not followed"):
        root.read_text("a.txt")
    with pytest.raises(FsError):
        root.write_text("a.txt", first, "two\n")
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "TOP SECRET\n"


def test_directory_swapped_for_symlink_after_listing_is_refused(
    workspace: Path, outside: Path
) -> None:
    (workspace / "d").mkdir()
    (workspace / "d" / "f.txt").write_text("ok\n", encoding="utf-8")
    root = Root(workspace)
    (workspace / "d" / "f.txt").unlink()
    (workspace / "d").rmdir()
    os.symlink(outside, workspace / "d")
    with pytest.raises(FsError, match="symbolic links are not followed"):
        root.read_text("d/secret.txt")


def test_atomic_write_replaces_a_link_instead_of_following_it(
    workspace: Path, outside: Path
) -> None:
    """A write through a rename never touches the link target."""
    (workspace / "x.txt").write_text("a\n", encoding="utf-8")
    root = Root(workspace)
    snapshot = root.read_text("x.txt")
    os.unlink(workspace / "x.txt")
    os.symlink(outside / "secret.txt", workspace / "x.txt")
    with pytest.raises(FsError):
        root.write_text("x.txt", snapshot, "b\n")
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "TOP SECRET\n"


# --- path rules ------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "../x",
        "a/../../x",
        "/etc/passwd",
        "a\x00b",
        "a\\b",
        "",
        ".git/config",
        "a/.git/x",
        ".remedy-abc.tmp",
    ],
)
def test_unsafe_paths_are_refused(workspace: Path, path: str) -> None:
    with pytest.raises(FsError):
        Root(workspace).read_text(path)


def test_git_directory_is_hidden_from_listing_and_search(workspace: Path) -> None:
    write_tree(workspace, {".git/config": b"[core]\nsecret = 1\n", "a.txt": b"hello\n"})
    tools = _tools(workspace)
    assert ".git" not in _run(tools["list_files"], glob="**/*")
    assert "(no matches)" in _run(tools["search"], regex="secret", glob="**/*")


def test_missing_file_message_names_only_the_path(workspace: Path) -> None:
    with pytest.raises(FsError, match=re.escape("no such file: missing.txt")):
        Root(workspace).read_text("missing.txt")


# --- line endings, encodings and modes --------------------------------------


def test_crlf_is_preserved_when_editing(workspace: Path) -> None:
    write_tree(workspace, {"w.txt": b"alpha\r\nbeta\r\ngamma\r\n"})
    tools = _tools(workspace)
    _run(tools["edit_file"], path="w.txt", old="beta\ngamma", new="beta2\ndelta")
    assert (workspace / "w.txt").read_bytes() == b"alpha\r\nbeta2\r\ndelta\r\n"


def test_lf_file_stays_lf_even_when_model_sends_crlf(workspace: Path) -> None:
    write_tree(workspace, {"l.txt": b"one\ntwo\n"})
    tools = _tools(workspace)
    _run(tools["edit_file"], path="l.txt", old="one\r\n", new="uno\r\n")
    assert (workspace / "l.txt").read_bytes() == b"uno\ntwo\n"


def test_mixed_line_endings_are_kept_byte_exact(workspace: Path) -> None:
    write_tree(workspace, {"m.txt": b"a\r\nb\nc\r\n"})
    tools = _tools(workspace)
    _run(tools["edit_file"], path="m.txt", old="b", new="B")
    assert (workspace / "m.txt").read_bytes() == b"a\r\nB\nc\r\n"


def test_bom_and_mode_are_preserved(workspace: Path) -> None:
    path = workspace / "run.sh"
    path.write_bytes(b"\xef\xbb\xbfecho one\n")
    path.chmod(0o751)
    tools = _tools(workspace)
    _run(tools["edit_file"], path="run.sh", old="one", new="two")
    assert path.read_bytes() == b"\xef\xbb\xbfecho two\n"
    assert path.stat().st_mode & 0o7777 == 0o751


def test_binary_and_non_utf8_files_are_refused(workspace: Path) -> None:
    write_tree(workspace, {"bin.dat": b"\x00\x01\x02", "latin.txt": b"caf\xe9\n"})
    root = Root(workspace)
    with pytest.raises(FsError, match="binary"):
        root.read_text("bin.dat")
    with pytest.raises(FsError, match="not UTF-8"):
        root.read_text("latin.txt")


# --- size limits ------------------------------------------------------------


def test_huge_file_is_refused_before_it_is_read(workspace: Path) -> None:
    (workspace / "big.txt").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    with pytest.raises(FsError, match="limit is"):
        Root(workspace).read_text("big.txt")
    tools = _tools(workspace)
    with pytest.raises(FsError, match="limit is"):
        _run(tools["edit_file"], path="big.txt", old="x", new="y")


def test_read_file_caps_lines_and_characters(workspace: Path) -> None:
    lines = "\n".join(f"line {i} " + "y" * 80 for i in range(1, 2000)) + "\n"
    write_tree(workspace, {"long.txt": lines.encode()})
    output = _run(_tools(workspace)["read_file"], path="long.txt", start=1, end=0)
    assert "[lines 1-" in output
    assert len(output) < 26_000
    assert "line 1999" not in output


# --- edits ------------------------------------------------------------------


def test_edit_requires_a_unique_match_unless_replace_all(workspace: Path) -> None:
    write_tree(workspace, {"d.txt": b"x = 1\nx = 1\n"})
    tools = _tools(workspace)
    with pytest.raises(FsError, match="matches 2 times"):
        _run(tools["edit_file"], path="d.txt", old="x = 1", new="x = 2")
    _run(tools["edit_file"], path="d.txt", old="x = 1", new="x = 2", replace_all=True)
    assert (workspace / "d.txt").read_text(encoding="utf-8") == "x = 2\nx = 2\n"


def test_no_match_gives_a_closest_line_hint(workspace: Path) -> None:
    write_tree(workspace, {"h.py": b"def compute_total(items):\n    return 0\n"})
    with pytest.raises(FsError, match="closest line 1") as err:
        _run(
            _tools(workspace)["edit_file"],
            path="h.py",
            old="def compute_totals(items):",
            new="x",
        )
    assert "<untrusted" in str(err.value)


def test_edit_that_changes_nothing_is_refused(workspace: Path) -> None:
    write_tree(workspace, {"n.txt": b"same\n"})
    with pytest.raises(FsError, match="changes nothing"):
        _run(_tools(workspace)["edit_file"], path="n.txt", old="same", new="same")


def test_create_refuses_existing_file(workspace: Path) -> None:
    write_tree(workspace, {"exists.txt": b"keep\n"})
    with pytest.raises(FsError, match="already exists"):
        _run(_tools(workspace)["create_file"], path="exists.txt", content="replace\n")
    assert (workspace / "exists.txt").read_bytes() == b"keep\n"


def test_create_makes_parent_directories(workspace: Path) -> None:
    _run(_tools(workspace)["create_file"], path="new/dir/f.txt", content="hi\n")
    assert (workspace / "new" / "dir" / "f.txt").read_text(encoding="utf-8") == "hi\n"


def test_can_edit_denial_blocks_edit_and_create(workspace: Path) -> None:
    write_tree(workspace, {"pom.xml": b"<a/>\n"})
    tools = _tools(workspace, can_edit=lambda rel: f"{rel} is protected")
    with pytest.raises(FsError, match=re.escape("edit refused: pom.xml is protected")):
        _run(tools["edit_file"], path="pom.xml", old="a", new="b")
    with pytest.raises(FsError, match="edit refused"):
        _run(tools["create_file"], path="ci/new.yml", content="x")
    assert (workspace / "pom.xml").read_bytes() == b"<a/>\n"


def test_failed_write_leaves_no_temporary_file(workspace: Path) -> None:
    write_tree(workspace, {"t.txt": b"a\n"})
    tools = _tools(workspace)
    with pytest.raises(FsError):
        _run(tools["edit_file"], path="t.txt", old="a", new="a" * (MAX_FILE_BYTES + 1))
    assert sorted(p.name for p in workspace.iterdir()) == ["t.txt"]


# --- glob -------------------------------------------------------------------


def test_glob_is_bounded() -> None:
    with pytest.raises(FsError):
        check_glob("*" * 500)


def test_the_hint_for_a_long_line_is_quick(workspace: Path) -> None:
    (workspace / "long.js").write_text("ab" * 1500 + "\n" + ("x" * 90 + "\n") * 3000)
    started = time.monotonic()
    with pytest.raises(FsError, match="closest line 1"):
        _run(
            _tools(workspace)["edit_file"],
            path="long.js",
            old="ab" * 1400 + "c",
            new="x",
        )
    assert time.monotonic() - started < 5
