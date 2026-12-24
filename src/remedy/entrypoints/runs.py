"""Runs started by the HTTP and MCP servers, one at a time, each in its own process.

A separate process keeps the health endpoint responsive and lets a stuck run be killed.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from remedy.config.loader import load_mission, load_missions
from remedy.config.models import Mode
from remedy.core.ports import RemedyError

RUN_ID: Final = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")
_KEEP: Final = 50
_STOP_SECONDS: Final = 100

Launch = Callable[[Sequence[str], Path], "subprocess.Popen[bytes]"]
Status = Literal["running", "finished", "crashed"]


class BusyError(RemedyError):
    pass


class UnknownError(RemedyError):
    pass


def new_run_id() -> str:
    return f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"


@dataclass(frozen=True)
class RunView:
    run_id: str
    status: Status
    result: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "status": self.status, "result": self.result}


def _launch(args: Sequence[str], log: Path) -> subprocess.Popen[bytes]:
    command = [sys.executable, "-m", "remedy.entrypoints.cli", *args]
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=2)


class RunManager:
    def __init__(
        self,
        missions_dir: Path,
        state_dir: Path,
        *,
        defaults: Path | None = None,
        launch: Launch = _launch,
    ) -> None:
        self._missions_dir = missions_dir
        self._state = state_dir
        self._defaults = defaults
        self._launch = launch
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._run_id = ""

    def missions(self) -> list[dict[str, str]]:
        found = []
        for name, path in sorted(load_missions(self._missions_dir).items()):
            mission = load_mission(path, defaults=self._defaults).mission
            found.append(
                {
                    "mission": name,
                    "mode": mission.mode.value,
                    "repository": mission.repo.slug,
                    "sonar_project": mission.sonar.project,
                }
            )
        return found

    def start(self, name: str, *, report_only: bool = False) -> str:
        """Start a mission. Callers can lower its mode to report, never raise it."""
        path = load_missions(self._missions_dir).get(name)
        if path is None:
            raise UnknownError("unknown mission")
        mission = load_mission(path, defaults=self._defaults).mission
        run_id = new_run_id()
        args = ["run", "--mission", name, "--missions-dir", str(self._missions_dir)]
        args += ["--run-id", run_id, "--output", str(self._file(run_id))]
        if self._defaults is not None:
            args += ["--defaults", str(self._defaults)]
        if report_only or mission.mode is Mode.REPORT:
            args.append("--report-only")
        with self._lock:
            if self._alive():
                raise BusyError(f"run {self._run_id} is still active")
            self._state.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._prune()
            self._process = self._launch(args, self._state)
            self._run_id = run_id
        return run_id

    def busy(self) -> bool:
        with self._lock:
            return self._alive()

    def get(self, run_id: str) -> RunView:
        if not RUN_ID.match(run_id):
            raise UnknownError("unknown run")
        with self._lock:
            if run_id == self._run_id and self._alive():
                return RunView(run_id, "running")
            current = run_id == self._run_id
        try:
            result = json.loads(self._file(run_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            if current:
                return RunView(run_id, "crashed")
            raise UnknownError("unknown run") from None
        except ValueError:
            return RunView(run_id, "crashed")
        return RunView(run_id, "finished", result)

    def stop(self) -> None:
        with self._lock:
            process = self._process
        if process is None or process.poll() is not None:
            return
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()

    def _alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _file(self, run_id: str) -> Path:
        return self._state / f"{run_id}.json"

    def _prune(self) -> None:
        for old in sorted(self._state.glob("*.json"))[:-_KEEP]:
            old.unlink(missing_ok=True)


def write_result(path: Path, text: str) -> None:
    """Readers see a complete file or none."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)
