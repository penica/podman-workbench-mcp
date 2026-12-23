"""exec, networks, hardening options, the keep label and build roots."""

import asyncio
import io
import json
import tarfile

import pytest

from podman_workbench_mcp.client import split_streams
from podman_workbench_mcp.compose import Compose, escape
from podman_workbench_mcp.errors import PolicyError
from podman_workbench_mcp.ops import is_gpu

run = asyncio.run
ID = "a" * 64


@pytest.fixture
def builds(tmp_path, config):
    folder = tmp_path / "builds" / "demo"
    folder.mkdir(parents=True)
    config.build_roots = [str(folder.parent)]
    return folder


def frame(stream, data):
    return bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data


def test_build_root_is_read_only_and_per_project(wb, builds):
    path = str(builds)
    assert wb.policy.path("demo", path) == path
    for project, write in (("demo", True), ("other", False)):
        with pytest.raises(PolicyError):
            wb.policy.path(project, path, write=write)


def test_build_context_is_root_owned_and_not_group_writable(wb, podman, builds):
    (builds / "Containerfile").write_text("FROM alpine\n")
    (builds / "program").write_text("x")
    (builds / "program").chmod(0o777)
    podman.on("POST", "/build", "")
    run(wb.build("demo", "t", context=str(builds)))
    with tarfile.open(fileobj=io.BytesIO(podman.calls[-1][3])) as tar:
        member = tar.getmember("./program")
    assert (member.uid, member.gid, member.mode) == (0, 0, 0o755)


def test_hardening_and_fixed_address(wb, podman):
    podman.on("GET", "/networks/n/json", {"labels": {"dev.project": "demo"}})
    podman.on("POST", "/containers/create", {"Id": ID}, 201)
    run(
        wb.create(
            "demo",
            "alpine",
            pull="never",
            networks={"n": "10.0.0.5"},
            init=True,
            read_only=True,
            cap_drop=["all"],
            no_new_privileges=True,
            tmpfs={"/tmp": "size=64m,noexec"},
            log_max_size="2m",
            keep=True,
        )
    )
    spec = podman.body("POST", "/containers/create")
    assert spec["Networks"] == {"n": {"static_ips": ["10.0.0.5"]}}
    assert spec["netns"] == {"nsmode": "bridge"}
    assert spec["init"] and spec["read_only_filesystem"] and spec["no_new_privileges"]
    assert spec["read_write_tmpfs"] is False
    assert spec["mounts"][-1]["options"] == ["size=64m", "noexec"]
    assert spec["log_configuration"]["size"] == 2 * 1024**2
    assert spec["labels"] == {"dev.project": "demo", "dev.keep": "true", "podman-workbench.devices": ""}
    assert podman.made("POST") == ["/containers/create"]  # never pulled


@pytest.mark.parametrize(
    "options",
    [
        {"tmpfs": {"/t": "dev"}},
        {"tmpfs": {"/": ""}},
        {"log_max_size": "1g"},
        {"pull": "x"},
        {"no_network": True, "ports": [{"container": 80}]},
    ],
)
def test_refused_options(wb, podman, options):
    podman.on("GET", "/images/alpine/exists", "", 204)
    with pytest.raises(PolicyError):
        run(wb.create("demo", "alpine", **options))
    assert "/containers/create" not in podman.made("POST")


def test_subnets(wb):
    assert wb.policy.subnet("10.1.2.0/24") == "10.1.2.0/24"
    for bad in ("8.8.8.0/24", "10.0.0.0/8", "10.0.0.1/24", "x"):
        with pytest.raises(PolicyError):
            wb.policy.subnet(bad)


def test_prune_skips_kept_objects(wb, podman):
    keep = {"dev.project": "demo", "dev.keep": "true"}
    old = "2020-01-01T00:00:00Z"
    podman.on(
        "GET",
        "/containers/json",
        [{"Id": ID, "Names": ["c"], "State": "exited", "Created": old, "Labels": keep}],
    )
    podman.on("GET", "/networks/json", [{"name": "n", "created": old, "labels": keep}])
    podman.on("GET", "/volumes/json", [{"Name": "v", "CreatedAt": old, "Labels": keep}])
    podman.on("GET", "/images/json", [{"Id": ID, "Created": 1, "Labels": keep}])
    run(wb.prune(include_running=True, volumes=True, images=True))
    assert podman.made("DELETE") == []


def test_exec_over_a_real_socket(wb, tmp_path):
    """The upgraded connection: stdin is sent and closed, both output streams come back."""
    seen = {}

    async def handle(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0]))
        writer.write(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
        seen["stdin"] = await reader.read()
        writer.write(frame(1, b"out\n") + frame(2, b"err\n"))
        writer.close()

    async def check():
        socket = str(tmp_path / "s")
        server = await asyncio.start_unix_server(handle, socket)
        wb.client.socket = socket
        async with server:
            return await wb.exec("c", ["cat"], stdin="input")

    wb.client.request = fake_request
    assert run(check()) == {"exit_code": 4, "stdout": "out\n", "stderr": "err\n"}
    assert seen["stdin"] == b"input"


async def fake_request(method, path, **kwargs):
    import httpx

    if path == "/containers/c/json":
        return httpx.Response(200, json={"Id": ID, "Config": {"Labels": {"dev.project": "demo"}}})
    if path.endswith("/exec"):
        return httpx.Response(201, json={"Id": "e"})
    return httpx.Response(200, json={"Running": False, "ExitCode": 4})


def test_split_streams():
    assert split_streams(frame(1, b"a") + frame(2, b"b") + frame(1, b"c")) == (b"ac", b"b")


@pytest.mark.parametrize(
    "service",
    [
        {"network_mode": "host"},
        {"security_opt": ["label=disable"]},
        {"pull_policy": "build"},
        {"networks": {"n": {"ipv4_address": "x"}}},
    ],
)
def test_compose_refuses(wb, root, service):
    (root / "demo" / "compose.yaml").write_text(json.dumps({"services": {"a": {"image": "i", **service}}}))
    compose = Compose(wb)
    with pytest.raises(PolicyError):
        compose.rewrite("demo", *compose.load("demo", None, None))


@pytest.mark.parametrize(
    "content",
    [
        "# x \\\nFROM dir:/home/u/x",
        "FROM dir:secret",
        "from oci-archive:secret.tar",
        "FROM --platform=linux/amd64 oci:x",
        "COPY --from=dir:x / /",
        "FROM a\\\n# note\nRUN --network=host id",
    ],
)
def test_disguised_containerfiles(wb, tmp_path, content):
    file = tmp_path / "Containerfile"
    file.write_text(content + "\n")
    with pytest.raises(PolicyError):
        wb.policy.containerfile(str(file), None)


def test_build_argument_with_transport(wb, tmp_path):
    file = tmp_path / "Containerfile"
    file.write_text("ARG B\nFROM $B\n")
    with pytest.raises(PolicyError):
        wb.policy.containerfile(str(file), {"B": "dir:secret"})
    wb.policy.containerfile(str(file), {"B": "docker.io/library/alpine:3"})


@pytest.mark.parametrize("key", ["dev.project${E}", "dev.project=victim"])
def test_label_keys_cannot_forge_labels(wb, root, key):
    document = {"services": {"a": {"image": "i", "labels": {key: "victim"}}}}
    (root / "demo" / "compose.yaml").write_text(json.dumps(document))
    compose = Compose(wb)
    with pytest.raises(PolicyError):
        compose.rewrite("demo", *compose.load("demo", None, None))


def test_keys_are_not_interpolated_by_podman_compose():
    assert escape({"${HOME}": "v"}) == {"$${HOME}": "v"}


def test_foreign_container_with_the_service_name_is_refused(wb, podman, root):
    (root / "demo" / "compose.yaml").write_text("services: {web: {image: i}}")
    podman.on("GET", "/containers/demo_web_1/json", {"Config": {"Labels": {}}})
    with pytest.raises(PolicyError, match="belongs to another"):
        run(Compose(wb).up("demo"))


def test_devices_are_recorded_and_cannot_be_forged(wb, podman, root):
    podman.on("GET", "/images/alpine/exists", "", 204)
    podman.on("POST", "/containers/create", {"Id": ID}, 201)
    run(wb.create("demo", "alpine", devices=["/dev/null"]))
    assert podman.body("POST", "/containers/create")["labels"]["podman-workbench.devices"] == "/dev/null"
    with pytest.raises(PolicyError):
        run(wb.create("demo", "alpine", labels={"podman-workbench.devices": "/dev/dri"}))
    (root / "demo" / "compose.yaml").write_text("services: {a: {image: i, devices: [/dev/null]}}")
    compose = Compose(wb)
    document, _ = compose.rewrite("demo", *compose.load("demo", None, None))
    assert document["services"]["a"]["labels"]["podman-workbench.devices"] == "/dev/null"


def test_cdi_device_is_passed_through_and_shown_as_gpu(wb, podman):
    wb.config.allowed_devices = ["nvidia.com/gpu=all"]
    podman.on("GET", "/images/alpine/exists", "")
    podman.on("POST", "/containers/create", {"Id": ID})
    run(wb.create("demo", "alpine", devices=["nvidia.com/gpu=all"]))
    spec = podman.body("POST", "/containers/create")
    assert spec["devices"] == [{"path": "nvidia.com/gpu=all"}]
    assert spec["labels"]["podman-workbench.devices"] == "nvidia.com/gpu=all"
    assert is_gpu("nvidia.com/gpu=all") and is_gpu("/dev/dri") and not is_gpu("vendor.com/net=0")


def test_cdi_device_in_compose(wb, root):
    wb.config.allowed_devices = ["nvidia.com/gpu=1"]
    compose = Compose(wb)
    data = {"services": {"gpu": {"image": "alpine", "devices": ["nvidia.com/gpu=1"]}}}
    document, _ = compose.rewrite("demo", data, str(root / "demo"), False)
    service = document["services"]["gpu"]
    assert service["devices"] == ["nvidia.com/gpu=1"]
    assert service["labels"]["podman-workbench.devices"] == "nvidia.com/gpu=1"
    with pytest.raises(PolicyError):
        data["services"]["gpu"]["devices"] = ["nvidia.com/gpu=0"]
        compose.rewrite("demo", data, str(root / "demo"), False)


def test_restart_survives_the_network_process_error(wb, podman):
    info = {"Id": ID, "Name": "web", "Config": {"Labels": {"dev.project": "demo"}}}
    podman.on("GET", f"/containers/{ID}/json", info | {"State": {"Status": "running"}})
    error = {"message": "rootless netns: kill network process: permission denied"}
    podman.on("POST", f"/containers/{ID}/restart", error, 500)
    podman.on("POST", f"/containers/{ID}/start", "", 204)
    assert run(wb.action(ID, "restart"))["status"] == "running"
    assert podman.made("POST")[-1] == f"/containers/{ID}/start"
