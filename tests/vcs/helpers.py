"""Test-only helpers: build a real source repository and clone it."""

from __future__ import annotations

import os
import subprocess
from contextlib import AbstractContextManager
from pathlib import Path

from remedy.vcs.git import GitWorkspace, clone


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, check=True, text=True
    )
    return done.stdout.strip()


def make_remote(
    root: Path, files: dict[str, bytes], *, executable: tuple[str, ...] = ()
) -> tuple[str, str]:
    """A repository with one commit. Returns (file:// URL, commit sha)."""
    src = root / "src"
    src.mkdir(parents=True)
    _git(src, "init", "-q", "-b", "main")
    for name, data in files.items():
        target = src / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if name in executable:
            target.chmod(0o755)
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "base")
    sha = _git(src, "rev-parse", "HEAD")
    return src.as_uri(), sha


def open_clone(root: Path, url: str, sha: str) -> AbstractContextManager[GitWorkspace]:
    return clone(
        url=url,
        allowed_host="github.com",
        sha=sha,
        token=None,
        parent=root / "work",
        allow_local=True,
    )
