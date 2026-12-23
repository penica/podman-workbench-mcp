"""The portal interface: a small JSON API under /api/v1 next to the MCP endpoint.

Same operations and policy as the MCP tools. See docs/PORTAL-INTERFACE.md.
"""

from __future__ import annotations

import json
import logging

from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__
from .errors import PodmanError, PolicyError, WorkbenchError
from .ops import Workbench
from .policy import check_name

log = logging.getLogger(__name__)
PREFIX = "/api/v1"
MAX_BODY = 64 * 1024
PRUNE_FIELDS = {"older_than": str, "include_running": bool, "volumes": bool, "images": bool, "dry_run": bool}


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _number(request: Request, name: str, default: int, low: int, high: int) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise ValueError(f"{name} must be a number from {low} to {high}")
    return int(raw)


def _flag(request: Request, name: str) -> bool:
    raw = request.query_params.get(name, "false")
    if raw not in ("true", "false"):
        raise ValueError(f"{name} must be true or false")
    return raw == "true"


def _ident(request: Request, name: str = "ident") -> str:
    try:
        return check_name(request.path_params[name])
    except PolicyError as exc:
        raise ValueError(str(exc)) from exc


async def _json_body(request: Request, fields: dict[str, type]) -> dict:
    """Strict types: the string "false" must never switch a deletion on."""
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise ValueError("request body is too large")
    body = json.loads(raw) if raw else {}
    if not isinstance(body, dict):
        raise ValueError("the body must be a JSON object")
    for key, value in body.items():
        if key not in fields:
            raise ValueError(f"unknown field: {key}")
        if type(value) is not fields[key]:
            raise ValueError(f"{key} must be of type {fields[key].__name__}")
    return body


def create_api(wb: Workbench, security: TransportSecuritySettings) -> Starlette:
    guard = TransportSecurityMiddleware(security)

    def route(path: str, method: str, handler) -> Route:
        async def endpoint(request: Request):
            # Host and Origin checks, as for /mcp (not its content type rule: most calls have no body).
            if refused := await guard.validate_request(request, is_post=False):
                return error(refused.status_code, "forbidden", bytes(refused.body).decode())
            try:
                return JSONResponse(await handler(request))
            except PolicyError as exc:
                return error(403, "not_allowed", str(exc))
            except PodmanError as exc:
                if exc.status == 404:
                    return error(404, "not_found", str(exc))
                if exc.status == 409:
                    return error(409, "conflict", str(exc))
                return error(502, "podman_error", str(exc))
            except ValueError as exc:
                return error(400, "bad_request", str(exc))
            except (WorkbenchError, OSError) as exc:
                return error(500, "internal", str(exc))
            except Exception:
                log.exception("portal API request failed")
                return error(500, "internal", "unexpected error, see the server log")

        return Route(PREFIX + path, endpoint, methods=[method])

    async def info(request):
        return {
            "name": "podman-workbench-mcp",
            "version": __version__,
            "podman_version": (await wb.version())["podman"],
            "label_key": wb.config.label_key,
            "keep_label": wb.config.keep_label,
        }

    async def containers(request):
        project = request.query_params.get("project")
        if project is not None:
            try:
                check_name(project, "project name")
            except PolicyError as exc:
                raise ValueError(str(exc)) from exc
        return {"containers": await wb.overview(project)}

    async def logs(request):
        tail = _number(request, "tail", 200, 1, 10000)
        return {"logs": await wb.logs(_ident(request), tail, request.query_params.get("since"))}

    def action(name: str):
        async def handler(request):
            timeout = _number(request, "timeout", 10, 0, 600)
            result = await wb.action(_ident(request), name, timeout)
            return {"id": result["id"], "state": result["status"], "exit_code": result["exit_code"]}

        return handler

    async def remove(request):
        return await wb.remove(_ident(request), force=_flag(request, "force"))

    async def keep(request):
        body = await _json_body(request, {"keep": bool})
        return await wb.set_keep(_ident(request), body.get("keep", True))

    async def extend(request):
        body = await _json_body(request, {"hours": int, "reason": str})
        if set(body) != {"hours", "reason"}:
            raise ValueError("hours and reason are required")
        return await wb.extend(_ident(request), body["hours"], body["reason"])

    async def prune(request):
        options = {"dry_run": True, **await _json_body(request, PRUNE_FIELDS)}
        return await wb.prune(_ident(request, "project"), **options)

    async def http_error(request, exc: HTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "bad_request")
        return error(exc.status_code, code, exc.detail)

    routes = [
        route("/info", "GET", info),
        route("/containers", "GET", containers),
        route("/containers/{ident}/logs", "GET", logs),
        *(route(f"/containers/{{ident}}/{a}", "POST", action(a)) for a in ("start", "stop", "restart")),
        route("/containers/{ident}", "DELETE", remove),
        route("/containers/{ident}/keep", "POST", keep),
        route("/containers/{ident}/extend", "POST", extend),
        route("/projects/{project}/prune", "POST", prune),
    ]
    return Starlette(routes=routes, exception_handlers={HTTPException: http_error})


def is_api_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class Dispatch:
    """Requests under /api/v1 go to the portal API, everything else (and lifespan) to the MCP app."""

    def __init__(self, mcp_app, api_app):
        self.mcp_app, self.api_app = mcp_app, api_app

    async def __call__(self, scope, receive, send):
        api = scope["type"] == "http" and is_api_path(scope["path"])
        await (self.api_app if api else self.mcp_app)(scope, receive, send)
