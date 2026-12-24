"""Builds the concrete adapters of one run. The only module that knows them all."""

from __future__ import annotations

import logging
import os
import shutil
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Final

from remedy import __version__
from remedy.config.loader import (
    OVERRIDE_FILE,
    LoadedMission,
    MissionDisabledError,
    apply_overrides,
)
from remedy.config.models import Mission, Mode, SonarConfig
from remedy.config.secrets import Secret, read_secret, require_secret
from remedy.core.models import CommandResult
from remedy.core.ports import (
    CommandRunner,
    IssueSource,
    RemedyError,
    Telemetry,
    Workspace,
)
from remedy.core.run import Run, Tools
from remedy.fixers.command import DeterministicFixer
from remedy.fixers.llm import LlmFixer
from remedy.sandbox.local import LocalRunner, prepare
from remedy.sandbox.remote import SidecarRunner
from remedy.sources.client import SonarClient
from remedy.sources.mcp import McpSource
from remedy.sources.web_api import WebApiSource
from remedy.telemetry.logging import register_secret
from remedy.telemetry.otel import setup_telemetry
from remedy.vcs.auth import TokenProvider
from remedy.vcs.github import GitHubHost
from remedy.verify.checks import run_commands
from remedy.verify.globs import matches_any
from remedy.verify.policy import DiffPolicy
from remedy.verify.scanner import SonarScanner
from remedy.verify.sonar import SonarScanVerifier

log = logging.getLogger(__name__)

# Toolchain locations inside the image. They hold no credentials.
TOOLCHAIN_ENV: Final = ("RUSTUP_HOME", "JAVA_HOME")
_GITHUB: Final = (Secret.GITHUB_TOKEN, Secret.GITHUB_APP_KEY)


def work_dir() -> Path:
    """Checkouts. Shared with the sandbox, so nothing private goes here."""
    return Path(os.environ.get("REMEDY_WORK_DIR", "remedy-runs/work")).absolute()


def state_dir() -> Path:
    """Git metadata, scans, results. Never visible to the sandbox."""
    return Path(os.environ.get("REMEDY_STATE_DIR", "remedy-runs/state")).absolute()


def redact_known_secrets() -> None:
    for name in Secret:
        value = read_secret(name)
        if value:
            register_secret(value)


def sonar_client(sonar: SonarConfig, secret: Secret) -> SonarClient:
    return SonarClient(sonar.url, lambda: require_secret(secret), sonar.timeout_seconds)


@contextmanager
def build_run(
    loaded: LoadedMission, run_id: str, cancel: threading.Event
) -> Iterator[Run]:
    mission = loaded.mission
    _check_directories(mission)
    telemetry = setup_telemetry(
        __version__, mission.mission, run_id, mission.telemetry.capture_content
    )
    private = state_dir() / "runs" / run_id
    private.mkdir(parents=True, mode=0o700)
    try:
        host = _host(mission, private, run_id)
        with (
            sonar_client(mission.sonar, Secret.SONAR_READ) as read,
            sonar_client(mission.sonar, Secret.SONAR_SCAN) as scan,
        ):
            yield Run(
                mission=mission,
                run_id=run_id,
                source=_source(mission, read),
                host=host,
                telemetry=telemetry,
                matches=matches_any,
                run_commands=run_commands,
                make_tools=_tool_factory(run_id, private, scan, telemetry, cancel),
                narrow=_narrower(loaded, host),
                cancel=cancel,
            )
    finally:
        shutil.rmtree(private, ignore_errors=True)
        telemetry.flush()


def _check_directories(mission: Mission) -> None:
    work, state = work_dir(), state_dir()
    if work == state or work in state.parents or state in work.parents:
        raise RemedyError("REMEDY_WORK_DIR and REMEDY_STATE_DIR must be separate trees")
    work.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if mission.verify.isolation == "process" and mission.mode is Mode.PROPOSE:
        log.warning(
            "isolation is 'process': repository code runs as this user and could read "
            "its credentials. Use sidecar or uid outside local development"
        )


def _source(mission: Mission, client: SonarClient) -> IssueSource:
    if mission.sonar.source == "mcp":
        return McpSource(
            mission.sonar, mission.select, lambda: require_secret(Secret.SONAR_READ)
        )
    return WebApiSource(client, mission.sonar, mission.select)


def _host(mission: Mission, private: Path, run_id: str) -> GitHubHost | None:
    if not any(read_secret(name) for name in _GITHUB):
        if mission.mode is Mode.PROPOSE:
            raise RemedyError("propose mode needs GitHub credentials")
        log.warning("no GitHub credentials: existing pull requests are not considered")
        return None
    return GitHubHost(
        mission.repo,
        mission.delivery,
        TokenProvider.from_secrets(api_url=mission.repo.api_url),
        private / "git",
        run_id,
        shared_dir=None if mission.verify.isolation == "process" else work_dir(),
    )


def _narrower(
    loaded: LoadedMission, host: GitHubHost | None
) -> Callable[[Mission, str], Mission | None]:
    def narrow(mission: Mission, sha: str) -> Mission | None:
        if host is None:
            return mission
        try:
            raw = host.read_file(OVERRIDE_FILE, sha)
            return apply_overrides(loaded, raw).mission
        except MissionDisabledError:
            return None

    return narrow


def _tool_factory(
    run_id: str,
    private: Path,
    scan_client: SonarClient,
    telemetry: Telemetry,
    cancel: threading.Event,
) -> Callable[[Mission, Workspace], Tools]:
    def make(mission: Mission, workspace: Workspace) -> Tools:
        runner = _runner(mission, workspace, private, run_id)
        policy = DiffPolicy(mission.fix)
        llm = None
        if mission.fix.llm and mission.model is not None:
            llm = LlmFixer(
                mission.mission,
                mission.model,
                mission.fix,
                mission.budget,
                runner,
                _model_checks(mission),
                _editable(policy, workspace),
                {"remedy.mission": mission.mission, "remedy.run_id": run_id},
            )
        return Tools(
            runner=runner,
            check_policy=lambda _group, tree: policy.check(tree),
            deterministic=_deterministic(mission, runner),
            llm=llm,
            sonar=_verifier(mission, workspace, scan_client, private, run_id, cancel),
        )

    return make


def _editable(policy: DiffPolicy, workspace: Workspace) -> Callable[[str], str | None]:
    def can_edit(path: str) -> str | None:
        denial = policy.can_edit(path)
        if denial is None and workspace.is_ignored(path):
            return "git ignores this path, so it would be missing from the pull request"
        return denial

    return can_edit


def _deterministic(
    mission: Mission, runner: CommandRunner
) -> Sequence[DeterministicFixer]:
    if not mission.fix.commands:
        return ()
    return (DeterministicFixer(mission.fix.commands, runner),)


def _model_checks(mission: Mission) -> dict[str, str]:
    """The checks the model may run by name. Each stops at its first failure."""
    stages = {"build": mission.verify.build, "test": mission.verify.test}
    return {
        name: "set -e\n" + "\n".join(f"( {command}\n)" for command in commands)
        for name, commands in stages.items()
        if commands
    }


def _runner(
    mission: Mission, workspace: Workspace, private: Path, run_id: str
) -> CommandRunner:
    verify = mission.verify
    if verify.isolation == "sidecar":
        return SidecarRunner(verify.sidecar_socket, cwd=workspace.root)
    if verify.isolation == "uid":
        home = work_dir() / f"home-{run_id}"
        runner = LocalRunner(
            workspace.root,
            home,
            uid=verify.sandbox_uid,
            env_passthrough=TOOLCHAIN_ENV,
        )
        return _OwnedRunner(runner, workspace.root, verify.sandbox_uid)
    return LocalRunner(
        workspace.root, private / "sandbox-home", env_passthrough=TOOLCHAIN_ENV
    )


class _OwnedRunner:
    """Edits and resets leave files owned by root, which the sandbox user could not
    change, so ownership is handed over before every command."""

    def __init__(self, runner: LocalRunner, root: Path, uid: int) -> None:
        self._runner = runner
        self._root = root
        self._uid = uid

    def run(
        self, command: str, *, timeout: float, cancel: threading.Event | None = None
    ) -> CommandResult:
        prepare(self._root, uid=self._uid)
        return self._runner.run(command, timeout=timeout, cancel=cancel)


def _verifier(
    mission: Mission,
    workspace: Workspace,
    client: SonarClient,
    private: Path,
    run_id: str,
    cancel: threading.Event,
) -> SonarScanVerifier | None:
    if mission.verify.sonar == "none":
        return None
    command = os.environ.get("REMEDY_SONAR_SCANNER") or shutil.which("sonar-scanner")
    if not command:
        raise RemedyError("sonar-scanner is not installed")
    scans, cache = private / "scans", state_dir() / "scanner-cache"
    for directory in (scans, cache):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def issues_for(key: str, branch: str | None) -> IssueSource:
        sonar = mission.sonar.model_copy(update={"project": key, "branch": branch})
        # The scan token owns the temporary project; the read token may not see it.
        return WebApiSource(client, sonar, mission.select, unfiltered=True)

    return SonarScanVerifier(
        client,
        sonar=mission.sonar,
        verify=mission.verify,
        scanner=SonarScanner(
            [command],
            work_root=scans,
            token_provider=lambda: require_secret(Secret.SONAR_SCAN),
            cancel=cancel,
            cache_dir=cache,
        ),
        issues_for=issues_for,
        # The tree is untouched when the base is scanned, and it already holds the
        # compiled classes and linter reports that a fresh export would lack.
        scan_base=lambda: nullcontext(workspace.root),
        base_sha=workspace.base_sha,
        run_id=run_id,
    )
