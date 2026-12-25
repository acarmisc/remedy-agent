"""Sidecar runner: commands run in a credential-free container sharing the workspace.

Wire format: one JSON object per line over a Unix socket, one connection per command.
Request: `_Request`. Response: `_Reply`, with a result or an error.

Trust: the server is less trusted than the client. The client bounds the size of what it
reads, checks every field's type and range, and never waits longer than timeout plus a
grace period. The server bounds what it reads, and it kills the command as soon as the
client disconnects.

Mounts: both containers mount the workspace at the same path. Commands run with the
server's root, so a client that reads files at a different path sees different content
from what was built. Commands start in the directory the client names.

The socket directory is shared, so the client and server refuse a socket path, or a
parent directory, that is a symlink.
"""

from __future__ import annotations

import contextlib
import math
import os
import select
import shlex
import socket
import stat
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from remedy.core.models import CommandResult
from remedy.core.ports import RemedyError
from remedy.sandbox.local import EXIT_CANCELLED, LocalRunner

MAX_REQUEST_BYTES = 32 * 1024
MAX_COMMAND_CHARS = 16 * 1024
MAX_TIMEOUT_SECONDS = 7200.0
MAX_OUTPUT_CHARS = 256 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
CLIENT_GRACE_SECONDS = 15.0
CONNECT_TIMEOUT_SECONDS = 5.0
SERVER_IO_TIMEOUT_SECONDS = 30.0
MAX_SOCKET_PATH_BYTES = 107


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class _Request(_Wire):
    command: str = Field(
        max_length=MAX_COMMAND_CHARS, pattern=r"\A[^\x00]*\S[^\x00]*\z"
    )
    timeout: float = Field(gt=0, le=MAX_TIMEOUT_SECONDS)


class _Result(CommandResult):
    exit_code: int = Field(ge=0, le=255)
    output: str = Field(max_length=MAX_OUTPUT_CHARS)
    duration_seconds: float = Field(ge=0, allow_inf_nan=False)


class _Reply(_Wire):
    result: _Result | None = None
    error: str = "unknown error"


class _BadMessage(Exception):
    pass


def _check_socket_path(path: str) -> None:
    if len(os.fsencode(path)) > MAX_SOCKET_PATH_BYTES:
        raise RemedyError("socket path is too long for a Unix socket")
    parent = Path(path).parent
    if parent.is_symlink():
        raise RemedyError("socket directory must not be a symlink")


def _encode(message: BaseModel) -> bytes:
    return message.model_dump_json().encode() + b"\n"


class SidecarRunner:
    """Client side. Implements CommandRunner; a malformed reply raises RemedyError.

    Commands run as the same user as the server, so one can stop it and answer in its
    place. After the first sign of that, nothing on the socket is believed again."""

    def __init__(self, socket_path: str | Path, cwd: Path | None = None) -> None:
        """`cwd` is where commands start, by default the server's root. It must be the
        same path in both containers."""
        self._path = str(socket_path)
        self._cwd = cwd
        self._lost = False
        _check_socket_path(self._path)

    def run(
        self,
        command: str,
        *,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> CommandResult:
        if not command.strip() or "\x00" in command or len(command) > MAX_COMMAND_CHARS:
            raise RemedyError("command is empty, has NUL bytes or is too long")
        if not (0 < timeout <= MAX_TIMEOUT_SECONDS) or not math.isfinite(timeout):
            raise RemedyError("timeout is out of range")
        if self._lost:
            raise RemedyError("the sidecar failed earlier in this run")
        try:
            return self._run(command, timeout, cancel)
        except RemedyError:
            self._lost = True
            raise

    def _run(
        self, command: str, timeout: float, cancel: threading.Event | None
    ) -> CommandResult:
        if os.path.islink(self._path):
            raise RemedyError("socket path is a symlink")
        line_to_run = command
        if self._cwd is not None:
            line_to_run = f"cd {shlex.quote(str(self._cwd))} || exit 126\n{command}"
        request = _encode(_Request(command=line_to_run, timeout=timeout))
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(CONNECT_TIMEOUT_SECONDS)
            sock.connect(self._path)
            sock.sendall(request)
            line = self._read_reply(sock, timeout, cancel)
        except OSError as exc:
            raise RemedyError(f"sidecar unreachable: {type(exc).__name__}") from exc
        finally:
            sock.close()
        if line is None:
            if cancel is None or not cancel.is_set():
                raise RemedyError("the sidecar did not stop the command in time")
            return CommandResult(command=command, exit_code=EXIT_CANCELLED, output="")
        return self._parse(command, line)

    @staticmethod
    def _read_reply(
        sock: socket.socket, timeout: float, cancel: threading.Event | None
    ) -> bytes | None:
        """The reply line, or None when the client gave up (cancel or deadline)."""
        deadline = time.monotonic() + timeout + CLIENT_GRACE_SECONDS
        buf = bytearray()
        while True:
            if cancel is not None and cancel.is_set():
                return None
            if time.monotonic() >= deadline:
                return None
            ready, _, _ = select.select([sock], [], [], 0.1)
            if not ready:
                continue
            chunk = sock.recv(65536)
            if not chunk:
                raise RemedyError("sidecar closed the connection before replying")
            buf += chunk
            newline = buf.find(b"\n")
            if newline >= 0:
                return bytes(buf[:newline])
            if len(buf) > MAX_RESPONSE_BYTES:
                raise RemedyError("sidecar reply is too large")

    @staticmethod
    def _parse(command: str, line: bytes) -> CommandResult:
        try:
            reply = _Reply.model_validate_json(line, strict=True)
        except ValidationError:
            raise RemedyError("sidecar reply is not valid") from None
        if reply.result is None:
            raise RemedyError(f"sidecar refused the command: {reply.error[:200]}")
        return reply.result.model_copy(update={"command": command})


def _prepare_socket(path: str) -> None:
    _check_socket_path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise RemedyError("socket path is a symlink")
    if not stat.S_ISSOCK(st.st_mode):
        raise RemedyError("socket path exists and is not a socket")
    os.unlink(path)


def _read_request(conn: socket.socket) -> tuple[str, float]:
    buf = bytearray()
    while b"\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            raise _BadMessage("connection closed before a request")
        buf += chunk
        if len(buf) > MAX_REQUEST_BYTES:
            raise _BadMessage("request is too large")
    try:
        request = _Request.model_validate_json(
            bytes(buf[: buf.index(b"\n")]), strict=True
        )
    except ValidationError:
        raise _BadMessage("request is not valid") from None
    return request.command, request.timeout


def _serve_one(conn: socket.socket, runner: LocalRunner) -> None:
    conn.settimeout(SERVER_IO_TIMEOUT_SECONDS)
    try:
        command, timeout = _read_request(conn)
    except _BadMessage as exc:
        _send(conn, _Reply(error=str(exc)))
        return
    except OSError:
        return  # one client that stalls must not end the server
    cancel = threading.Event()
    outcome: dict[str, CommandResult | str] = {}

    def work() -> None:
        try:
            outcome["result"] = runner.run(command, timeout=timeout, cancel=cancel)
        except RemedyError as exc:
            outcome["error"] = str(exc)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    while worker.is_alive():
        readable, _, _ = select.select([conn], [], [], 0.1)
        if readable:
            cancel.set()
            break
    worker.join()
    result = outcome.get("result")
    if isinstance(result, CommandResult):
        _send(conn, _Reply(result=_Result(**{**result.model_dump(), "command": ""})))
    else:
        _send(conn, _Reply(error=str(outcome.get("error", "failed"))[:200]))


def _send(conn: socket.socket, message: BaseModel) -> None:
    with contextlib.suppress(OSError):
        conn.sendall(_encode(message))


def serve_workspace(
    socket_path: str | Path,
    root: Path,
    *,
    home: Path,
    env_passthrough: Iterable[str] = (),
    stop: threading.Event | None = None,
) -> None:
    """Serve commands for `root` until `stop` is set. One request at a time."""
    path = str(socket_path)
    _prepare_socket(path)
    runner = LocalRunner(root, home, env_passthrough=env_passthrough)
    old_umask = os.umask(0o117)
    try:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
    finally:
        os.umask(old_umask)
    try:
        server.listen(1)
        server.settimeout(0.2)
        while stop is None or not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            with conn:
                _serve_one(conn, runner)
    finally:
        server.close()
        with contextlib.suppress(OSError):
            os.unlink(path)
