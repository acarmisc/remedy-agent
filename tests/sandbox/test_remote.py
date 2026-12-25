"""Sidecar protocol over real Unix sockets, plus hostile servers for the client."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from remedy.core.ports import RemedyError
from remedy.sandbox import remote
from remedy.sandbox.remote import SidecarRunner, serve_workspace


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    # Short path: AF_UNIX paths are limited to about 107 bytes.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="rs") as name:
        yield Path(name)


@pytest.fixture
def sidecar(sock_dir: Path, tmp_path: Path) -> Iterator[Path]:
    root = tmp_path / "ws"
    root.mkdir()
    socket_path = sock_dir / "w.sock"
    stop = threading.Event()
    thread = threading.Thread(
        target=serve_workspace,
        args=(socket_path, root),
        kwargs={"home": tmp_path / "home", "stop": stop},
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 5
    while not socket_path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    yield socket_path
    stop.set()
    thread.join(timeout=10)


def _raw(path: Path, payload: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(path))
        sock.sendall(payload)
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
        return data


def test_round_trip_returns_exit_code_and_output(sidecar: Path) -> None:
    result = SidecarRunner(sidecar).run("echo hi; echo bad >&2; exit 4", timeout=10)
    assert result.exit_code == 4
    assert result.output.splitlines() == ["hi", "bad"]
    assert not result.timed_out


def test_server_side_timeout_is_reported(sidecar: Path) -> None:
    started = time.monotonic()
    result = SidecarRunner(sidecar).run("sleep 60", timeout=1.0)
    assert result.timed_out
    assert result.exit_code == 124
    assert time.monotonic() - started < 10


def test_client_cancel_kills_the_remote_command(sidecar: Path) -> None:
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    result = SidecarRunner(sidecar).run("sleep 60", timeout=30, cancel=cancel)
    assert result.exit_code == 130
    assert time.monotonic() - started < 10
    # The server is free again after the cancel.
    assert (
        SidecarRunner(sidecar).run("echo again", timeout=10).output.strip() == "again"
    )


def test_server_rejects_malformed_requests(sidecar: Path) -> None:
    bad = [
        b"not json\n",
        b'["list"]\n',
        b'{"command":"true","timeout":1,"extra":1}\n',
        b'{"command":"true","timeout":true}\n',
        b'{"command":"true","timeout":-1}\n',
        b'{"command":"true\\u0000","timeout":1}\n',
        b'{"command":"","timeout":1}\n',
    ]
    for payload in bad:
        reply = json.loads(_raw(sidecar, payload))
        assert reply["result"] is None and reply["error"], payload


def test_server_rejects_oversize_request(sidecar: Path) -> None:
    payload = b'{"command":"' + b"a" * (remote.MAX_REQUEST_BYTES + 10)
    reply = json.loads(_raw(sidecar, payload + b'","timeout":1}\n'))
    assert reply == {"result": None, "error": "request is too large"}


def test_a_client_that_stalls_does_not_end_the_server(
    sidecar: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(remote, "SERVER_IO_TIMEOUT_SECONDS", 0.2)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stalled:
        stalled.settimeout(10)
        stalled.connect(str(sidecar))
        assert stalled.recv(1) == b"", "the server hangs up"
    assert SidecarRunner(sidecar).run("echo ok", timeout=10).output == "ok\n"


def test_after_a_failure_the_sidecar_is_not_believed_again(sock_dir: Path) -> None:
    runner = SidecarRunner(sock_dir / "none.sock")
    with pytest.raises(RemedyError, match="unreachable"):
        runner.run("true", timeout=1)
    with pytest.raises(RemedyError, match="failed earlier"):
        runner.run("true", timeout=1)


def test_a_socket_path_that_is_too_long_is_refused() -> None:
    with pytest.raises(RemedyError, match="too long"):
        SidecarRunner("/tmp/" + "x" * 200)


def test_client_refuses_symlink_socket_path(sock_dir: Path) -> None:
    target = sock_dir / "real.sock"
    target.touch()
    link = sock_dir / "link.sock"
    link.symlink_to(target)
    with pytest.raises(RemedyError):
        SidecarRunner(link).run("true", timeout=1)


def test_server_refuses_symlink_and_non_socket_paths(
    sock_dir: Path, tmp_path: Path
) -> None:
    link = sock_dir / "link.sock"
    link.symlink_to(sock_dir / "elsewhere")
    with pytest.raises(RemedyError, match="symlink"):
        serve_workspace(link, tmp_path, home=tmp_path / "h")
    regular = sock_dir / "file.sock"
    regular.write_text("not a socket")
    with pytest.raises(RemedyError, match="not a socket"):
        serve_workspace(regular, tmp_path, home=tmp_path / "h")
    assert regular.read_text() == "not a socket"


def test_server_refuses_symlinked_directory(sock_dir: Path, tmp_path: Path) -> None:
    real = sock_dir / "real"
    real.mkdir()
    (sock_dir / "dirlink").symlink_to(real)
    with pytest.raises(RemedyError, match="symlink"):
        SidecarRunner(sock_dir / "dirlink" / "w.sock")


def _fake_server(
    sock_dir: Path, reply: Callable[[bytes], bytes]
) -> tuple[Path, threading.Thread]:
    path = sock_dir / "fake.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)

    def serve() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(65536)
            payload = reply(b"")
            if payload:
                conn.sendall(payload)
        server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return path, thread


def _good(**overrides: object) -> bytes:
    body: dict[str, object] = {
        "v": 1,
        "ok": True,
        "exit_code": 0,
        "output": "x",
        "duration_seconds": 0.1,
        "timed_out": False,
    }
    body.update(overrides)
    return (json.dumps(body) + "\n").encode()


@pytest.mark.parametrize(
    "payload",
    [
        b"not json\n",
        b"[1,2]\n",
        b'{"v":1,"ok":true}\n',
        _good(v=2),
        _good(exit_code=True),
        _good(exit_code=256),
        _good(exit_code="0"),
        _good(output=5),
        _good(output="a" * (remote.MAX_OUTPUT_CHARS + 1)),
        _good(duration_seconds=-1),
        _good(duration_seconds="1"),
        _good(timed_out="no"),
        _good(extra=1),
        _good(ok=False),
        _good(ok="yes"),
        b"\xff\xfe\n",
    ],
)
def test_client_rejects_malformed_replies(sock_dir: Path, payload: bytes) -> None:
    path, thread = _fake_server(sock_dir, lambda _: payload)
    with pytest.raises(RemedyError):
        SidecarRunner(path).run("true", timeout=5)
    thread.join(timeout=5)


def test_client_rejects_reply_without_newline_and_close(sock_dir: Path) -> None:
    path, thread = _fake_server(sock_dir, lambda _: b'{"v":1,"ok":true')
    with pytest.raises(RemedyError, match="closed"):
        SidecarRunner(path).run("true", timeout=5)
    thread.join(timeout=5)


def test_client_rejects_oversize_reply(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(remote, "MAX_RESPONSE_BYTES", 1024)
    path, thread = _fake_server(sock_dir, lambda _: b"x" * 4096)
    with pytest.raises(RemedyError, match="too large"):
        SidecarRunner(path).run("true", timeout=5)
    thread.join(timeout=5)


def test_client_never_hangs_past_timeout_plus_grace(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(remote, "CLIENT_GRACE_SECONDS", 0.5)
    path = sock_dir / "silent.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    held: list[socket.socket] = []

    def accept_and_hold() -> None:
        conn, _ = server.accept()
        held.append(conn)

    thread = threading.Thread(target=accept_and_hold, daemon=True)
    thread.start()
    started = time.monotonic()
    runner = SidecarRunner(path)
    with pytest.raises(RemedyError, match="in time"):
        runner.run("true", timeout=0.5)
    assert time.monotonic() - started < 5
    for conn in held:
        conn.close()
    server.close()
    # A command that stopped the server may answer in its place from now on.
    path.unlink()
    forged, _ = _fake_server(sock_dir, lambda _: _good())
    runner._path = str(forged)
    with pytest.raises(RemedyError, match="earlier"):
        runner.run("true", timeout=0.5)


def test_client_validates_command_and_timeout(sidecar: Path) -> None:
    runner = SidecarRunner(sidecar)
    with pytest.raises(RemedyError):
        runner.run("", timeout=1)
    with pytest.raises(RemedyError):
        runner.run("true", timeout=0)
    with pytest.raises(RemedyError):
        runner.run("true", timeout=float("inf"))
    with pytest.raises(RemedyError):
        runner.run("x" * (remote.MAX_COMMAND_CHARS + 1), timeout=1)


def test_unreachable_sidecar_is_a_remedy_error(sock_dir: Path) -> None:
    with pytest.raises(RemedyError, match="unreachable"):
        SidecarRunner(sock_dir / "missing.sock").run("true", timeout=1)
    assert os.path.exists(sock_dir)
