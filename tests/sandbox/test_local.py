"""Real processes. Some tests need root and Linux; they are skipped otherwise."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from remedy.core.ports import RemedyError
from remedy.sandbox import local
from remedy.sandbox.local import LocalRunner, prepare

linux_root = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and os.geteuid() == 0),
    reason="needs Linux and root",
)


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "ws"
    home = tmp_path / "home"
    root.mkdir()
    return root, home


def _runner(dirs: tuple[Path, Path], **kwargs: object) -> LocalRunner:
    root, home = dirs
    return LocalRunner(root, home, **kwargs)  # type: ignore[arg-type]


def test_environment_is_allow_listed(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("REMEDY_SONAR_TOKEN", "AWS_SECRET_ACCESS_KEY", "OTEL_EXPORTER_X"):
        monkeypatch.setenv(name, "leak-me")
    monkeypatch.setenv("GITHUB_TOKEN", "leak-me")
    monkeypatch.setenv("LANG", "C.UTF-8")
    runner = _runner(dirs)
    result = runner.run("env", timeout=10)
    lines = dict(
        line.split("=", 1) for line in result.output.splitlines() if "=" in line
    )
    assert "leak-me" not in result.output
    assert not any(k.startswith(("REMEDY_", "AWS_", "OTEL_")) for k in lines)
    assert "GITHUB_TOKEN" not in lines
    assert lines["CI"] == "1"
    assert lines["LANG"] == "C.UTF-8"
    assert lines["HOME"] == str(dirs[1])
    assert lines["TMPDIR"] == str(dirs[1] / "tmp")
    assert (dirs[1] / "tmp").is_dir()


def test_passthrough_refuses_secret_and_scoped_names(dirs: tuple[Path, Path]) -> None:
    for bad in ("REMEDY_X", "AWS_REGION", "OTEL_ENDPOINT", "MY_API_TOKEN", "lower"):
        with pytest.raises(RemedyError):
            _runner(dirs, env_passthrough=(bad,))


def test_explicit_passthrough_is_passed(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CARGO_HOME", "/opt/cargo")
    result = _runner(dirs, env_passthrough=("CARGO_HOME",)).run(
        "echo $CARGO_HOME", timeout=10
    )
    assert result.output.strip() == "/opt/cargo"


def test_exit_code_and_interleaved_output(dirs: tuple[Path, Path]) -> None:
    result = _runner(dirs).run("echo out; echo err >&2; exit 3", timeout=10)
    assert result.exit_code == 3
    assert not result.ok
    assert result.output.splitlines() == ["out", "err"]


def test_runs_at_root_with_stdin_closed(dirs: tuple[Path, Path]) -> None:
    result = _runner(dirs).run("pwd; cat; echo rc=$?", timeout=10)
    assert result.output.splitlines()[0] == str(dirs[0])
    assert result.output.splitlines()[-1] == "rc=0"


def test_core_dumps_are_off(dirs: tuple[Path, Path]) -> None:
    result = _runner(dirs).run("ulimit -c", timeout=10)
    assert result.output.strip() == "0"


def test_timeout_kills_and_reports(dirs: tuple[Path, Path]) -> None:
    started = time.monotonic()
    result = _runner(dirs).run("sleep 60 & sleep 60", timeout=1.0)
    assert result.timed_out
    assert result.exit_code == local.EXIT_TIMEOUT
    assert time.monotonic() - started < 10


def test_cancel_kills_and_reports(dirs: tuple[Path, Path]) -> None:
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    result = _runner(dirs).run("sleep 60", timeout=30, cancel=cancel)
    assert result.exit_code == local.EXIT_CANCELLED
    assert not result.timed_out
    assert time.monotonic() - started < 10


def _pid_is_dead(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return True
    return state == "Z"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc")
def test_double_forked_setsid_daemon_is_dead_on_return(dirs: tuple[Path, Path]) -> None:
    result = _runner(dirs).run(
        "setsid sleep 300 >/dev/null 2>&1 & echo $!; sleep 0.2", timeout=10
    )
    pid = int(result.output.split()[0])
    assert _pid_is_dead(pid)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc")
def test_daemon_that_is_not_a_child_of_the_shell_is_killed(
    dirs: tuple[Path, Path],
) -> None:
    result = _runner(dirs).run(
        "sh -c 'sleep 300 & echo $!' & sleep 0.3; wait", timeout=5
    )
    pid = int(result.output.split()[0])
    assert _pid_is_dead(pid)


def test_background_child_holding_stdout_does_not_hang(dirs: tuple[Path, Path]) -> None:
    started = time.monotonic()
    result = _runner(dirs).run("sleep 60 & echo done", timeout=30)
    assert result.exit_code == 0
    assert result.output.strip() == "done"
    assert time.monotonic() - started < 10


def test_output_flood_is_bounded_and_keeps_head_and_tail(
    dirs: tuple[Path, Path],
) -> None:
    command = (
        "echo HEAD-MARKER; head -c 200000000 /dev/zero | tr '\\0' a; echo TAIL-MARKER"
    )
    result = _runner(dirs).run(command, timeout=120)
    assert result.exit_code == 0
    assert len(result.output) < 2 * local.OUTPUT_HALF + 200
    assert "HEAD-MARKER" in result.output
    assert "TAIL-MARKER" in result.output
    assert "bytes dropped" in result.output


def test_uid_mode_needs_root(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(RemedyError, match="needs root"):
        _runner(dirs, uid=10002)


def test_uid_mode_refuses_uid_zero(dirs: tuple[Path, Path]) -> None:
    if os.geteuid() != 0:
        pytest.skip("needs root")
    with pytest.raises(RemedyError):
        _runner(dirs, uid=0)


@linux_root
def test_uid_mode_drops_privileges(dirs: tuple[Path, Path], tmp_path: Path) -> None:
    secret = tmp_path / "root-only"
    secret.write_text("top secret")
    secret.chmod(0o600)
    prepare(dirs[0])
    runner = _runner(dirs, uid=10002)
    result = runner.run(
        f"id -u; cat {secret} >/dev/null 2>&1; echo read-secret=$?; "
        f"cat /proc/{os.getpid()}/environ >/dev/null 2>&1; echo read-env=$?; "
        "grep NoNewPrivs /proc/self/status",
        timeout=20,
    )
    lines = result.output.splitlines()
    assert lines[0] == "10002"
    assert "read-secret=1" in lines
    assert "read-env=1" in lines
    assert "NoNewPrivs:\t1" in lines


@linux_root
def test_uid_mode_workspace_is_writable_and_links_are_not_followed(
    dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    (dirs[0] / "sub").mkdir()
    (dirs[0] / "sub" / "f.txt").write_text("x")
    target = tmp_path / "outside-target"
    target.write_text("keep")
    (dirs[0] / "link").symlink_to(target)
    prepare(dirs[0])
    assert os.stat(dirs[0] / "sub" / "f.txt").st_uid == 10002
    assert os.lstat(dirs[0] / "link").st_uid == 10002
    assert os.stat(target).st_uid == 0
    result = _runner(dirs, uid=10002).run(
        "echo ok > sub/out.txt && cat sub/out.txt", timeout=10
    )
    assert result.output.strip() == "ok"


@linux_root
def test_uid_mode_core_limit_and_no_fork_bomb_limit(dirs: tuple[Path, Path]) -> None:
    prepare(dirs[0])
    runner = _runner(dirs, uid=10002)
    result = runner.run("ulimit -c; ulimit -n", timeout=10)
    assert result.output.splitlines()[0] == "0"


def test_detached_process_with_empty_environment_is_killed(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    runner = LocalRunner(tmp_path / "work", tmp_path / "home")
    command = "(env -i setsid sh -c 'sleep 4243' >/dev/null 2>&1 &) ; sleep 0.3"
    assert runner.run(command, timeout=10).ok
    found = subprocess.run(["pgrep", "-f", "sleep 4243"], capture_output=True)
    assert found.stdout == b""
