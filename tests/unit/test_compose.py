import asyncio
import os

import pytest
import yaml

from podman_workbench_mcp.compose import Compose, escape, interpolate
from podman_workbench_mcp.errors import PolicyError


@pytest.fixture
def compose(wb):
    return Compose(wb)


def rewrite(compose, root, document, env=None):
    (root / "demo" / "compose.yaml").write_text(yaml.safe_dump(document))
    return compose.rewrite("demo", *compose.load("demo", None, env))


def test_rewrite(compose, root):
    project = str(root / "demo")
    document, builds = rewrite(
        compose,
        root,
        {
            "x-anything": 1,
            "services": {
                "web": {
                    "image": "nginx:${TAG:-1}",
                    "ports": ["0.0.0.0:8080:80", "81"],
                    "volumes": ["./data:/data:ro", "cache:/cache"],
                    "x-podman.uidmaps": ["0:0:1"],
                },
                "app": {"build": ".", "command": "echo $$HOME"},
            },
            "volumes": {"cache": None},
        },
    )
    web = document["services"]["web"]
    assert web["image"] == "nginx:1"
    assert web["ports"] == ["192.0.2.1:8080:80/tcp", "192.0.2.1::81/tcp"]
    assert web["volumes"] == [f"{project}:{project}:rw", f"{project}/data:/data:ro", "cache:/cache:rw"]
    assert web["labels"] == {"dev.project": "demo", "podman-workbench.devices": ""}
    assert (web["cpus"], web["mem_limit"], web["pids_limit"]) == (2.0, 2 * 1024**3, 2048)
    assert "x-podman.uidmaps" not in web
    assert builds["app"]["tag"] == "localhost/demo_app:latest"
    assert document["networks"]["default"]["labels"] == {"dev.project": "demo"}
    assert escape(document)["services"]["app"]["command"] == "echo $$HOME"


@pytest.mark.parametrize(
    "service",
    [
        {"privileged": True},
        {"network_mode": "host"},
        {"pid": "host"},
        {"cap_add": ["ALL"]},
        {"security_opt": ["seccomp=unconfined"]},
        {"volumes": ["/etc:/x"]},
        {"volumes": ["../other:/x"]},
        {"volumes": ["${SRC}:/x"]},
        {"volumes": [{"type": "bind", "source": "/", "target": "/x"}]},
        {"volumes": ["undeclared:/x"]},
        {"devices": ["/dev/sda"]},
        {"env_file": "/etc/hostname"},
        {"mem_limit": "1t"},
        {"deploy": {"resources": {"limits": {"cpus": "64"}}}},
        {"extends": {"file": "x", "service": "y"}},
        {"labels": {"dev.project": "other"}},
        {"ports": ["80:80:80:80"]},
        {"build": {"context": "/etc"}},
        {"build": {"context": ".", "ssh": "x"}},
    ],
)
def test_refused(compose, root, service):
    with pytest.raises(PolicyError):
        _, builds = rewrite(compose, root, {"services": {"a": {"image": "i", **service}}}, {"SRC": "/etc"})
        # Build contexts are checked by the build itself.
        for build in builds.values():
            compose.policy.path("demo", build["context"])
            assert "ssh" not in build


@pytest.mark.parametrize(
    "top",
    [
        {"volumes": {"v": {"driver_opts": {"device": "/etc"}}}},
        {"volumes": {"v": {"external": True}}},
        {"networks": {"n": {"external": True}}},
        {"include": ["x"]},
        {"secrets": {}},
    ],
)
def test_refused_top_level(compose, root, top):
    with pytest.raises(PolicyError):
        rewrite(compose, root, {"services": {"a": {"image": "i"}}, **top})


def test_server_environment_is_not_used(compose, root, monkeypatch):
    monkeypatch.setenv("SERVER_SECRET", "s")
    document, _ = rewrite(
        compose,
        root,
        {"services": {"a": {"image": "i", "environment": ["SERVER_SECRET", "B=${SERVER_SECRET}"]}}},
    )
    assert document["services"]["a"]["environment"] == {"B": ""}


def test_interpolation():
    assert interpolate("$A ${B:-b} ${C-c} $$D", {"A": "a", "C": ""}) == "a b  $D"
    for bad in ("${A:?needed}", "${A:-${B}}", "$1"):
        with pytest.raises(PolicyError):
            interpolate(bad, {})


@pytest.mark.parametrize(
    "image", ["--privileged", "-v=/:/x", "dir:/etc", "oci-archive:x.tar", "containers-storage:x", "a b"]
)
def test_unsafe_image_names(compose, root, image):
    with pytest.raises(PolicyError):
        rewrite(compose, root, {"services": {"a": {"image": image}}})


@pytest.mark.parametrize(
    "image",
    [
        "alpine",
        "alpine:3",
        "docker.io/library/alpine:latest",
        "registry.example:5000/a/b:v1",
        "localhost/x_y",
        "a@sha256:" + "0" * 64,
    ],
)
def test_normal_image_names(compose, root, image):
    rewrite(compose, root, {"services": {"a": {"image": image}}})


def test_anonymous_volume(compose, root):
    document, _ = rewrite(compose, root, {"services": {"a": {"image": "i", "volumes": ["/cache"]}}})
    assert document["services"]["a"]["volumes"][1] == "/cache"


def test_stack_of_another_project_is_refused(compose, root, podman):
    (root / "demo" / "compose.yaml").write_text("services: {a: {image: i}}")
    podman.on("GET", "/containers/json", [{"Labels": {"dev.project": "other"}}])
    with pytest.raises(PolicyError, match="belongs to another"):
        asyncio.run(compose.up("demo"))


def test_a_cancelled_call_ends_podman_compose(wb, compose, tmp_path):
    started = tmp_path / "pid"
    command = tmp_path / "compose"
    command.write_text(f"#!/bin/sh\necho $$ > {started}.tmp && mv {started}.tmp {started}\nexec sleep 60\n")
    command.chmod(0o755)
    wb.config.compose_command = str(command)

    async def check():
        running = asyncio.create_task(compose._run("demo", {}, "up"))
        while not started.exists():
            await asyncio.sleep(0.05)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    asyncio.run(check())
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)
