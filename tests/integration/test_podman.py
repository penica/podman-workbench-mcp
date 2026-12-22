"""Against a real Podman. Run with scripts/integration.sh.

Everything is created for the project PROJECT (so it carries that label) and removed again.
"""

import asyncio
import os
import shutil
from pathlib import Path

import httpx
import pytest

from podman_workbench_mcp.client import PodmanClient
from podman_workbench_mcp.compose import Compose
from podman_workbench_mcp.config import Config, default_socket
from podman_workbench_mcp.errors import PodmanError, PolicyError
from podman_workbench_mcp.ops import Workbench
from podman_workbench_mcp.server import create_server, http_app

if not os.environ.get("PWM_TEST_ROOT"):
    pytest.skip("set PWM_TEST_ROOT to a folder for test projects", allow_module_level=True)

PROJECT = "podman-workbench-mcp-test"
IMAGE = "docker.io/library/alpine:3"
DEVICE = os.environ.get("PWM_TEST_DEVICE", "/dev/dri")
ADDRESS = os.environ.get("PWM_TEST_ADDRESS", "127.0.0.1")


@pytest.fixture(scope="module")
def env():
    root = Path(os.environ["PWM_TEST_ROOT"])
    project = root / PROJECT
    project.mkdir(parents=True, exist_ok=True)
    config = Config(
        project_roots=[str(root)],
        allowed_devices=[DEVICE] if os.path.exists(DEVICE) else [],
        publish_address=ADDRESS,
        socket=default_socket(),
    )
    loop = asyncio.new_event_loop()
    wb = Workbench(config, PodmanClient(config.socket))
    before = {i["id"] for i in loop.run_until_complete(wb.images())}
    yield loop.run_until_complete, wb, project

    async def clean():
        wb.config.keep_label = "pwm.none=none"  # test objects with the keep label go too
        await Compose(wb).down(PROJECT, volumes=True)
        report = await wb.prune(PROJECT, include_running=True, volumes=True, images=True)
        for image in await wb.images():
            if image["id"] not in before:
                try:
                    await wb.remove_image(image["id"])
                except PodmanError as exc:
                    report["skipped"].append(str(exc))
        return report

    print("clean-up:", loop.run_until_complete(clean()))
    loop.run_until_complete(wb.client.close())
    loop.close()
    shutil.rmtree(project)


def test_version(env):
    run, wb, _ = env
    assert run(wb.version())["podman"]


def test_run_with_project_mount_and_limits(env):
    run, wb, project = env
    (project / "in.txt").write_text("from-host\n")
    script = "cat in.txt; echo written > out.txt; cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max"
    result = run(
        wb.run(
            PROJECT,
            IMAGE,
            command=["sh", "-c", script],
            wait=True,
            remove=True,
            memory="64m",
            cpus=0.5,
            pids=100,
        )
    )
    assert result["exit_code"] == 0, result
    assert "from-host" in result["logs"] and str(64 * 1024**2) in result["logs"] and "100" in result["logs"]
    assert (project / "out.txt").read_text() == "written\n"


def test_long_running_container(env):
    run, wb, _ = env
    name = "pwm-test-web"
    server = "echo started; while true; do printf 'HTTP/1.0 200 OK\\r\\n\\r\\nok' | nc -l -p 80; done"
    result = run(
        wb.run(
            PROJECT,
            IMAGE,
            name=name,
            command=["sh", "-c", server],
            ports=[{"container": 80}],
            mount_project=False,
        )
    )
    assert result["status"] == "running"
    binding = result["ports"]["80/tcp"][0]
    assert binding["HostIp"] == ADDRESS

    async def fetch():
        await asyncio.sleep(1)
        reader, writer = await asyncio.open_connection(ADDRESS, int(binding["HostPort"]))
        writer.write(b"GET / HTTP/1.0\r\n\r\n")
        data = await reader.read()
        writer.close()
        return data

    assert b"ok" in run(fetch())
    assert [c["name"] for c in run(wb.list_containers(PROJECT, all=False))] == [name]
    assert "started" in run(wb.logs(name))
    assert run(wb.stats(name))
    assert run(wb.inspect(name))["Name"].strip("/") == name
    assert run(wb.action(name, "stop", 1))["status"] in ("exited", "stopped")
    assert run(wb.action(name, "start"))["status"] == "running"
    assert run(wb.action(name, "restart", 1))["status"] == "running"
    run(wb.remove(name, force=True))


def test_wait_timeout(env):
    run, wb, _ = env
    result = run(wb.run(PROJECT, IMAGE, command=["sleep", "60"], wait=True, timeout=2, remove=True))
    assert result["timed_out"]


def test_device(env):
    run, wb, _ = env
    if not wb.config.allowed_devices:
        pytest.skip("no test device")
    result = run(wb.run(PROJECT, IMAGE, command=["ls", DEVICE], devices=[DEVICE], wait=True, remove=True))
    assert result["exit_code"] == 0 and "renderD" in result["logs"], result


def test_build_volume_network(env):
    run, wb, project = env
    (project / "Containerfile").write_text(f"FROM {IMAGE}\nCOPY in.txt /in.txt\nRUN cat /in.txt\n")
    assert run(wb.build(PROJECT, "localhost/pwm-test:latest"))["id"]
    run(wb.create_volume(PROJECT, "pwm-test-vol"))
    run(wb.create_network(PROJECT, "pwm-test-net"))
    result = run(
        wb.run(
            PROJECT,
            "localhost/pwm-test:latest",
            command=["sh", "-c", "cat /in.txt > /v/x"],
            volumes={"pwm-test-vol": "/v"},
            network="pwm-test-net",
            wait=True,
            remove=True,
        )
    )
    assert result["exit_code"] == 0, result
    assert [v["name"] for v in run(wb.volumes(PROJECT))] == ["pwm-test-vol"]
    report = run(wb.prune(PROJECT, volumes=True, images=True))
    assert report["volumes"] == ["pwm-test-vol"] and report["networks"] == ["pwm-test-net"], report
    assert report["images"], report


def test_compose(env):
    run, wb, project = env
    compose = Compose(wb)
    (project / "Containerfile").write_text(f"FROM {IMAGE}\n")
    (project / "compose.yaml").write_text(f"""
services:
  db:
    image: {IMAGE}
    command: ["sh", "-c", "echo $$HOSTNAME; sleep 60"]
    volumes: ["data:/data"]
    stop_grace_period: 1s
  app:
    build: .
    command: ["sleep", "60"]
    ports: ["80"]
    depends_on: [db]
volumes:
  data: {{}}
""")
    result = run(compose.up(PROJECT))
    containers = result["containers"]
    assert len(containers) == 2 and all(c["state"] == "running" for c in containers), result
    assert all(p["host_ip"] == ADDRESS for c in containers for p in c["ports"])
    info = run(wb.inspect(containers[0]["name"]))
    assert info["HostConfig"]["Memory"] == 2 * 1024**3, info["HostConfig"]
    assert info["HostConfig"]["PidsLimit"] == 2048
    assert len(run(compose.ps(PROJECT))) == 2
    name = containers[0]["name"]
    assert run(wb.action(name, "stop", 1))["status"] != "running"
    assert run(wb.action(name, "start"))["status"] == "running"
    assert run(wb.action(name, "restart", 1))["status"] == "running"
    assert run(wb.logs(containers[1]["name"])) is not None
    down = run(compose.down(PROJECT, volumes=True))
    assert len(down["containers"]) == 2 and down["networks"] and down["volumes"], down
    assert run(compose.ps(PROJECT)) == []


def test_refused_on_real_server(env):
    run, wb, _ = env
    with pytest.raises(PolicyError):
        run(wb.create(PROJECT, IMAGE, mounts=[{"source": "/etc", "target": "/x"}]))
    with pytest.raises(PodmanError):
        run(wb.pull("oci-archive:/etc/hostname"))


def test_exec_top_and_stats(env):
    run, wb, _ = env
    name = "pwm-test-exec"
    run(wb.run(PROJECT, IMAGE, name=name, command=["sleep", "60"], init=True, mount_project=False))
    result = run(wb.exec(name, ["sh", "-c", "cat; echo err >&2; exit 3"], stdin="hello\n"))
    assert result == {"exit_code": 3, "stdout": "hello\n", "stderr": "err\n"}
    assert run(wb.exec(name, ["sh", "-c", "echo $A"], env={"A": "b"}))["stdout"] == "b\n"
    big = "x" * 100_000
    assert run(wb.exec(name, ["wc", "-c"], stdin=big))["stdout"].strip() == "100000"
    assert run(wb.exec(name, ["sleep", "30"], timeout=2))["timed_out"]
    processes = run(wb.top(name))
    assert {"pid", "ppid", "pgid", "sid"} <= set(processes[0])
    assert any("podman-init" in p["command"] for p in processes), processes
    assert run(wb.stats(name))[0]["MemPeak"] > 0
    run(wb.remove(name, force=True))


def test_one_off_with_stdin_and_hardening(env):
    run, wb, _ = env
    script = (
        "cat; id -u; grep -E 'NoNewPrivs|CapBnd' /proc/self/status; ls /sys/class/net; "
        "touch /x 2>/dev/null || echo ro-root; touch /tmp/x && echo tmp-ok; grep ' /tmp ' /proc/mounts"
    )
    result = run(
        wb.run(
            PROJECT,
            IMAGE,
            command=["sh", "-c", script],
            stdin="from-stdin\n",
            wait=True,
            remove=True,
            no_network=True,
            init=True,
            read_only=True,
            cap_drop=["all"],
            no_new_privileges=True,
            user="1000:1000",
            tmpfs={"/tmp": "size=64m,noexec"},
            log_max_size="2m",
            pull="never",
            mount_project=False,
        )
    )
    logs = result["logs"]
    assert result["exit_code"] == 0, result
    for expected in (
        "from-stdin",
        "1000",
        "NoNewPrivs:\t1",
        "CapBnd:\t0000000000000000",
        "ro-root",
        "tmp-ok",
        "noexec",
        "size=65536k",
    ):
        assert expected in logs, (expected, logs)
    assert "eth0" not in logs


def test_fixed_addresses_keep_and_egress_pattern(env):
    """App on an internal network only; a forwarder is the only container with a published port."""
    run, wb, _ = env
    run(wb.create_network(PROJECT, "pwm-test-int", internal=True, subnet="10.89.210.0/24", keep=True))
    run(wb.create_network(PROJECT, "pwm-test-out", subnet="10.89.211.0/24"))
    run(wb.create_volume(PROJECT, "pwm-test-keep", keep=True))
    serve = "while true; do printf 'HTTP/1.0 200 OK\\r\\n\\r\\napp' | nc -l -p 80; done"
    run(
        wb.run(
            PROJECT,
            IMAGE,
            name="pwm-test-app",
            command=["sh", "-c", serve],
            keep=True,
            networks={"pwm-test-int": "10.89.210.10"},
            volumes={"pwm-test-keep": "/data"},
            mount_project=False,
        )
    )
    forward = run(
        wb.run(
            PROJECT,
            IMAGE,
            name="pwm-test-fwd",
            command=["nc", "-lk", "-p", "80", "-e", "nc", "10.89.210.10", "80"],
            init=True,
            ports=[{"container": 80}],
            mount_project=False,
            networks={"pwm-test-out": "", "pwm-test-int": "10.89.210.11"},
        )
    )
    binding = forward["ports"]["80/tcp"][0]

    async def fetch():
        await asyncio.sleep(1)
        reader, writer = await asyncio.open_connection(ADDRESS, int(binding["HostPort"]))
        writer.write(b"GET / HTTP/1.0\r\n\r\n")
        data = await asyncio.wait_for(reader.readuntil(b"app"), 10)  # nc keeps it open
        writer.close()
        return data

    assert b"app" in run(fetch())
    address = run(wb.exec("pwm-test-app", ["ip", "-4", "addr"]))["stdout"]
    assert "10.89.210.10/24" in address
    out = run(wb.exec("pwm-test-app", ["wget", "-qT4", "-O", "/dev/null", "http://1.1.1.1"]))
    assert out["exit_code"] != 0, out

    run(wb.action("pwm-test-app", "stop", 1))
    report = run(wb.prune(PROJECT, include_running=True, volumes=True))
    assert report["containers"] == ["pwm-test-fwd"] and report["volumes"] == [], report
    assert report["networks"] == ["pwm-test-out"], report
    assert run(wb.action("pwm-test-app", "start"))["status"] == "running"
    run(wb.remove("pwm-test-app", force=True))
    run(wb.remove_volume("pwm-test-keep"))
    run(wb.remove_network("pwm-test-int"))


def test_compose_fixed_addresses_and_build_root(env, tmp_path_factory):
    run, wb, project = env
    builds = tmp_path_factory.mktemp("builds")
    folder = builds / PROJECT
    folder.mkdir()
    (folder / "program").write_text("#!/bin/sh\necho program\n")
    (folder / "program").chmod(0o775)
    (folder / "Containerfile").write_text(f"FROM {IMAGE}\nCOPY program /opt/program\n")
    (folder / "compose.yaml").write_text("""
services:
  app:
    build: .
    command: ["sh", "-c", "stat -c '%u %a' /opt/program; sleep 60"]
    init: true
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    stop_grace_period: 1s
    networks: {lab: {ipv4_address: 10.89.212.10}}
networks:
  lab: {internal: true, ipam: {config: [{subnet: 10.89.212.0/24}]}}
""")
    wb.config.build_roots = [str(builds)]
    try:
        compose = Compose(wb)
        result = run(compose.up(PROJECT, file=str(folder / "compose.yaml"), mount_project=False))
        name = result["containers"][0]["name"]
        assert "0 755" in run(wb.logs(name))
        limits = run(wb.inspect(name))["HostConfig"]
        assert limits["MemorySwap"] == limits["Memory"] == 2 * 1024**3, limits
        assert "10.89.212.10/24" in run(wb.exec(name, ["ip", "-4", "addr"]))["stdout"]
        with pytest.raises(PolicyError):
            run(wb.create(PROJECT, IMAGE, mounts=[{"source": str(folder), "target": "/x"}]))
        run(compose.down(PROJECT))
    finally:
        wb.config.build_roots = []


def test_portal_api(env):
    run, wb, _ = env
    wb.config.api_enabled = True
    app = http_app(wb.config, create_server(wb.config, wb), wb)
    devices = [DEVICE] if wb.config.allowed_devices else []
    name = "pwm-test-portal"
    run(
        wb.run(
            PROJECT,
            IMAGE,
            name=name,
            command=["sh", "-c", "echo hello; exec sleep 60"],
            init=True,
            ports=[{"container": 80}],
            devices=devices,
            mount_project=False,
        )
    )

    async def call(method, path, **kwargs):
        transport = httpx.ASGITransport(app)
        base = f"http://127.0.0.1:{wb.config.port}"
        async with httpx.AsyncClient(transport=transport, base_url=base, timeout=60) as client:
            response = await client.request(method, "/api/v1" + path, **kwargs)
            assert response.status_code == 200, response.text
            return response.json()

    assert run(call("GET", "/info"))["podman_version"]
    (entry,) = run(call("GET", f"/containers?project={PROJECT}"))["containers"]
    assert entry["name"] == name and entry["state"] == "running" and entry["project"] == PROJECT, entry
    assert entry["created"].endswith("Z") and entry["started"].endswith("Z"), entry
    assert entry["ports"][0]["host_ip"] == ADDRESS and entry["ports"][0]["container_port"] == 80
    assert isinstance(entry["disk_bytes"], int), entry
    assert entry["gpu"] is bool(devices), entry
    ident = entry["id"]
    assert "hello" in run(call("GET", f"/containers/{ident}/logs?tail=5"))["logs"]
    assert run(call("POST", f"/containers/{ident}/stop?timeout=1"))["state"] != "running"
    assert run(call("POST", f"/containers/{ident}/start"))["state"] == "running"
    assert run(call("POST", f"/containers/{ident}/restart?timeout=1"))["state"] == "running"
    plan = run(call("POST", f"/projects/{PROJECT}/prune", json={"include_running": True}))
    assert plan["dry_run"] and plan["containers"] == [name], plan
    assert run(call("DELETE", f"/containers/{ident}?force=true"))["removed"] == ident
    assert run(call("GET", f"/containers?project={PROJECT}"))["containers"] == []
