"""Same-origin playback for resources issued by the TVBox resolver."""

import asyncio
import re
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from urllib.parse import urljoin

import httpx
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from .tvbox_http import TvBoxError, http_url, open_remote, partial_extent

HLS = "application/vnd.apple.mpegurl"
playback_account: ContextVar[str] = ContextVar("playback_account", default="")
_LEASE_SECONDS = 4 * 3600
_RESOURCE_LIMIT = 20000
_MANIFEST_LIMIT = 2 * 1024 * 1024
_URI = re.compile(r'(?<=\bURI=)"([^"]+)"')
_RANGE = re.compile(r"bytes=(?:\d{1,18}-\d{0,18}|-\d{1,18})")
_SAFE_RESPONSE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
}


@dataclass(slots=True)
class StreamTarget:
    url: str
    mime: str = ""


@dataclass(slots=True)
class PlaybackSession:
    site_id: str
    prefix: str
    deadline: float
    allow_http: bool
    headers: dict[str, str]
    proxy: httpx.URL | None = None
    allowed_hosts: frozenset[str] | None = None
    resources: dict[str, StreamTarget] = field(default_factory=dict)
    by_url: dict[str, str] = field(default_factory=dict)
    account: str = field(default_factory=playback_account.get)
    fallback_variants: dict[str, tuple[str, str]] = field(default_factory=dict)

    def register(self, url: str, mime: str = "") -> str:
        if url in self.by_url:
            return self.by_url[url]
        if len(self.resources) >= _RESOURCE_LIMIT:
            raise TvBoxError("播放清单资源数量超限")
        key = secrets.token_urlsafe(12)
        self.resources[key] = StreamTarget(url, mime)
        self.by_url[url] = key
        return key

    def rewrite_manifest(self, source_url: str, text: str, *, relative_prefix: str = "") -> str:
        def rewrite(value: str, mime: str = "") -> str:
            if "{$" in value:
                raise TvBoxError("此播放清单需要变量替换")
            url = str(http_url(urljoin(source_url, value), allow_http=self.allow_http))
            return relative_prefix + self.register(url, mime)

        def rewrite_uri(match: re.Match[str], mime: str) -> str:
            return f'"{rewrite(match[1], mime)}"'

        # A successful alternative is useful only if the browser won't select the
        # already failed variant again. Require the same exact master entry.
        preferred = self.fallback_variants.get(source_url)
        if preferred:
            kept: list[str] = []
            descriptor = ""
            matched = False
            for raw in text.splitlines():
                item = raw.strip()
                if item.startswith("#EXT-X-STREAM-INF:"):
                    descriptor = item
                elif descriptor and item and not item.startswith("#"):
                    if (descriptor, item) == preferred:
                        kept.extend(preferred)
                        matched = True
                    descriptor = ""
                else:
                    kept.append(raw)
            if not matched:
                raise TvBoxError("HLS 备用档位已更新。请重新解析")
            text = "\n".join(kept)
        lines = []
        variant = False
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#"):
                if line.startswith("#EXT-X-STREAM-INF:"):
                    variant = True
                playlist = line.startswith(("#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF:"))
                line = _URI.sub(partial(rewrite_uri, mime=HLS if playlist else ""), line)
            elif line:
                # A player may send Range even on extensionless child playlists.
                line = rewrite(line, HLS if variant else "")
                variant = False
            lines.append(line)
        return "\n".join(lines) + "\n"


class BrowserStreams:
    def __init__(self, max_connections: int = 24) -> None:
        self.sessions: OrderedDict[str, PlaybackSession] = OrderedDict()
        self.connections = asyncio.Semaphore(max_connections)

    def issue(
        self,
        site_id: str,
        url: str,
        mime: str,
        headers: dict[str, str],
        *,
        allow_http: bool,
        prefix: str,
        proxy: httpx.URL | None = None,
        allowed_hosts: frozenset[str] | None = None,
        fallback_variants: dict[str, tuple[str, str]] | None = None,
    ) -> str:
        now = monotonic()
        while self.sessions and (
            len(self.sessions) >= 32 or next(iter(self.sessions.values())).deadline < now
        ):
            self.sessions.popitem(last=False)
        key = secrets.token_urlsafe(24)
        session = PlaybackSession(
            site_id,
            prefix,
            now + _LEASE_SECONDS,
            allow_http,
            headers,
            proxy,
            allowed_hosts,
            fallback_variants=fallback_variants or {},
        )
        self.sessions[key] = session
        return f"{prefix}/{key}/{session.register(url, mime)}"

    def lookup(self, key: str, prefix: str) -> PlaybackSession:
        session = self.sessions.get(key)
        if (
            session is None
            or session.prefix != prefix
            or session.deadline < monotonic()
            or session.account != playback_account.get()
        ):
            raise LookupError("播放地址已过期")
        # Keep sessions in use; new probes and preloads must evict idle ones first.
        self.sessions.move_to_end(key)
        return session

    async def response(
        self,
        session: PlaybackSession,
        resource: str,
        range_value: str | None,
        *,
        method: str = "GET",
        manifest_prefix: str = "",
        timeout: float = 4,
    ) -> Response:
        target = session.resources.get(resource)
        if target is None:
            raise LookupError("播放资源不存在")
        if range_value and not _RANGE.fullmatch(range_value):
            return Response(status_code=416, headers=_SAFE_RESPONSE_HEADERS)
        headers = session.headers.copy()
        if range_value and target.mime != HLS:
            headers["Range"] = range_value
        stack = AsyncExitStack()
        try:
            async with asyncio.timeout(12):
                await stack.enter_async_context(self.connections)

                async def connect() -> tuple[httpx.URL, httpx.Response]:
                    return await stack.enter_async_context(
                        open_remote(
                            target.url,
                            allow_http=session.allow_http,
                            headers=headers,
                            proxy=session.proxy,
                            method=method,
                            timeout=timeout,
                            allowed_hosts=session.allowed_hosts,
                        ),
                    )

                try:
                    url, upstream = await connect()
                except (TimeoutError, httpx.TimeoutException):
                    # Only retry a scoped GET before receiving upstream headers.
                    # Never restart a partially delivered segment or retry an HTTP refusal.
                    if session.allowed_hosts is None or method != "GET":
                        raise
                    url, upstream = await connect()
                if upstream.status_code == 416:
                    response_headers = _SAFE_RESPONSE_HEADERS.copy()
                    if content_range := upstream.headers.get("content-range"):
                        response_headers["Content-Range"] = content_range
                    await stack.aclose()
                    return Response(status_code=416, headers=response_headers)
                upstream.raise_for_status()
                expected = None
                if upstream.status_code == 206:
                    expected, _ = partial_extent(headers.get("Range"), upstream)
                response_headers = _SAFE_RESPONSE_HEADERS | {
                    name: upstream.headers[name]
                    for name in ("content-length", "content-range", "accept-ranges")
                    if name in upstream.headers
                }
                upstream_type = upstream.headers.get("content-type", "").split(";", 1)[0].lower()
                media_type = target.mime or (
                    upstream_type
                    if upstream_type.startswith(("audio/", "video/"))
                    else "application/octet-stream"
                )
                if method == "HEAD":
                    await stack.aclose()
                    return Response(
                        status_code=upstream.status_code,
                        media_type=media_type,
                        headers=response_headers,
                    )
                # Keep the strict initial extent check for Range. For normal
                # segments sniff only the manifest signature, without coalescing
                # 64 KiB before passing the first network packet downstream.
                chunks = upstream.aiter_raw(chunk_size=65536 if expected is not None else None)
                first = await anext(chunks, b"")
                if expected is None and first:
                    while len(first) < 4096 and len(first.lstrip(b"\xef\xbb\xbf \t\r\n")) < 7:
                        more = await anext(chunks, b"")
                        if not more:
                            break
                        first += more
                if expected is not None and len(first) != min(expected, 65536):
                    raise TvBoxError("播放资源分段长度不符")
                if target.mime == HLS or first.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U"):
                    if upstream.status_code != 200:
                        raise TvBoxError("播放清单响应不完整")
                    if len(first) > _MANIFEST_LIMIT:
                        raise TvBoxError("播放清单超过大小限制")
                    manifest = bytearray(first)
                    async for chunk in chunks:
                        if len(manifest) + len(chunk) > _MANIFEST_LIMIT:
                            raise TvBoxError("播放清单超过大小限制")
                        manifest.extend(chunk)
                    text = manifest.decode("utf-8-sig", errors="replace").lstrip()
                    if not text.startswith("#EXTM3U"):
                        raise TvBoxError("上游未返回 HLS 清单")
                    body = session.rewrite_manifest(str(url), text, relative_prefix=manifest_prefix)
                    await stack.aclose()
                    return Response(body, media_type=HLS, headers=_SAFE_RESPONSE_HEADERS)
                response_headers["Content-Encoding"] = "identity"
        except BaseException:
            await stack.aclose()
            raise

        async def body_chunks() -> AsyncIterator[bytes]:
            try:
                sent = len(first)
                yield first
                async for chunk in chunks:
                    sent += len(chunk)
                    if expected is not None and sent > expected:
                        raise TvBoxError("播放资源超出请求范围")
                    yield chunk
                if expected is not None and sent != expected:
                    raise TvBoxError("播放资源分段提前结束")
            finally:
                await stack.aclose()

        return StreamingResponse(
            body_chunks(),
            status_code=upstream.status_code,
            media_type=media_type,
            headers=response_headers,
            background=BackgroundTask(stack.aclose),
        )
