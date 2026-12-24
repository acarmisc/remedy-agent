"""Command line. Exit codes: 0 done, 1 the run failed, 2 wrong configuration."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
from collections import Counter
from pathlib import Path
from typing import Annotated, Any

import click
import typer

from remedy import __version__
from remedy.config.loader import (
    ConfigError,
    LoadedMission,
    explain,
    find_mission,
    load_mission,
    load_missions,
)
from remedy.config.models import Mode
from remedy.config.secrets import Secret
from remedy.core.models import RunResult
from remedy.core.ports import RemedyError
from remedy.entrypoints import wiring
from remedy.entrypoints.runs import RUN_ID, RunManager, new_run_id, write_result
from remedy.telemetry.logging import configure_logging

app = typer.Typer(no_args_is_help=True, add_completion=False)
config_app = typer.Typer(no_args_is_help=True, help="Inspect mission files.")
app.add_typer(config_app, name="config")

MissionName = Annotated[str, typer.Option("--mission", help="Mission name")]
MissionsDir = Annotated[Path, typer.Option("--missions-dir", help="Mission files")]
Defaults = Annotated[
    Path | None, typer.Option("--defaults", help="Shared defaults file")
]
_MISSIONS = Path("/etc/remedy/missions")


@app.command()
def version() -> None:
    typer.echo(__version__)


@app.command()
def run(
    mission: MissionName,
    missions_dir: MissionsDir = _MISSIONS,
    defaults: Defaults = None,
    output: Annotated[
        Path | None, typer.Option(help="Write the result as JSON")
    ] = None,
    report_only: Annotated[bool, typer.Option("--report-only")] = False,
    run_id: Annotated[str, typer.Option(hidden=True)] = "",
) -> None:
    """Run one mission once."""
    loaded = _load(mission, missions_dir, defaults)
    if report_only:
        narrowed = loaded.mission.model_copy(update={"mode": Mode.REPORT})
        loaded = LoadedMission(narrowed, loaded.origins)
    if run_id and not RUN_ID.match(run_id):
        raise ConfigError("invalid run id")
    run_id = run_id or new_run_id()
    _logging(loaded, run_id)
    cancel = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: cancel.set())
    with wiring.build_run(loaded, run_id, cancel) as prepared:
        result = prepared.execute()
    if output is not None:
        write_result(output, result.model_dump_json(indent=2))
    _print_summary(result)
    raise typer.Exit(0 if result.ok else 1)


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8080,
    missions_dir: MissionsDir = _MISSIONS,
    defaults: Defaults = None,
) -> None:
    """HTTP server with the AgentCore Runtime contract."""
    import uvicorn

    from remedy.entrypoints.auth import server_token
    from remedy.entrypoints.server import create_app

    configure_logging()
    wiring.redact_known_secrets()
    runs = _manager(missions_dir, defaults)
    uvicorn.run(create_app(runs, server_token()), host=host, port=port, log_config=None)


@app.command()
def mcp(
    transport: Annotated[str, typer.Option(help="stdio or http")] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8081,
    missions_dir: MissionsDir = _MISSIONS,
    defaults: Defaults = None,
) -> None:
    """MCP server that lists missions and starts runs."""
    from remedy.entrypoints.mcp_server import create_mcp

    configure_logging()
    wiring.redact_known_secrets()
    runs = _manager(missions_dir, defaults)
    server = create_mcp(runs)
    try:
        if transport == "stdio":
            server.run()
        elif transport == "http":
            import uvicorn

            from remedy.entrypoints.auth import BearerAuth, server_token

            protected = BearerAuth(
                server.streamable_http_app(host=host), server_token()
            )
            uvicorn.run(protected, host=host, port=port, log_config=None)
        else:
            raise ConfigError("--transport must be stdio or http")
    finally:
        runs.stop()


@app.command()
def workspace(
    socket: Annotated[Path, typer.Option(help="Unix socket to listen on")],
    root: Annotated[Path, typer.Option(help="Directory shared with the agent")],
    home: Annotated[Path, typer.Option(help="Writable home for build caches")],
) -> None:
    """Credential-free sidecar that runs the build and test commands."""
    from remedy.sandbox.remote import serve_workspace

    configure_logging()
    present = [name.value for name in Secret if _is_set(name)]
    if present:
        raise ConfigError(
            "the sandbox must not receive credentials: unset " + ", ".join(present)
        )
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    serve_workspace(
        socket, root, home=home, env_passthrough=wiring.TOOLCHAIN_ENV, stop=stop
    )


@app.command()
def janitor(
    mission: MissionName,
    missions_dir: MissionsDir = _MISSIONS,
    defaults: Defaults = None,
    older_than_hours: float = 24,
) -> None:
    """Delete temporary Sonar projects that a killed run left behind."""
    from remedy.verify.sonar import janitor as clean

    loaded = _load(mission, missions_dir, defaults)
    _logging(loaded, "janitor")
    sonar = loaded.mission.sonar
    with wiring.sonar_client(sonar, Secret.SONAR_SCAN) as client:
        deleted = clean(
            client,
            loaded.mission.verify.temp_project_prefix,
            older_than_hours,
            protected_key=sonar.project,
        )
    typer.echo(f"deleted {len(deleted)} temporary project(s)")


@config_app.command("validate")
def validate(missions_dir: MissionsDir = _MISSIONS, defaults: Defaults = None) -> None:
    """Check every mission file."""
    missions = load_missions(missions_dir)
    if not missions:
        raise ConfigError(f"no missions in {missions_dir}")
    for name, path in missions.items():
        loaded = load_mission(path, defaults=defaults)
        typer.echo(f"{name}: ok ({loaded.mission.mode.value})")


@config_app.command("explain")
def explain_mission(
    mission: MissionName,
    missions_dir: MissionsDir = _MISSIONS,
    defaults: Defaults = None,
) -> None:
    """Show every effective value and the file it comes from."""
    for key, value, origin in explain(_load(mission, missions_dir, defaults)):
        typer.echo(f"{key} = {json.dumps(value)}  [{origin}]")


def _load(name: str, directory: Path, defaults: Path | None) -> LoadedMission:
    return load_mission(find_mission(directory, name), defaults=defaults)


def _logging(loaded: LoadedMission, run_id: str) -> None:
    configure_logging(
        capture_content=loaded.mission.telemetry.capture_content,
        mission=loaded.mission.mission,
        run_id=run_id,
    )
    wiring.redact_known_secrets()


def _manager(missions_dir: Path, defaults: Path | None) -> RunManager:
    return RunManager(missions_dir, wiring.state_dir() / "results", defaults=defaults)


def _is_set(name: Secret) -> bool:
    keys = (f"REMEDY_{name.value}{suffix}" for suffix in ("", "_FILE", "_SECRET_ID"))
    return any(os.environ.get(key) for key in keys)


def _clean(text: Any) -> str:
    return "".join(c if c.isprintable() else " " for c in str(text))


def _print_summary(result: RunResult) -> None:
    line = f"{result.mission}: {result.selected} issue(s) selected"
    typer.echo(
        f"{line} in {len(result.groups)} group(s), {len(result.skipped)} skipped"
    )
    outcomes = {o.group.id: o for o in result.outcomes}
    for group in result.groups:
        what = f"{', '.join(group.rules)}: {len(group.issues)} issue(s)"
        where = f"{len(group.paths)} file(s)"
        outcome = outcomes.get(group.id)
        state = "found"
        if outcome is not None:
            state = outcome.status
            if outcome.reason is not None:
                state += f" ({outcome.reason.value})"
            if outcome.pull_request is not None:
                state += f" {outcome.pull_request.url}"
        typer.echo(_clean(f"  {group.id} {what} in {where}: {state}"))
    reasons = Counter((s.reason, s.rule) for s in result.skipped)
    for (reason, rule), count in reasons.most_common(15):
        typer.echo(_clean(f"  skipped {count} x {rule}: {reason}"))
    if result.usage.total_tokens:
        typer.echo(f"{result.usage.total_tokens} tokens, ${result.usage.cost_usd:.2f}")
    if result.stop is not None:
        typer.echo(f"stopped: {result.stop.value}")
    if result.error:
        typer.echo(f"error: {_clean(result.error.partition(chr(10))[0])}")


def main() -> None:
    try:
        # Without standalone mode, typer.Exit comes back as a return value.
        code = app(standalone_mode=False)
    except click.ClickException as exc:
        exc.show()
        sys.exit(2)
    except ConfigError as exc:
        typer.echo(f"configuration error: {exc}", err=True)
        sys.exit(2)
    except RemedyError as exc:
        logging.getLogger("remedy").error("%s", str(exc).partition("\n")[0])
        typer.echo(f"error: {exc}", err=True)
        sys.exit(1)
    except typer.Abort:
        sys.exit(130)
    sys.exit(code if isinstance(code, int) else 0)


if __name__ == "__main__":
    main()
