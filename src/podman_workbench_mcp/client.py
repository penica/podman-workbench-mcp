"""Small client for the Podman (libpod) REST API on a Unix socket."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from .errors import PodmanError

API = "/v5.0.0/libpod"


def segment(name: str) -> str:
    """Quote a name for use as one URL path segment."""
    if name in ("", ".", ".."):
        raise PodmanError(f"invalid name: {name!r}")
    return quote(name, safe="")


def split_streams(data: bytes) -> tuple[bytes, bytes]:
    """Split an attach stream (8-byte frame headers) into stdout and stderr."""
    streams: tuple[list, list] = ([], [])
    pos = 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos + 4 : pos + 8], "big")
        streams[data[pos] == 2].append(data[pos + 8 : pos + 8 + size])
        pos += 8 + size
    return b"".join(streams[0]), b"".join(streams[1])


def demux(data: bytes) -> str:
    """Decode a container log stream (8-byte frame headers, or raw text for TTY containers)."""
    chunks, pos = [], 0
    while pos + 8 <= len(data):
        header = data[pos : pos + 8]
        if header[0] not in (0, 1, 2) or header[1:4] != b"\0\0\0":
            return data.decode(errors="replace")
        size = int.from_bytes(header[4:], "big")
        chunks.append(data[pos + 8 : pos + 8 + size])
        pos += 8 + size
    if not chunks:
        return data.decode(errors="replace")
    return b"".join(chunks).decode(errors="replace")


async def pump(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, stdin: bytes | None, limit: int
) -> bytes:
    """Send stdin, close that direction, and collect the output (at most about 'limit' bytes)."""

    async def send() -> None:
        try:
            if stdin:
                writer.write(stdin)
                await writer.drain()
            writer.write_eof()
        except (OSError, RuntimeError):
            pass  # the process ended without reading its input

    sender = asyncio.create_task(send())
    output = bytearray()
    try:
        while chunk := await reader.read(65536):
            if len(output) < limit:
                output += chunk
        await sender
    finally:
        sender.cancel()
        writer.close()
    return bytes(output)


class PodmanClient:
    def __init__(self, socket: str, transport: httpx.AsyncBaseTransport | None = None):
        self.socket = socket
        self._http = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(uds=socket),
            base_url="http://podman",
            timeout=httpx.Timeout(120.0),
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        content: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = 120.0,
        ok: tuple[int, ...] = (),
    ) -> httpx.Response:
        try:
            response = await self._http.request(
                method,
                API + path,
                params=params,
                json=body,
                content=content,
                headers=headers,
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise PodmanError(f"Podman did not answer in time ({method} {path})") from exc
        except httpx.HTTPError as exc:
            raise PodmanError(f"cannot talk to Podman at {self.socket}: {exc}") from exc
        if response.status_code >= 400 and response.status_code not in ok:
            try:
                data = response.json()
                message = data.get("cause") or data.get("message") or response.text
                if data.get("message") and data["message"] != message:
                    message = data["message"]
            except (json.JSONDecodeError, AttributeError):
                message = response.text
            raise PodmanError(f"Podman: {message.strip()}", response.status_code)
        return response

    async def upgrade(
        self, path: str, *, params: dict | None = None, body: Any = None
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """POST that turns the connection into a two-way stream (attach, exec), which httpx cannot do."""
        payload = b"" if body is None else json.dumps(body).encode()
        query = f"?{urlencode(params)}" if params else ""
        head = (
            f"POST {API}{path}{query} HTTP/1.1\r\nHost: podman\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n"
        )
        try:
            reader, writer = await asyncio.open_unix_connection(self.socket)
            writer.write(head.encode() + payload)
            await writer.drain()
            answer = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 60)
        except (OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
            raise PodmanError(f"cannot talk to Podman at {self.socket}: {exc}") from exc
        status = int(answer.split()[1])
        if status not in (101, 200):
            detail = (await reader.read(2000)).decode(errors="replace")
            writer.close()
            raise PodmanError(f"Podman: {detail.strip()}", status)
        return reader, writer

    async def get(self, path: str, **kwargs) -> Any:
        return (await self.request("GET", path, **kwargs)).json()
