"""HTTP contract of AgentCore Runtime, also usable on Kubernetes."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Final

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from remedy.core.ports import RemedyError
from remedy.entrypoints.auth import BearerAuth
from remedy.entrypoints.mcp_server import create_mcp
from remedy.entrypoints.runs import BusyError, RunManager, UnknownError

_MAX_BODY: Final = 64 * 1024


def create_app(runs: RunManager, token: str | None) -> Starlette:
    health = _Health(runs)

    async def ping(_request: Request) -> Response:
        return JSONResponse(health.read())

    async def invoke(request: Request) -> Response:
        payload = await _payload(request)
        if payload is None:
            return JSONResponse({"error": "expected a JSON object"}, status_code=400)
        name = _mission_name(payload)
        if not name:
            return JSONResponse(
                {"error": "missing 'mission'", "result": "Which mission? None given."},
                status_code=400,
            )
        report_only = _report_only(payload)
        if report_only is None:
            return JSONResponse(
                {
                    "error": "'mode' is report or propose; 'post' and 'report_only' "
                    "are true or false"
                },
                status_code=400,
            )
        try:
            run_id = await run_in_threadpool(runs.start, name, report_only=report_only)
        except UnknownError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except BusyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except RemedyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse(
            {
                "run_id": run_id,
                "status": "running",
                "result": f"Mission {name} started as run {run_id}.",
            },
            status_code=202 if request.url.path == "/runs" else 200,
        )

    async def get_run(request: Request) -> Response:
        try:
            view = await run_in_threadpool(runs.get, request.path_params["run_id"])
        except UnknownError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(view.as_dict())

    mcp = create_mcp(runs).streamable_http_app(host="0.0.0.0")  # noqa: S104

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with mcp.router.lifespan_context(mcp):
            yield
        await run_in_threadpool(runs.stop)

    return Starlette(
        routes=[
            Route("/ping", ping),
            Route("/invocations", invoke, methods=["POST"]),
            Route("/runs", invoke, methods=["POST"]),
            Route("/runs/{run_id}", get_run),
            *mcp.routes,
        ],
        middleware=[Middleware(BearerAuth, token=token, public=("/ping",))],
        lifespan=lifespan,
    )


class _Health:
    """`time_of_last_update` moves only when the status does: refreshing it on every
    ping would keep an idle AgentCore session alive, and billed, until its maximum."""

    def __init__(self, runs: RunManager) -> None:
        self._runs = runs
        self._status = "Healthy"
        self._since = int(time.time())

    def read(self) -> dict[str, Any]:
        status = "HealthyBusy" if self._runs.busy() else "Healthy"
        if status != self._status:
            self._status, self._since = status, int(time.time())
        return {"status": status, "time_of_last_update": self._since}


async def _payload(request: Request) -> dict[str, Any] | None:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY:
            return None
    try:
        data = json.loads(bytes(body))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _report_only(payload: dict[str, Any]) -> bool | None:
    """None when a value is not understood: a caller who asked for less must not get a
    run that opens pull requests."""
    mode, post = payload.get("mode"), payload.get("post")
    report_only = payload.get("report_only")
    if mode not in (None, "report", "propose"):
        return None
    if any(v is not None and not isinstance(v, bool) for v in (post, report_only)):
        return None
    return mode == "report" or post is False or report_only is True


def _mission_name(payload: dict[str, Any]) -> str:
    # Backstage's ai-agents plugin forwards only a few named fields.
    for key in ("mission", "project", "target"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""
