"""The MCP server: tool definitions and transports."""

from __future__ import annotations

import asyncio
import functools
import hmac
import logging
from contextlib import suppress

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__
from .api import Dispatch, create_api, is_api_path
from .client import PodmanClient
from .compose import Compose
from .config import Config, parse_duration
from .errors import WorkbenchError
from .idle import Cleaner
from .ops import Workbench
from .shutdown import Calls, HttpServer, orderly_exit

log = logging.getLogger("podman_workbench_mcp")


def public(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in ("label_keep", "full_id")}


def instructions(config: Config) -> str:
    return (
        "Run test containers with Podman. Every call that creates something needs 'project': the name of a "
        f"folder under {', '.join(config.project_roots)}. "
        + ("That folder is mounted into containers at the same path. " if config.mount_project else "")
        + (
            f"<build root>/<project> under {', '.join(config.build_roots)} can be built from and mounted "
            "read-only. "
            if config.build_roots
            else ""
        )
        + f"Ports are published on {config.publish_address}. Limits per container: default "
        f"{config.default_cpus} CPUs / {config.default_memory}, maximum {config.max_cpus} CPUs / "
        f"{config.max_memory}. Devices allowed: {', '.join(config.allowed_devices) or 'none'}. "
        "Remove what you no longer need."
        + (
            f" Idle running containers are stopped after {config.idle_stop_running} (container_extend "
            f"postpones that) and removed after {config.idle_delete} without activity, announced to the "
            "project lead first; set_keep protects from removal."
            if config.idle_cleanup
            else ""
        )
    )


def create_server(
    config: Config, workbench: Workbench | None = None, calls: Calls | None = None
) -> MCPServer:
    wb = workbench or Workbench(config, PodmanClient(config.socket))
    calls = calls or Calls()
    compose = Compose(wb)
    # subscriptions=False: nothing here ever changes while the server runs, so there is nothing to
    # announce, and a subscriptions/listen stream would only stay open until the server is stopped
    server = MCPServer(
        "podman-workbench-mcp", version=__version__, instructions=instructions(config), subscriptions=False
    )

    def tool(function):
        """Register a tool and report our own errors as tool errors."""

        @functools.wraps(function)
        async def wrapper(*args, **kwargs):
            try:
                return await calls.run(function(*args, **kwargs))
            except (WorkbenchError, ValueError, TypeError, OSError) as exc:
                raise ToolError(str(exc)) from exc

        server.tool()(wrapper)
        return function

    @tool
    async def version() -> dict:
        """Version of this server and of Podman."""
        return {"podman_workbench_mcp": __version__, **(await wb.version())}

    @tool
    async def container_run(
        project: str,
        image: str,
        command: list[str] | None = None,
        name: str | None = None,
        env: dict[str, str] | None = None,
        ports: list[dict] | None = None,
        mounts: list[dict] | None = None,
        volumes: dict[str, str] | None = None,
        devices: list[str] | None = None,
        cpus: float | None = None,
        memory: str | None = None,
        pids: int | None = None,
        workdir: str | None = None,
        user: str | None = None,
        entrypoint: list[str] | None = None,
        network: str | None = None,
        labels: dict[str, str] | None = None,
        mount_project: bool | None = None,
        restart: str | None = None,
        networks: dict[str, str] | None = None,
        no_network: bool = False,
        init: bool | None = None,
        read_only: bool = False,
        cap_drop: list[str] | None = None,
        no_new_privileges: bool = False,
        tmpfs: dict[str, str] | None = None,
        log_max_size: str | None = None,
        pull: str = "missing",
        keep: bool = False,
        stdin: str | None = None,
        wait: bool = False,
        timeout: int = 600,
        remove: bool = False,
    ) -> dict:
        """Create and start a container (the image is pulled if missing).

        ports: [{"container": 80, "host": 8080, "protocol": "tcp"}]; omit "host" for a free port.
        mounts: [{"source": "data", "target": "/data", "read_only": true}]; source is inside the project.
        volumes: {"volume-name": "/path/in/container"} for volumes made with volume_create.
        wait=true waits for the container to finish (at most 'timeout' seconds) and returns exit code and
        logs; remove=true then deletes it. Use this for test runs and builds. stdin (with wait) is fed to it.
        networks: {"name": "10.0.0.5"} joins networks made with network_create, "" for any address.
        no_network=true gives no network at all. tmpfs: {"/tmp": "size=64m,noexec"}. cap_drop: ["all"].
        init: by default an init runs as PID 1 (it reaps zombies and passes signals on), except for images
        that start their own. Pass init=false for an image that must be PID 1 (s6-overlay, systemd and
        the like, also behind a wrapper script: it exits at once otherwise). With init, a process killed
        by a signal gives exit code 128+signal (also one that signals itself, which as PID 1 it survives)
        and a command that does not exist does not fail at start but exits with code 1. The result's
        "init" says what was done.
        pull: missing, never or always. keep=true protects the container from prune and clean-up.
        """
        return await wb.run(
            project,
            image,
            command=command,
            name=name,
            env=env,
            ports=ports,
            mounts=mounts,
            volumes=volumes,
            devices=devices,
            cpus=cpus,
            memory=memory,
            pids=pids,
            workdir=workdir,
            user=user,
            entrypoint=entrypoint,
            network=network,
            labels=labels,
            mount_project=mount_project,
            restart=restart,
            wait=wait,
            timeout=timeout,
            remove=remove,
            stdin=stdin,
            networks=networks,
            no_network=no_network,
            init=init,
            read_only=read_only,
            cap_drop=cap_drop,
            no_new_privileges=no_new_privileges,
            tmpfs=tmpfs,
            log_max_size=log_max_size,
            pull=pull,
            keep=keep,
        )

    @tool
    async def container_create(
        project: str,
        image: str,
        command: list[str] | None = None,
        name: str | None = None,
        env: dict[str, str] | None = None,
        ports: list[dict] | None = None,
        mounts: list[dict] | None = None,
        volumes: dict[str, str] | None = None,
        devices: list[str] | None = None,
        cpus: float | None = None,
        memory: str | None = None,
        pids: int | None = None,
        workdir: str | None = None,
        user: str | None = None,
        entrypoint: list[str] | None = None,
        network: str | None = None,
        labels: dict[str, str] | None = None,
        mount_project: bool | None = None,
        restart: str | None = None,
        networks: dict[str, str] | None = None,
        no_network: bool = False,
        init: bool | None = None,
        read_only: bool = False,
        cap_drop: list[str] | None = None,
        no_new_privileges: bool = False,
        tmpfs: dict[str, str] | None = None,
        log_max_size: str | None = None,
        pull: str = "missing",
        keep: bool = False,
    ) -> dict:
        """Create a container without starting it. Arguments as for container_run, also the init it gets by
        default (init=false for an image that must be PID 1)."""
        return await wb.create(
            project,
            image,
            command=command,
            name=name,
            env=env,
            ports=ports,
            mounts=mounts,
            volumes=volumes,
            devices=devices,
            cpus=cpus,
            memory=memory,
            pids=pids,
            workdir=workdir,
            user=user,
            entrypoint=entrypoint,
            network=network,
            labels=labels,
            mount_project=mount_project,
            restart=restart,
            networks=networks,
            no_network=no_network,
            init=init,
            read_only=read_only,
            cap_drop=cap_drop,
            no_new_privileges=no_new_privileges,
            tmpfs=tmpfs,
            log_max_size=log_max_size,
            pull=pull,
            keep=keep,
        )

    @tool
    async def container_list(project: str | None = None, all: bool = True) -> list[dict]:
        """List containers, optionally of one project; all=false for running ones only."""
        return await wb.list_containers(project, all)

    @tool
    async def container_inspect(container: str) -> dict:
        """Full details of a container."""
        return await wb.inspect(container)

    @tool
    async def container_logs(container: str, tail: int = 200, since: str | None = None) -> str:
        """Last log lines of a container; since: e.g. "10m"."""
        return await wb.logs(container, tail, since)

    @tool
    async def container_start(container: str) -> dict:
        """Start a stopped container."""
        return await wb.action(container, "start")

    @tool
    async def container_stop(container: str, timeout: int = 10) -> dict:
        """Stop a container (killed after 'timeout' seconds)."""
        return await wb.action(container, "stop", timeout)

    @tool
    async def container_restart(container: str, timeout: int = 10) -> dict:
        """Restart a container."""
        return await wb.action(container, "restart", timeout)

    @tool
    async def container_remove(container: str, force: bool = False, volumes: bool = False) -> dict:
        """Delete a container; force=true also if running; volumes=true removes its anonymous volumes."""
        return await wb.remove(container, force, volumes)

    @tool
    async def container_exec(
        container: str,
        command: list[str],
        stdin: str | None = None,
        env: dict[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        timeout: int = 600,
    ) -> dict:
        """Run a command in a running container; returns exit_code, stdout and stderr."""
        return await wb.exec(
            container, command, stdin=stdin, env=env, workdir=workdir, user=user, timeout=timeout
        )

    @tool
    async def container_top(container: str) -> list[dict]:
        """Processes in a container: pid, ppid, pgid, sid, user, command."""
        return await wb.top(container)

    @tool
    async def container_stats(container: str | None = None, project: str | None = None) -> list[dict]:
        """CPU, memory (MemPeak: highest so far), network and I/O use of one or all running containers."""
        return await wb.stats(container, project)

    @tool
    async def image_build(
        project: str,
        tag: str,
        context: str = ".",
        containerfile: str | None = None,
        build_args: dict[str, str] | None = None,
        target: str | None = None,
        labels: dict[str, str] | None = None,
        no_cache: bool = False,
        cpus: float | None = None,
        memory: str | None = None,
    ) -> dict:
        """Build an image from a folder of the project (Containerfile or Dockerfile)."""
        return await wb.build(
            project,
            tag,
            context=context,
            containerfile=containerfile,
            build_args=build_args,
            target=target,
            labels=labels,
            no_cache=no_cache,
            cpus=cpus,
            memory=memory,
        )

    @tool
    async def image_list() -> list[dict]:
        """List local images."""
        return [public(i) for i in await wb.images()]

    @tool
    async def image_pull(reference: str) -> dict:
        """Pull an image from a registry, e.g. docker.io/library/alpine:latest."""
        return await wb.pull(reference)

    @tool
    async def image_remove(image: str, force: bool = False) -> dict:
        """Delete an image; force=true also removes managed containers using it."""
        return await wb.remove_image(image, force)

    @tool
    async def volume_list(project: str | None = None) -> list[dict]:
        """List volumes."""
        return [public(v) for v in await wb.volumes(project)]

    @tool
    async def volume_create(project: str, name: str, keep: bool = False) -> dict:
        """Create a named volume; keep=true protects it from prune and clean-up."""
        return await wb.create_volume(project, name, keep)

    @tool
    async def volume_remove(name: str, force: bool = False) -> dict:
        """Delete a volume and its data."""
        return await wb.remove_volume(name, force)

    @tool
    async def network_list(project: str | None = None) -> list[dict]:
        """List networks."""
        return [public(n) for n in await wb.networks(project)]

    @tool
    async def network_create(
        project: str, name: str, internal: bool = False, subnet: str | None = None, keep: bool = False
    ) -> dict:
        """Create a bridge network; internal=true has no access to the outside.

        subnet (e.g. "10.89.10.0/24") is needed to give containers fixed addresses.
        """
        return await wb.create_network(project, name, internal, subnet, keep)

    @tool
    async def network_remove(name: str) -> dict:
        """Delete a network."""
        return await wb.remove_network(name)

    @tool
    async def compose_up(
        project: str,
        file: str | None = None,
        name: str | None = None,
        env: dict[str, str] | None = None,
        build: bool = True,
        mount_project: bool | None = None,
    ) -> dict:
        """Start a Compose file of the project in the background.

        name separates several stacks of one project; env fills ${VAR} in the file (with the file's .env).
        Only a safe subset of Compose is accepted; the error names what is not allowed.
        A service without "init:" gets one as in container_run; set "init: false" for an image that must be
        PID 1.
        """
        return await compose.up(project, file, name, env, build, mount_project)

    @tool
    async def compose_ps(project: str, name: str | None = None) -> list[dict]:
        """Containers of a Compose stack."""
        return await compose.ps(project, name)

    @tool
    async def compose_down(project: str, name: str | None = None, volumes: bool = False) -> dict:
        """Stop and remove a Compose stack; volumes=true also deletes its volumes."""
        return await compose.down(project, name, volumes)

    @tool
    async def container_extend(container: str, hours: int, reason: str) -> dict:
        """Still needed: postpone the idle stop by 'hours' (at most 24 per call, call again to renew)."""
        return await wb.extend(container, hours, reason)

    @tool
    async def set_keep(name: str, keep: bool = True, kind: str = "container") -> dict:
        """Keep an object from removal: neither clean-up nor prune deletes it; keep=false ends that.

        Idle running containers are still stopped.

        kind: container (its whole stack, for Compose), stack, volume, network or image.
        """
        return await wb.set_keep(name, keep, kind)

    @tool
    async def prune(
        project: str | None = None,
        older_than: str = "0s",
        include_running: bool = False,
        volumes: bool = False,
        images: bool = False,
        networks: bool = True,
        dry_run: bool = False,
    ) -> dict:
        """Delete managed containers, networks and optionally volumes and built images.

        project=None means every project. older_than: e.g. "12h", "7d". Use dry_run=true to look first.
        """
        return await wb.prune(project, older_than, include_running, volumes, images, networks, dry_run)

    return server


def security_settings(config: Config) -> TransportSecuritySettings:
    """Host header check against DNS rebinding: a web page must not be able to drive this server."""
    hosts = list(config.allowed_hosts)
    if not hosts:
        names = {"127.0.0.1", "localhost", config.publish_address}
        if config.host not in ("0.0.0.0", "::"):
            names.add(config.host)
        hosts = [f"{name}:{config.port}" for name in sorted(names)]
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=config.allowed_origins)


class BearerAuth:
    """Require a bearer token: one for /mcp, and for /api/v1 its own or else the same."""

    def __init__(self, app, token: str, api_token: str = ""):
        self.app, self.token, self.api_token = app, token, api_token or token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            api = is_api_path(scope["path"])
            token = self.api_token if api else self.token
            given = dict(scope["headers"]).get(b"authorization", b"")
            if token and not hmac.compare_digest(given, f"Bearer {token}".encode()):
                body = b'{"error": {"code": "unauthorized", "message": "bearer token required"}}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"www-authenticate", b"Bearer"),
                            (b"content-type", b"application/json" if api else b"text/plain"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body if api else b"unauthorized"})
                return
        await self.app(scope, receive, send)


def http_app(config: Config, server: MCPServer, wb: Workbench):
    """The ASGI application of the HTTP transport."""
    security = security_settings(config)
    app = server.streamable_http_app(
        streamable_http_path=config.path, host=config.host, transport_security=security
    )
    if config.api_enabled:
        app = Dispatch(app, create_api(wb, security))
    if config.auth_token or (config.api_enabled and config.api_token):
        app = BearerAuth(app, config.auth_token, config.api_token if config.api_enabled else "")
    return app


async def cleanup_loop(config: Config, wb: Workbench, stop: asyncio.Event) -> None:
    cleaner = Cleaner(config, wb)
    while not stop.is_set():
        try:
            report = await cleaner.run()
            if any(report.values()):
                log.info("idle clean-up: %s", report)
        except Exception:  # keep the loop alive whatever Podman answers
            log.exception("idle clean-up failed")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), parse_duration(config.cleanup_interval))


async def serve(config: Config) -> None:
    wb = Workbench(config, PodmanClient(config.socket))
    calls = Calls()
    server = create_server(config, wb, calls)
    if config.cleanup_max_age:
        log.warning("cleanup_max_age is no longer used; see idle_cleanup in docs/CLEANUP.md")
    stop = asyncio.Event()
    cleaner = asyncio.create_task(cleanup_loop(config, wb, stop)) if config.idle_cleanup else None
    try:
        if config.transport == "stdio":
            await server.run_stdio_async()
        else:
            import uvicorn

            app = http_app(config, server, wb)
            http = HttpServer(
                uvicorn.Config(app, host=config.host, port=config.port),
                calls,
                parse_duration(config.shutdown_grace),
            )
            with orderly_exit():
                await http.serve()
    finally:
        await stop_cleanup(cleaner, stop)
        await wb.client.close()


async def stop_cleanup(cleaner: asyncio.Task | None, stop: asyncio.Event) -> None:
    """End the clean-up loop; a pass that is running gets a moment to finish and save what it did."""
    stop.set()
    if cleaner:
        with suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(cleaner, 1)
