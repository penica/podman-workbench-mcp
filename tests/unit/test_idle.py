import asyncio
import dataclasses
import functools
import json

import httpx
import pytest

from podman_workbench_mcp.client import PodmanClient
from podman_workbench_mcp.config import Config
from podman_workbench_mcp.errors import PolicyError, WorkbenchError
from podman_workbench_mcp.idle import Cleaner
from podman_workbench_mcp.ops import Workbench

DAY = 86400
CID = "c" * 64
START = 1_700_000_000.0


def sync(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        asyncio.run(test(*args, **kwargs))

    return wrapper


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


@pytest.fixture
def lab(config, podman, tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    config = dataclasses.replace(config, idle_cleanup=True, notify_spool=str(spool))
    wb = Workbench(config, PodmanClient(config.socket, httpx.MockTransport(podman)))
    clock = wb.store.clock = Clock()
    return Lab(config, wb, podman, spool, clock)


class Lab:
    def __init__(self, config, wb, podman, spool, clock):
        self.config, self.wb, self.podman, self.spool, self.clock = config, wb, podman, spool, clock
        self.cleaner = Cleaner(config, wb)
        self.status = "running"
        self.cpu = 0
        self.labels = {"dev.project": "demo"}
        self.volumes = []
        self.stats_error = None
        self.pid, self.ports = 0, {}
        self.serve()

    def serve(self):
        on = self.podman.on
        on("GET", "/containers/json", [{"Id": CID, "Labels": self.labels, "Names": ["web"]}])
        on(
            "GET",
            f"/containers/{CID}/json",
            {
                "Id": CID,
                "Name": "web",
                "Image": "i" * 64,
                "Config": {"Labels": self.labels},
                "State": {"Status": self.status, "StartedAt": "2023-01-01T00:00:00Z", "Pid": self.pid},
                "Mounts": [],
                "NetworkSettings": {"Networks": {}, "Ports": self.ports},
            },
        )
        stats = {"Stats": [{"ContainerID": CID, "CPUNano": self.cpu}]}
        if self.stats_error:
            stats = {"Error": self.stats_error, "Stats": None}
        on("GET", "/containers/stats", stats)
        on("GET", "/volumes/json", self.volumes)
        on("GET", "/networks/json", [])
        on("GET", "/images/json", [])
        on("POST", f"/containers/{CID}/stop", "")
        on("DELETE", f"/containers/{CID}", [])

    async def day(self, days):
        self.clock.now = START + days * DAY
        self.serve()
        return await self.cleaner.run()

    def notices(self):
        return [json.loads(p.read_text()) for p in sorted(self.spool.glob("*.json"))]

    def deliver(self):
        for path in self.spool.glob("*.json"):
            path.unlink()

    def stops(self):
        return self.podman.made("POST").count(f"/containers/{CID}/stop")

    def deletes(self):
        return self.podman.made("DELETE")


HOUR = 1 / 24


@sync
async def test_running_is_stopped_after_8h_then_removed_after_a_day(lab):
    await lab.day(0)
    assert (await lab.day(3.9 * HOUR))["notices"] == []
    assert (await lab.day(4 * HOUR))["notices"] == ["demo"]
    (notice,) = lab.notices()
    assert notice["project"] == "demo" and notice["source"] == "podman-workbench-mcp"
    assert "IDLE  container web" in notice["body"] and "container_extend" in notice["body"]
    lab.deliver()
    await lab.day(4.25 * HOUR)
    await lab.day(8 * HOUR)
    assert lab.stops() == 0  # four hours after the notice was delivered
    assert (await lab.day(8.3 * HOUR))["stopped"] == ["web"]
    lab.status = "exited"
    await lab.day(8.5 * HOUR)
    assert (await lab.day(12 * HOUR))["notices"] == ["demo"]
    assert "will be DELETED" in lab.notices()[0]["body"]
    lab.deliver()
    await lab.day(12.25 * HOUR)
    await lab.day(23.9 * HOUR)
    assert lab.deletes() == []
    assert (await lab.day(24.3 * HOUR))["deleted"] == ["web"]


@sync
async def test_extend_postpones_the_stop(lab):
    await lab.day(0)
    result = await lab.wb.extend(CID, 24, "long benchmark")
    assert result["reason"] == "long benchmark"
    (entry,) = await lab.wb.list_containers()
    assert entry["extended_until"] == result["extended_until"] and entry["extend_reason"]
    assert (await lab.day(19 * HOUR))["notices"] == []
    assert (await lab.day(20 * HOUR))["notices"] == ["demo"]
    lab.deliver()
    await lab.day(20.25 * HOUR)
    await lab.day(23.9 * HOUR)
    assert lab.stops() == 0
    assert (await lab.day(24.5 * HOUR))["stopped"] == ["web"]


@pytest.mark.parametrize(("hours", "reason"), [(25, "x"), (0, "x"), (1, "  ")])
@sync
async def test_extend_has_limits(lab, hours, reason):
    with pytest.raises(PolicyError):
        await lab.wb.extend(CID, hours, reason)


@sync
async def test_nothing_happens_until_the_notice_is_delivered(lab):
    await lab.day(0)
    await lab.day(1)
    for when in (2, 20, 60):
        await lab.day(when)
    assert lab.stops() == 0 and lab.deletes() == [] and len(lab.notices()) == 1
    lab.deliver()
    await lab.day(60.01)
    assert lab.stops() == 0  # the gap between notice and stop counts from delivery
    await lab.day(60.2)
    assert lab.stops() == 1
    lab.status = "exited"
    await lab.day(100)
    assert lab.deletes() == []  # the removal notice is still waiting


@sync
async def test_a_missing_spool_is_not_a_delivery(lab):
    await lab.day(0)
    await lab.day(1)
    lab.deliver()
    lab.spool.rmdir()
    await lab.day(30)
    assert lab.stops() == 0


@sync
async def test_an_unwritable_spool_blocks_every_step(lab):
    lab.spool.rmdir()
    await lab.day(0)
    for when in (1, 8, 20):
        assert (await lab.day(when))["failed"]
    assert lab.stops() == 0 and lab.deletes() == []


@sync
async def test_a_call_resets_the_clock_and_is_recorded(lab, caplog):
    await lab.day(0)
    await lab.day(4 * HOUR)
    lab.deliver()
    lab.clock.now = START + 6 * 3600
    with caplog.at_level("INFO"):
        await lab.wb.inspect(CID)
    assert "action=container_inspect container=web" in caplog.text
    (entry,) = await lab.wb.list_containers()
    assert entry["last_action"] == "container_inspect" and entry["idle_seconds"] == 0
    await lab.day(9.9 * HOUR)
    assert lab.stops() == 0
    assert (await lab.day(10 * HOUR))["notices"] == ["demo"]


@sync
async def test_listing_is_not_activity(lab):
    await lab.day(0)
    lab.clock.now = START + 3 * 3600
    (entry,) = await lab.wb.list_containers()
    assert entry["idle_seconds"] == 3 * 3600
    assert (await lab.day(4 * HOUR))["notices"] == ["demo"]


@pytest.mark.parametrize(("cpu_seconds", "busy"), [(1, False), (600, True)])
@sync
async def test_cpu_use_is_activity(lab, cpu_seconds, busy):
    await lab.day(0)
    lab.cpu = cpu_seconds * 10**9
    assert bool((await lab.day(4 * HOUR))["notices"]) is not busy


@sync
async def test_keep_protects_from_removal_not_from_stopping(lab):
    await lab.day(0)
    await lab.wb.set_keep(CID)
    await lab.day(4 * HOUR)
    lab.deliver()
    await lab.day(4.25 * HOUR)
    assert (await lab.day(8.5 * HOUR))["stopped"] == ["web"]
    lab.status = "exited"
    assert (await lab.day(29))["notices"] == []
    assert (await lab.day(31))["notices"] == ["demo"]
    assert "KEPT" in lab.notices()[0]["body"]
    lab.deliver()
    assert (await lab.day(40))["notices"] == []
    assert lab.deletes() == []


@sync
async def test_keep_label_and_unmanaged(lab):
    lab.labels["dev.keep"] = "true"
    lab.status = "exited"
    await lab.day(0)
    await lab.day(20)
    assert lab.deletes() == []
    result = await lab.wb.set_keep(CID, False)
    assert result["keep"] and "label" in result["note"]
    lab.labels.clear()
    lab.status = "running"
    lab.deliver()
    for when in (200, 201, 202):
        assert (await lab.day(when))["notices"] == []
    assert lab.stops() == 0 and lab.deletes() == []


@sync
async def test_unused_volume_is_announced_and_deleted_later(lab):
    lab.volumes = [{"Name": "data", "Labels": {"dev.project": "demo"}}]
    lab.podman.on("DELETE", "/volumes/data", "")
    lab.labels.clear()  # only the volume is ours
    lab.status = "exited"
    await lab.day(0)
    assert (await lab.day(4.9))["notices"] == []
    await lab.day(5)
    assert "with its data" in lab.notices()[0]["body"]
    lab.deliver()
    await lab.day(5.1)
    await lab.day(13.9)
    assert lab.deletes() == []
    assert (await lab.day(14.2))["deleted"] == ["volume data"]


@sync
async def test_state_survives_a_restart_and_broken_state_stops_cleanup(lab):
    await lab.day(0)
    lab.wb.store.save()
    again = Workbench(lab.config, lab.wb.client)
    assert again.store.items[f"container:{CID}"]["seen"] == START
    again.store.path.write_text("{")
    broken = Workbench(lab.config, lab.wb.client)
    assert broken.store.broken
    assert await Cleaner(lab.config, broken).run() == {
        "notices": [],
        "stopped": [],
        "deleted": [],
        "failed": [],
    }
    assert broken.store.path.read_text() == "{"


@pytest.mark.parametrize(
    "values",
    [
        {"idle_delete": "12h"},
        {"idle_stop_running": "4h"},
        {"idle_delete_unused": "1d"},
        {"notify_spool": "spool"},
    ],
)
def test_bad_settings_are_refused(root, values):
    with pytest.raises(ValueError):
        Config(project_roots=[str(root)], **values)


@sync
async def test_a_call_while_the_pass_runs_leaves_no_mark(lab):
    await lab.day(0)
    queue = lab.cleaner._send

    def used_meanwhile(lines, now, report):
        lab.wb.store.touch(f"container:{CID}", "container_exec")
        queue(lines, now, report)

    lab.cleaner._send = used_meanwhile
    assert (await lab.day(4 * HOUR))["notices"] == []
    item = lab.wb.store.items[f"container:{CID}"]
    assert "notice" not in item and "stage_at" not in item


@sync
async def test_a_long_list_is_split_so_every_item_is_named(lab):
    lab.labels.clear()
    lab.volumes = [{"Name": f"volume-{n:03}", "Labels": {"dev.project": "demo"}} for n in range(150)]
    await lab.day(0)
    await lab.day(5)
    text = "".join(n["body"] for n in lab.notices())
    assert len(lab.notices()) > 1
    assert all(f"volume volume-{n:03}:" in text for n in range(150))


@sync
async def test_without_statistics_nothing_is_taken_for_idle(lab):
    await lab.day(0)
    lab.stats_error = "boom"
    assert (await lab.day(1))["notices"] == []
    assert lab.stops() == 0


@sync
async def test_another_spool_folder_is_not_a_receipt(lab, tmp_path):
    await lab.day(0)
    await lab.day(1)
    other = tmp_path / "other-spool"
    other.mkdir()
    lab.cleaner.spool.directory = other
    await lab.day(2)
    await lab.day(3)
    assert lab.stops() == 0 and len(list(other.glob("*.json"))) == 1


@sync
async def test_nothing_is_removed_while_something_is_being_created(lab):
    lab.status = "exited"
    await lab.day(0)
    await lab.day(1)
    lab.deliver()
    await lab.day(1.1)
    with lab.wb.working("creating"):
        await lab.day(3)
    assert lab.deletes() == []
    assert (await lab.day(3.1))["deleted"] == ["web"]
    delete = next(c for c in lab.podman.calls if c[0] == "DELETE")
    assert delete[2]["force"] == "false"


@sync
async def test_keep_that_cannot_be_stored_is_an_error(lab):
    lab.wb.store.broken = True
    with pytest.raises(WorkbenchError):
        await lab.wb.set_keep(CID)


@pytest.mark.parametrize(("ports", "busy"), [({"80/tcp": [{"HostPort": "1"}]}, True), ({}, False)])
@sync
async def test_loopback_traffic_counts_for_published_ports(lab, monkeypatch, tmp_path, ports, busy):
    device = tmp_path / "proc" / "7" / "net" / "dev"
    device.parent.mkdir(parents=True)
    monkeypatch.setattr("podman_workbench_mcp.idle.PROC_ROOT", str(tmp_path / "proc"))
    lab.pid, lab.ports = 7, ports
    device.write_text("head\n    lo:     0 0\n  eth0: 0 0\n")
    await lab.day(0)
    device.write_text("head\n    lo: 2000000 1\n  eth0: 0 0\n")
    assert bool((await lab.day(4 * HOUR))["notices"]) is not busy
