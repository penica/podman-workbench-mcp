import asyncio

import httpx

from podman_workbench_mcp import __version__
from podman_workbench_mcp.server import BearerAuth, create_server, security_settings


def test_all_tools_are_registered(config, wb):
    tools = {t.name for t in asyncio.run(create_server(config, wb).list_tools())}
    assert len(tools) == 29
    assert {"version", "container_run", "image_build", "compose_up", "prune"} <= tools


def test_version_tool(config, wb, podman):
    podman.on("GET", "/version", {"Version": "5.7.0", "APIVersion": "5.7.0"})
    result = asyncio.run(create_server(config, wb).call_tool("version", {}))
    assert __version__ in str(result)


def test_allowed_hosts(config):
    config.host = "0.0.0.0"
    assert security_settings(config).allowed_hosts == ["127.0.0.1:9300", "192.0.2.1:9300", "localhost:9300"]


def test_bearer_auth():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def check():
        transport = httpx.ASGITransport(BearerAuth(app, "t"))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            assert (await client.get("/")).status_code == 401
            ok = await client.get("/", headers={"Authorization": "Bearer t"})
            assert ok.status_code == 200

    asyncio.run(check())
