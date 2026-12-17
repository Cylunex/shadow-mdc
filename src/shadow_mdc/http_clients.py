"""HTTPX clients that retire failed CONNECT tunnels without resetting the pool.

httpcore 1.0.9 can leave the proxy's HTTP/1.1 connection ACTIVE after a
successful CONNECT followed by a failed TLS handshake. It is neither reusable
nor expired. Mark just that tunnel expired before the pool's exception handler
assigns queued requests and closes expired connections.
"""

from __future__ import annotations

import ssl
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpcore
import httpx
from httpx._config import DEFAULT_LIMITS
from httpx._types import CertTypes


class _Tunnel[Connection: (httpcore.ConnectionInterface, httpcore.AsyncConnectionInterface)]:
    def __init__(self, connection: Connection) -> None:
        self.connection: Connection = connection
        self._established = False
        self._failed = False

    @contextmanager
    def _opening(self) -> Iterator[None]:
        if self._established:
            yield
            return
        try:
            yield
            self._established = True
        finally:
            # Includes cancellation. The pool handles disposal under its own
            # cancellation shield. Do not replay the caller's request.
            self._failed = not self._established

    def has_expired(self) -> bool:
        return self._failed or self.connection.has_expired()

    def is_available(self) -> bool:
        return not self._failed and self.connection.is_available()

    def is_closed(self) -> bool:
        return self.connection.is_closed()

    def is_idle(self) -> bool:
        return self.connection.is_idle()

    def info(self) -> str:
        return self.connection.info()

    def can_handle_request(self, origin: httpcore.Origin) -> bool:
        return self.connection.can_handle_request(origin)


class _SyncTunnel(_Tunnel[httpcore.ConnectionInterface], httpcore.ConnectionInterface):
    def handle_request(self, request: httpcore.Request) -> httpcore.Response:
        with self._opening():
            return self.connection.handle_request(request)

    def close(self) -> None:
        self.connection.close()


class _AsyncTunnel(_Tunnel[httpcore.AsyncConnectionInterface], httpcore.AsyncConnectionInterface):
    async def handle_async_request(self, request: httpcore.Request) -> httpcore.Response:
        with self._opening():
            return await self.connection.handle_async_request(request)

    async def aclose(self) -> None:
        await self.connection.aclose()


# Keep HTTPX's configured connection factory (TLS, authentication, proxy headers).
# Only the outer pool leases connections. The original factory never opens its
# own pool entries. HTTPX 0.28 exposes the factory through the transport's _pool.
class _SyncPool(httpcore.ConnectionPool):
    def __init__(
        self, factory: Callable[[httpcore.Origin], httpcore.ConnectionInterface], limits: httpx.Limits
    ) -> None:
        super().__init__(
            max_connections=limits.max_connections, max_keepalive_connections=limits.max_keepalive_connections
        )
        self._factory = factory

    def create_connection(self, origin: httpcore.Origin) -> httpcore.ConnectionInterface:
        connection = self._factory(origin)
        return _SyncTunnel(connection) if origin.scheme == b"https" else connection


class _AsyncPool(httpcore.AsyncConnectionPool):
    def __init__(
        self, factory: Callable[[httpcore.Origin], httpcore.AsyncConnectionInterface], limits: httpx.Limits
    ) -> None:
        super().__init__(
            max_connections=limits.max_connections, max_keepalive_connections=limits.max_keepalive_connections
        )
        self._factory = factory

    def create_connection(self, origin: httpcore.Origin) -> httpcore.AsyncConnectionInterface:
        connection = self._factory(origin)
        return _AsyncTunnel(connection) if origin.scheme == b"https" else connection


class ExternalClient(httpx.Client):
    def _init_proxy_transport(
        self,
        proxy: httpx.Proxy,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits = DEFAULT_LIMITS,
    ) -> httpx.BaseTransport:
        transport = super()._init_proxy_transport(proxy, verify, cert, trust_env, http1, http2, limits)
        if isinstance(transport, httpx.HTTPTransport) and isinstance(transport._pool, httpcore.HTTPProxy):
            transport._pool = _SyncPool(transport._pool.create_connection, limits)
        return transport


class ExternalAsyncClient(httpx.AsyncClient):
    def _init_proxy_transport(
        self,
        proxy: httpx.Proxy,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits = DEFAULT_LIMITS,
    ) -> httpx.AsyncBaseTransport:
        transport = super()._init_proxy_transport(proxy, verify, cert, trust_env, http1, http2, limits)
        if isinstance(transport, httpx.AsyncHTTPTransport) and isinstance(
            transport._pool, httpcore.AsyncHTTPProxy
        ):
            transport._pool = _AsyncPool(transport._pool.create_connection, limits)
        return transport
