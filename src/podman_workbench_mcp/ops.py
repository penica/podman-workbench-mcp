"""Operations behind the MCP tools: build requests, enforce the policy, shape the answers."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import tarfile
import tempfile
import time
from contextlib import suppress

from .client import PodmanClient, demux, pump, segment, split_streams
from .config import Config, parse_bytes, parse_duration
from .errors import PodmanError, PolicyError, WorkbenchError
from .idle import CREATING, Store, stamp
from .policy import DEVICES_LABEL, Policy, check_name, within

COMPOSE_LABEL = "io.podman.compose.project"
# First word of an image's command: it is an init itself, and some of them exit unless they are PID 1.
OWN_INITS = {"init", "my_init", "systemd", "s6-svscan", "tini", "tini-static", "dumb-init", "catatonit"}
NO_INIT_BINARY = "lookup init binary"  # Podman's error when the host has no catatonit
WITHOUT_INIT = "no init program (catatonit) on the Podman host: started without init"
log = logging.getLogger(__name__)
CGROUP_ROOT = "/sys/fs/cgroup"
GPU_DEVICES = ("/dev/dri", "/dev/nvidia", "/dev/kfd")


def is_gpu(device: str) -> bool:
    """A GPU device node, or a CDI name of kind <vendor>/gpu."""
    return device.startswith(GPU_DEVICES) or device.partition("=")[0].endswith("/gpu")


# Some hosts (AppArmor profile of pasta) forbid Podman to stop the rootless network process: Podman then
# reports an error although the container was stopped or removed.
NETNS_ERROR = "rootless netns: kill network process"


def _epoch(value) -> float:
    """Creation time from the API (epoch number or RFC 3339); unknown counts as new."""
    if isinstance(value, int | float):
        return float(value)
    try:
        return dt.datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return time.time()


def _rfc3339(value) -> str | None:
    """A time from the API (epoch or RFC 3339) as RFC 3339 in UTC; None for "never"."""
    if not value or str(value).startswith("0001-"):
        return None
    if isinstance(value, int | float):
        if value <= 0:
            return None
        moment = dt.datetime.fromtimestamp(value, dt.UTC)
    else:
        moment = dt.datetime.fromisoformat(str(value)).astimezone(dt.UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Workbench:
    def __init__(self, config: Config, client: PodmanClient):
        self.config = config
        self.client = client
        self.policy = Policy(config)
        self.store = Store(config.state_dir)
        self.busy: dict[str, int] = {}  # units with a command running through this server

    def _trim(self, text: str) -> str:
        limit = parse_bytes(self.config.max_output)
        return text if len(text) <= limit else "[... earlier output cut ...]\n" + text[-limit:]

    def _filters(self, project: str | None = None, extra: list[str] | None = None) -> str:
        label = self.config.label_key
        if project:
            label += "=" + check_name(project, "project name")
        return json.dumps({"label": [label, *(extra or [])]})

    def _owned(self, labels: dict | None, what: str) -> dict:
        """Only objects carrying the project label may be read or changed."""
        if not labels or self.config.label_key not in labels:
            raise PolicyError(f"{what} is not managed by this server (no {self.config.label_key} label)")
        return labels

    # -- activity and keep --------------------------------------------------

    def unit_key(self, ident: str, labels: dict | None) -> str:
        """What ages as one: a whole Compose stack, or a single container."""
        stack = (labels or {}).get(COMPOSE_LABEL)
        return f"stack:{stack}" if stack else f"container:{ident}"

    def kept(self, key: str, labels: dict | None) -> bool:
        return self.policy.kept(labels) or self.store.kept(key)

    def activity(self, key: str) -> dict:
        """The activity record; all None if nothing is recorded yet. Reading it is not activity."""
        item = self.store.items.get(key)
        empty = ("last_activity", "last_action", "idle_seconds", "extended_until", "extend_reason")
        if not item:
            return dict.fromkeys(empty)
        held = item.get("hold_until", 0) > self.store.clock()
        return {
            "extended_until": stamp(item["hold_until"]) if held else None,
            "extend_reason": item.get("hold_reason") if held else None,
            "last_activity": stamp(item["seen"]),
            "last_action": item.get("what"),
            "idle_seconds": max(int(self.store.clock() - item["seen"]), 0),
        }

    def record(self, what: str, info: dict) -> None:
        """One log line per action on a container, and its activity record."""
        labels = info["Config"].get("Labels") or {}
        log.info(
            "action=%s container=%s id=%s project=%s",
            what,
            str(info.get("Name", "")).lstrip("/"),
            info["Id"][:12],
            labels.get(self.config.label_key),
        )
        self.store.touch(self.unit_key(info["Id"], labels), what)

    async def _used(self, name: str, what: str) -> dict:
        """A managed container that a caller is working with: this is activity."""
        info = await self._container(name)
        self.record(what, info)
        return info

    async def extend(self, name: str, hours: int, reason: str) -> dict:
        """Postpone the stop of an idle container (of its whole stack); calling again renews it."""
        reason = " ".join(str(reason).split())[:200]
        limit = parse_duration(self.config.idle_extend_max)
        if not reason:
            raise PolicyError("give a reason")
        if not 0 < hours * 3600 <= limit:
            raise PolicyError(f"hours must be more than 0 and at most {limit // 3600}")
        info = await self._container(name)
        key = self.unit_key(info["Id"], info["Config"].get("Labels"))
        until = self.store.clock() + hours * 3600
        self.store.extend(key, until, reason)
        log.info("action=container_extend container=%s hours=%s reason=%r", name, hours, reason)
        return {"name": name, "extended_until": stamp(until), "reason": reason}

    async def set_keep(self, name: str, keep: bool = True, kind: str = "container") -> dict:
        """Keep an object until further notice (or give it back to the clean-up)."""
        if kind == "container":
            info = await self._container(name)
            labels = info["Config"].get("Labels")
            key = self.unit_key(info["Id"], labels)
        elif kind == "stack":
            found = await self.client.get(
                "/containers/json",
                params={
                    "all": "true",
                    "filters": self._filters(extra=[f"{COMPOSE_LABEL}={check_name(name)}"]),
                },
            )
            if not found:
                raise PolicyError(f"no managed Compose stack {name!r}")
            labels, key = found[0].get("Labels"), f"stack:{name}"
        elif kind == "volume":
            labels, key = (await self._volume(name)).get("Labels"), f"volume:{name}"
        elif kind == "network":
            labels, key = (await self._network(name)).get("labels"), f"network:{name}"
        elif kind == "image":
            data = await self.client.get(f"/images/{segment(name)}/json")
            labels = self._owned(
                data.get("Labels") or data.get("Config", {}).get("Labels"), f"image {name!r}"
            )
            key = f"image:{data['Id']}"
        else:
            raise PolicyError("kind must be container, stack, volume, network or image")
        self.store.set_keep(key, keep)
        result = {"kind": kind, "name": name, "keep": self.kept(key, labels)}
        if not keep and result["keep"]:
            result["note"] = "it was created with the keep label, which cannot be removed"
        log.info("action=set_keep %s=%s keep=%s", kind, name, result["keep"])
        return result

    @contextlib.contextmanager
    def working(self, *keys: str):
        """Nothing under these keys is stopped or removed meanwhile; "creating" holds every removal."""
        for key in keys:
            self.busy[key] = self.busy.get(key, 0) + 1
        try:
            yield
        finally:
            for key in keys:
                self.busy[key] -= 1
                if not self.busy[key]:
                    del self.busy[key]

    async def _mark_resources(self, ident: str) -> None:
        """The volumes, networks and image of a container have just been used."""
        try:
            info = await self.client.get(f"/containers/{ident}/json")
        except PodmanError:
            return
        keys = [f"image:{info.get('Image')}"]
        keys += [f"volume:{m['Name']}" for m in info.get("Mounts") or [] if m.get("Name")]
        keys += [f"network:{n}" for n in info.get("NetworkSettings", {}).get("Networks") or {}]
        for key in keys:
            self.store.touch(key, "used by a container")

    # -- containers ---------------------------------------------------------

    async def _container(self, name: str) -> dict:
        data = await self.client.get(f"/containers/{segment(name)}/json")
        self._owned(data.get("Config", {}).get("Labels"), f"container {name!r}")
        return data

    async def create(self, project: str, image: str, **options) -> dict:
        with self.working(CREATING):
            result = await self._create(project, image, **options)
            await self._mark_resources(result["id"])
        return result

    async def _create(
        self,
        project: str,
        image: str,
        *,
        name: str | None = None,
        command: list[str] | None = None,
        entrypoint: list[str] | None = None,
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
        open_stdin: bool = False,
    ) -> dict:
        policy = self.policy
        image = policy.image(image.removeprefix("docker://"))
        project_dir = policy.project_dir(project)
        binds = []
        if self.config.mount_project if mount_project is None else mount_project:
            binds.append(
                {
                    "type": "bind",
                    "source": project_dir,
                    "destination": project_dir,
                    "options": [self.config.project_mount_mode, "rbind"],
                }
            )
        for mount in mounts or []:
            unknown = set(mount) - {"source", "target", "read_only"}
            if unknown or "source" not in mount or "target" not in mount:
                raise PolicyError("a mount needs 'source' and 'target', optionally 'read_only'")
            binds.append(
                {
                    "type": "bind",
                    "source": policy.path(project, mount["source"], write=not mount.get("read_only")),
                    "destination": policy.target(mount["target"]),
                    "options": ["ro" if mount.get("read_only") else "rw", "rbind"],
                }
            )
        named = []
        for volume, target in (volumes or {}).items():
            await self._volume(check_name(volume, "volume name"))
            named.append({"Name": volume, "Dest": policy.target(target)})
        memory_bytes = policy.memory(memory)
        allowed_devices = [policy.device(d) for d in devices or []]
        spec: dict = {
            "image": image,
            "labels": {**policy.labels(project, labels, keep), DEVICES_LABEL: ",".join(allowed_devices)},
            "env": {str(k): str(v) for k, v in (env or {}).items()},
            "httpproxy": False,
            "log_configuration": {
                "driver": self.config.log_driver,
                "size": policy.log_size(log_max_size),
            },
            "mounts": binds,
            "volumes": named,
            "devices": [{"path": d} for d in allowed_devices],
            "portmappings": [
                policy.port(p.get("container", 0), p.get("host"), p.get("protocol", "tcp"))
                for p in ports or []
            ],
            "resource_limits": {
                "cpu": {"period": 100000, "quota": int(policy.cpus(cpus) * 100000)},
                "memory": {"limit": memory_bytes, "swap": memory_bytes},
                "pids": {"limit": policy.pids(pids)},
            },
            "work_dir": workdir or (project_dir if binds and binds[0]["source"] == project_dir else None),
        }
        optional = {
            "name": check_name(name) if name else None,
            "command": command,
            "entrypoint": entrypoint,
            "user": user,
        }
        spec.update({k: v for k, v in optional.items() if v})
        if restart:
            if restart not in ("no", "on-failure", "always", "unless-stopped"):
                raise PolicyError("restart must be no, on-failure, always or unless-stopped")
            spec["restart_policy"] = restart
        wanted = {**({network: ""} if network else {}), **(networks or {})}
        if no_network:
            if wanted or ports:
                raise PolicyError("no_network cannot be combined with networks or ports")
            spec["netns"] = {"nsmode": "none"}
        elif wanted:
            spec["netns"] = {"nsmode": "bridge"}
            spec["Networks"] = {}
            for net, address in wanted.items():
                await self._network(net)
                spec["Networks"][net] = {"static_ips": [policy.address(address)]} if address else {}
        spec["mounts"] += [policy.tmpfs(target, options) for target, options in (tmpfs or {}).items()]
        if read_only:
            spec |= {"read_only_filesystem": True, "read_write_tmpfs": False}
        flags = {
            "no_new_privileges": no_new_privileges,
            "cap_drop": cap_drop,
            "stdin": open_stdin,
        }
        spec.update({k: v for k, v in flags.items() if v})
        if not spec["work_dir"]:
            del spec["work_dir"]
        if pull not in ("missing", "never", "always"):
            raise PolicyError("pull must be missing, never or always")
        if pull == "always":
            await self.pull(image)
        elif pull == "missing":
            await self._ensure_image(image)
        automatic = init is None
        if automatic:  # only now is the image sure to be here
            init = await self.wants_init(image, entrypoint, command)
        if init:
            spec["init"] = True
        warnings = []
        try:
            response = await self.client.request("POST", "/containers/create", body=spec, timeout=600)
        except PodmanError as exc:
            if not (automatic and init and NO_INIT_BINARY in str(exc)):
                raise
            del spec["init"]
            init = False
            warnings.append(WITHOUT_INIT)
            response = await self.client.request("POST", "/containers/create", body=spec, timeout=600)
        data = response.json()
        log.info(
            "action=container_create container=%s id=%s project=%s", name or "-", data["Id"][:12], project
        )
        self.store.touch(f"container:{data['Id']}", "container_create")
        return {"id": data["Id"][:12], "init": init, "warnings": warnings + (data.get("Warnings") or [])}

    async def wants_init(
        self, image: str, entrypoint: list[str] | None = None, command: list[str] | None = None
    ) -> bool:
        """Whether a container whose caller said nothing about init gets one."""
        if not self.config.default_init:
            return False
        response = await self.client.request("GET", f"/images/{segment(image)}/json", ok=(404,))
        if response.status_code == 404:  # pull="never": creating the container will say so
            return False
        config = response.json().get("Config") or {}
        if entrypoint:  # replaces the image's entrypoint, and its command with it
            argv = [*entrypoint, *(command or [])]
        else:
            argv = [*(config.get("Entrypoint") or []), *(command or config.get("Cmd") or [])]
        return not (argv and str(argv[0]).rsplit("/", 1)[-1] in OWN_INITS)

    async def has_init_binary(self, project: str, image: str) -> bool:
        """Podman says only when a container is created whether the host has an init program."""
        spec = {"image": image, "command": ["true"], "init": True, "netns": {"nsmode": "none"}}
        spec["labels"] = self.policy.labels(project)
        try:
            response = await self.client.request("POST", "/containers/create", body=spec, timeout=600)
        except PodmanError as exc:
            if NO_INIT_BINARY in str(exc):
                return False
            raise
        await self.delete_container(response.json()["Id"], {"force": "true"})
        return True

    async def run(
        self,
        project: str,
        image: str,
        *,
        wait: bool = False,
        timeout: int = 600,
        remove: bool = False,
        stdin: str | None = None,
        **options,
    ) -> dict:
        if (remove or stdin is not None) and not wait:
            raise PolicyError("remove and stdin need wait=true")
        result = await self.create(project, image, open_stdin=stdin is not None, **options)
        ident = result["id"]
        try:
            attached = None
            if stdin is not None:
                attached = await self.client.upgrade(
                    f"/containers/{ident}/attach",
                    params={"stdin": "true", "stdout": "true", "stderr": "true", "stream": "true"},
                )
            await self.client.request("POST", f"/containers/{ident}/start")
        except PodmanError:
            await self.delete_container(ident, {"force": "true"})
            raise
        sending = None
        if attached:
            limit = parse_bytes(self.config.max_output)
            sending = asyncio.create_task(pump(*attached, stdin.encode(), limit))
        if wait:
            try:
                with self.working(f"container:{ident}"):  # a caller is waiting for it
                    response = await self.client.request(
                        "POST",
                        f"/containers/{ident}/wait",
                        params={"condition": ["stopped", "exited"]},
                        timeout=timeout,
                    )
                result["exit_code"] = int(response.text)
            except PodmanError as exc:
                if "in time" not in str(exc):
                    raise
                result["timed_out"] = True
                await self.stop_container(ident, 5)
            if sending:
                sending.cancel()
                with suppress(asyncio.CancelledError, OSError):
                    await sending
            result["logs"] = await self._logs(ident, tail=1000)
            log.info(
                "action=container_run id=%s project=%s exit_code=%s", ident, project, result.get("exit_code")
            )
            if remove:
                await self.delete_container(ident, {"force": "true"})
                result["removed"] = True
                return result
        info = await self._container(ident)
        self.record("container_run", info)
        result["status"] = info["State"]["Status"]
        result["ports"] = info.get("NetworkSettings", {}).get("Ports") or {}
        return result

    async def list_containers(self, project: str | None = None, all: bool = True) -> list[dict]:
        items = await self.client.get(
            "/containers/json",
            params={"all": str(all).lower(), "filters": self._filters(project)},
        )
        return [
            {
                "id": c["Id"][:12],
                "name": (c.get("Names") or [""])[0],
                "project": (c.get("Labels") or {}).get(self.config.label_key),
                "compose_project": (c.get("Labels") or {}).get(COMPOSE_LABEL),
                "image": c.get("Image"),
                "state": c.get("State"),
                "exit_code": c.get("ExitCode"),
                "created": c.get("Created"),
                "ports": c.get("Ports") or [],
                "keep": self.kept(self.unit_key(c["Id"], c.get("Labels")), c.get("Labels")),
                **self.activity(self.unit_key(c["Id"], c.get("Labels"))),
            }
            for c in items or []
        ]

    async def overview(self, project: str | None = None) -> list[dict]:
        """Every container, also unassigned ones, with what the portal shows. Reads only."""
        params = {"all": "true", "size": "true"}
        if project:
            params["filters"] = self._filters(project)
        items = await self.client.get("/containers/json", params=params) or []
        entries = await asyncio.gather(*(self._entry(c) for c in items))
        return [e for e in entries if e]

    async def _entry(self, c: dict) -> dict | None:
        try:
            info = await self.client.get(f"/containers/{c['Id']}/json")
        except PodmanError as exc:
            if exc.status == 404:  # removed since it was listed
                return None
            raise
        labels = c.get("Labels") or {}
        if DEVICES_LABEL in labels:
            devices = [d for d in labels[DEVICES_LABEL].split(",") if d]
        else:  # not created by this server, or by a version before 0.2.0
            devices = [d.get("PathOnHost") for d in info.get("HostConfig", {}).get("Devices") or []]
        ports = [
            {
                "host_ip": p.get("host_ip") or "0.0.0.0",
                "host_port": p["host_port"] + offset,
                "container_port": p["container_port"] + offset,
                "protocol": p.get("protocol", "tcp"),
            }
            for p in c.get("Ports") or []
            for offset in range(p.get("range") or 1)
        ]
        state = c.get("State")
        return {
            "id": c["Id"][:12],
            "name": (c.get("Names") or [""])[0],
            "project": labels.get(self.config.label_key),
            "compose_project": labels.get(COMPOSE_LABEL),
            "image": c.get("Image"),
            "state": state,
            "exit_code": c.get("ExitCode") if state in ("exited", "stopped") else None,
            "created": _rfc3339(c.get("Created")),
            "started": _rfc3339(c.get("StartedAt")),
            "ports": ports,
            "gpu": any(is_gpu(str(d)) for d in devices),
            "devices": devices,
            "disk_bytes": (c.get("Size") or {}).get("rwSize"),
            **self._idle_state(self.unit_key(c["Id"], labels), labels, state in ("running", "paused")),
        }

    def _idle_state(self, key: str, labels: dict, running: bool) -> dict:
        """What the portal shows of the clean-up. stop_at and delete_at are the earliest times."""
        state = {**self.activity(key), "keep": self.kept(key, labels), "stop_at": None, "delete_at": None}
        item = self.store.items.get(key)
        if not item or not self.config.idle_cleanup or self.config.label_key not in labels:
            return state
        config, seen, now = self.config, item["seen"], self.store.clock()
        remove_after = parse_duration(config.idle_delete)
        notice = remove_after - parse_duration(config.idle_notify)
        announced = item.get("stage_at", now)  # a late notice moves the step back
        if running:
            stop_after = parse_duration(config.idle_stop_running)
            stop = seen + stop_after
            if item["stage"] == "stop-due":
                stop = max(stop, announced + stop_after - parse_duration(config.idle_notify_running))
            stop = max(stop, item.get("hold_until", 0))
            state["stop_at"] = stamp(stop)
            if not state["keep"]:
                state["delete_at"] = stamp(max(seen + remove_after, stop + notice))
        elif not state["keep"]:
            delete = seen + remove_after
            if item["stage"] == "delete-due":
                delete = max(delete, announced + notice)
            state["delete_at"] = stamp(delete)
        return state

    async def inspect(self, name: str) -> dict:
        return await self._used(name, "container_inspect")

    async def action(self, name: str, action: str, timeout: int = 10) -> dict:
        info = await self._used(name, f"container_{action}")
        if action == "stop":
            await self.stop_container(info["Id"], timeout)
        elif action == "restart":
            await self.restart_container(info["Id"], timeout)
        else:
            path = f"/containers/{info['Id']}/{action}"
            await self.client.request("POST", path, ok=(304,), timeout=timeout + 120)
        state = (await self._container(info["Id"]))["State"]
        return {"id": info["Id"][:12], "status": state["Status"], "exit_code": state.get("ExitCode")}

    async def remove(self, name: str, force: bool = False, volumes: bool = False) -> dict:
        info = await self._used(name, "container_remove")
        await self.delete_container(info["Id"], {"force": str(force).lower(), "v": str(volumes).lower()})
        return {"removed": info["Id"][:12]}

    async def stop_container(self, ident: str, timeout: int = 10) -> None:
        try:
            await self.client.request(
                "POST",
                f"/containers/{ident}/stop",
                params={"timeout": timeout},
                ok=(304,),
                timeout=timeout + 120,
            )
        except PodmanError as exc:
            if NETNS_ERROR not in str(exc):
                raise
            state = (await self.client.get(f"/containers/{ident}/json"))["State"]["Status"]
            if state in ("running", "paused"):
                raise
            log.warning("stopped %s; %s", ident, exc)

    async def restart_container(self, ident: str, timeout: int = 10) -> None:
        try:
            await self.client.request(
                "POST", f"/containers/{ident}/restart", params={"timeout": timeout}, timeout=timeout + 120
            )
        except PodmanError as exc:
            if NETNS_ERROR not in str(exc):
                raise
            # Podman gave up after stopping it: start it, unless it is running again.
            await self.client.request("POST", f"/containers/{ident}/start", ok=(304,), timeout=timeout + 120)
            log.warning("restarted %s; %s", ident, exc)

    async def delete_container(self, ident: str, params: dict, ok: tuple[int, ...] = ()) -> None:
        try:
            await self.client.request("DELETE", f"/containers/{ident}", params=params, ok=ok)
        except PodmanError as exc:
            if NETNS_ERROR not in str(exc):
                raise
            check = await self.client.request("GET", f"/containers/{ident}/exists", ok=(404,))
            if check.status_code != 404:
                raise
            log.warning("removed %s; %s", ident, exc)

    async def remove_all(
        self, containers: list[dict], on_error=None, force: bool = True, guard=None
    ) -> list[str]:
        """Remove containers; one that others depend on is retried after them. guard can call it off."""
        pending, removed = list(containers), []
        while pending:
            failed = []
            for c in pending:
                if guard and not guard():
                    return removed
                try:
                    params = {"force": str(force).lower(), "v": "true"}
                    await self.delete_container(c["id"], params, ok=(404,))
                    removed.append(c["name"])
                except PodmanError as exc:
                    failed.append((c, exc))
            if len(failed) == len(pending):
                if not on_error:
                    raise failed[0][1]
                for c, exc in failed:
                    on_error(f"{c['name']}: {exc}")
                break
            pending = [c for c, _ in failed]
        return removed

    async def _logs(self, ident: str, tail: int = 200, since: str | None = None) -> str:
        params = {"stdout": "true", "stderr": "true", "tail": str(tail)}
        if since:
            params["since"] = str(int(time.time()) - parse_duration(since))
        response = await self.client.request("GET", f"/containers/{segment(ident)}/logs", params=params)
        return self._trim(demux(response.content))

    async def logs(self, name: str, tail: int = 200, since: str | None = None) -> str:
        info = await self._used(name, "container_logs")
        return await self._logs(info["Id"], tail, since)

    async def exec(
        self,
        name: str,
        command: list[str],
        *,
        stdin: str | None = None,
        env: dict[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        timeout: int = 600,
    ) -> dict:
        if not command:
            raise PolicyError("command must not be empty")
        info = await self._used(name, "container_exec")
        body: dict = {
            "Cmd": command,
            "AttachStdin": stdin is not None,
            "AttachStdout": True,
            "AttachStderr": True,
            "Env": [f"{k}={v}" for k, v in (env or {}).items()],
        }
        body.update({k: v for k, v in {"WorkingDir": workdir, "User": user}.items() if v})
        created = await self.client.request("POST", f"/containers/{info['Id']}/exec", body=body)
        ident = created.json()["Id"]
        reader, writer = await self.client.upgrade(
            f"/exec/{ident}/start", body={"Detach": False, "Tty": False}
        )
        limit = parse_bytes(self.config.max_output) * 2
        unit = self.unit_key(info["Id"], info["Config"].get("Labels"))
        try:
            with self.working(unit):
                data = await asyncio.wait_for(
                    pump(reader, writer, None if stdin is None else stdin.encode(), limit), timeout
                )
        except TimeoutError:
            return {"timed_out": True, "note": "the process may still be running in the container"}
        finally:
            self.store.touch(unit, "container_exec")
        stdout, stderr = split_streams(data)
        status = await self.client.get(f"/exec/{ident}/json")
        for _ in range(50):  # the exit code can arrive shortly after the output ends
            if not status.get("Running"):
                break
            await asyncio.sleep(0.1)
            status = await self.client.get(f"/exec/{ident}/json")
        return {
            "exit_code": None if status.get("Running") else status.get("ExitCode"),
            "stdout": self._trim(stdout.decode(errors="replace")),
            "stderr": self._trim(stderr.decode(errors="replace")),
        }

    async def top(self, name: str) -> list[dict]:
        info = await self._used(name, "container_top")
        data = await self.client.get(
            f"/containers/{info['Id']}/top",
            params=[("stream", "false"), ("ps_args", "-eo"), ("ps_args", "pid,ppid,pgid,sid,user,args")],
        )
        titles = [t.lower() for t in data.get("Titles") or []]
        return [dict(zip(titles, row, strict=False)) for row in data.get("Processes") or []]

    async def _memory_peak(self, ident: str) -> int | None:
        """Highest memory use so far, from the cgroup (the server has to run on the Podman host)."""
        state = (await self._container(ident))["State"]
        if not (path := state.get("CgroupPath")):
            return None
        try:
            with open(f"{CGROUP_ROOT}{path}/memory.peak") as handle:
                return int(handle.read())
        except (OSError, ValueError):
            return None

    async def stats(self, name: str | None = None, project: str | None = None) -> list[dict]:
        if name:
            ids = [(await self._used(name, "container_stats"))["Id"]]
        else:
            ids = [c["id"] for c in await self.list_containers(project, all=False)]
        if not ids:
            return []  # an empty list would ask Podman for all containers
        data = await self.client.get("/containers/stats", params={"containers": ids, "stream": "false"})
        if data.get("Error"):
            raise PodmanError(f"Podman: {data['Error']}")
        result = data.get("Stats") or []
        for entry in result:
            if (peak := await self._memory_peak(entry["ContainerID"])) is not None:
                entry["MemPeak"] = peak
        return result

    # -- images -------------------------------------------------------------

    async def images(self) -> list[dict]:
        items = await self.client.get("/images/json")
        return [
            {
                "id": i["Id"][:12],
                "names": i.get("Names") or i.get("RepoTags") or [],
                "size": i.get("Size"),
                "created": i.get("Created"),
                "project": (i.get("Labels") or {}).get(self.config.label_key),
                "keep": self.kept(f"image:{i['Id']}", i.get("Labels")),
                "label_keep": self.policy.kept(i.get("Labels")),
                "full_id": i["Id"],
            }
            for i in items or []
        ]

    async def pull(self, reference: str) -> dict:
        # The docker:// prefix forces a registry pull: other transports (dir:, oci-archive:) read host files.
        reference = reference.removeprefix("docker://")
        response = await self.client.request(
            "POST", "/images/pull", params={"reference": "docker://" + reference}, timeout=1800
        )
        result: dict = {}
        for line in response.text.splitlines():
            data = json.loads(line)
            if data.get("error"):
                raise PodmanError(f"Podman: {data['error']}")
            if data.get("id"):
                result = {"image": reference, "id": data["id"][:12]}
        log.info("action=image_pull image=%s", reference)
        return result

    async def _ensure_image(self, image: str) -> None:
        response = await self.client.request("GET", f"/images/{segment(image)}/exists", ok=(404,))
        if response.status_code == 404:
            await self.pull(image)

    async def remove_image(self, name: str, force: bool = False) -> dict:
        if force:
            # Forcing also removes containers using the image; only allow that for managed ones.
            info = await self.client.get(f"/images/{segment(name)}/json")
            users = await self.client.get(
                "/containers/json",
                params={"all": "true", "filters": json.dumps({"ancestor": [info["Id"]]})},
            )
            for container in users or []:
                self._owned(container.get("Labels"), f"container using {name!r}")
        data = (
            await self.client.request(
                "DELETE", f"/images/{segment(name)}", params={"force": str(force).lower()}
            )
        ).json()
        log.info("action=image_remove image=%s", name)
        return {"untagged": data.get("Untagged") or [], "deleted": data.get("Deleted") or []}

    async def build(self, project: str, tag: str, **options) -> dict:
        with self.working(CREATING):
            result = await self._build(project, tag, **options)
            if self.config.idle_cleanup:  # a rebuild from cache is use of an existing image
                with contextlib.suppress(PodmanError):
                    data = await self.client.get(f"/images/{segment(tag)}/json")
                    self.store.touch(f"image:{data['Id']}", "image_build")
        return result

    async def _build(
        self,
        project: str,
        tag: str,
        *,
        context: str = ".",
        containerfile: str | None = None,
        build_args: dict[str, str] | None = None,
        target: str | None = None,
        labels: dict[str, str] | None = None,
        no_cache: bool = False,
        cpus: float | None = None,
        memory: str | None = None,
    ) -> dict:
        policy = self.policy
        directory = policy.path(project, context)
        if not os.path.isdir(directory):
            raise PolicyError("build context must be a folder")
        if containerfile is None:
            containerfile = next(
                (n for n in ("Containerfile", "Dockerfile") if os.path.isfile(os.path.join(directory, n))),
                "Containerfile",
            )
        resolved = os.path.realpath(os.path.join(directory, containerfile))
        if not within(resolved, directory) or not os.path.isfile(resolved):
            raise PolicyError(f"no file {containerfile!r} in the build context")
        policy.image(tag)
        policy.containerfile(resolved, build_args)
        memory_bytes = policy.memory(memory)
        params = {
            "t": tag,
            "dockerfile": os.path.relpath(resolved, directory),
            "labels": json.dumps(policy.labels(project, labels)),
            "buildargs": json.dumps(build_args or {}),
            "nocache": str(no_cache).lower(),
            "cpuperiod": 100000,
            "cpuquota": int(policy.cpus(cpus) * 100000),
            "memory": memory_bytes,
            "memswap": memory_bytes,
            "layers": "true",
            "rm": "true",
            "forcerm": "true",
            "httpproxy": "false",
        }
        if target:
            params["target"] = target
        with tempfile.TemporaryFile() as archive:
            await asyncio.to_thread(self._pack, directory, archive)
            size = archive.tell()
            archive.seek(0)

            async def chunks():
                while chunk := await asyncio.to_thread(archive.read, 1 << 20):
                    yield chunk

            response = await self.client.request(
                "POST",
                "/build",
                params=params,
                content=chunks(),
                headers={"Content-Type": "application/x-tar", "Content-Length": str(size)},
                timeout=3600,
            )
        output, image = [], None
        for line in response.text.splitlines():
            data = json.loads(line)
            if data.get("error"):
                raise WorkbenchError(f"build failed: {data['error']}\n{self._trim(''.join(output))}")
            if stream := data.get("stream"):
                output.append(stream)
                if len(stream.strip()) == 64:
                    image = stream.strip()[:12]
        log.info("action=image_build image=%s project=%s", tag, project)
        return {"tag": tag, "id": image, "output": self._trim("".join(output))}

    def _pack(self, directory: str, archive) -> None:
        limit, total = parse_bytes(self.config.max_build_context), 0

        def check(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
            nonlocal total
            if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
                return None
            # As a clean checkout would be: owned by root, writable by the owner only.
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            if not member.issym():
                member.mode &= ~0o022
            total += member.size
            if total > limit:
                raise PolicyError(f"build context is larger than {self.config.max_build_context}")
            return member

        with tarfile.open(fileobj=archive, mode="w") as tar:
            tar.add(directory, arcname=".", filter=check)

    # -- volumes and networks ----------------------------------------------

    async def _volume(self, name: str) -> dict:
        data = await self.client.get(f"/volumes/{segment(name)}/json")
        self._owned(data.get("Labels"), f"volume {name!r}")
        if data.get("Options") and set(data["Options"]) - {"UID", "GID", "NOCOPY"}:
            raise PolicyError(f"volume {name!r} has driver options and cannot be used")
        return data

    async def _network(self, name: str) -> dict:
        data = await self.client.get(f"/networks/{segment(check_name(name, 'network name'))}/json")
        self._owned(data.get("labels"), f"network {name!r}")
        return data

    async def volumes(self, project: str | None = None) -> list[dict]:
        items = await self.client.get("/volumes/json", params={"filters": self._filters(project)})
        return [
            {
                "name": v["Name"],
                "project": (v.get("Labels") or {}).get(self.config.label_key),
                "created": v.get("CreatedAt"),
                "keep": self.kept(f"volume:{v['Name']}", v.get("Labels")),
                "label_keep": self.policy.kept(v.get("Labels")),
            }
            for v in items or []
        ]

    async def create_volume(self, project: str, name: str, keep: bool = False) -> dict:
        self.policy.project_dir(project)
        await self.client.request(
            "POST",
            "/volumes/create",
            body={"Name": check_name(name), "Label": self.policy.labels(project, keep=keep)},
        )
        log.info("action=volume_create volume=%s project=%s", name, project)
        return {"created": name}

    async def remove_volume(self, name: str, force: bool = False) -> dict:
        await self._volume(name)
        await self.client.request("DELETE", f"/volumes/{segment(name)}", params={"force": str(force).lower()})
        log.info("action=volume_remove volume=%s", name)
        return {"removed": name}

    async def networks(self, project: str | None = None) -> list[dict]:
        items = await self.client.get("/networks/json", params={"filters": self._filters(project)})
        return [
            {
                "name": n["name"],
                "project": (n.get("labels") or {}).get(self.config.label_key),
                "created": n.get("created"),
                "subnets": n.get("subnets") or [],
                "internal": n.get("internal", False),
                "keep": self.kept(f"network:{n['name']}", n.get("labels")),
                "label_keep": self.policy.kept(n.get("labels")),
            }
            for n in items or []
        ]

    async def create_network(
        self, project: str, name: str, internal: bool = False, subnet: str | None = None, keep: bool = False
    ) -> dict:
        self.policy.project_dir(project)
        body = {
            "name": check_name(name),
            "labels": self.policy.labels(project, keep=keep),
            "internal": internal,
            "dns_enabled": True,
        }
        if subnet:
            body["subnets"] = [{"subnet": self.policy.subnet(subnet)}]
        await self.client.request("POST", "/networks/create", body=body)
        log.info("action=network_create network=%s project=%s", name, project)
        return {"created": name}

    async def remove_network(self, name: str) -> dict:
        await self._network(name)
        await self.client.request("DELETE", f"/networks/{segment(name)}")
        log.info("action=network_remove network=%s", name)
        return {"removed": name}

    # -- clean-up -------------------------------------------------------------

    async def prune(
        self,
        project: str | None = None,
        older_than: str = "0s",
        include_running: bool = False,
        volumes: bool = False,
        images: bool = False,
        networks: bool = True,
        dry_run: bool = False,
    ) -> dict:
        """Delete managed objects of a project (or of all projects) older than the given age."""
        cutoff = time.time() - parse_duration(older_than)
        report: dict = {
            "dry_run": dry_run,
            "containers": [],
            "networks": [],
            "volumes": [],
            "images": [],
            "skipped": [],
        }

        async def delete(kind: str, label: str, path: str, params: dict | None = None) -> None:
            if not dry_run:
                try:
                    await self.client.request("DELETE", path, params=params, ok=(404,))
                except PodmanError as exc:
                    report["skipped"].append(f"{label}: {exc}")
                    return
            report[kind].append(label)

        old = [
            c
            for c in await self.list_containers(project)
            if _epoch(c["created"]) <= cutoff
            and not c["keep"]
            and (include_running or c["state"] not in ("running", "paused"))
        ]
        report["containers"] = (
            [c["name"] for c in old] if dry_run else await self.remove_all(old, report["skipped"].append)
        )
        if networks:
            for n in await self.networks(project):
                if _epoch(n["created"]) <= cutoff and not n["keep"]:
                    await delete("networks", n["name"], f"/networks/{segment(n['name'])}")
        if volumes:
            for v in await self.volumes(project):
                if _epoch(v["created"]) <= cutoff and not v["keep"]:
                    await delete("volumes", v["name"], f"/volumes/{segment(v['name'])}")
        if images:
            for i in await self.images():
                if i["keep"] or not i["project"] or (project and i["project"] != project):
                    continue
                if _epoch(i["created"]) <= cutoff:
                    await delete("images", (i["names"] or [i["id"]])[0], f"/images/{i['id']}")
        if not dry_run:
            for kind in ("containers", "networks", "volumes", "images"):
                for item in report[kind]:
                    log.info("action=prune removed %s %s project=%s", kind[:-1], item, project or "*")
        return report

    async def version(self) -> dict:
        data = await self.client.get("/version")
        return {"podman": data.get("Version"), "api": data.get("APIVersion")}
