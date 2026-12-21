"""Reverse-proxy tube swipefeed APIs under ``/api/swipe/*``.

The Node sidecar (``services/swipefeed``) owns listing, resolve, circuit breaker,
and media byte proxy (HLS/stream/png-hls). FastAPI only forwards so the SPA and
nginx ``/mdc/`` OIDC edge stay one product — no separate public swipefeed app.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urljoin

import httpx
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .config import Settings

logger = logging.getLogger(__name__)

# Hop-by-hop / framing headers we must not blindly copy.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


def create_swipe_proxy_router(settings: Settings) -> APIRouter:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        timeout = httpx.Timeout(settings.swipe_proxy_timeout_seconds, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            app.state.swipe_http = client
            yield

    router = APIRouter(prefix="/api/swipe", tags=["swipe"], lifespan=lifespan)

    @router.get("/health")
    async def swipe_health(request: Request) -> JSONResponse:
        upstream = (settings.swipe_upstream_url or "").rstrip("/")
        if not upstream:
            return JSONResponse(
                {"ok": False, "upstream": None, "error": "swipe_upstream_url unset"},
                status_code=503,
            )
        try:
            client: httpx.AsyncClient = request.app.state.swipe_http
            probe = httpx.Request("GET", f"{upstream}/api/sites",
                                  extensions={"timeout": httpx.Timeout(5.0).as_dict()})
            resp = await client.send(probe)
            return JSONResponse(
                {
                    "ok": resp.status_code < 500,
                    "upstream": upstream,
                    "status": resp.status_code,
                },
                status_code=200 if resp.status_code < 500 else 503,
            )
        except httpx.RequestError as exc:
            return JSONResponse(
                {"ok": False, "upstream": upstream, "error": str(exc)},
                status_code=503,
            )

    async def proxy(path: str, request: Request) -> Response:
        upstream = (settings.swipe_upstream_url or "").rstrip("/")
        if not upstream:
            return JSONResponse(
                {"error": "tube swipe sidecar not configured (SHADOW_MDC_SWIPE_UPSTREAM_URL)"},
                status_code=503,
            )

        # Map /api/swipe/<rest> → sidecar /api/<rest>
        # Also accept /api/swipe/api/<rest> (legacy SWIPEFEED_BASE style) → /api/<rest>
        rest = path.lstrip("/")
        if any(segment in (".", "..") for segment in rest.replace("\\", "/").split("/")):
            # urljoin would resolve dot segments and escape the sidecar /api namespace.
            return JSONResponse({"error": "invalid swipe path"}, status_code=400)
        target_path = f"/{rest}" if rest.startswith("api/") else f"/api/{rest or 'sites'}"
        query = request.url.query
        url = urljoin(upstream + "/", target_path.lstrip("/"))
        if query:
            url = f"{url}?{query}"

        headers = _forward_request_headers(request.headers)
        body = await request.body()
        client: httpx.AsyncClient = request.app.state.swipe_http
        try:
            # A raw request uses the pool without applying any stored upstream cookies.
            req = httpx.Request(
                request.method,
                url,
                headers=headers,
                content=body if body else None,
            )
            upstream_resp = await client.send(req, stream=True)
        except httpx.RequestError as exc:
            logger.warning("swipe upstream error %s %s: %s", request.method, url, exc)
            return JSONResponse({"error": f"swipe upstream unreachable: {exc}"}, status_code=502)

        resp_headers = _forward_response_headers(upstream_resp.headers)
        media_type = upstream_resp.headers.get("content-type")

        async def stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream_resp.aiter_raw():
                    yield chunk
            finally:
                await upstream_resp.aclose()

        return StreamingResponse(
            stream(),
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=media_type,
        )

    # Separate operations keep generated clients from conflating different HTTP verbs.
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        router.add_api_route("/{path:path}", proxy, methods=[method])
    return router


def _forward_request_headers(headers: Mapping[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        lk = key.lower()
        if lk in _HOP_BY_HOP or lk in {"cookie", "authorization"}:
            # Cookie stays on the mdc OIDC edge; sidecar does not need browser cookies.
            continue
        out[key] = value
    # Identify proxy for logs
    out.setdefault("X-Forwarded-By", "shadow-mdc-swipe-proxy")
    return out


def _forward_response_headers(headers: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        lk = key.lower()
        if lk in _HOP_BY_HOP or lk == "set-cookie":
            continue
        out[key] = value
    return out
