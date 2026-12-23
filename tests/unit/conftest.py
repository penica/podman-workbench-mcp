"""A fake Podman API: answers the calls the server makes and records them."""

import json

import httpx
import pytest

from podman_workbench_mcp.client import PodmanClient
from podman_workbench_mcp.config import Config
from podman_workbench_mcp.ops import Workbench


class FakePodman:
    def __init__(self):
        self.calls: list[tuple[str, str, dict, bytes]] = []
        self.routes: dict[tuple[str, str], tuple[int, object]] = {}

    def on(self, method, path, body=None, status=200):
        self.routes[(method, path)] = (status, body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v5.0.0/libpod")
        params = dict(request.url.params)
        self.calls.append((request.method, path, params, request.read()))
        status, body = self.routes.get((request.method, path), (404, {"message": "no such object"}))
        if isinstance(body, str | bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    def body(self, method, path):
        return next(json.loads(c[3]) for c in self.calls if c[:2] == (method, path))

    def made(self, method):
        return [c[1] for c in self.calls if c[0] == method]


@pytest.fixture
def root(tmp_path):
    (tmp_path / "root" / "demo" / "data").mkdir(parents=True)
    (tmp_path / "root" / "other").mkdir()
    (tmp_path / "outside").mkdir()
    return tmp_path / "root"


@pytest.fixture
def config(root):
    return Config(
        project_roots=[str(root)],
        allowed_devices=["/dev/null"],
        publish_address="192.0.2.1",
        socket="/nonexistent",
        state_dir=str(root.parent / "state"),
    )


@pytest.fixture
def podman():
    return FakePodman()


@pytest.fixture
def wb(config, podman):
    return Workbench(config, PodmanClient(config.socket, httpx.MockTransport(podman)))
