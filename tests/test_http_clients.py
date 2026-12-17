"""Loopback CONNECT failures exercise the actual HTTPX and httpcore pools."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field

import httpx
import pytest

from shadow_mdc.api import _http_client
from shadow_mdc.config import Settings
from shadow_mdc.http_clients import ExternalAsyncClient, ExternalClient

BROKEN = "https://broken.example.com/"
HEALTHY = "http://healthy.example.com/"


@dataclass
class LocalProxy:
    url: str = ""
    tunnels: int = 0
    forwarded: int = 0
    handshake: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            if headers.startswith(b"CONNECT "):
                self.tunnels += 1
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await reader.read(4096)
                if headers.startswith(b"CONNECT stalled.example.com:"):
                    self.handshake.set()
                    await reader.read()
                    self.closed.set()
                # Drop the tunnel after the TLS ClientHello.
                return
            self.forwarded += 1
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()


@pytest.fixture
async def proxy() -> AsyncIterator[LocalProxy]:
    local = LocalProxy()
    async with await asyncio.start_server(local.serve, "127.0.0.1", 0) as server:
        local.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        yield local


@pytest.mark.parametrize("capacity", [1, 8])
async def test_service_pool_recovers_after_more_failures_than_slots(proxy: LocalProxy, capacity: int) -> None:
    async with _http_client(Settings(proxy_url=proxy.url), max_connections=capacity) as client:
        for _ in range(capacity + 2):
            with pytest.raises(httpx.ConnectError):
                await client.get(BROKEN, timeout=1)
        assert (await client.get(HEALTHY, timeout=1)).text == "ok"
    assert proxy.tunnels == capacity + 2
    assert proxy.forwarded == 1


async def test_synchronous_proxy_pool_recovers(proxy: LocalProxy) -> None:
    def exercise() -> None:
        with ExternalClient(proxy=proxy.url, limits=httpx.Limits(max_connections=1), timeout=1) as client:
            for _ in range(3):
                with pytest.raises(httpx.ConnectError):
                    client.get(BROKEN)
            assert client.get(HEALTHY).text == "ok"

    await asyncio.to_thread(exercise)
    assert proxy.tunnels == 3 and proxy.forwarded == 1


async def test_cancelled_handshake_releases_slot_for_queued_request(proxy: LocalProxy) -> None:
    async with ExternalAsyncClient(proxy=proxy.url, limits=httpx.Limits(max_connections=1)) as client:
        hanging = asyncio.create_task(client.get("https://stalled.example.com/"))
        await asyncio.wait_for(proxy.handshake.wait(), timeout=2)
        with pytest.raises(httpx.PoolTimeout):
            await client.get(HEALTHY, timeout=httpx.Timeout(1, pool=0.05))
        waiting = asyncio.create_task(client.get(HEALTHY, timeout=2))
        await asyncio.sleep(0)
        hanging.cancel()
        with pytest.raises(asyncio.CancelledError):
            await hanging
        assert (await waiting).text == "ok"
        await asyncio.wait_for(proxy.closed.wait(), timeout=2)
    assert proxy.forwarded == proxy.tunnels == 1


async def test_handshake_timeout_does_not_block_the_next_request(proxy: LocalProxy) -> None:
    async with ExternalAsyncClient(proxy=proxy.url, limits=httpx.Limits(max_connections=1)) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.get("https://stalled.example.com/", timeout=httpx.Timeout(2, connect=0.3))
        assert (await client.get(HEALTHY, timeout=1)).text == "ok"
        await asyncio.wait_for(proxy.closed.wait(), timeout=2)
    assert proxy.forwarded == proxy.tunnels == 1


async def test_failed_tunnel_leaves_another_stream_open(proxy: LocalProxy) -> None:
    async with (
        ExternalAsyncClient(proxy=proxy.url, limits=httpx.Limits(max_connections=2)) as client,
        client.stream("GET", HEALTHY) as active,
    ):
        for _ in range(3):
            with pytest.raises(httpx.ConnectError):
                await client.get(BROKEN, timeout=1)
        assert (await client.get(HEALTHY, timeout=1)).text == "ok"
        assert await active.aread() == b"ok"
    assert proxy.tunnels == 3 and proxy.forwarded == 2
