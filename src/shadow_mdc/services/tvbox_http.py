"""Bounded HTTP fetching for untrusted public catalogs and playback checks."""

import asyncio
import ipaddress
import re
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from time import monotonic
from urllib.parse import urljoin

import httpx

from .playback import validate_m3u8_playlist_text
from .tvbox_proxy import open_proxy


class TvBoxError(ValueError):
    pass


@dataclass(slots=True)
class MediaProbe:
    steps: list[str] = field(default_factory=list)
    fallback_variants: dict[str, tuple[str, str]] = field(default_factory=dict)


_probe: ContextVar[MediaProbe | None] = ContextVar("tvbox_media_probe", default=None)


@contextmanager
def trace_media() -> Iterator[MediaProbe]:
    trace = MediaProbe()
    token = _probe.set(trace)
    try:
        yield trace
    finally:
        _probe.reset(token)


def _note(step: str) -> None:
    if trace := _probe.get():
        trace.steps.append(step)


@dataclass(frozen=True, slots=True)
class Download:
    url: str
    mime: str
    body: bytes
    status: int = 200
    total_length: int | None = None


def partial_extent(requested: str | None, response: httpx.Response) -> tuple[int, int]:
    """Validate a 206 against a single byte range, including suffix and open-ended reads."""
    request = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", requested or "")
    content = re.fullmatch(
        r"bytes ([0-9]{1,18})-([0-9]{1,18})/([0-9]{1,18})",
        response.headers.get("content-range", ""),
        re.I,
    )
    if not request or not content or not (request[1] or request[2]):
        raise TvBoxError("分段响应缺少有效字节范围")
    start, end, total = map(int, content.groups())
    first = int(request[1]) if request[1] else max(0, total - int(request[2]))
    last = min(total - 1, int(request[2])) if request[1] and request[2] else total - 1
    length = end - start + 1
    if start != first or end != last or length <= 0:
        raise TvBoxError("分段响应与请求范围不符")
    if response.headers.get("content-length", str(length)) != str(length):
        raise TvBoxError("分段响应长度与字节范围不符")
    return length, total


def http_url(value: str, *, allow_http: bool) -> httpx.URL:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise TvBoxError("地址格式无效") from exc
    if (
        not url.host
        or url.userinfo
        or url.scheme not in ("https", "http")
        or (url.scheme == "http" and not allow_http)
        or url.host.lower().rstrip(".").endswith((".localhost", ".local"))
        or url.host.lower().rstrip(".") == "localhost"
    ):
        raise TvBoxError("需要允许访问的 HTTPS 地址")
    return url.copy_with(fragment=None)


@lru_cache(maxsize=256)
def _routes(authority: bytes, proxy: httpx.URL | None) -> dict[str, tuple[float, bool]]:
    # Short-lived ranking only. No address from here can substitute for DNS.
    return {}


async def _public_address(url: httpx.URL, proxy: httpx.URL | None) -> str:
    rows = await asyncio.get_running_loop().getaddrinfo(
        url.raw_host.decode(),
        url.port or (443 if url.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
    )
    addresses = [ipaddress.ip_address(row[4][0]) for row in rows]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise TvBoxError("地址解析到了非公网目标")
    routes = _routes(url.netloc, proxy)
    now = monotonic()

    def rank(ip: str) -> tuple[int, float]:
        expiry, success = routes.get(ip, (0.0, False))
        if expiry <= now:
            return 0, 0.0
        # Prefer a recent success, then a fresh address, then the oldest timeout.
        return (1, expiry) if success else (-1, -expiry)

    return max(map(str, addresses), key=rank)


def _record_route(url: httpx.URL, proxy: httpx.URL | None, ip: str, *, success: bool) -> None:
    routes = _routes(url.netloc, proxy)
    routes.pop(ip, None)
    if len(routes) >= 16:
        del routes[next(iter(routes))]
    routes[ip] = monotonic() + 60, success


@asynccontextmanager
async def open_remote(
    value: str,
    *,
    allow_http: bool,
    headers: dict[str, str] | None = None,
    proxy: httpx.URL | None = None,
    method: str = "GET",
    content: bytes | None = None,
    timeout: float = 4,
    allowed_hosts: frozenset[str] | None = None,
) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
    if content is not None and (allow_http or method != "POST"):
        raise TvBoxError("不支持此请求正文")
    async with httpx.AsyncClient(
        trust_env=False,
        timeout=timeout,
        limits=httpx.Limits(max_keepalive_connections=0),
    ) as client:
        url = http_url(value, allow_http=allow_http)
        for _ in range(4):
            if allowed_hosts is not None and url.netloc.decode() not in allowed_hosts:
                raise TvBoxError("请求超出来源允许的范围")
            async with AsyncExitStack() as stack:
                ip = ""
                try:
                    async with asyncio.timeout(7):
                        ip = await _public_address(url, proxy)
                        request_headers = {
                            "Accept-Encoding": "identity",
                            **(headers or {}),
                            "Host": url.netloc.decode(),
                        }
                        request = client.build_request(
                            method,
                            url.copy_with(host=ip),
                            headers=request_headers,
                            content=content,
                            extensions={"sni_hostname": url.raw_host.decode()},
                        )
                        request.headers.pop("cookie", None)
                        if proxy is None:
                            response = await client.send(request, stream=True)
                            stack.push_async_callback(response.aclose)
                        else:
                            response = await stack.enter_async_context(open_proxy(proxy, request))
                except (httpx.TimeoutException, TimeoutError):
                    if ip and allowed_hosts is not None:
                        _record_route(url, proxy, ip, success=False)
                    raise
                if allowed_hosts is not None and response.is_success:
                    _record_route(url, proxy, ip, success=True)
                if response.is_redirect:
                    if method == "POST":
                        if response.status_code not in (301, 302, 303):
                            raise TvBoxError("不允许转发查询正文")
                        method, content = "GET", None
                        headers = {k: v for k, v in (headers or {}).items() if k.lower() != "content-type"}
                    location = response.headers.get("location")
                    if not location:
                        raise TvBoxError("上游重定向缺少目标")
                    next_url = http_url(urljoin(str(url), location), allow_http=allow_http)
                    if url.scheme == "https" and next_url.scheme != "https":
                        raise TvBoxError("上游重定向降低了连接安全性")
                    url = next_url
                    continue
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise TvBoxError("上游返回不支持的压缩方式")
                yield url, response
                return
    raise TvBoxError("上游重定向过多")


async def download(
    value: str,
    *,
    allow_http: bool,
    max_bytes: int = 2 * 1024 * 1024,
    headers: dict[str, str] | None = None,
    prefix_only: bool = False,
    proxy: httpx.URL | None = None,
) -> Download:
    try:
        async with (
            asyncio.timeout(9),
            open_remote(value, allow_http=allow_http, headers=headers, proxy=proxy) as (url, response),
        ):
            response.raise_for_status()
            mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
            expected = total = None
            if response.status_code == 206:
                expected, total = partial_extent((headers or {}).get("Range"), response)
            body = bytearray()
            async for chunk in response.aiter_raw(chunk_size=min(16384, max_bytes)):
                if prefix_only:
                    body.extend(chunk[: max_bytes - len(body)])
                    if len(body) >= max_bytes:
                        break
                elif len(body) + len(chunk) > max_bytes:
                    raise TvBoxError("上游响应超过大小限制")
                else:
                    body.extend(chunk)
            if expected is not None and len(body) != min(expected, max_bytes):
                raise TvBoxError("上游分段响应截断")
            return Download(str(url), mime, bytes(body), response.status_code, total)
    except httpx.HTTPStatusError as exc:
        raise TvBoxError(f"上游返回 HTTP {exc.response.status_code}") from exc
    except (OSError, TimeoutError, httpx.HTTPError) as exc:
        raise TvBoxError("上游连接失败或超时") from exc


async def playback_mime(
    url: str,
    *,
    allow_http: bool,
    headers: dict[str, str],
    proxy: httpx.URL | None = None,
) -> str:
    response = await download(
        url,
        allow_http=allow_http,
        max_bytes=256 * 1024,
        prefix_only=True,
        headers=headers,
        proxy=proxy,
    )
    text = response.body.decode("utf-8-sig", errors="replace")
    if validate_m3u8_playlist_text(text) is None:
        _note("HLS 主清单")
        try:
            async with asyncio.timeout(8):
                await _HlsProbe(allow_http, headers, proxy).playlist(response.url, text)
        except TimeoutError as exc:
            raise TvBoxError("HLS 分片读取超时") from exc
        return "application/vnd.apple.mpegurl"
    body = response.body
    first_size = int.from_bytes(body[:4])
    if (
        body[4:8] == b"ftyp"
        and 16 <= first_size <= len(body) - 8
        and body[first_size + 4 : first_size + 8] in {b"moov", b"mdat", b"free", b"wide", b"sidx", b"moof"}
    ):
        return "video/mp4"
    raise TvBoxError("线路未返回可确认的 HLS 或 MP4")


def _attributes(line: str) -> dict[str, str]:
    return {
        key: value.strip('"')
        for key, value in re.findall(r'(?:^|,)([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.partition(":")[2])
    }


@dataclass(slots=True)
class _HlsProbe:
    """A bounded admission check. It cannot confirm decoding or audio output."""

    allow_http: bool
    headers: dict[str, str]
    proxy: httpx.URL | None
    remaining: int = 16

    async def fetch(self, url: str, limit: int, byte_range: str | None = None) -> Download:
        if self.remaining <= 0:
            raise TvBoxError("HLS 探测请求次数超限")
        self.remaining -= 1
        headers = self.headers.copy()
        offset = length = 0
        if byte_range is not None:
            # We inspect the first segment only, so no previous byte offset is available.
            match = re.fullmatch(r"([0-9]{1,15})@([0-9]{1,15})", byte_range)
            if not match or not int(match[1]):
                raise TvBoxError("HLS 字节范围无效")
            length, offset = int(match[1]), int(match[2])
            limit = min(limit, length)
            headers["Range"] = f"bytes={offset}-{offset + limit - 1}"
        result = await download(
            url,
            allow_http=self.allow_http,
            max_bytes=limit,
            prefix_only=True,
            headers=headers,
            proxy=self.proxy,
        )
        if byte_range is not None:
            if result.status != 206 or result.total_length is None:
                raise TvBoxError("上游未确认 HLS 字节范围")
            if result.total_length < offset + length or len(result.body) != limit:
                raise TvBoxError("HLS 字节范围越界")
            _note("范围读取通过")
        return result

    async def media(self, base: str, path: str, byte_range: str | None) -> None:
        sample = await self.fetch(urljoin(base, path), 1024, byte_range)
        head = sample.body[:128].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        if (
            not sample.body
            or head.startswith((b"<", b"#extm3u", b"{", b"["))
            or sample.mime in {"text/html", "application/json", "application/xml"}
            or all(byte in (9, 10, 13) or 32 <= byte < 127 for byte in sample.body[:128])
        ):
            raise TvBoxError("HLS 资源未返回媒体")

    async def child(self, url: str, depth: int) -> None:
        if depth > 2:
            raise TvBoxError("HLS 子清单层数超过限制")
        response = await self.fetch(url, 256 * 1024)
        text = response.body.decode("utf-8-sig", errors="replace")
        if validate_m3u8_playlist_text(text) is not None:
            raise TvBoxError("HLS 子清单无效")
        await self.playlist(response.url, text, depth)

    async def playlist(self, url: str, text: str, depth: int = 0) -> None:
        audio: dict[str, list[dict[str, str]]] = {}
        variants: list[tuple[str, str | None, str]] = []
        stream: dict[str, str] | None = None
        descriptor = ""
        init: dict[str, str] | None = None
        byte_range: str | None = None
        segment = False
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith("#EXT-X-MEDIA:"):
                attrs = _attributes(line)
                if attrs.get("TYPE") == "AUDIO" and attrs.get("GROUP-ID"):
                    audio.setdefault(attrs["GROUP-ID"], []).append(attrs)
            elif line.startswith("#EXT-X-STREAM-INF:"):
                stream = _attributes(line)
                descriptor = line
            elif line.startswith("#EXT-X-MAP:"):
                init = _attributes(line)
            elif line.startswith("#EXT-X-BYTERANGE:"):
                byte_range = line.partition(":")[2]
            elif line.startswith("#EXTINF:"):
                segment = True
            elif line and not line.startswith("#"):
                if stream is not None:
                    variants.append((line, stream.get("AUDIO"), descriptor))
                    stream = None
                elif segment:
                    if init is not None:
                        if not init.get("URI"):
                            raise TvBoxError("HLS 初始化段缺少地址")
                        _note("初始化段")
                        await self.media(url, init["URI"], init.get("BYTERANGE"))
                    await self.media(url, line, byte_range)
                    _note("首分片通过")
                    return
        failure = TvBoxError("HLS 清单没有可读取的媒体")
        candidates = variants[:3]
        for index, (path, group, descriptor) in enumerate(candidates):
            try:
                _note(f"档位 {index + 1}")
                # Reserve part of the eight-second overall budget for later variants.
                async with asyncio.timeout(3 if index + 1 < len(candidates) else 8):
                    if group is not None:
                        tracks = audio.get(group)
                        if not tracks:
                            raise TvBoxError("HLS 音轨组不存在")
                        primary = next((t for t in tracks if t.get("DEFAULT") == "YES"), tracks[0])
                        if "URI" in primary:
                            if not primary["URI"]:
                                raise TvBoxError("HLS 音轨地址无效")
                            _note("外置音轨")
                            await self.child(urljoin(url, primary["URI"]), depth + 1)
                        else:
                            _note("内嵌音轨")
                    await self.child(urljoin(url, path), depth + 1)
            except TimeoutError:
                _note("档位超时")
                failure = TvBoxError("HLS 档位探测超时")
                continue
            except TvBoxError as exc:
                failure = exc
                _note("档位失败")
                continue
            trace = _probe.get()
            if index and trace is not None:
                trace.fallback_variants[url] = (descriptor, path)
            return
        raise failure
