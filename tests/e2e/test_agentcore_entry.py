"""The AgentCore entry script keeps repository code away from the credentials."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.e2e.test_cli import (
    FILES,
    RUFF,
    environment,
    good_model,
    result,
    write_mission,
)
from tests.e2e.world import World

ENTRY = Path(__file__).resolve().parents[2] / "deploy" / "agentcore" / "entry.sh"


@pytest.mark.skipif(
    os.geteuid() != 0 or shutil.which("setpriv") is None or not Path(RUFF).exists(),
    reason="needs root and setpriv",
)
def test_two_users_in_one_container(tmp_path: Path) -> None:
    world = World(tmp_path, FILES, RUFF)
    world.analyse_main()
    world.reply = good_model
    for folder in [tmp_path, *tmp_path.parents[:-1]]:
        folder.chmod(folder.stat().st_mode | 0o055)
    base = tmp_path / "container"
    base.mkdir(mode=0o755)
    probe = (
        "id -u > $HOME/uid; "
        "cat /proc/[0-9]*/environ 2>/dev/null | grep -c gh-token > $HOME/leaks; "
        f"ls {base / 'state'} > $HOME/state 2>&1; /usr/bin/python3 -B tests/check.py"
    )
    missions = write_mission(
        world, isolation="sidecar", socket=str(base / "run/workspace.sock"), test=probe
    )
    remedy = base / "remedy"
    remedy.write_text(
        f'#!/bin/sh\nexec {sys.executable} -m remedy.entrypoints.cli "$@"\n'
    )
    remedy.chmod(0o755)
    out = base / "out"
    out.mkdir()
    os.chown(out, 10001, 10000)
    env = environment(world) | {
        "HOME": str(out),
        "REMEDY_WORK_DIR": str(base / "work"),
        "REMEDY_STATE_DIR": str(base / "state"),
        "REMEDY_SOCKET_DIR": str(base / "run"),
        "REMEDY_SANDBOX_HOME": str(base / "home"),
        "REMEDY_BIN": str(remedy),
    }
    command = [str(ENTRY), "run", "--mission", "demo", "--missions-dir", str(missions)]
    command += ["--output", str(out / "result.json")]
    log = tmp_path / "log"
    with log.open("wb") as sink:
        process = subprocess.Popen(
            command, env=env, stdout=sink, stderr=sink, start_new_session=True
        )
        try:
            code = process.wait(timeout=120)
        finally:
            # In the container tini ends the workspace server with the agent.
            subprocess.run(["pkill", "-9", "-s", str(process.pid)], check=False)
    assert code == 0, log.read_text()
    assert result(world, out)["outcomes"][0]["status"] == "proposed"
    home = base / "home"
    assert (home / "uid").read_text().strip() == "10002"
    assert (home / "leaks").read_text().strip() == "0"
    assert "denied" in (home / "state").read_text()
