"""The portal API against the fake Podman."""

import asyncio

import httpx
import pytest

from podman_workbench_mcp.server import create_server, http_app

ID = "a" * 64
OLD = "2020-01-01T00:00:00Z"


@pytest.fixture
def call(config, wb):
    config.api_enabled = True

    def request(method, path, token=None, host="127.0.0.1:9300", **kwargs):
        async def go():
            app = http_app(config, create_server(config, wb), wb)
            headers = {"Host": host, **kwargs.pop("headers", {})}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://x") as client:
                return await client.request(method, path, headers=headers, **kwargs)

        return asyncio.run(go())

    return request


def listed(labels):
    return {
        "Id": ID,
        "Names": ["c"],
        "State": "running",
        "Created": "2026-01-02T03:04:05.5+01:00",
        "StartedAt": 1767319445,
        "Image": "alpine",
        "Labels": labels,
        "Size": {"rwSize": 42},
        "Ports": [{"host_ip": "192.0.2.1", "host_port": 8000, "container_port": 80, "range": 2}],
    }


def test_containers_including_unassigned(call, podman):
    podman.on("GET", "/containers/json", [listed({"dev.project": "demo"}), listed(None)])
    podman.on("GET", f"/containers/{ID}/json", {"HostConfig": {"Devices": [{"PathOnHost": "/dev/dri/x"}]}})
    first, second = call("GET", "/api/v1/containers").json()["containers"]
    assert (first["project"], second["project"]) == ("demo", None)
    assert first["created"] == "2026-01-02T02:04:05Z" and first["started"] == "2026-01-02T02:04:05Z"
    assert first["gpu"] and first["disk_bytes"] == 42 and first["exit_code"] is None
    assert [p["host_port"] for p in first["ports"]] == [8000, 8001]


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/logs"), ("POST", "/start"), ("POST", "/stop"), ("POST", "/restart"), ("DELETE", "")],
)
def test_unassigned_containers_are_read_only(call, podman, method, path):
    podman.on("GET", "/containers/x/json", {"Id": ID, "Config": {"Labels": {}}})
    response = call(method, f"/api/v1/containers/x{path}")
    assert response.status_code == 403 and response.json()["error"]["code"] == "not_allowed"
    assert podman.made("POST") == podman.made("DELETE") == []


def test_errors_have_one_shape(call, podman):
    for method, path, status, code in (
        ("GET", "/api/v1/containers/gone/logs", 404, "not_found"),
        ("GET", "/api/v1/nothing", 404, "not_found"),
        ("PUT", "/api/v1/info", 405, "method_not_allowed"),
        ("GET", "/api/v1/containers/x/logs?tail=all", 400, "bad_request"),
        ("GET", "/api/v1/containers?project=a%20b", 400, "bad_request"),
        ("GET", "/api/v1/info", 404, "not_found"),
    ):
        response = call(method, path)
        assert (response.status_code, response.json()["error"]["code"]) == (status, code), path


def test_prune_is_a_dry_run_unless_said_otherwise(call, podman):
    item = {"Id": ID, "Names": ["c"], "State": "exited", "Created": OLD, "Labels": {"dev.project": "demo"}}
    podman.on("GET", "/containers/json", [item])
    podman.on("GET", "/networks/json", [])
    url = "/api/v1/projects/demo/prune"
    assert call("POST", url).json()["containers"] == ["c"]
    for body in ({"dry_run": "false"}, {"nope": 1}, [1]):
        assert call("POST", url, json=body).status_code == 400
    assert podman.made("DELETE") == []
    assert call("POST", url, json={"dry_run": False}).json()["dry_run"] is False
    assert podman.made("DELETE") == [f"/containers/{ID[:12]}"]


def test_host_and_origin_checks(call):
    assert call("GET", "/api/v1/info", host="evil.example").status_code == 421
    assert call("GET", "/api/v1/info", headers={"Origin": "http://evil.example"}).status_code == 403


@pytest.mark.parametrize(
    ("auth", "api", "good", "bad"),
    [("", "a", "a", None), ("m", "", "m", None), ("m", "a", "a", "m")],
)
def test_tokens(call, config, podman, auth, api, good, bad):
    config.auth_token, config.api_token = auth, api
    podman.on("GET", "/containers/json", [])
    assert call("GET", "/api/v1/containers", token=bad).status_code == 401
    assert call("GET", "/api/v1/containers", token=good).status_code == 200


def test_off_by_default(config, wb):
    async def go():
        app = http_app(config, create_server(config, wb), wb)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://x") as client:
            return await client.get("/api/v1/containers", headers={"Host": "127.0.0.1:9300"})

    assert asyncio.run(go()).status_code == 404


def test_devices_come_from_the_label(call, podman):
    podman.on("GET", "/containers/json", [listed({"podman-workbench.devices": "/dev/dri"})])
    podman.on("GET", f"/containers/{ID}/json", {"HostConfig": {"Devices": []}})
    (entry,) = call("GET", "/api/v1/containers").json()["containers"]
    assert entry["gpu"] and entry["devices"] == ["/dev/dri"]
