from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import anyio
import pytest
from starlette.testclient import TestClient

from remedy.core.ports import RemedyError
from remedy.entrypoints.auth import server_token
from remedy.entrypoints.mcp_server import create_mcp
from remedy.entrypoints.runs import BusyError, RunManager, UnknownError
from remedy.entrypoints.server import create_app

MISSION = """
mission: {name}
mode: {mode}
sonar: {{url: "https://sonar.example", project: demo}}
repo: {{slug: acme/demo}}
model: {{base_url: "http://llm", default: small}}
"""
WRITES = "import sys;open(sys.argv[1],'w').write('{\"ok\": true}')"


class Launcher:
    def __init__(self, code: str = "import time;time.sleep(60)") -> None:
        self.code = code
        self.args: list[Sequence[str]] = []
        self.processes: list[subprocess.Popen[bytes]] = []

    def __call__(self, args: Sequence[str], log: Path) -> subprocess.Popen[bytes]:
        self.args.append(args)
        output = args[list(args).index("--output") + 1]
        process = subprocess.Popen([sys.executable, "-c", self.code, output])
        self.processes.append(process)
        return process


@pytest.fixture
def launcher() -> Launcher:
    return Launcher()


@pytest.fixture
def runs(tmp_path: Path, launcher: Launcher) -> RunManager:
    missions = tmp_path / "missions"
    missions.mkdir()
    for name, mode in (("nightly", "propose"), ("look", "report")):
        (missions / f"{name}.yaml").write_text(MISSION.format(name=name, mode=mode))
    return RunManager(missions, tmp_path / "runs", launch=launcher)


def test_invocation_answers_at_once_and_reports_busy(
    runs: RunManager, launcher: Launcher
) -> None:
    with TestClient(create_app(runs, token=None)) as client:
        idle = client.get("/ping").json()
        started = client.post("/invocations", json={"mission": "nightly"})
        busy = client.get("/ping").json()
        again = client.post("/invocations", json={"mission": "nightly"})
        view = client.get(f"/runs/{started.json()['run_id']}").json()
    assert idle["status"] == "Healthy"
    assert started.status_code == 200
    assert "nightly" in started.json()["result"]
    assert busy["status"] == "HealthyBusy"
    assert again.status_code == 409
    assert view["status"] == "running"
    assert launcher.processes[0].poll() is not None, "shutdown must stop the run"


def test_idle_ping_does_not_refresh_the_timestamp(
    runs: RunManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TestClient(create_app(runs, token=None)) as client:
        first = client.get("/ping").json()
        monkeypatch.setattr("time.time", lambda: 9_999_999_999)
        assert client.get("/ping").json() == first


@pytest.mark.parametrize("header", [None, "Bearer wrong", "secret", "Bearer secré"])
def test_token_is_required(runs: RunManager, header: str | None) -> None:
    with TestClient(create_app(runs, token="secret")) as client:
        headers = [(b"authorization", header.encode("latin-1"))] if header else []
        response = client.post(
            "/invocations", json={"mission": "nightly"}, headers=headers
        )
        assert response.status_code == 401
        assert client.get("/ping").status_code == 200


def test_server_refuses_to_start_open(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("REMEDY_API_TOKEN", "REMEDY_API_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("REMEDY_TRUST_PLATFORM_AUTH", raising=False)
    with pytest.raises(RemedyError):
        server_token()


@pytest.mark.parametrize(
    ("payload", "report"),
    [
        ({"mission": "nightly"}, False),
        ({"project": "nightly", "post": True}, False),
        ({"mission": "nightly", "post": False}, True),
        ({"mission": "nightly", "mode": "report"}, True),
        ({"mission": "look", "mode": "propose", "post": True}, True),
        ({"mission": "nightly", "report_only": True}, True),
        ({"mission": "look", "report_only": False}, True),
    ],
)
def test_callers_can_only_lower_the_mode(
    runs: RunManager, launcher: Launcher, payload: dict[str, object], report: bool
) -> None:
    with TestClient(create_app(runs, token=None)) as client:
        client.post("/invocations", json=payload)
    assert ("--report-only" in launcher.args[0]) is report


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"[]", 400),
        (b"{", 400),
        (b"{}", 400),
        (b'{"mission": 3}', 400),
        (b'{"mission": "nightly", "mode": "Report"}', 400),
        (b'{"mission": "nightly", "mode": "report-only"}', 400),
        (b'{"mission": "nightly", "post": "false"}', 400),
        (b'{"mission": "nightly", "post": 0}', 400),
        (b'{"mission": "nightly", "report_only": "yes"}', 400),
        (b'{"mission": "../etc/passwd"}', 404),
        (b'{"mission": "--output=/x"}', 404),
        (b'{"mission": "' + b"a" * 70_000 + b'"}', 400),
        (b"[" * 60_000, 400),
    ],
)
def test_bad_requests(runs: RunManager, body: bytes, status: int) -> None:
    with TestClient(create_app(runs, token=None)) as client:
        assert client.post("/invocations", content=body).status_code == status


def test_finished_and_crashed_runs(runs: RunManager, launcher: Launcher) -> None:
    launcher.code = WRITES
    finished = runs.start("nightly")
    launcher.processes[-1].wait()
    assert runs.get(finished).result == {"ok": True}
    launcher.code = "raise SystemExit(3)"
    crashed = runs.start("nightly")
    launcher.processes[-1].wait()
    assert runs.get(crashed).status == "crashed"
    assert runs.get(finished).status == "finished"


@pytest.mark.parametrize("run_id", ["../x", "", "20261224-000000-deadbeef", "a/b"])
def test_unknown_run_ids(runs: RunManager, run_id: str) -> None:
    with pytest.raises(UnknownError):
        runs.get(run_id)


def test_only_one_run_at_a_time(runs: RunManager) -> None:
    runs.start("nightly")
    with pytest.raises(BusyError):
        runs.start("look")
    runs.stop()


def test_mcp_tools_default_to_report(runs: RunManager, launcher: Launcher) -> None:
    server = create_mcp(runs)

    async def scenario() -> None:
        assert {t.name for t in await server.list_tools()} == {
            "list_missions",
            "start_run",
            "get_run",
        }
        await server.call_tool("start_run", {"mission": "nightly"})

    anyio.run(scenario)
    runs.stop()
    assert "--report-only" in launcher.args[0]
