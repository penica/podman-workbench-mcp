"""Stopping the HTTP server soon after the signal, whatever clients have open.

uvicorn waits without limit until every request is answered. So tool calls get a short grace period and are
then answered with an error, the event streams are closed after that, and whatever is left is cancelled.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from contextlib import contextmanager

import uvicorn
from mcp.server.mcpserver.exceptions import ToolError
from sse_starlette.sse import AppStatus

log = logging.getLogger("podman_workbench_mcp")

FLUSH = 0.5  # seconds for the last answers to leave before the event streams are closed
LEFTOVER = 3  # seconds uvicorn waits for any other open request before cancelling it

INTERRUPTED = (
    "the server is stopping and interrupted this call; it may be partly done. Containers it created are "
    "kept (also with remove=true): check their state with container_list, then repeat if needed"
)
REFUSED = "the server is stopping; nothing was done, repeat the call in a moment"


class Calls:
    """The tool calls in flight."""

    def __init__(self):
        self.stopping = False
        self.running: set[asyncio.Task] = set()

    async def run(self, coroutine):
        if self.stopping:
            coroutine.close()
            raise ToolError(REFUSED)
        task = asyncio.ensure_future(coroutine)
        self.running.add(task)
        try:
            return await task  # cancelling the caller cancels the task too
        except asyncio.CancelledError:
            # cancelled by stop() and not by the client: the caller still gets an answer
            if self.stopping and not asyncio.current_task().cancelling():
                raise ToolError(INTERRUPTED) from None
            raise
        finally:
            self.running.discard(task)

    async def stop(self, grace: float) -> None:
        """Refuse new calls, give the running ones 'grace' seconds and then interrupt them."""
        self.stopping = True
        if not self.running:
            return
        log.info("stopping: waiting up to %ss for %d tool call(s)", grace, len(self.running))
        _, pending = await asyncio.wait(set(self.running), timeout=grace)
        if pending:
            log.warning("stopping: interrupting %d tool call(s)", len(pending))
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=1)
        await asyncio.sleep(FLUSH)


class HttpServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, calls: Calls, grace: float):
        config.timeout_graceful_shutdown = LEFTOVER
        super().__init__(config)
        self.calls, self.grace = calls, grace

    async def shutdown(self, sockets=None) -> None:
        for server in self.servers:  # no new connections while calls finish
            server.close()
        if not self.force_exit:
            await self.calls.stop(self.grace)
        AppStatus.should_exit = True  # ends the event streams of 2025-era sessions
        await super().shutdown(sockets)


@contextmanager
def orderly_exit():
    """Around HttpServer.serve().

    The event streams must stay open while calls finish, so sse-starlette may not close them on the signal
    itself. And uvicorn raises the signal again when it is done: the default SIGTERM handler would end the
    process, and asyncio's SIGINT handler would cancel it, before the caller has tidied up.
    """
    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {s: signal.signal(s, lambda *_: None) for s in (signal.SIGTERM, signal.SIGINT)}
    AppStatus.disable_automatic_graceful_drain()
    try:
        yield
    finally:
        AppStatus.enable_automatic_graceful_drain_mode()
        AppStatus.should_exit = False
        for signum, handler in previous.items():
            signal.signal(signum, handler)
