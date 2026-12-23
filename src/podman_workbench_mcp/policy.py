"""The rules every create request has to pass. All checks of paths, devices and limits live here."""

from __future__ import annotations

import ipaddress
import os
import re

from .config import CDI_NAME, Config, parse_bytes
from .errors import PolicyError

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
# Build features that reach outside the build: host file transports, host network, extra privileges.
_TRANSPORTS = "dir|oci|oci-archive|docker|docker-archive|docker-daemon|containers-storage|sif|tarball|ostree"
# "docker://" is the registry transport: fine in a Containerfile
_HOST_TRANSPORTS = "dir|oci|oci-archive|docker-archive|docker-daemon|containers-storage|sif|tarball|ostree"
_UNSAFE_BUILD = re.compile(
    rf"^\s*(?i:FROM)\s+(?:--\S+\s+)*[\"']?(?:{_HOST_TRANSPORTS}):"
    rf"|from=[\"']?(?:{_HOST_TRANSPORTS}):"
    rf"|(?<![\w.-])(?:{_HOST_TRANSPORTS}):(?=[/.\[$])"
    r"|--(?:security|device)[= ]|--network[= ][\"']?host"
)
_UNSAFE_ARGUMENT = re.compile(rf"^\s*[\"']?(?:{_HOST_TRANSPORTS}):")
_IMAGE = re.compile(
    rf"(?!(?:{_TRANSPORTS}):)"
    r"[A-Za-z0-9][A-Za-z0-9._-]*(?::\d+(?=/))?(?:/[A-Za-z0-9._-]+)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]*)?"
    r"(?:@sha256:[0-9a-f]{64})?"
)
# Set by this server on every container it creates: rootless Podman does not report devices back.
DEVICES_LABEL = "podman-workbench.devices"
RESERVED_LABEL_PREFIXES = ("io.podman.", "com.docker.", "io.containers.", "PODMAN_", "podman-workbench.")


def check_name(value: str, what: str = "name") -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise PolicyError(f"invalid {what}: {value!r} (letters, digits, '_', '.', '-')")
    return value


def within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


class Policy:
    def __init__(self, config: Config):
        self.config = config

    def project_dir(self, project: str) -> str:
        check_name(project, "project name")
        for root in self.config.project_roots:
            path = os.path.realpath(os.path.join(root, project))
            if os.path.isdir(path):
                if path != os.path.join(root, project):
                    raise PolicyError(f"project folder {project!r} is a symlink")
                return path
        raise PolicyError(f"no project folder {project!r} under {', '.join(self.config.project_roots)}")

    def path(self, project: str, source: str, write: bool = False) -> str:
        """Resolve a path (relative to the project folder) and require it to be in scope.

        Build roots are only in scope for reading.
        """
        base = self.project_dir(project)
        if not isinstance(source, str) or not source or ":" in source or "\0" in source:
            raise PolicyError(f"invalid path: {source!r}")
        resolved = os.path.realpath(os.path.join(base, source))
        allowed = [base] if self.config.mount_scope == "project" else self.config.project_roots
        if not write:
            for root in self.config.build_roots:
                folder = os.path.join(root, project)
                if os.path.realpath(folder) == folder:
                    allowed = [*allowed, folder]
        if not any(within(resolved, parent) for parent in allowed):
            raise PolicyError(f"path {source!r} is outside {', '.join(allowed)}")
        if not os.path.exists(resolved):
            raise PolicyError(f"path does not exist: {resolved}")
        return resolved

    def target(self, target: str) -> str:
        if (
            not isinstance(target, str)
            or not target.startswith("/")
            or ":" in target
            or os.path.normpath(target) == "/"
        ):
            raise PolicyError(f"invalid container path: {target!r}")
        return os.path.normpath(target)

    def device(self, device: str) -> str:
        """A host path under an allowed one, or a CDI name exactly as listed."""
        if isinstance(device, str) and CDI_NAME.fullmatch(device):
            if device in self.config.allowed_devices:
                return device
            raise PolicyError(f"device {device!r} is not allowed (allowed: {self.config.allowed_devices})")
        if not isinstance(device, str) or ":" in device or not device.startswith("/dev/"):
            raise PolicyError(f"invalid device: {device!r} (give a host path under /dev or a CDI name)")
        resolved = os.path.realpath(device)
        for allowed in self.config.allowed_devices:
            if os.path.isabs(allowed) and within(resolved, os.path.realpath(allowed)):
                return resolved
        raise PolicyError(f"device {device!r} is not allowed (allowed: {self.config.allowed_devices})")

    def image(self, reference: str) -> str:
        """A plain image name: no transport (host file access), nothing that looks like an option."""
        if not isinstance(reference, str) or not _IMAGE.fullmatch(reference):
            raise PolicyError(f"invalid image name: {reference!r}")
        return reference

    def containerfile(self, path: str, build_args: dict[str, str] | None) -> None:
        """A text check, not a parser: it stops the plain forms, not deliberately disguised ones."""
        with open(path, errors="replace") as handle:
            raw = handle.read().splitlines()
        # Comment lines go first, as the builder does it: they never continue onto the next line.
        code = "\n".join(line for line in raw if not line.lstrip().startswith("#"))
        arguments = [str(value) for value in (build_args or {}).values()]
        for line in [*code.replace("\\\n", " ").splitlines(), *arguments]:
            if match := _UNSAFE_BUILD.search(line):
                raise PolicyError(f"build uses a feature that is not allowed: {match[0]!r}")
        for value in arguments:
            if match := _UNSAFE_ARGUMENT.search(value):
                raise PolicyError(f"build argument is not allowed: {match[0]!r}")

    def cpus(self, cpus: float | None) -> float:
        value = self.config.default_cpus if cpus is None else float(cpus)
        if not 0.01 <= value <= self.config.max_cpus:
            raise PolicyError(f"cpus must be between 0.01 and {self.config.max_cpus}")
        return value

    def memory(self, memory: str | int | None) -> int:
        try:
            value = parse_bytes(self.config.default_memory if memory is None else memory)
        except ValueError as exc:
            raise PolicyError(str(exc)) from exc
        maximum = parse_bytes(self.config.max_memory)
        if not 6 * 1024**2 <= value <= maximum:
            raise PolicyError(f"memory must be between 6m and {self.config.max_memory}")
        return value

    def pids(self, pids: int | None) -> int:
        value = self.config.default_pids if pids is None else int(pids)
        if not 1 <= value <= self.config.default_pids:
            raise PolicyError(f"pids must be between 1 and {self.config.default_pids}")
        return value

    def labels(
        self, project: str, labels: dict[str, str] | None = None, keep: bool = False
    ) -> dict[str, str]:
        result = {}
        for key, value in (labels or {}).items():
            if "=" in key or "$" in key:
                raise PolicyError(f"label key {key!r} must not contain '=' or '$'")
            if key == self.config.label_key or key.startswith(RESERVED_LABEL_PREFIXES):
                raise PolicyError(f"label {key!r} is reserved")
            result[str(key)] = str(value)
        result[self.config.label_key] = check_name(project, "project name")
        if keep:
            key, _, value = self.config.keep_label.partition("=")
            result[key] = value
        return result

    def kept(self, labels: dict | None) -> bool:
        key, _, value = self.config.keep_label.partition("=")
        return (labels or {}).get(key) == value

    def address(self, value: str) -> str:
        try:
            return str(ipaddress.IPv4Address(value))
        except ValueError as exc:
            raise PolicyError(f"invalid IPv4 address: {value!r}") from exc

    def subnet(self, value: str) -> str:
        try:
            network = ipaddress.IPv4Network(value)
        except ValueError as exc:
            raise PolicyError(f"invalid IPv4 subnet: {value!r}") from exc
        if not network.is_private or not 16 <= network.prefixlen <= 30:
            raise PolicyError("the subnet must be a private range between /16 and /30")
        return str(network)

    def tmpfs(self, target: str, options: str) -> dict:
        parts = [o for o in str(options or "").split(",") if o]
        for option in parts:
            if not re.fullmatch(
                r"(size=\d+[kmg]?|mode=[0-7]{3,4}|[ug]id=\d+|no(exec|suid|dev)|exec|ro|rw)", option
            ):
                raise PolicyError(f"tmpfs option not allowed: {option!r}")
        return {"type": "tmpfs", "source": "tmpfs", "destination": self.target(target), "options": parts}

    def log_size(self, value: str | None) -> int:
        maximum = parse_bytes(self.config.log_max_size)
        size = maximum if value is None else parse_bytes(value)
        if not 1024 <= size <= maximum:
            raise PolicyError(f"log_max_size must be between 1k and {self.config.log_max_size}")
        return size

    def port(self, container: int, host: int | None = None, protocol: str = "tcp") -> dict:
        if protocol not in ("tcp", "udp"):
            raise PolicyError("protocol must be tcp or udp")
        if not 1 <= int(container) <= 65535 or (host and not 1024 <= int(host) <= 65535):
            raise PolicyError("container ports are 1-65535, host ports 1024-65535 (or omit for a free one)")
        result = {
            "host_ip": self.config.publish_address,
            "container_port": int(container),
            "protocol": protocol,
        }
        if host:
            result["host_port"] = int(host)
        return result
