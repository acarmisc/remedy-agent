from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from remedy.vcs.errors import VcsError
from remedy.vcs.git import GitWorkspace, _Git, clone
from tests.vcs.helpers import make_remote, open_clone


def _status(ws: GitWorkspace) -> dict[str, str]:
    return {c.path: c.status for c in ws.changes()}


@pytest.fixture
def remote(tmp_path: Path) -> tuple[str, str]:
    return make_remote(
        tmp_path,
        {
            "a.txt": b"one\ntwo\n",
            "run.sh": b"#!/bin/sh\n",
            "dir/b.txt": b"bee\n",
            "link-target.txt": b"target\n",
            ".gitignore": b"cache/\n",
        },
        executable=("run.sh",),
    )


def test_clone_materialises_base_without_git_metadata(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    with open_clone(tmp_path, url, sha) as ws:
        assert ws.base_sha == sha
        assert (ws.root / "a.txt").read_bytes() == b"one\ntwo\n"
        assert (ws.root / "run.sh").stat().st_mode & stat.S_IXUSR
        assert not (ws.root / ".git").exists()
        assert ws.changes() == ()
        assert ws.read_base("dir/b.txt") == b"bee\n"
        assert ws.read_base("missing.txt") is None


def test_changes_report_add_modify_delete_and_executable(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"one\nthree\n")
        (ws.root / "dir" / "b.txt").unlink()
        (ws.root / "new.txt").write_bytes(b"fresh\n")
        (ws.root / "link-target.txt").chmod(0o755)
        status = {c.path: c for c in ws.changes()}
        assert status["a.txt"].status == "modified"
        assert (status["a.txt"].added, status["a.txt"].removed) == (1, 1)
        assert status["dir/b.txt"].status == "deleted"
        assert status["new.txt"].status == "added"
        assert status["link-target.txt"].executable is True
        diff = ws.diff()
        assert "+fresh" in diff
        assert "dir/b.txt" in diff


def test_symlink_swap_is_reported_and_never_read(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    secret = tmp_path / "host-secret.txt"
    secret.write_bytes(b"HOST SECRET\n")
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").unlink()
        (ws.root / "a.txt").symlink_to(secret)
        status = _status(ws)
        assert status["a.txt"] == "symlink"
        plan = ws.plan()
        assert all(b"HOST SECRET" not in (f.data or b"") for f in plan.files)


def test_symlinked_parent_directory_is_not_followed(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.txt").write_bytes(b"untouched\n")
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "dir").rename(tmp_path / "moved")
        (ws.root / "dir").symlink_to(outside, target_is_directory=True)
        ws.reset()
        assert (outside / "b.txt").read_bytes() == b"untouched\n"
        assert (ws.root / "dir" / "b.txt").read_bytes() == b"bee\n"
        assert not (ws.root / "dir").is_symlink()
        assert ws.changes() == ()


def test_unusual_file_names_round_trip(tmp_path: Path, remote: tuple[str, str]) -> None:
    url, sha = remote
    names = ["new\nline.txt", "ünï cødé.txt", "with space.txt", "tab\tname.txt"]
    with open_clone(tmp_path, url, sha) as ws:
        for name in names:
            (ws.root / name).write_bytes(b"x\n")
        assert {c.path for c in ws.changes()} == set(names)
        assert {f.path for f in ws.plan().files} == set(names)


def test_planted_nested_git_does_not_confuse_status(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    with open_clone(tmp_path, url, sha) as ws:
        nested = ws.root / "vendor" / "lib"
        (nested / ".git" / "hooks").mkdir(parents=True)
        (nested / ".git" / "HEAD").write_text("ref: refs/heads/evil\n")
        (nested / "code.py").write_bytes(b"print(1)\n")
        status = _status(ws)
        assert status == {"vendor/lib/code.py": "added"}
        ws.reset()
        assert ws.changes() == ()
        assert (nested / ".git" / "HEAD").exists()  # never committed, never touched
        assert not (nested / "code.py").exists()


def test_hostile_git_configuration_in_tree_is_ignored(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    marker = tmp_path / "pwned"
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / ".git").mkdir()
        (ws.root / ".git" / "config").write_text(
            f"[core]\n\tfsmonitor = touch {marker}\n\thooksPath = /tmp\n"
        )
        (ws.root / ".git" / "hooks").mkdir()
        (ws.root / ".git" / "hooks" / "pre-commit").write_text(
            f"#!/bin/sh\ntouch {marker}\n"
        )
        (ws.root / ".gitattributes").write_text("* filter=evil diff=evil\n")
        (ws.root / "a.txt").write_bytes(b"changed\n")
        assert _status(ws) == {"a.txt": "modified", ".gitattributes": "added"}
        ws.diff()
        ws.changes()
        assert not marker.exists()


def test_reset_removes_untracked_keeps_ignored_and_survives_read_only(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "cache").mkdir()
        (ws.root / "cache" / "built.bin").write_bytes(b"cached")
        (ws.root / "a.txt").write_bytes(b"edited\n")
        (ws.root / "dir" / "b.txt").unlink()
        (ws.root / "dir" / "extra.txt").write_bytes(b"extra\n")
        (ws.root / "dir").chmod(0o555)
        (ws.root / "dir" / "b.txt").parent.chmod(0o555)
        (ws.root / "run.sh").chmod(0o444)
        ws.reset()
        assert (ws.root / "a.txt").read_bytes() == b"one\ntwo\n"
        assert (ws.root / "dir" / "b.txt").read_bytes() == b"bee\n"
        assert not (ws.root / "dir" / "extra.txt").exists()
        assert (ws.root / "cache" / "built.bin").read_bytes() == b"cached"
        assert ws.changes() == ()


def test_reset_keeps_nested_repository_intact(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    with open_clone(tmp_path, url, sha) as ws:
        nested = ws.root / "sub"
        (nested / ".git").mkdir(parents=True)
        (nested / ".git" / "config").write_text("[core]\n")
        (nested / "junk.txt").write_bytes(b"junk\n")
        ws.reset()
        assert not (nested / "junk.txt").exists()
        assert (nested / ".git" / "config").exists()


def test_clone_refuses_wrong_host_and_credentials(tmp_path: Path) -> None:
    with pytest.raises(VcsError):
        clone(
            url="https://evil.example/o/r.git",
            allowed_host="github.com",
            sha="a" * 40,
            token="t",
            parent=tmp_path,
        ).__enter__()
    with pytest.raises(VcsError):
        clone(
            url="https://user:pw@github.com/o/r.git",
            allowed_host="github.com",
            sha="a" * 40,
            token=None,
            parent=tmp_path,
        ).__enter__()
    with pytest.raises(VcsError):
        clone(
            url="https://github.com/o/r.git",
            allowed_host="github.com",
            sha="not-a-sha",
            token=None,
            parent=tmp_path,
        ).__enter__()


def test_files_lists_what_git_would_add_and_not_installed_packages(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / ".gitignore").write_text("node_modules/\n")
        (ws.root / "node_modules" / "x").mkdir(parents=True)
        (ws.root / "node_modules" / "x" / "index.js").write_text("x")
        (ws.root / "new.ts").write_text("x")
        files = ws.files()
        assert {"a.txt", "new.ts"} <= set(files)
        assert not [f for f in files if "node_modules" in f]


def test_private_directory_is_removed_and_mode_0700(
    tmp_path: Path, remote: tuple[str, str]
) -> None:
    url, sha = remote
    with open_clone(tmp_path, url, sha) as ws:
        private = ws.root.parent
        assert stat.S_IMODE(os.stat(private).st_mode) == 0o700
    assert not private.exists()


def test_token_reaches_only_the_fetch_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess as sp

    secret = "ghs_UNIQUE_TOKEN_VALUE_987"
    calls: list[tuple[list[str], dict[str, str] | None]] = []
    real_run = sp.run

    def spy(argv: list[str], **kwargs: Any) -> sp.CompletedProcess[bytes]:
        env = kwargs.get("env")
        calls.append((list(argv), dict(env) if isinstance(env, dict) else None))
        if "fetch" in argv:
            return sp.CompletedProcess(argv, 0, b"", b"")
        return real_run(argv, **kwargs)

    monkeypatch.setattr("remedy.vcs.git.subprocess.run", spy)
    with pytest.raises(VcsError):  # the fetched object does not exist; that is fine
        clone(
            url="https://github.com/acme/app.git",
            allowed_host="github.com",
            sha="a" * 40,
            token=secret,
            parent=tmp_path,
        ).__enter__()
    fetch_argv, fetch_env = next(c for c in calls if "fetch" in c[0])
    assert all(secret not in arg for arg in fetch_argv)
    assert "http.followRedirects=false" in fetch_argv
    assert fetch_env is not None and fetch_env["REMEDY_GIT_TOKEN"] == secret
    for argv, env in calls:
        if argv is not fetch_argv:
            assert secret not in " ".join(argv)
            assert env is None or secret not in env.values()
    assert not any(p.read_text().count(secret) for p in tmp_path.rglob("askpass.sh"))


def test_large_tracked_file_breaks_only_when_changed(tmp_path: Path) -> None:
    from remedy.vcs.errors import VcsError
    from remedy.vcs.git import MAX_FILE_BYTES

    big = b"x" * (MAX_FILE_BYTES + 1024)
    url, sha = make_remote(tmp_path, {"big.bin": big, "small.txt": b"s\n"})
    with open_clone(tmp_path, url, sha) as ws:
        assert ws.changes() == ()
        assert ws.diff() == ""
        (ws.root / "small.txt").write_bytes(b"s2\n")
        assert [c.path for c in ws.changes()] == ["small.txt"]
        (ws.root / "big.bin").write_bytes(big + b"y")
        with pytest.raises(VcsError, match="too large"):
            ws.plan()


def test_a_secret_cut_by_the_length_limit_is_still_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "glpat-" + "s" * 40
    fake = tmp_path / "git"
    fake.write_text(f"#!/bin/sh\necho '{'x' * 380}{secret}' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    git = _Git(tmp_path, tmp_path / "none.git", tmp_path)
    with pytest.raises(VcsError) as info:
        git.run("fetch", secrets=[secret])
    assert "glpat" not in str(info.value)
