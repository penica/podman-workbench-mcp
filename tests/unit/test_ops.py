import asyncio
import io
import json
import tarfile

import httpx
import pytest

from podman_workbench_mcp.client import PodmanClient, demux
from podman_workbench_mcp.errors import PodmanError, PolicyError

run = asyncio.run
ID = "a" * 64


def container(labels):
    return {"Id": ID, "Config": {"Labels": labels}, "State": {"Status": "running"}, "NetworkSettings": {}}


def test_create_applies_policy(wb, podman, root):
    podman.on("GET", "/images/alpine/exists", status=204, body="")
    podman.on("POST", "/containers/create", {"Id": ID}, 201)
    run(wb.create("demo", "alpine", ports=[{"container": 80}], devices=["/dev/null"]))
    spec = podman.body("POST", "/containers/create")
    project = str(root / "demo")
    assert spec["labels"] == {"dev.project": "demo", "podman-workbench.devices": "/dev/null"}
    assert spec["mounts"][0]["source"] == spec["mounts"][0]["destination"] == spec["work_dir"] == project
    assert spec["portmappings"] == [{"host_ip": "192.0.2.1", "container_port": 80, "protocol": "tcp"}]
    assert spec["resource_limits"]["memory"]["limit"] == 2 * 1024**3
    assert spec["resource_limits"]["cpu"] == {"period": 100000, "quota": 200000}
    assert "privileged" not in spec


def test_create_refuses_before_calling_podman(wb, podman):
    with pytest.raises(PolicyError):
        run(wb.create("demo", "alpine", mounts=[{"source": "/etc", "target": "/x"}]))
    assert podman.calls == []


def test_missing_image_is_pulled_from_a_registry(wb, podman):
    podman.on("POST", "/images/pull", json.dumps({"id": "b" * 64}) + "\n")
    podman.on("POST", "/containers/create", {"Id": ID}, 201)
    run(wb.create("demo", "alpine"))
    pull = next(c for c in podman.calls if c[1] == "/images/pull")
    assert pull[2]["reference"] == "docker://alpine"


def test_unmanaged_objects_are_left_alone(wb, podman):
    podman.on("GET", "/containers/x/json", container({}))
    podman.on("GET", "/volumes/v/json", {"Name": "v", "Labels": {}})
    for call in (wb.remove("x"), wb.logs("x"), wb.action("x", "stop"), wb.remove_volume("v")):
        with pytest.raises(PolicyError):
            run(call)
    assert podman.made("POST") == podman.made("DELETE") == []


def test_volume_with_driver_options_is_refused(wb, podman):
    podman.on("GET", "/volumes/v/json", {"Labels": {"dev.project": "demo"}, "Options": {"device": "/etc"}})
    with pytest.raises(PolicyError):
        run(wb.create("demo", "alpine", volumes={"v": "/v"}))


def test_podman_error_message(wb, podman):
    podman.on("GET", "/version", {"message": "boom"}, 500)
    with pytest.raises(PodmanError, match="boom"):
        run(wb.version())


def test_build_sends_the_context(wb, podman, root):
    (root / "demo" / "Containerfile").write_text("FROM alpine\n")
    podman.on("POST", "/build", json.dumps({"stream": "c" * 64 + "\n"}) + "\n")
    assert run(wb.build("demo", "localhost/t"))["id"] == "c" * 12
    _, _, params, body = podman.calls[-1]
    assert json.loads(params["labels"]) == {"dev.project": "demo"}
    with tarfile.open(fileobj=io.BytesIO(body)) as tar:
        assert "./Containerfile" in tar.getnames()


def test_build_error(wb, podman, root):
    (root / "demo" / "Containerfile").write_text("FROM alpine\n")
    podman.on("POST", "/build", '{"stream":"step"}\n{"error":"no such thing"}\n')
    with pytest.raises(Exception, match="no such thing"):
        run(wb.build("demo", "t"))


def test_prune_by_age(wb, podman):
    def item(name, state, created):
        return {
            "Id": name * 12,
            "Names": [name],
            "State": state,
            "Created": created,
            "Labels": {"dev.project": "demo"},
        }

    podman.on(
        "GET",
        "/containers/json",
        [
            item("o", "exited", "2020-01-01T00:00:00Z"),
            item("r", "running", "2020-01-01T00:00:00Z"),
            item("n", "exited", "2999-01-01T00:00:00Z"),
        ],
    )
    podman.on("GET", "/networks/json", [])
    assert run(wb.prune(older_than="1d", dry_run=True))["containers"] == ["o"]
    assert podman.made("DELETE") == []
    run(wb.prune(older_than="1d"))
    assert podman.made("DELETE") == ["/containers/" + "o" * 12]
    filters = json.loads(podman.calls[0][2]["filters"])
    assert filters == {"label": ["dev.project"]}


def test_demux():
    assert demux(b"\x01\0\0\0\0\0\0\x03hi\n\x02\0\0\0\0\0\0\x02e\n") == "hi\ne\n"
    assert demux(b"plain terminal output") == "plain terminal output"


def test_dependent_containers_are_retried(wb, podman):
    podman.on("DELETE", "/containers/a", [])
    attempts = []

    def answer(request):
        attempts.append(request.url.path[-1])
        first_b = request.url.path.endswith("/b") and attempts.count("b") == 1
        return httpx.Response(409 if first_b else 200, json={"message": "has dependents"})

    wb.client = PodmanClient("/x", httpx.MockTransport(answer))
    removed = run(wb.remove_all([{"id": "b", "name": "b"}, {"id": "a", "name": "a"}]))
    assert removed == ["a", "b"]


def test_netns_error_after_removal_is_not_a_failure(wb, podman):
    message = {"message": "rootless netns: kill network process: permission denied"}
    podman.on("DELETE", "/containers/a", message, 500)
    run(wb.delete_container("a", {}))  # "exists" answers 404: gone
    podman.on("GET", "/containers/a/exists", "", 204)
    with pytest.raises(PodmanError):
        run(wb.delete_container("a", {}))
