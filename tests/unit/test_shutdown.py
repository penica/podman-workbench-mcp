"""SIGTERM while clients hold streams open and calls are in flight: the real command, a silent Podman."""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time

import httpx
import pytest
from mcp import Client, ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client

LIMIT = 10  # seconds a stop may take


@pytest.fixture
def silent_podman():
    """A socket that accepts and never answers, so every call to Podman stays in flight."""
    with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX) as server:
        path = os.path.join(folder, "s")
        server.bind(path)
        server.listen(64)
        yield path


@pytest.fixture
def server(root, silent_podman):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PWM_PROJECT_ROOTS": str(root),
        "PWM_SOCKET": silent_podman,
        "PWM_SHUTDOWN_GRACE": "1s",
        "PWM_IDLE_CLEANUP": "true",  # its first pass hangs on Podman as well
        "PWM_STATE_DIR": str(root.parent / "state"),
    }
    args = [sys.executable, "-m", "podman_workbench_mcp", "--transport", "http", "--port", str(port)]
    process = subprocess.Popen(args, env=env, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        for _ in range(100):
            try:
                httpx.get(url, timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.1)
        yield process, url
    finally:
        process.kill()
        process.wait(10)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_stop_with_clients_connected_and_calls_in_flight(server, signum):
    process, url = server

    async def newest():
        async with Client(url) as client:
            return await client.call_tool("version", {})

    async def with_session():
        async with streamable_http_client(url) as streams, ClientSession(*streams[:2]) as session:
            await session.initialize()
            return await session.call_tool("version", {})

    async def listen():
        # an open listen stream held the stop until the process was killed
        async with Client(url) as client:
            assert not client.server_capabilities.tools.list_changed
            with pytest.raises(MCPError, match="Method not found"):
                async with client.listen(tools_list_changed=True):
                    pass

    async def run():
        calls = [asyncio.create_task(c()) for c in (newest, with_session)]
        await asyncio.wait_for(listen(), LIMIT)
        await asyncio.sleep(2)
        assert not any(c.done() for c in calls)
        started = time.monotonic()
        process.send_signal(signum)
        results = await asyncio.wait_for(asyncio.gather(*calls), LIMIT)
        code = await asyncio.to_thread(process.wait, LIMIT)
        assert time.monotonic() - started < LIMIT
        return code, results

    code, results = asyncio.run(run())
    assert code == 0  # the server came to its own end, after tidying up
    for result in results:
        assert result.is_error and "server is stopping and interrupted" in result.content[0].text


def test_calls_finish_within_the_grace_or_are_refused():
    from podman_workbench_mcp.shutdown import Calls

    async def check():
        calls = Calls()

        async def quick():
            await asyncio.sleep(0.1)
            return "done"

        running = asyncio.create_task(calls.run(quick()))
        await asyncio.sleep(0)
        await calls.stop(5)
        assert await running == "done"
        with pytest.raises(Exception, match="nothing was done"):
            await calls.run(quick())

    asyncio.run(check())


def test_a_call_cancelled_by_its_client_stays_cancelled():
    from podman_workbench_mcp.shutdown import Calls

    async def check():
        calls = Calls()
        running = asyncio.create_task(calls.run(asyncio.sleep(60)))
        await asyncio.sleep(0)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert not calls.running

    asyncio.run(check())
