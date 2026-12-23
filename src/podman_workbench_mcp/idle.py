"""Idle clean-up: remember when things were last used, give notice, then stop or delete.

See docs/CLEANUP.md. A "unit" is what ages as one: a container, a Compose stack, or a volume, network or
built image that no container uses. Nothing is stopped or deleted before its notice has been delivered,
which is when the notice file has disappeared from the spool folder.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import secrets
import time
from pathlib import Path

from .client import segment
from .config import Config, parse_bytes, parse_duration
from .errors import PodmanError, WorkbenchError

log = logging.getLogger(__name__)

SOURCE = "podman-workbench-mcp"
ACTIVE, STOP_DUE, DELETE_DUE = "active", "stop-due", "delete-due"  # which step has been announced
MAX_BODY = 12 * 1024
PROC_ROOT = "/proc"
CREATING = "creating"  # busy key while something is being created or built


def stamp(moment: float) -> str:
    return dt.datetime.fromtimestamp(moment, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value) -> float:
    """A time from the Podman API; 0 for "never" or unreadable."""
    if isinstance(value, int | float):
        return max(float(value), 0)
    if not value or str(value).startswith("0001-"):
        return 0
    try:
        return dt.datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0


def span(seconds: float) -> str:
    if seconds >= 2 * 86400:
        return f"{seconds / 86400:.0f} days"
    if seconds >= 2 * 3600:
        return f"{seconds / 3600:.0f} hours"
    return f"{seconds / 60:.0f} minutes"


class Store:
    """Last activity, keep flags and clean-up stage per unit, kept in one JSON file."""

    def __init__(self, directory: str, clock=time.time):
        self.path = Path(directory) / "idle.json"
        self.clock = clock
        self.items: dict[str, dict] = {}
        self.broken = False
        try:
            self.items = json.loads(self.path.read_text())["items"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            # Keep the file for a person to look at: without it, keep flags are unknown.
            self.broken = True
            log.error("cannot read %s; idle clean-up is off until it is repaired or removed", self.path)

    def get(self, key: str) -> dict:
        """The record of a unit; one never seen before counts as active now."""
        if key not in self.items:
            self.items[key] = {"seen": self.clock(), "stage": ACTIVE}
        return self.items[key]

    def touch(self, key: str, what: str) -> None:
        """Activity: reset the clock and cancel pending steps."""
        item = self.get(key)
        item["what"] = what
        self.reset(item, self.clock())
        self.save()

    def reset(self, item: dict, seen: float) -> None:
        item["seen"] = max(item["seen"], seen)
        self.cancel(item)

    def cancel(self, item: dict) -> None:
        """Forget an announced step."""
        item["stage"] = ACTIVE
        item.pop("stage_at", None)
        item.pop("notice", None)

    def kept(self, key: str) -> bool:
        return bool(self.items.get(key, {}).get("keep"))

    def extend(self, key: str, until: float, reason: str) -> None:
        """Postpone the stop of a unit."""
        self._require_file()
        item = self.get(key)
        item["hold_until"], item["hold_reason"] = until, reason
        self.touch(key, "container_extend")
        self._require_saved()

    def set_keep(self, key: str, keep: bool) -> None:
        self._require_file()
        item = self.get(key)
        item["keep"] = keep
        item["reminded"] = self.clock()
        self.touch(key, f"set_keep {str(keep).lower()}")
        self._require_saved()

    def _require_file(self) -> None:
        if self.broken:
            raise WorkbenchError(f"not stored: {self.path} cannot be read; repair or remove it")

    def _require_saved(self) -> None:
        if not self.save():
            raise WorkbenchError(f"not stored: cannot write {self.path}")

    def save(self) -> bool:
        if self.broken:
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(f".{os.getpid()}.tmp")
            temporary.write_text(json.dumps({"version": 1, "items": self.items}))
            os.replace(temporary, self.path)
        except OSError as exc:
            log.warning("cannot save %s: %s", self.path, exc)
            return False
        return True


class Spool:
    """Notices as files; whoever delivers one deletes it. Without a folder they are only logged."""

    def __init__(self, directory: str):
        self.directory = Path(directory) if directory else None

    def write(self, project: str, subject: str, body: str, now: float) -> list | None:
        """[file, device of its folder] of the queued notice, [] if only logged, None on failure."""
        if not self.directory:
            log.info("notice for %s: %s\n%s", project, subject, body)
            return []
        notice = {"project": project, "subject": subject[:200], "body": body, "source": SOURCE}
        time_part = dt.datetime.fromtimestamp(now, dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        name = f"{time_part}-{secrets.token_hex(4)}.json"
        temporary = self.directory / f".{name}.tmp"
        try:
            # The folder is not created here: a missing one usually means that a share is not mounted.
            temporary.write_text(json.dumps(notice, indent=1) + "\n")
            temporary.chmod(0o640)
            os.replace(temporary, self.directory / name)
            device = self.directory.stat().st_dev
        except OSError as exc:
            log.error("cannot queue a notice in %s: %s", self.directory, exc)
            return None
        return [str(self.directory / name), device]

    def state(self, notice: list) -> str:
        """ "delivered", "waiting", or "lost": the folder is not the one the notice was written to."""
        path, device = Path(notice[0]), notice[1]
        if not self.directory or path.parent != self.directory:
            return "lost"
        try:
            if self.directory.stat().st_dev != device:  # another file system: a share went or came
                return "lost"
            path.stat()
        except FileNotFoundError:
            return "delivered" if self.directory.is_dir() else "waiting"
        except OSError:
            return "waiting"
        return "waiting"


def published_loopback_bytes(info: dict) -> int:
    """Bytes received on the loopback interface of a container with published ports.

    Rootless Podman hands published connections to a container on a bridge network over its loopback
    interface, which the Podman statistics leave out. The server has to run on the Podman host.
    """
    pid = info.get("State", {}).get("Pid")
    if not pid or not any((info.get("NetworkSettings", {}).get("Ports") or {}).values()):
        return 0
    try:
        with open(f"{PROC_ROOT}/{int(pid)}/net/dev") as handle:
            for line in handle:
                name, _, counters = line.partition(":")
                if name.strip() == "lo":
                    return int(counters.split()[0])
    except (OSError, ValueError, IndexError) as exc:
        log.warning("cannot read loopback traffic of %s: %s", info.get("Id", "")[:12], exc)
    return 0


class Unit:
    def __init__(self, key: str, kind: str, name: str, project: str):
        self.key, self.kind, self.name, self.project = key, kind, name, project
        self.kept = False
        self.members: list[dict] = []  # container inspect data
        self.running = False
        self.unknown = False  # its use could not be measured in this pass
        self.ident = name  # what the delete call takes

    def describe(self) -> str:
        return f"{self.kind} {self.name}"


class Cleaner:
    """One pass of the idle clean-up; call run() regularly."""

    def __init__(self, config: Config, workbench):
        self.config = config
        self.wb = workbench
        self.store: Store = workbench.store
        self.spool = Spool(config.notify_spool)
        self.reminder_after = parse_duration(config.idle_keep_reminder)

    def plan(self, unit: Unit, kept: bool) -> tuple[str, int, int] | None:
        """The next step of a unit: (stage, idle time until the notice, until the step). None: nothing."""
        config = self.config
        if unit.running:
            stage, names = STOP_DUE, ("idle_notify_running", "idle_stop_running")
        elif kept:
            return None
        elif unit.members:
            stage, names = DELETE_DUE, ("idle_notify", "idle_delete")
        else:
            stage, names = DELETE_DUE, ("idle_notify_unused", "idle_delete_unused")
        notify, act = (parse_duration(getattr(config, n)) for n in names)
        return stage, notify, act

    def since(self, unit: Unit, item: dict, act_after: int) -> float:
        """The moment idleness counts from: the last activity, later while a stop is postponed."""
        hold = item.get("hold_until", 0) if unit.running else 0
        return max(item["seen"], hold - act_after) if hold else item["seen"]

    # -- what exists --------------------------------------------------------

    async def _containers(self) -> list[dict]:
        listed = await self.wb.client.get("/containers/json", params={"all": "true"}) or []
        found = []
        for entry in listed:
            try:
                found.append(await self.wb.client.get(f"/containers/{entry['Id']}/json"))
            except PodmanError as exc:
                if exc.status != 404:
                    raise
        return found

    async def units(self) -> tuple[list[Unit], set[str]]:
        """Units to age, and the keys of resources that a container uses right now."""
        label = self.config.label_key
        units: dict[str, Unit] = {}
        used: set[str] = set()
        for info in await self._containers():
            labels = info.get("Config", {}).get("Labels") or {}
            used.add(f"image:{info.get('Image', '')}")
            used.update(f"volume:{m['Name']}" for m in info.get("Mounts") or [] if m.get("Name"))
            used.update(f"network:{n}" for n in info.get("NetworkSettings", {}).get("Networks") or {})
            if label not in labels:
                continue
            key = self.wb.unit_key(info["Id"], labels)
            kind, name = key.split(":", 1)
            if kind == "container":
                name = str(info.get("Name", "")).lstrip("/") or name[:12]
            unit = units.setdefault(key, Unit(key, kind, name, labels[label]))
            unit.members.append(info)
            unit.running |= info.get("State", {}).get("Status") in ("running", "paused")
            unit.kept |= self.wb.policy.kept(labels)

        def unused(kind: str, key_name: str, name: str, project, keep: bool, ident: str) -> None:
            key = f"{kind}:{key_name}"
            if key in used or not project:
                return
            unit = units[key] = Unit(key, kind, name, project)
            unit.kept, unit.ident = keep, ident

        for v in await self.wb.volumes():
            unused("volume", v["name"], v["name"], v["project"], v["label_keep"], v["name"])
        for n in await self.wb.networks():
            unused("network", n["name"], n["name"], n["project"], n["label_keep"], n["name"])
        for i in await self.wb.images():
            name = (i["names"] or [i["id"]])[0]
            unused("image", i["full_id"], name, i["project"], i["label_keep"], i["full_id"])
        for unit in units.values():
            unit.kept |= self.store.kept(unit.key)
        return list(units.values()), used

    # -- activity -----------------------------------------------------------

    async def _stats(self, idents: list[str]) -> dict[str, dict]:
        """Statistics by container; one that fails is asked for alone and left out."""
        if not idents:
            return {}
        try:
            data = await self.wb.client.get(
                "/containers/stats", params={"containers": idents, "stream": "false"}
            )
            if not data.get("Error"):
                return {s["ContainerID"]: s for s in data.get("Stats") or []}
            reason = data["Error"]
        except PodmanError as exc:
            reason = exc
        if len(idents) == 1:
            log.warning("no statistics for %s: %s", idents[0][:12], reason)
            return {}
        found: dict[str, dict] = {}
        for ident in idents:
            found |= await self._stats([ident])
        return found

    async def _sample(self, units: list[Unit], now: float) -> None:
        """Count use since the last pass: CPU time, network traffic, restarts and exits."""
        running = [i["Id"] for u in units for i in u.members if i.get("State", {}).get("Status") == "running"]
        stats = await self._stats(running)
        network_limit = parse_bytes(self.config.idle_network_bytes)
        for unit in units:
            if not unit.members:
                continue
            item = self.store.get(unit.key)
            previous = item.get("samples", {})
            samples, latest, what = {}, 0.0, ""

            def seen(moment: float, reason: str) -> None:
                nonlocal latest, what
                if moment > latest:
                    latest, what = moment, reason

            for info in unit.members:
                ident, state = info["Id"], info.get("State", {})
                seen(parse_time(state.get("StartedAt")), "started")
                finished = parse_time(state.get("FinishedAt"))
                if finished != item.get("our_stop", {}).get(ident):  # not the stop that we did
                    seen(finished, "exited")
                if ident not in stats:
                    if state.get("Status") == "running":
                        unit.unknown = True
                        if ident in previous:
                            samples[ident] = previous[ident]
                    continue
                entry = stats[ident]
                cpu = entry.get("CPUNano") or 0
                traffic = (entry.get("NetInput") or 0) + (entry.get("NetOutput") or 0)
                for interface in (entry.get("Network") or {}).values():
                    traffic += (interface.get("RxBytes") or 0) + (interface.get("TxBytes") or 0)
                traffic += published_loopback_bytes(info)
                samples[ident] = [cpu, traffic, now]
                if ident in previous:
                    old_cpu, old_traffic, since = previous[ident]
                    used_cpu = (cpu - old_cpu if cpu >= old_cpu else cpu) / 1e9
                    moved = traffic - old_traffic if traffic >= old_traffic else traffic
                    busy_cpu = used_cpu > (now - since) * self.config.idle_cpu_percent / 100
                    if busy_cpu or moved > network_limit:
                        seen(now, "cpu use" if busy_cpu else "network traffic")
            item["samples"] = samples
            if unit.key in self.wb.busy:
                seen(now, "container_exec")
            if latest > item["seen"]:
                item["what"] = what
                self.store.reset(item, latest)

    # -- the pass -----------------------------------------------------------

    async def run(self) -> dict:
        report: dict = {"notices": [], "stopped": [], "deleted": [], "failed": []}
        if self.store.broken:
            return report
        now = self.store.clock()
        units, used = await self.units()
        for key in used:  # in use: the clock of the resource starts when its last container is gone
            if key in self.store.items:
                self.store.reset(self.store.items[key], now)
            else:
                self.store.get(key)
        await self._sample(units, now)

        lines: dict[str, list[tuple[dict, str]]] = {}
        for unit in units:
            item = self.store.get(unit.key)
            idle = now - item["seen"]
            if unit.kept and not unit.running:
                if now - item.setdefault("reminded", now) >= self.reminder_after:
                    text = (
                        f"KEPT  {unit.describe()}: unused for {span(idle)}, kept (keep flag). "
                        "Remove it if it is no longer needed."
                    )
                    lines.setdefault(unit.project, []).append(({"reminder": item}, text, None))
            plan = self.plan(unit, unit.kept)
            if not plan or item["stage"] not in (ACTIVE, plan[0]):
                self.store.cancel(item)  # for example: it stopped by itself, or is kept now
            if not plan or unit.unknown:
                continue
            stage, notify_after, act_after = plan
            idle = now - self.since(unit, item, act_after)
            if item.get("notice"):
                state = self.spool.state(item["notice"])
                if state != "waiting":
                    item.pop("notice")
                    if state == "delivered":
                        item["stage_at"] = now
            if item["stage"] == ACTIVE:
                if idle >= notify_after:
                    self.store.cancel(item)
                    item["stage"] = stage
            elif "stage_at" in item and idle >= act_after:
                if now >= item["stage_at"] + act_after - notify_after:
                    if stage == STOP_DUE:
                        if await self._stop(unit, item, act_after, report):
                            self.store.cancel(item)  # now ages as a stopped container
                    elif not self.wb.busy.get(CREATING):
                        await self._delete(unit, item, act_after, report)
                    continue
            if item["stage"] != ACTIVE and "stage_at" not in item and "notice" not in item:
                entry = (item, self._line(unit, item, plan, now), (item["stage"], item["seen"]))
                lines.setdefault(unit.project, []).append(entry)

        self._send(lines, now, report)
        present = used | {u.key for u in units}
        for key in [k for k in self.store.items if k not in present]:
            del self.store.items[key]
        self.store.save()
        return report

    def _line(self, unit: Unit, item: dict, plan: tuple[str, int, int], now: float) -> str:
        stage, notify_after, act_after = plan
        idle = now - item["seen"]
        when = stamp(max(self.since(unit, item, act_after) + act_after, now + act_after - notify_after))
        keep = f'set_keep(kind="{unit.kind}", name="{unit.name}")'
        if stage == STOP_DUE:
            return (
                f"IDLE  {unit.describe()}: running, unused for {span(idle)}; will be STOPPED not before "
                f"{when} (then announced again before removal). Still needed: "
                f'container_extend(container="{unit.members[0].get("Name", "").lstrip("/")}", hours=..., '
                f'reason="..."). {keep} only protects from removal.'
            )
        data = " with its data" if unit.kind == "volume" else ""
        state = "stopped" if unit.members else "not used by any container"
        return (
            f"LAST  {unit.describe()}: {state}, unused for {span(idle)}; will be DELETED{data} "
            f"not before {when}. Keep: {keep}"
        )

    def _send(self, lines: dict, now: float, report: dict) -> None:
        for project, entries in lines.items():
            # A call during this pass may have reset a unit after its line was built.
            current = [e for e in entries if e[2] is None or (e[0]["stage"], e[0]["seen"]) == e[2]]
            batches: list[list] = []
            size = MAX_BODY
            for entry in current:
                length = len(entry[1].encode()) + 1
                if size + length > MAX_BODY:
                    batches.append([])
                    size = 0
                batches[-1].append(entry)
                size += length
            for batch in batches:
                self._queue(project, batch, now, report)

    def _queue(self, project: str, entries: list, now: float, report: dict) -> None:
        body = (
            "Idle clean-up of test containers.\n\n"
            + "\n".join(text for _, text, _ in entries)
            + "\n\nAny call on an item (container_inspect, container_logs, container_exec, ...) resets "
            "its clock."
        )
        subject = f"Idle test containers of {project}: {len(entries)} item(s)"
        notice = self.spool.write(project, subject, body, now)
        if notice is None:
            report["failed"].append(f"notice for {project} could not be queued")
            return
        report["notices"].append(project)
        for item, text, _ in entries:
            log.info("clean-up: notice project=%s %s", project, text)
            if "reminder" in item:
                item["reminder"]["reminded"] = now
            elif notice:
                item["notice"] = notice
            else:
                item["stage_at"] = now

    def _still_idle(self, unit: Unit, item: dict, after: float) -> bool:
        """Something may have used the unit while this pass was running."""
        return (
            item["stage"] != ACTIVE
            and unit.key not in self.wb.busy
            and self.store.clock() - self.since(unit, item, after) >= after
        )

    async def _stop(self, unit: Unit, item: dict, after: int, report: dict) -> bool:
        if not self._still_idle(unit, item, after):
            return False
        for info in unit.members:
            if info.get("State", {}).get("Status") not in ("running", "paused"):
                continue
            if not self._still_idle(unit, item, after):
                return False
            try:
                if info["State"]["Status"] == "paused":
                    await self.wb.client.request("POST", f"/containers/{info['Id']}/unpause")
                await self.wb.stop_container(info["Id"], 30)
                state = (await self.wb.client.get(f"/containers/{info['Id']}/json"))["State"]
                item.setdefault("our_stop", {})[info["Id"]] = parse_time(state.get("FinishedAt"))
            except PodmanError as exc:
                report["failed"].append(f"stop {unit.describe()}: {exc}")
                return False
            report["stopped"].append(str(info.get("Name", "")).lstrip("/"))
            log.info("clean-up: stopped %s project=%s", unit.describe(), unit.project)
        return True

    async def _delete(self, unit: Unit, item: dict, after: int, report: dict) -> None:
        if not self._still_idle(unit, item, after) or self.store.kept(unit.key):
            return
        try:
            if unit.members:
                pending = [{"id": i["Id"], "name": str(i.get("Name", "")).lstrip("/")} for i in unit.members]
                # Without force, Podman refuses to remove what runs again.
                report["deleted"] += await self.wb.remove_all(
                    pending, force=False, guard=lambda: self._still_idle(unit, item, after)
                )
            else:
                kind = {"volume": "volumes", "network": "networks", "image": "images"}[unit.kind]
                # Without force: Podman refuses to delete what has come into use meanwhile.
                await self.wb.client.request("DELETE", f"/{kind}/{segment(unit.ident)}", ok=(404,))
                report["deleted"].append(unit.describe())
            log.info("clean-up: deleted %s project=%s", unit.describe(), unit.project)
        except PodmanError as exc:
            report["failed"].append(f"delete {unit.describe()}: {exc}")
