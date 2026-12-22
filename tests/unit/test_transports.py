"""Start the real command and talk to it with the MCP client, over stdio and Streamable HTTP."""

import asyncio
import os
import socket
import subprocess
import sys
import time

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from podman_workbench_mcp import __version__

COMMAND = ["-m", "podman_workbench_mcp"]


async def check(read, write):
    async with ClientSession(read, write) as session:
        info = await session.initialize()
        assert info.server_info.version == __version__
        assert len((await session.list_tools()).tools) == 27
        refused = await session.call_tool("container_run", {"project": "missing", "image": "alpine"})
        assert refused.is_error and "no project folder" in refused.content[0].text


def test_stdio(root):
    env = {**os.environ, "PWM_PROJECT_ROOTS": str(root), "PWM_SOCKET": "/nonexistent"}
    params = StdioServerParameters(command=sys.executable, args=COMMAND, env=env)

    async def run():
        async with stdio_client(params) as streams:
            await check(*streams[:2])

    asyncio.run(run())


def test_http(root):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "PWM_PROJECT_ROOTS": str(root), "PWM_SOCKET": "/nonexistent"}
    env["PWM_API_ENABLED"] = "true"
    args = [sys.executable, *COMMAND, "--transport", "http", "--port", str(port)]
    process = subprocess.Popen(args, env=env, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        for _ in range(100):
            try:
                httpx.get(url, timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.1)

        async def run():
            async with streamable_http_client(url) as streams:
                await check(*streams[:2])

        asyncio.run(run())
        api = httpx.get(f"http://127.0.0.1:{port}/api/v1/containers")
        assert (api.status_code, api.json()["error"]["code"]) == (502, "podman_error")
        assert httpx.post(url, headers={"Host": "evil.example"}, json={}).status_code == 421
        assert httpx.post(url, headers={"Origin": "http://evil.example"}, json={}).status_code == 403
    finally:
        process.terminate()
        process.wait(10)
