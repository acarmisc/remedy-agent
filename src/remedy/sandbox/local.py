"""Runs repository-controlled commands as a child process of the agent.

`process` isolation (default) gives: an allow-listed environment without credentials,
a new session, a dedicated HOME and TMPDIR, stdin from /dev/null, a single output pipe
with a size cap, and a kill of every descendant on return. It also gives: no core
dumps, and optional limits on processes and file size.

`uid` isolation needs root. It additionally runs the command as another numeric user
with no supplementary groups, sets no_new_privs, and requires the workspace to be
owned by that user (see `prepare`).

What `process` isolation does NOT protect against: a command runs with the same uid as
the agent, so it can read every file that uid can read, and read `/proc/<pid>/environ`
of the agent and of other processes of that uid. It can also reach the network. Only
`uid` isolation keeps the command from reading root-owned files and the agent's
`/proc` entries. Neither protects against a kernel exploit.

Descendant tracking: the agent process becomes a child subreaper (Linux), so orphaned
daemons reparent to it. Each run puts a random marker in the environment of the command.
On return every process that descends from the command, carries the marker or became a
child of the agent during the run is sent SIGKILL: detaching or clearing the environment
does not help. The price is that the agent must start no other child process while a
command runs; commands of one agent process are serialised here. Non-Linux systems fall
back to killing the process group, which misses daemons that changed their session.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import resource
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from remedy.core.models import CommandResult
from remedy.core.ports import RemedyError

SHELL = "/bin/sh"
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
ALLOWED_ENV = ("PATH", "LANG", "LC_ALL", "TZ")
PROXY_ENV = (
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)
CA_ENV = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
RUN_MARKER = "SANDBOX_RUN_ID"
OUTPUT_HALF = 64 * 1024
READ_CHUNK = 64 * 1024
EXIT_TIMEOUT = 124
EXIT_CANCELLED = 130
EXIT_GRACE_SECONDS = 1.0
SANDBOX_UID = 10002
DEFAULT_NPROC = 4096
DEFAULT_FSIZE = 4 * 1024**3

_FORBIDDEN_PREFIXES = ("REMEDY_", "AWS_", "OTEL_", RUN_MARKER)
_SECRET_WORDS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "CREDENTIAL",
    "API_KEY",
    "APIKEY",
    "PRIVATE",
)
_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")

PR_SET_CHILD_SUBREAPER = 36
PR_SET_NO_NEW_PRIVS = 38
_LIBC: ctypes.CDLL | None = (
    ctypes.CDLL(None, use_errno=True) if sys.platform.startswith("linux") else None
)

_ONE_AT_A_TIME = threading.Lock()


def _require_root() -> None:
    if os.geteuid() != 0:
        raise RemedyError(
            "uid isolation needs root: run as root or set verify.isolation to process"
        )


def _set_subreaper() -> None:
    if _LIBC is None:
        return
    if _LIBC.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise RemedyError(f"prctl(SUBREAPER) failed: errno {ctypes.get_errno()}")


def _cap_limit(which: int, wanted: int) -> None:
    _soft, hard = resource.getrlimit(which)
    if hard != resource.RLIM_INFINITY:
        wanted = min(wanted, hard)
    resource.setrlimit(which, (wanted, hard))


class _Output:
    """Keeps the first and last OUTPUT_HALF bytes; the middle is counted, not stored."""

    def __init__(self, half: int) -> None:
        self._half = half
        self._head = bytearray()
        self._tail = bytearray()
        self._dropped = 0

    def add(self, data: bytes) -> None:
        room = self._half - len(self._head)
        if room > 0:
            self._head += data[:room]
            data = data[room:]
        if data:
            self._tail += data
            excess = len(self._tail) - self._half
            if excess > 0:
                del self._tail[:excess]
                self._dropped += excess

    def text(self) -> str:
        head = self._head.decode("utf-8", errors="replace")
        tail = self._tail.decode("utf-8", errors="replace")
        if not self._dropped:
            return head + tail
        return (
            f"{head}\n[... {self._dropped} bytes dropped from the middle ...]\n{tail}"
        )


def _has_exited(pid: int) -> bool:
    """True when the child exited. WNOWAIT keeps it a zombie, so its children still
    point at it and the sweep can find them."""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _scan(marker: bytes) -> dict[int, tuple[int, str, bool]]:
    """pid -> (ppid, state, has marker). Zombies are not read for their environment."""
    found: dict[int, tuple[int, str, bool]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat = Path(f"/proc/{pid}/stat").read_bytes()
        except OSError:
            continue
        fields = stat[stat.rfind(b")") + 2 :].split()
        if len(fields) < 2:
            continue
        state = fields[0].decode(errors="replace")
        ppid = int(fields[1])
        has_marker = False
        if state != "Z":
            try:
                environ = Path(f"/proc/{pid}/environ").read_bytes()
            except OSError:
                environ = b""
            has_marker = marker in environ.split(b"\0")
        found[pid] = (ppid, state, has_marker)
    return found


def _own_children() -> frozenset[int]:
    me = os.getpid()
    return frozenset(pid for pid, (ppid, _s, _m) in _scan(b"").items() if ppid == me)


def _victims(root_pid: int, run_marker: str, before: frozenset[int]) -> set[int]:
    marker = f"{RUN_MARKER}={run_marker}".encode()
    scan = _scan(marker)
    children: dict[int, list[int]] = {}
    for pid, (ppid, _state, _has) in scan.items():
        children.setdefault(ppid, []).append(pid)
    tree: set[int] = set()
    adopted = set(children.get(os.getpid(), ())) - before
    frontier = [root_pid, *adopted]
    while frontier:
        pid = frontier.pop()
        if pid in tree:
            continue
        tree.add(pid)
        frontier.extend(children.get(pid, ()))
    marked = {pid for pid, (_p, _s, has) in scan.items() if has}
    alive = {pid for pid in tree | marked if scan.get(pid, (0, "Z", False))[1] != "Z"}
    alive.discard(os.getpid())
    return alive


def _kill_tree(root_pid: int, run_marker: str, before: frozenset[int]) -> bool:
    """SIGKILL every descendant until a sweep finds none. False when it cannot."""
    if not os.path.isdir("/proc"):
        with contextlib.suppress(OSError):
            os.killpg(root_pid, signal.SIGKILL)
        return True
    for _ in range(50):
        victims = _victims(root_pid, run_marker, before)
        if not victims:
            return True
        for pid in victims:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.02)
        for pid in victims - {root_pid}:
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
    return not _victims(root_pid, run_marker, before)


def _child_limits(
    nproc: int | None, fsize: int | None, no_new_privs: bool
) -> Callable[[], None]:
    def setup() -> None:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if fsize is not None:
            _cap_limit(resource.RLIMIT_FSIZE, fsize)
        if nproc is not None:
            _cap_limit(resource.RLIMIT_NPROC, nproc)
        if (
            no_new_privs
            and _LIBC is not None
            and _LIBC.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
        ):
            raise RemedyError("prctl(NO_NEW_PRIVS) failed")

    return setup


def prepare(root: Path, *, uid: int = SANDBOX_UID, gid: int | None = None) -> None:
    """Give the workspace to the sandbox user before `uid` isolation runs commands.
    Symlinks are re-owned, never followed."""
    _require_root()
    group = uid if gid is None else gid
    os.lchown(root, uid, group)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in (*dirnames, *filenames):
            os.lchown(os.path.join(dirpath, name), uid, group)


class LocalRunner:
    """CommandRunner that runs `/bin/sh -c` at `root`. A failing command is a result,
    not an exception; RemedyError means a misconfigured runner."""

    def __init__(
        self,
        root: Path,
        home: Path,
        *,
        uid: int | None = None,
        env_passthrough: Iterable[str] = (),
        nproc: int | None = None,
        fsize: int | None = DEFAULT_FSIZE,
    ) -> None:
        if root.is_symlink() or not root.is_dir():
            raise RemedyError("sandbox root must be a real directory")
        if home.is_symlink():
            raise RemedyError("sandbox home must not be a symlink")
        self._root = root
        self._home = home
        self._tmp = home / "tmp"
        self._passthrough = tuple(self._check_passthrough(env_passthrough))
        self._uid = uid
        if uid is not None:
            _require_root()
            if uid == 0:
                raise RemedyError("sandbox uid must not be 0")
            nproc = DEFAULT_NPROC if nproc is None else nproc
        for directory in (home, self._tmp):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if uid is not None:
                os.chown(directory, uid, uid)
        self._nproc = nproc
        self._fsize = fsize
        self._setup = _child_limits(nproc, fsize, no_new_privs=uid is not None)
        _set_subreaper()

    @staticmethod
    def _check_passthrough(names: Iterable[str]) -> list[str]:
        checked: list[str] = []
        for name in names:
            upper = name.upper()
            if not _NAME.match(name):
                raise RemedyError("env_passthrough names must be UPPER_SNAKE_CASE")
            if name.startswith(_FORBIDDEN_PREFIXES) or any(
                w in upper for w in _SECRET_WORDS
            ):
                raise RemedyError(
                    f"env_passthrough refuses {name.split('_')[0]}-scoped or secret "
                    "names"
                )
            checked.append(name)
        return checked

    def _env(self, run_marker: str) -> dict[str, str]:
        env: dict[str, str] = {}
        for name in (*ALLOWED_ENV, *PROXY_ENV, *CA_ENV, *self._passthrough):
            value = os.environ.get(name)
            if value is not None:
                env[name] = value
        env.setdefault("PATH", DEFAULT_PATH)
        env["HOME"] = str(self._home)
        env["TMPDIR"] = str(self._tmp)
        env["CI"] = "1"
        env[RUN_MARKER] = run_marker
        return env

    def run(
        self,
        command: str,
        *,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> CommandResult:
        if not command.strip() or "\x00" in command:
            raise RemedyError("command must be non-empty text without NUL bytes")
        if timeout <= 0:
            raise RemedyError("timeout must be positive")
        started = time.monotonic()
        with _ONE_AT_A_TIME:
            return self._run(command, started, timeout, cancel)

    def _run(
        self,
        command: str,
        started: float,
        timeout: float,
        cancel: threading.Event | None,
    ) -> CommandResult:
        run_marker = secrets.token_hex(16)
        out = _Output(OUTPUT_HALF)
        before = _own_children() if os.path.isdir("/proc") else frozenset()
        proc = subprocess.Popen(
            [SHELL, "-c", command],
            cwd=self._root,
            env=self._env(run_marker),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
            user=self._uid,
            group=self._uid,
            extra_groups=[] if self._uid is not None else None,
            preexec_fn=self._setup,
        )
        if proc.stdout is None:
            raise RemedyError("failed to open the command's output pipe")
        fd = proc.stdout.fileno()
        deadline = started + timeout
        exited_at: float | None = None
        eof = False
        timed_out = cancelled = False
        try:
            while True:
                now = time.monotonic()
                if cancel is not None and cancel.is_set():
                    cancelled = True
                    break
                if now >= deadline:
                    timed_out = True
                    break
                if exited_at is None and _has_exited(proc.pid):
                    exited_at = now
                if exited_at is not None and (
                    eof or now - exited_at >= EXIT_GRACE_SECONDS
                ):
                    break
                if eof:
                    time.sleep(0.02)
                    continue
                ready, _, _ = select.select([fd], [], [], 0.05)
                if ready:
                    chunk = os.read(fd, READ_CHUNK)
                    if chunk:
                        out.add(chunk)
                    else:
                        eof = True
        finally:
            clean = _kill_tree(proc.pid, run_marker, before)
            code = proc.wait()
            proc.stdout.close()
        if not clean:
            raise RemedyError(
                "could not kill every process of a command; the sandbox is unsafe"
            )
        if cancelled:
            code = EXIT_CANCELLED
        elif timed_out:
            code = EXIT_TIMEOUT
        elif code < 0:
            code = 128 - code
        return CommandResult(
            command=command,
            exit_code=code,
            output=out.text(),
            duration_seconds=time.monotonic() - started,
            timed_out=timed_out,
        )
