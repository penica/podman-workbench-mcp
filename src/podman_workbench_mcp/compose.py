"""Compose support: check a Compose file against the policy, rewrite it, run podman-compose on the copy.

Only listed keys are accepted. Everything podman-compose would resolve itself (variables, env files,
relative paths, builds) is resolved here, so that what is checked is what runs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import tempfile

import yaml

from .client import segment
from .errors import PodmanError, PolicyError, WorkbenchError
from .idle import CREATING
from .ops import COMPOSE_LABEL, WITHOUT_INIT, Workbench
from .policy import DEVICES_LABEL, check_name

FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
TOP_KEYS = {"services", "volumes", "networks", "version", "name"}
SERVICE_KEYS = {
    "image",
    "build",
    "command",
    "entrypoint",
    "environment",
    "env_file",
    "ports",
    "expose",
    "volumes",
    "depends_on",
    "healthcheck",
    "working_dir",
    "user",
    "labels",
    "networks",
    "restart",
    "devices",
    "hostname",
    "init",
    "tty",
    "stdin_open",
    "stop_signal",
    "stop_grace_period",
    "shm_size",
    "tmpfs",
    "read_only",
    "cap_drop",
    "mem_limit",
    "cpus",
    "pids_limit",
    "deploy",
    "security_opt",
    "network_mode",
    "pull_policy",
}
_VARIABLE = re.compile(
    r"\$(?:(?P<escape>\$)|(?P<plain>[A-Za-z_]\w*)|\{(?P<name>[A-Za-z_]\w*)(?:(?P<op>:?[-?])(?P<arg>[^${}]*))?\}|)"
)
_PORT = re.compile(
    r"(?:(?:\[[0-9a-fA-F:.]*\]|\d{1,3}(?:\.\d{1,3}){3}):)?"
    r"(?:(?P<host>\d+(?:-\d+)?)?:)?(?P<container>\d+(?:-\d+)?)(?:/(?P<proto>tcp|udp))?"
)

log = logging.getLogger(__name__)


def interpolate(value, variables: dict[str, str]):
    if isinstance(value, dict):
        return {k: interpolate(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [interpolate(v, variables) for v in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match) -> str:
        if match["escape"]:
            return "$"
        name = match["plain"] or match["name"]
        if not name:
            raise PolicyError(f"unsupported variable syntax in {value!r}")
        current, op = variables.get(name), match["op"]
        missing = current is None or (bool(op) and op.startswith(":") and current == "")
        if op and op.endswith("?") and missing:
            raise PolicyError(f"variable {name} is required: {match['arg']}")
        if op and op.endswith("-") and missing:
            return match["arg"]
        return current or ""

    return _VARIABLE.sub(replace, value)


def escape(value):
    """Protect literal '$' from a second interpolation by podman-compose."""
    if isinstance(value, dict):
        return {escape(k): escape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [escape(v) for v in value]
    return value.replace("$", "$$") if isinstance(value, str) else value


def read_env_file(path: str) -> dict[str, str]:
    result = {}
    with open(path) as handle:
        for line in handle:
            line = line.strip().removeprefix("export ")
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            result[key.strip()] = value
    return result


def mapping(value, what: str) -> dict:
    """Accept both the mapping and the KEY=VALUE list form."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        return dict(str(item).split("=", 1) if "=" in str(item) else (str(item), None) for item in value)
    raise PolicyError(f"{what} must be a mapping or a list")


class Compose:
    def __init__(self, workbench: Workbench):
        self.workbench = workbench
        self.config = workbench.config
        self.policy = workbench.policy

    def name(self, project: str, name: str | None) -> str:
        """Compose project name, always prefixed with the project so that names cannot collide."""
        self.policy.project_dir(project)
        full = f"{project}-{name}" if name else project
        # No "_": it separates the Compose name from network and volume names.
        return re.sub(r"[^a-z0-9-]", "-", full.lower()).lstrip("-")

    def load(self, project: str, file: str | None, env: dict[str, str] | None) -> tuple[dict, str]:
        base = self.policy.project_dir(project)
        if file is None:
            file = next((n for n in FILES if os.path.isfile(os.path.join(base, n))), FILES[0])
        path = self.policy.path(project, file)
        directory = os.path.dirname(path)
        with open(path) as handle:
            try:
                data = yaml.safe_load(handle)
            except yaml.YAMLError as exc:
                raise PolicyError(f"invalid YAML: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("services"), dict) or not data["services"]:
            raise PolicyError("the Compose file needs a 'services' mapping")
        dotenv = os.path.join(directory, ".env")
        variables = read_env_file(self.policy.path(project, dotenv)) if os.path.exists(dotenv) else {}
        variables.update(env or {})
        return interpolate(data, variables), directory

    def rewrite(
        self, project: str, data: dict, directory: str, mount_project: bool | None = None
    ) -> tuple[dict, dict]:
        """Return the checked Compose document and the builds to do before starting it."""
        data = {k: v for k, v in data.items() if not str(k).startswith("x-")}
        if unknown := set(data) - TOP_KEYS:
            raise PolicyError(f"Compose keys not allowed: {', '.join(sorted(map(str, unknown)))}")
        volumes = {}
        for name, spec in (data.get("volumes") or {}).items():
            self._plain(spec, f"volume {check_name(name)}", set())
            volumes[name] = {"labels": self._labels(project, spec)}
        networks = {"default": {"labels": self.policy.labels(project)}}
        for name, spec in (data.get("networks") or {}).items():
            self._plain(spec, f"network {check_name(name)}", {"internal", "ipam"})
            networks[name] = {
                "labels": self._labels(project, spec),
                "internal": bool((spec or {}).get("internal")),
            }
            if ipam := (spec or {}).get("ipam"):
                configs = ipam.get("config") or []
                if set(ipam) - {"config"} or any(set(c) - {"subnet"} for c in configs):
                    raise PolicyError(f"network {name}: only ipam.config[].subnet is supported")
                networks[name]["ipam"] = {
                    "config": [{"subnet": self.policy.subnet(c.get("subnet"))} for c in configs]
                }
        services, builds = {}, {}
        for name, service in data["services"].items():
            services[name], build = self._service(project, name, service, directory, volumes, mount_project)
            if build:
                builds[name] = build
        result = {"services": services, "networks": networks}
        if volumes:
            result["volumes"] = volumes
        return result, builds

    def _labels(self, project: str, spec) -> dict:
        given = mapping((spec or {}).get("labels"), "labels")
        return self.policy.labels(project, {k: v or "" for k, v in given.items()})

    def _plain(self, spec, what: str, allowed: set) -> None:
        keys = {k for k in (spec or {}) if not str(k).startswith("x-")}
        if unknown := keys - allowed - {"labels"}:
            raise PolicyError(f"{what}: not allowed: {', '.join(sorted(unknown))}")

    def _service(self, project, name, service, directory, volumes, mount_project) -> tuple[dict, dict | None]:
        check = self.policy
        where = f"service {check_name(name, 'service name')}"
        if not isinstance(service, dict):
            raise PolicyError(f"{where} must be a mapping")
        out = {k: v for k, v in service.items() if not str(k).startswith("x-")}
        if unknown := set(out) - SERVICE_KEYS:
            raise PolicyError(f"{where}: not allowed: {', '.join(sorted(map(str, unknown)))}")

        environment = {}
        env_files = out.pop("env_file", [])
        for entry in [env_files] if isinstance(env_files, str | dict) else env_files:
            required = True
            if isinstance(entry, dict):
                entry, required = entry.get("path"), entry.get("required", True)
            full = os.path.join(directory, str(entry))
            if required or os.path.exists(full):
                environment.update(read_env_file(check.path(project, full)))
        # A variable without a value would be taken from the server's environment: leave it out.
        environment.update(
            {k: v for k, v in mapping(out.get("environment"), "environment").items() if v is not None}
        )
        out["environment"] = {str(k): str(v) for k, v in environment.items()}

        user_labels = mapping(out.get("labels"), "labels")
        out["labels"] = check.labels(project, {k: v or "" for k, v in user_labels.items()})

        mounts = [self._volume(project, v, directory, volumes) for v in out.pop("volumes", [])]
        base = check.project_dir(project)
        if (self.config.mount_project if mount_project is None else mount_project) and not any(
            base in m.split(":")[1:2] for m in mounts
        ):
            mounts.insert(0, f"{base}:{base}:{self.config.project_mount_mode}")
        if mounts:
            out["volumes"] = mounts

        if isinstance(out.get("networks"), dict):
            for spec in out["networks"].values():
                if set(spec or {}) - {"aliases", "ipv4_address"}:
                    raise PolicyError(f"{where}: only 'aliases' and 'ipv4_address' are allowed for a network")
                if address := (spec or {}).get("ipv4_address"):
                    check.address(address)
        if out.get("network_mode", "none") != "none":
            raise PolicyError(f"{where}: the only network_mode allowed is 'none'")
        if set(map(str, out.get("security_opt") or [])) - {"no-new-privileges", "no-new-privileges:true"}:
            raise PolicyError(f"{where}: the only security_opt allowed is no-new-privileges")
        if out.get("pull_policy", "missing") not in ("missing", "never", "always"):
            raise PolicyError(f"{where}: pull_policy must be missing, never or always")
        if "ports" in out:
            out["ports"] = [self._port(p) for p in out["ports"]]
        if "devices" in out:
            out["devices"] = [check.device(d) for d in out["devices"]]

        out["labels"][DEVICES_LABEL] = ",".join(out.get("devices", []))

        deploy = out.pop("deploy", None) or {}
        if set(deploy) - {"resources"} or set(deploy.get("resources") or {}) - {"limits", "reservations"}:
            raise PolicyError(f"{where}: only deploy.resources is supported")
        limits = (deploy.get("resources") or {}).get("limits") or {}
        out["cpus"] = check.cpus(limits.get("cpus", out.get("cpus")))
        out["mem_limit"] = check.memory(limits.get("memory", out.get("mem_limit")))
        out["pids_limit"] = check.pids(limits.get("pids", out.get("pids_limit")))

        out["logging"] = {
            "driver": self.config.log_driver,
            "options": {"max-size": self.config.log_max_size},
        }
        if "image" in out:
            check.image(out["image"])
        build = out.pop("build", None)
        if build is None:
            if not out.get("image"):
                raise PolicyError(f"{where} needs 'image' or 'build'")
            return out, None
        if isinstance(build, str):
            build = {"context": build}
        if unknown := set(build) - {"context", "dockerfile", "args", "target"}:
            raise PolicyError(f"{where}: build keys not allowed: {', '.join(sorted(unknown))}")
        out["image"] = out.get("image") or f"localhost/{self.name(project, None)}_{name.lower()}:latest"
        return out, {
            "tag": out["image"],
            "context": os.path.join(directory, str(build.get("context", "."))),
            "containerfile": build.get("dockerfile"),
            "build_args": {k: str(v) for k, v in mapping(build.get("args"), "args").items() if v is not None},
            "target": build.get("target"),
        }

    def _volume(self, project, entry, directory, volumes) -> str:
        if isinstance(entry, str):
            parts = entry.split(":")
            if len(parts) == 1:
                return self.policy.target(parts[0])  # anonymous volume
            if len(parts) > 3:
                raise PolicyError(f"invalid volume: {entry!r}")
            source, target = parts[0], parts[1]
            options = parts[2].split(",") if len(parts) == 3 else []
            if set(options) - {"ro", "rw", "z", "Z"}:
                raise PolicyError(f"volume options not allowed: {entry!r}")
            read_only, bind = "ro" in options, source.startswith((".", "/", "~"))
        elif isinstance(entry, dict) and entry.get("type") in ("bind", "volume"):
            if set(entry) - {"type", "source", "target", "read_only"}:
                raise PolicyError(f"volume keys not allowed: {entry!r}")
            source, target = str(entry.get("source", "")), entry.get("target")
            read_only, bind = bool(entry.get("read_only")), entry["type"] == "bind"
        else:
            raise PolicyError(f"invalid volume: {entry!r}")
        if bind:
            source = self.policy.path(project, os.path.join(directory, source), write=not read_only)
        elif source not in volumes:
            raise PolicyError(f"volume {source!r} is not declared under 'volumes'")
        return f"{source}:{self.policy.target(target)}:{'ro' if read_only else 'rw'}"

    def _port(self, entry) -> str:
        if isinstance(entry, dict):
            if set(entry) - {"target", "published", "protocol", "host_ip", "mode", "name"}:
                raise PolicyError(f"port keys not allowed: {entry!r}")
            published = entry.get("published")
            entry = f"{published or ''}:{entry.get('target')}/{entry.get('protocol', 'tcp')}"
            entry = entry.removeprefix(":")
        match = _PORT.fullmatch(str(entry))
        if not match:
            raise PolicyError(f"invalid port: {entry!r}")
        host = match["host"] or ""
        if host and any(not 1024 <= int(p) <= 65535 for p in host.split("-")):
            raise PolicyError(f"host ports must be 1024-65535: {entry!r}")
        proto = match["proto"] or "tcp"
        return f"{self.config.publish_address}:{host}:{match['container']}/{proto}"

    async def up(
        self,
        project: str,
        file: str | None = None,
        name: str | None = None,
        env: dict[str, str] | None = None,
        build: bool = True,
        mount_project: bool | None = None,
    ) -> dict:
        compose_name = self.name(project, name)
        stack = f"stack:{compose_name}"
        with self.workbench.working(CREATING, stack):
            self.workbench.store.touch(stack, "compose_up")
            return await self._up(project, name, compose_name, file, env, build, mount_project)

    async def _up(self, project, name, compose_name, file, env, build, mount_project) -> dict:
        data, directory = self.load(project, file, env)
        document, builds = self.rewrite(project, data, directory, mount_project)
        await self._check_free(project, compose_name, document)
        built = []
        for spec in builds.values():
            exists = await self.workbench.client.request(
                "GET", f"/images/{segment(spec['tag'])}/exists", ok=(404,)
            )
            if build or exists.status_code == 404:
                options = {k: v for k, v in spec.items() if k != "tag" and v is not None}
                await self.workbench.build(project, spec["tag"], **options)
                built.append(spec["tag"])
        # Pull through the API, which only pulls from registries; podman-compose then finds them locally.
        for service in document["services"].values():
            policy = service.pop("pull_policy", "missing")
            if service["image"] in built or policy == "never":
                continue
            if policy == "always":
                await self.workbench.pull(service["image"])
            else:
                await self.workbench._ensure_image(service["image"])
        warnings = await self._add_init(project, document)
        log.info("action=compose_up stack=%s project=%s", compose_name, project)
        output = await self._run(compose_name, document, "up", "-d")
        await self._limit_swap(project, name, compose_name, document)
        return {
            "compose_project": compose_name,
            "built": built,
            "output": output,
            "warnings": warnings,
            "containers": await self.ps(project, name),
        }

    async def _add_init(self, project: str, document: dict) -> list[str]:
        """Give services that say nothing about init one, as containers get it."""

        def words(value):
            return shlex.split(value) if isinstance(value, str) else value

        wanting = [
            service
            for service in document["services"].values()
            if "init" not in service
            and await self.workbench.wants_init(
                service["image"], words(service.get("entrypoint")), words(service.get("command"))
            )
        ]
        if not wanting:
            return []
        if not await self.workbench.has_init_binary(project, wanting[0]["image"]):
            return [WITHOUT_INIT]
        for service in wanting:
            service["init"] = True
        return []

    async def _limit_swap(self, project: str, name: str | None, compose_name: str, document: dict) -> None:
        """podman-compose cannot set the swap limit, and Podman's default allows as much swap as memory."""
        try:
            for service, spec in document["services"].items():
                limit = spec["mem_limit"]
                await self.workbench.client.request(
                    "POST",
                    f"/containers/{compose_name}_{service}_1/update",
                    body={"memory": {"limit": limit, "swap": limit}},
                )
        except PodmanError:
            await self.down(project, name)
            raise

    async def _check_free(self, project: str, compose_name: str, document: dict) -> None:
        """podman-compose reuses objects by name: they must be unused or belong to this project."""
        client, key = self.workbench.client, self.config.label_key

        def check(labels: dict | None, what: str) -> None:
            if (labels or {}).get(key) != project:
                raise PolicyError(f"{what} belongs to another project or none ({project!r} cannot use it)")

        for kind, labels_key, names in (
            ("volumes", "Labels", document.get("volumes", {})),
            ("networks", "labels", document["networks"]),
        ):
            for name in names:
                path = f"/{kind}/{compose_name}_{name}/json"
                response = await client.request("GET", path, ok=(404,))
                if response.status_code != 404:
                    check(response.json().get(labels_key), f"{kind[:-1]} {compose_name}_{name}")
        filters = json.dumps({"label": [f"{COMPOSE_LABEL}={compose_name}"]})
        # A container that only has the name would be started by podman-compose as if it were its own.
        for service in document["services"]:
            container = f"{compose_name}_{service}_1"
            response = await client.request("GET", f"/containers/{container}/json", ok=(404,))
            if response.status_code != 404:
                check(response.json().get("Config", {}).get("Labels"), f"container {container}")
        for c in await client.get("/containers/json", params={"all": "true", "filters": filters}) or []:
            check(c.get("Labels"), f"Compose stack {compose_name}")

    async def _run(self, compose_name: str, document: dict, *args: str) -> str:
        command = shutil.which(self.config.compose_command)
        if not command:
            raise WorkbenchError(f"{self.config.compose_command} is not installed on the server")
        env = {k: os.environ[k] for k in ("PATH", "HOME", "XDG_RUNTIME_DIR", "LANG") if k in os.environ}
        env["CONTAINER_HOST"] = f"unix://{self.config.socket}"
        with tempfile.TemporaryDirectory(prefix="pwm-compose-") as workdir:
            path = os.path.join(workdir, "compose.yaml")
            with open(path, "w") as handle:
                yaml.safe_dump(escape(document), handle)
            process = await asyncio.create_subprocess_exec(
                command,
                "--in-pod=false",
                "-p",
                compose_name,
                "-f",
                path,
                *args,
                cwd=workdir,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(process.communicate(), 1800)
            except TimeoutError:
                raise WorkbenchError("podman-compose timed out") from None
            finally:  # also when the call is cancelled: it must not run on without its file
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        text = self.workbench._trim(out.decode(errors="replace"))
        if process.returncode:
            raise WorkbenchError(f"podman-compose failed:\n{text}")
        return text

    async def ps(self, project: str, name: str | None = None) -> list[dict]:
        compose_name = self.name(project, name)
        containers = await self.workbench.list_containers(project)
        found = [c for c in containers if c["compose_project"] == compose_name]
        if found:  # asking about a stack is activity
            self.workbench.store.touch(f"stack:{compose_name}", "compose_ps")
        return found

    async def down(self, project: str, name: str | None = None, volumes: bool = False) -> dict:
        """Remove the containers and networks (optionally volumes) of a Compose project through the API."""
        compose_name = self.name(project, name)
        client = self.workbench.client
        removed: dict = {"containers": [], "networks": [], "volumes": []}
        log.info("action=compose_down stack=%s project=%s", compose_name, project)
        containers = await self.ps(project, name)
        for c in containers:
            await self.workbench.stop_container(c["id"])
        removed["containers"] = await self.workbench.remove_all(containers)
        # Networks and volumes carry no Compose label of their own: match the name prefix.
        for network in await self.workbench.networks(project):
            if network["name"].startswith(compose_name + "_"):
                await client.request("DELETE", f"/networks/{segment(network['name'])}")
                removed["networks"].append(network["name"])
        if volumes:
            for volume in await self.workbench.volumes(project):
                if volume["name"].startswith(compose_name + "_"):
                    await client.request("DELETE", f"/volumes/{segment(volume['name'])}")
                    removed["volumes"].append(volume["name"])
        return removed
