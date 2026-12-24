"""Shared mode with two real uids. The agent side runs as a non-root uid in a long-lived
subprocess; a sidecar as another non-root uid edits the shared tree. Needs root to
switch uids, so it is skipped otherwise. Root itself would hide permission bugs."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.vcs.helpers import make_remote

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="needs root to switch uids")

AGENT_UID = 10001
SIDECAR_UID = 10002
COMMON_GID = 20001
SRC = str(Path(__file__).resolve().parents[2] / "src")

AGENT_CHILD = r"""
import json, sys
from pathlib import Path
from remedy.vcs.git import clone

cfg = json.loads(sys.argv[1])
cm = clone(
    url=cfg["url"], allowed_host="github.com", sha=cfg["sha"], token=None,
    parent=Path(cfg["parent"]), shared=Path(cfg["shared"]), allow_local=True,
)
ws = cm.__enter__()
import os
info = {"tree": str(ws.root), "private": str(ws._private), "uid": os.getuid()}
print(json.dumps(info), flush=True)
for line in sys.stdin:
    cmd = json.loads(line)
    try:
        if cmd == "changes":
            out = {"changes": sorted([c.path, c.status] for c in ws.changes())}
        elif cmd == "reset":
            ws.reset()
            out = {"ok": True}
        elif cmd == "exit":
            cm.__exit__(None, None, None)
            print(json.dumps({"ok": True}), flush=True)
            break
        else:
            out = {"error": "unknown command"}
    except Exception as exc:  # reported to the driver, which asserts on it
        out = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(out), flush=True)
"""

SIDECAR_EDIT = r"""
import os, sys
root = sys.argv[1]
def write(rel, data):
    with open(os.path.join(root, rel), "wb") as handle:
        handle.write(data)
write("a.txt", b"sidecar edit\n")
write("new.txt", b"from sidecar\n")
write("sub/keep.txt", b"keep edited\n")
os.mkdir(os.path.join(root, "sub", "fresh"))
write("sub/fresh/x.txt", b"x\n")
"""

PRIVATE_PROBE = r"""
import os, sys
private = sys.argv[1]
print("UID", os.getuid(), flush=True)
git_dir = os.path.join(private, "repo.git")
targets = [private, git_dir, os.path.join(git_dir, "HEAD")]
for target in targets:
    try:
        if os.path.isdir(target):
            os.listdir(target)
        else:
            open(target, "rb").read()
        print("READ", target)
    except PermissionError:
        print("DENIED", target)
    except FileNotFoundError:
        print("MISSING", target)
"""


def _env() -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": SRC,
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": "/nonexistent",
    }


def _sidecar(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        user=SIDECAR_UID,
        group=COMMON_GID,
        umask=0o002,
        env=_env(),
        cwd="/",
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _ask(proc: subprocess.Popen[str], command: Any) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(command) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, proc.stderr.read() if proc.stderr else ""
    result: dict[str, Any] = json.loads(line)
    return result


def test_two_uids_share_the_tree_and_the_private_dir_stays_private() -> None:
    base = Path(tempfile.mkdtemp(prefix="shared-uids-", dir="/tmp"))
    os.chmod(base, 0o755)
    try:
        src_root = base / "remote"
        src_root.mkdir()
        url, sha = make_remote(src_root, {"a.txt": b"one\n", "sub/keep.txt": b"keep\n"})
        # Git refuses repositories owned by another user, so the remote belongs to
        # the agent uid, as it would in production.
        for path in [src_root, *src_root.rglob("*")]:
            os.chown(path, AGENT_UID, -1, follow_symlinks=False)
        shared = base / "shared"
        shared.mkdir()
        os.chown(shared, 0, COMMON_GID)
        os.chmod(shared, 0o2775)
        parent = base / "private-parent"
        parent.mkdir()
        os.chown(parent, AGENT_UID, AGENT_UID)
        os.chmod(parent, 0o700)
        script = base / "agent_child.py"
        script.write_text(AGENT_CHILD)
        os.chmod(script, 0o644)

        proc = subprocess.Popen(
            [
                sys.executable,
                str(script),
                json.dumps(
                    {
                        "url": url,
                        "sha": sha,
                        "parent": str(parent),
                        "shared": str(shared),
                    }
                ),
            ],
            user=AGENT_UID,
            group=AGENT_UID,
            extra_groups=[COMMON_GID],
            umask=0o002,
            env=_env(),
            cwd="/",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready = json.loads(proc.stdout.readline() if proc.stdout else "{}")
        assert ready["uid"] == AGENT_UID and ready["uid"] != 0
        tree = Path(ready["tree"])
        private = Path(ready["private"])

        tree_mode = os.stat(tree)
        assert tree_mode.st_gid == COMMON_GID
        assert stat.S_IMODE(tree_mode.st_mode) & stat.S_ISGID
        assert stat.S_IMODE(tree_mode.st_mode) & stat.S_IWGRP

        done = _sidecar(SIDECAR_EDIT, str(tree))
        assert done.returncode == 0, done.stderr

        seen = _ask(proc, "changes")
        assert seen == {
            "changes": [
                ["a.txt", "modified"],
                ["new.txt", "added"],
                ["sub/fresh/x.txt", "added"],
                ["sub/keep.txt", "modified"],
            ]
        }, seen

        probe = _sidecar(PRIVATE_PROBE, str(private))
        lines = probe.stdout.splitlines()
        assert lines[0] == f"UID {SIDECAR_UID}", probe.stderr
        assert all(line.startswith("DENIED") for line in lines[1:]), lines
        assert len(lines) == 4

        assert _ask(proc, "reset") == {"ok": True}
        assert _ask(proc, "changes") == {"changes": []}
        assert (tree / "a.txt").read_bytes() == b"one\n"
        assert not (tree / "new.txt").exists()
        assert not (tree / "sub" / "fresh").exists()

        # Edit again after the reset, then clean up: the agent must remove what the
        # sidecar created, in directories that only the shared group can write.
        assert _sidecar(SIDECAR_EDIT, str(tree)).returncode == 0
        assert _ask(proc, "changes")["changes"]
        assert _ask(proc, "exit") == {"ok": True}
        assert proc.wait(timeout=60) == 0, proc.stderr.read() if proc.stderr else ""
        assert not tree.exists()
        assert not private.exists()
        assert list(parent.iterdir()) == []
        assert list(shared.iterdir()) == []
    finally:
        shutil.rmtree(base, ignore_errors=True)
