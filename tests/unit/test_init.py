"""Which containers get an init when the caller says nothing about it."""

import asyncio
import json

import httpx
import pytest

from podman_workbench_mcp.client import PodmanClient
from podman_workbench_mcp.compose import Compose
from podman_workbench_mcp.errors import PodmanError
from podman_workbench_mcp.ops import WITHOUT_INIT, Workbench

ID = "c" * 64
MISSING = {"cause": 'lookup init binary: exec: "catatonit": executable file not found in $PATH'}


def image(podman, entrypoint=None, cmd=("sleep", "1")):
    podman.on("GET", "/images/alpine/exists", "", 204)
    podman.on("GET", "/images/alpine/json", {"Config": {"Entrypoint": entrypoint, "Cmd": list(cmd or [])}})
    podman.on("POST", "/containers/create", {"Id": ID}, 201)


def create(wb, **options):
    result = asyncio.run(wb.create("demo", "alpine", **options))
    return result, wb_spec(wb)


def wb_spec(wb):
    fake = wb.client._http._transport.handler
    return json.loads([c[3] for c in fake.calls if c[:2] == ("POST", "/containers/create")][-1])


def test_init_is_the_default(wb, podman):
    image(podman)
    result, spec = create(wb)
    assert result["init"] is True and spec["init"] is True and result["warnings"] == []


@pytest.mark.parametrize(
    "entrypoint,cmd",
    [
        (["/init"], None),  # s6-overlay
        (None, ["/sbin/init"]),
        (None, ["/usr/lib/systemd/systemd"]),
        (["/usr/bin/tini", "--"], ["sleep", "1"]),
        (["dumb-init"], ["sleep", "1"]),
        (["/sbin/my_init"], None),
    ],
)
def test_an_image_with_its_own_init_gets_none(wb, podman, entrypoint, cmd):
    image(podman, entrypoint, cmd)
    result, spec = create(wb)
    assert result["init"] is False and "init" not in spec


def test_what_the_caller_runs_counts_not_the_image(wb, podman):
    image(podman, None, ["/sbin/init"])
    assert create(wb, command=["sleep", "1"])[0]["init"] is True
    image(podman, ["/init"], None)
    assert create(wb, entrypoint=["/bin/sh"])[0]["init"] is True
    image(podman)
    assert create(wb, command=["/sbin/init"])[0]["init"] is False


@pytest.mark.parametrize("asked,entrypoint", [(True, ["/init"]), (False, None)])
def test_the_caller_decides(wb, podman, asked, entrypoint):
    image(podman, entrypoint)
    result, spec = create(wb, init=asked)
    assert result["init"] is asked and spec.get("init", False) is asked


def test_the_default_can_be_turned_off(wb, podman):
    image(podman)
    wb.config.default_init = False
    assert create(wb)[0]["init"] is False


def test_an_image_pulled_first_is_still_looked_at(config):
    calls = []

    def answer(request):
        path = request.url.path.removeprefix("/v5.0.0/libpod")
        calls.append(path)
        if path.endswith("/exists"):
            return httpx.Response(404, json={})
        if path == "/images/pull":
            return httpx.Response(200, content=b'{"id": "x"}\n')
        if path == "/images/alpine/json":
            assert "/images/pull" in calls
            return httpx.Response(200, json={"Config": {"Entrypoint": ["/init"]}})
        return httpx.Response(201, json={"Id": ID})

    wb = Workbench(config, PodmanClient(config.socket, httpx.MockTransport(answer)))
    assert asyncio.run(wb.create("demo", "alpine"))["init"] is False


def without_binary(config):
    """A host without catatonit: creating a container with init fails."""
    specs = []

    def answer(request):
        path = request.url.path.removeprefix("/v5.0.0/libpod")
        if path.endswith("/exists"):
            return httpx.Response(204)
        if path == "/images/alpine/json":
            return httpx.Response(200, json={"Config": {"Cmd": ["sh"]}})
        if request.method == "GET":
            return httpx.Response(404, json={"message": "no such container"})
        specs.append(json.loads(request.read()))
        if specs[-1].get("init"):
            return httpx.Response(500, json=MISSING)
        return httpx.Response(201, json={"Id": ID})

    return Workbench(config, PodmanClient(config.socket, httpx.MockTransport(answer))), specs


def test_a_host_without_an_init_program(config):
    wb, specs = without_binary(config)
    result = asyncio.run(wb.create("demo", "alpine"))
    assert result["init"] is False and result["warnings"] == [WITHOUT_INIT]
    assert [s.get("init") for s in specs] == [True, None]
    with pytest.raises(PodmanError, match="catatonit"):  # asked for: not silently dropped
        asyncio.run(wb.create("demo", "alpine", init=True))


def test_compose_on_a_host_without_an_init_program(config):
    wb, _ = without_binary(config)
    document = {"services": {"a": {"image": "alpine"}}}
    assert asyncio.run(Compose(wb)._add_init("demo", document)) == [WITHOUT_INIT]
    assert "init" not in document["services"]["a"]


def test_compose_services(wb, podman):
    image(podman)
    podman.on("DELETE", f"/containers/{ID}", [])
    document = {
        "services": {
            "plain": {"image": "alpine"},
            "off": {"image": "alpine", "init": False},
            "own": {"image": "alpine", "command": "/sbin/init --quiet"},
        }
    }
    assert asyncio.run(Compose(wb)._add_init("demo", document)) == []
    services = document["services"]
    assert services["plain"]["init"] is True and services["off"]["init"] is False
    assert "init" not in services["own"]
    assert podman.made("DELETE") == [f"/containers/{ID}"]  # the probe is gone
