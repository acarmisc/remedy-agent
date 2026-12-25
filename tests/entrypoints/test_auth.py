"""Who may call the server, and what a run refuses before it starts."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from remedy.core.ports import RemedyError
from remedy.entrypoints.auth import BearerAuth, server_token
from remedy.entrypoints.runs import RunManager
from remedy.entrypoints.server import create_app
from remedy.entrypoints.wiring import _check_directories, _host
from tests.core import fakes


@pytest.fixture
def runs(tmp_path: Path) -> RunManager:
    return RunManager(tmp_path, tmp_path / "runs")


@pytest.mark.parametrize("host", ["x/ping?", "x/ping#", "x/ping"])
def test_a_host_header_can_not_make_a_path_public(runs: RunManager, host: str) -> None:
    with TestClient(create_app(runs, token="secret")) as client:
        response = client.post(
            "/invocations", json={"mission": "nightly"}, headers={"Host": host}
        )
    assert response.status_code == 401


def test_the_right_token_is_accepted_and_mcp_needs_it_too(runs: RunManager) -> None:
    with TestClient(create_app(runs, token="secret")) as client:
        found = client.get(
            "/runs/20261224-000000-deadbeef", headers={"Authorization": "Bearer secret"}
        )
        assert found.status_code == 404
        assert client.post("/mcp", json={}).status_code == 401


def test_a_websocket_never_reaches_the_application() -> None:
    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("not reached")

    async def receive() -> Message:
        raise AssertionError("not used")

    async def send(_message: Message) -> None:
        raise AssertionError("not used")

    anyio.run(BearerAuth(application, None), {"type": "websocket"}, receive, send)


@pytest.mark.parametrize(
    ("trust", "token", "expected"),
    [("true", "", None), ("TRUE", "", None), ("true", "secret", "secret")],
)
def test_a_configured_token_wins_over_platform_trust(
    monkeypatch: pytest.MonkeyPatch, trust: str, token: str, expected: str | None
) -> None:
    monkeypatch.delenv("REMEDY_API_TOKEN_FILE", raising=False)
    monkeypatch.setenv("REMEDY_API_TOKEN", token)
    monkeypatch.setenv("REMEDY_TRUST_PLATFORM_AUTH", trust)
    assert server_token() == expected


@pytest.mark.parametrize("trust", ["", "1", "yes", "false"])
def test_only_true_means_platform_trust(
    monkeypatch: pytest.MonkeyPatch, trust: str
) -> None:
    for name in ("REMEDY_API_TOKEN", "REMEDY_API_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REMEDY_TRUST_PLATFORM_AUTH", trust)
    with pytest.raises(RemedyError):
        server_token()


@pytest.mark.parametrize(("work", "state"), [("a", "a"), ("a", "a/b"), ("a/b", "a")])
def test_private_state_never_overlaps_the_shared_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, work: str, state: str
) -> None:
    monkeypatch.setenv("REMEDY_WORK_DIR", str(tmp_path / work))
    monkeypatch.setenv("REMEDY_STATE_DIR", str(tmp_path / state))
    with pytest.raises(RemedyError, match="separate trees"):
        _check_directories(fakes.mission())


def test_proposing_without_credentials_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("remedy.entrypoints.wiring.read_secret", lambda _name: None)
    with pytest.raises(RemedyError, match="needs github credentials"):
        _host(fakes.mission(mode="propose"), tmp_path, "run1")
    assert _host(fakes.mission(mode="report"), tmp_path, "run1") is None
