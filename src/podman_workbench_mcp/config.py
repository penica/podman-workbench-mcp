"""Configuration from a TOML file and PWM_* environment variables (environment wins)."""

from __future__ import annotations

import dataclasses
import os
import re
import tomllib
from pathlib import Path

# A Container Device Interface name, e.g. "nvidia.com/gpu=0". No commas: names are joined in a label.
CDI_NAME = re.compile(
    r"[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)+/[A-Za-z][A-Za-z0-9_.-]*=[A-Za-z0-9][A-Za-z0-9_.:-]*"
)
_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
_DURATIONS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_bytes(value: str | int) -> int:
    """'512m', '2g', '2GB' or a number of bytes."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([bkmg]?)(?:i?b)?\s*", str(value), re.IGNORECASE)
    if not match:
        raise ValueError(f"invalid size: {value!r}")
    return int(float(match[1]) * _UNITS[match[2].lower()])


def parse_duration(value: str | int) -> int:
    """'90s', '12h', '7d' or a number of seconds."""
    match = re.fullmatch(r"\s*(\d+)\s*([smhdw]?)\s*", str(value))
    if not match:
        raise ValueError(f"invalid duration: {value!r}")
    return int(match[1]) * _DURATIONS[match[2] or "s"]


def default_socket() -> str:
    host = os.environ.get("CONTAINER_HOST", "")
    if host.startswith("unix://"):
        return host.removeprefix("unix://")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return f"{runtime}/podman/podman.sock"


def default_state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "podman-workbench-mcp")


@dataclasses.dataclass
class Config:
    # Podman
    socket: str = dataclasses.field(default_factory=default_socket)
    compose_command: str = "podman-compose"
    # Projects and mounts
    project_roots: list[str] = dataclasses.field(default_factory=list)
    mount_scope: str = "project"  # "project": only the caller's project folder; "roots": any root
    mount_project: bool = True
    project_mount_mode: str = "rw"
    label_key: str = "dev.project"
    # Objects with this label ("key=value") are never removed by prune or the automatic clean-up
    keep_label: str = "dev.keep=true"
    # <build root>/<project> may be used as build context and for read-only mounts
    build_roots: list[str] = dataclasses.field(default_factory=list)
    allowed_devices: list[str] = dataclasses.field(default_factory=list)
    # Limits
    default_cpus: float = 2.0
    max_cpus: float = 4.0
    default_memory: str = "2g"
    max_memory: str = "8g"
    default_pids: int = 2048
    default_init: bool = True  # an init as PID 1, unless the caller says otherwise or the image has one
    max_build_context: str = "1g"
    max_output: str = "200k"
    # Network
    publish_address: str = "127.0.0.1"
    # Logs: "k8s-file" can always be read back through the API, journald often cannot when rootless
    log_driver: str = "k8s-file"
    log_max_size: str = "10m"
    # Server
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 9300
    path: str = "/mcp"
    # HTTP: how long a stop waits for tool calls in flight before it interrupts them
    shutdown_grace: str = "5s"
    auth_token: str = ""
    allowed_hosts: list[str] = dataclasses.field(default_factory=list)
    allowed_origins: list[str] = dataclasses.field(default_factory=list)
    # Portal interface under /api/v1 (HTTP transport only); without api_token, auth_token applies to it
    api_enabled: bool = False
    api_token: str = ""
    # Idle clean-up (docs/CLEANUP.md), counted from the last activity. keep protects from removal only.
    idle_cleanup: bool = False
    idle_notify_running: str = "4h"
    idle_stop_running: str = "8h"
    idle_notify: str = "12h"  # containers that are not running
    idle_delete: str = "1d"
    idle_notify_unused: str = "5d"  # volumes, networks and built images that no container uses
    idle_delete_unused: str = "14d"
    idle_keep_reminder: str = "30d"
    idle_extend_max: str = "24h"  # longest postponement of a stop per container_extend call
    cleanup_interval: str = "15m"
    # Use that counts as activity between two passes
    idle_cpu_percent: float = 1.0
    idle_network_bytes: str = "100k"
    notify_spool: str = ""  # folder for notices; "" only logs them
    state_dir: str = dataclasses.field(default_factory=default_state_dir)
    cleanup_max_age: str = ""  # removed in 0.3.0; accepted and ignored

    def __post_init__(self) -> None:
        if not self.project_roots:
            raise ValueError("project_roots must list at least one folder")
        roots = []
        for root in self.project_roots:
            if not os.path.isabs(root) or os.path.realpath(root) == "/":
                raise ValueError(f"project root must be an absolute path other than /: {root!r}")
            roots.append(os.path.realpath(root))
        self.project_roots = roots
        for root in self.build_roots:
            if not os.path.isabs(root) or os.path.realpath(root) == "/":
                raise ValueError(f"build root must be an absolute path other than /: {root!r}")
        self.build_roots = [os.path.realpath(root) for root in self.build_roots]
        for device in self.allowed_devices:
            if not (os.path.isabs(device) or CDI_NAME.fullmatch(device)):
                raise ValueError(f"allowed_devices: not an absolute path or a CDI name: {device!r}")
        key, sep, value = self.keep_label.partition("=")
        if not (key and sep and value) or key == self.label_key:
            raise ValueError("keep_label must be key=value, with a key other than label_key")
        if self.mount_scope not in ("project", "roots"):
            raise ValueError("mount_scope must be 'project' or 'roots'")
        if self.project_mount_mode not in ("rw", "ro"):
            raise ValueError("project_mount_mode must be 'rw' or 'ro'")
        if self.transport not in ("stdio", "http"):
            raise ValueError("transport must be 'stdio' or 'http'")
        if self.api_enabled and (self.path.rstrip("/") + "/").startswith("/api/"):
            raise ValueError("path must not be under /api/ when the API is enabled")
        if not 0 < self.default_cpus <= self.max_cpus:
            raise ValueError("need 0 < default_cpus <= max_cpus")
        if not 0 < parse_bytes(self.default_memory) <= parse_bytes(self.max_memory):
            raise ValueError("need 0 < default_memory <= max_memory")
        for size in (self.max_build_context, self.max_output, self.log_max_size, self.idle_network_bytes):
            parse_bytes(size)
        for first, then in (
            ("idle_notify_running", "idle_stop_running"),
            ("idle_notify", "idle_delete"),
            ("idle_notify_unused", "idle_delete_unused"),
        ):
            if not 0 < parse_duration(getattr(self, first)) < parse_duration(getattr(self, then)):
                raise ValueError(f"need 0 < {first} < {then}")
        parse_duration(self.shutdown_grace)
        for positive in ("idle_extend_max", "idle_keep_reminder", "cleanup_interval"):
            if not parse_duration(getattr(self, positive)):
                raise ValueError(f"{positive} must be longer than 0")
        if self.notify_spool and not os.path.isabs(self.notify_spool):
            raise ValueError("notify_spool must be an absolute path")


def _convert(field: dataclasses.Field, value: str):
    kind = str(field.type)
    if kind.startswith("list"):
        return [item.strip() for item in value.split(",") if item.strip()]
    if kind == "bool":
        if value.lower() in ("1", "true", "yes", "on"):
            return True
        if value.lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"invalid boolean for {field.name}: {value!r}")
    if kind == "int":
        return int(value)
    if kind == "float":
        return float(value)
    return value


def load_config(path: str | None = None, env: dict[str, str] | None = None, **overrides) -> Config:
    env = dict(os.environ) if env is None else env
    fields = {f.name: f for f in dataclasses.fields(Config)}
    values: dict = {}
    path = path or env.get("PWM_CONFIG")
    if path:
        values = tomllib.loads(Path(path).read_text())
        unknown = set(values) - set(fields)
        if unknown:
            raise ValueError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    for name, field in fields.items():
        if (raw := env.get(f"PWM_{name.upper()}")) is not None:
            values[name] = _convert(field, raw)
    values.update({k: v for k, v in overrides.items() if v is not None})
    return Config(**values)
