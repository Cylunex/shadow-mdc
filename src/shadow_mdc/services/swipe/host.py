"""Local HPP modules. Only the parent owns the network and the source allowlist."""

import asyncio
import base64
import contextlib
import json
import re
import sys
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from time import monotonic, time
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationInfo, field_validator

from ..pan_common import SingleFlight
from ..tvbox_http import TvBoxError, http_url, open_remote
from ..tvbox_proxy import connect_proxy

PluginId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Identifier = Annotated[str, Field(min_length=1, max_length=256)]
Action = Literal[
    "describe",
    "list",
    "categories",
    "resolve",
    "home",
    "filters",
    "suggest",
    "articles",
    "detail",
    "episodes",
]
Filters = Annotated[
    dict[Identifier, Annotated[list[Identifier], Field(min_length=1, max_length=40)]], Field(max_length=24)
]


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: PluginId
    source_id: PluginId | None = None
    hosts: frozenset[str] = Field(max_length=32)
    media_hosts: frozenset[str] = Field(default_factory=frozenset, max_length=64)
    read_post_urls: frozenset[str] = Field(default_factory=frozenset, max_length=24)
    enabled: bool = True
    allow_mature: bool = False
    endpoint: str | None = None
    settings: dict[Identifier, str | int | bool | float] = Field(default_factory=dict, max_length=64)

    _proxy: httpx.URL | None = PrivateAttr(default=None)

    def routed(self, server_proxy: str | None) -> "Registration":
        route = self.model_copy()
        route._proxy = connect_proxy(server_proxy)
        return route

    @property
    def proxy(self) -> httpx.URL | None:
        return self._proxy

    @field_validator("hosts", "media_hosts")
    @classmethod
    def validate_hosts(cls, values: frozenset[str], info: ValidationInfo) -> frozenset[str]:
        for value in values:
            url = http_url("https://" + value, allow_http=False)
            if value != url.netloc.decode() or (
                url.port is not None and (info.field_name != "media_hosts" or not 1 <= url.port <= 65535)
            ):
                raise ValueError("需要规范的主机名或明确的媒体端口")
        return values

    def __hash__(self) -> int:
        return hash(
            (
                self.id,
                self.source_id,
                self._proxy,
                self.hosts,
                self.media_hosts,
                self.read_post_urls,
                self.enabled,
                self.allow_mature,
                self.endpoint,
                tuple(sorted(self.settings.items())),
            )
        )

    @property
    def playback_hosts(self) -> frozenset[str]:
        return self.hosts | self.media_hosts

    def address(self, raw: str, *, playback: bool = False) -> httpx.URL:
        if self.endpoint and not raw.startswith("https://"):
            raw = str(httpx.URL(self.endpoint).join(raw))
        url = http_url(raw, allow_http=False)
        allowed = url.port is None and url.host in self.hosts
        if playback and url.netloc.decode() in self.media_hosts:
            allowed = True
        if len(raw) > 8192 or not allowed:
            raise TvBoxError("地址不在该站点的允许范围内")
        return url


@dataclass(frozen=True, slots=True)
class Module:
    config: Registration
    source: str
    revision: str
    cache: dict[str, tuple[float, object]] = field(default_factory=dict, compare=False, repr=False)
    responses: dict[bytes, tuple[float, bytes]] = field(default_factory=dict, compare=False, repr=False)
    inflight: SingleFlight[bytes] = field(default_factory=SingleFlight, compare=False, repr=False)


class Selection(BaseModel):
    id: Identifier
    playlistId: Identifier | None = None


class Episode(Selection):
    line: str | None = Field(default=None, max_length=128)
    title: str = Field(max_length=200)
    season: int | None = Field(default=None, ge=0)
    episodeNumber: int | None = Field(default=None, ge=0)
    index: int | None = Field(default=None, ge=0)
    ambiguous_line: bool = False
    truncated_line: bool = False


class PageParams(BaseModel):
    cursor: str | None = Field(default=None, max_length=2048)
    query: str = Field(default="", max_length=160)
    categoryId: Identifier | None = None
    sectionId: Identifier | None = None
    filters: Filters = Field(default_factory=dict)
    sort: Identifier | None = None


class ResolveParams(BaseModel):
    mediaId: Identifier
    season: int | None = Field(default=None, ge=0)
    article: bool = False
    entryEpisodeId: Identifier | None
    reason: Literal["play", "preload", "refresh"]
    selection: Selection | None
    issued: Episode | None = None


class EpisodeParams(BaseModel):
    mediaId: Identifier
    playlistId: Identifier
    cursor: str | None = Field(default=None, max_length=2048)
    offset: int = Field(default=0, ge=0)
    label: str | None = None
    season: int | None = Field(default=None, ge=0)


class Invocation(BaseModel):
    id: PluginId
    mature: bool
    settings: dict[str, str | int | bool | float]
    endpoint: str | None
    action: Action
    params: PageParams | ResolveParams | EpisodeParams | None
    cached: dict[str, object]


class Resource(BaseModel):
    url: str = Field(max_length=8192)
    headers: dict[str, str] = Field(default_factory=dict, max_length=24)
    transform: None = None

    def safe_headers(self) -> dict[str, str]:
        allowed = {"user-agent": "User-Agent", "referer": "Referer", "origin": "Origin", "accept": "Accept"}
        return {
            allowed[k.lower()]: value
            for k, value in self.headers.items()
            if k.lower() in allowed and value.isascii() and value.isprintable() and len(value) <= 2048
        }


class FormBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    form: dict[Identifier, str | int | bool | float] = Field(max_length=128)


class JsonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    json_value: dict[str, object] = Field(alias="json", max_length=128)


class CacheHint(BaseModel):
    ttlSec: float = 0


class Fetch(Resource):
    method: Literal["GET", "HEAD", "POST"] = "GET"
    body: str | FormBody | JsonBody | None = None
    responseType: Literal["json", "text", "bytes"] = "text"
    query: dict[str, str | int | bool | float] = Field(default_factory=dict, max_length=64)
    maxBytes: int = Field(default=2**21, gt=0)
    cache: CacheHint | bool | None = None


class CacheWrite(BaseModel):
    key: Identifier
    value: object = None
    ttl: float = Field(default=0, ge=0, le=86400)


class Packet(BaseModel):
    writes: list[CacheWrite] = Field(default_factory=list, max_length=256)
    requests: list[Fetch] = Field(default_factory=list, max_length=4)
    result: object | None = None
    failure: str | None = None


def _encode_body(request: Fetch) -> tuple[str, bytes]:
    if isinstance(request.body, JsonBody):
        encoded = json.dumps(request.body.json_value, ensure_ascii=False, allow_nan=False).encode()
        mime = "application/json"
    else:
        mime = "application/x-www-form-urlencoded"
        if isinstance(request.body, FormBody):
            encoded = urlencode(request.body.form).encode()
        elif isinstance(request.body, str):
            encoded = request.body.encode()
            for key, value in request.headers.items():
                if key.lower() == "content-type" and value.split(";")[0].lower() == "application/json":
                    json.loads(encoded)
                    mime = "application/json"
        else:
            raise TvBoxError("缺少查询正文")
    if len(encoded) > 65536:
        raise TvBoxError("查询正文过大")
    return mime, encoded


@dataclass(frozen=True, slots=True)
class ResourceResponse:
    url: httpx.URL
    status: int
    headers: dict[str, str]
    body: bytes


async def read_resource(config: Registration, request: Fetch) -> ResourceResponse:
    limit = min(request.maxBytes, 2**21)
    byte_range = next((v for k, v in request.headers.items() if k.lower() == "range"), None)
    probe = request.method == "HEAD"
    if byte_range is not None:
        match = re.fullmatch(r"bytes=0-(\d{1,7})", byte_range)
        if not match or request.method != "GET" or int(match[1]) >= limit:
            raise TvBoxError("无效的资源探测范围")
        probe = True
        limit = int(match[1]) + 1
    url = config.address(request.url, playback=probe)
    if request.query:
        url = config.address(str(url.copy_merge_params(request.query)), playback=probe)
    headers = request.safe_headers()
    if byte_range:
        headers["Range"] = byte_range
    content = None
    if request.method == "POST":
        if str(url) not in config.read_post_urls:
            raise TvBoxError("站点未授权此查询接口")
        headers["Content-Type"], content = _encode_body(request)
    elif request.body is not None:
        raise TvBoxError("此方法不允许携带正文")
    async with open_remote(
        str(url),
        allow_http=False,
        method=request.method,
        content=content,
        proxy=config.proxy,
        timeout=5 if request.method == "GET" and not probe else 4,
        headers=headers,
        allowed_hosts=config.playback_hosts if probe else config.hosts,
    ) as (final, response):
        data = bytearray()
        async for chunk in response.aiter_raw(chunk_size=16384):
            data.extend(chunk)
            if len(data) > limit:
                raise TvBoxError("插件请求超过大小限制")
        visible = {"content-type", "content-length", "content-range", "accept-ranges", "last-modified"}
        fields = {k: v for k, v in response.headers.items() if k in visible}
        return ResourceResponse(final, response.status_code, fields, bytes(data))


async def _fetch(config: Registration, request: Fetch) -> bytes:
    try:
        try:
            response = await read_resource(config, request)
        except (TimeoutError, httpx.TimeoutException):
            # CONNECT wraps transport failures. Never replay a POST, an HTTP
            # refusal, or a failed validation. Both attempts share invoke's budget.
            if request.method != "GET":
                raise
            response = await read_resource(config, request)
        text = (
            base64.b64encode(response.body).decode("ascii")
            if request.responseType == "bytes"
            else response.body.decode("utf-8-sig", errors="replace")
        )
        data: object = text
        if request.responseType == "json" and text:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                if response.status not in (403, 429, 451):
                    raise
                data = None
        return json.dumps(
            {
                "ok": 200 <= response.status < 300,
                "status": response.status,
                "url": str(response.url),
                "headers": response.headers,
                "fromCache": False,
                "setCookies": [],
                "data": data,
            },
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    except (ValueError, RecursionError, TimeoutError, OSError, httpx.HTTPError, httpx.InvalidURL):
        return b'{"error":true}'


async def _request(module: Module, request: Fetch, refresh: bool) -> bytes:
    """Reuse opt-in, bounded GET responses across detail and playback of this revision."""
    if (
        request.method != "GET"
        or request.responseType == "bytes"
        or any(k.lower() == "range" for k in request.headers)
        or not isinstance(request.cache, CacheHint)
        or not request.cache.ttlSec > 0
    ):
        return await _fetch(module.config, request)
    canonical = json.dumps(
        request.model_dump(exclude={"cache"}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    key = sha256(canonical).digest()
    cache = module.responses
    now = monotonic()
    hit = cache.get(key)
    if hit and not refresh and hit[0] > now:
        cache[key] = cache.pop(key)
        return hit[1]
    cache.pop(key, None)
    ttl = min(request.cache.ttlSec, 60)

    async def load() -> bytes:
        reply = await _fetch(module.config, request)
        if len(reply) <= 512 * 1024:
            envelope = json.loads(reply)
            if envelope.get("status") == 200:
                envelope["fromCache"] = True
                cached = json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode()
                now_inner = monotonic()
                for expired in [k for k, (deadline, _) in cache.items() if deadline <= now_inner]:
                    cache.pop(expired, None)
                size = sum(len(value) for _, value in cache.values())
                while cache and (len(cache) >= 32 or size + len(cached) > 2 * 1024 * 1024):
                    size -= len(cache.pop(next(iter(cache)))[1])
                cache[key] = (now_inner + ttl, cached)
        return reply

    if refresh:
        return await load()
    return await module.inflight.run(key.hex(), load)


def _store(module: Module, writes: list[CacheWrite]) -> None:
    # Apply a delta to the latest state so two concurrent requests for distinct
    # keys cannot undo one another. Cache belongs to this exact module revision.
    now = time()
    updated = {k: v for k, v in module.cache.items() if v[0] > now}
    for op in writes:
        if op.ttl:
            updated[op.key] = (now + op.ttl, op.value)
        else:
            updated.pop(op.key, None)
    if len(updated) > 256 or len(json.dumps(updated, ensure_ascii=False, allow_nan=False).encode()) > 262144:
        raise TvBoxError("插件缓存过大")
    module.cache.clear()
    module.cache.update(updated)


class SourceRefused(TvBoxError):
    """The upstream explicitly refused a registered plugin request."""

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"上游站点拒绝请求 (HTTP {status})。请稍后重试")


async def invoke(
    module: Module,
    action: Action,
    params: PageParams | ResolveParams | EpisodeParams | None = None,
) -> object:
    config = module.config
    call = Invocation(
        id=config.id,
        mature=config.allow_mature,
        settings=config.settings,
        cached={k: v for k, (deadline, v) in module.cache.items() if deadline > time()},
        endpoint=config.endpoint,
        action=action,
        params=params,
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        str(Path(__file__).with_name("worker.py")),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={},
        limit=1024 * 1024,
    )
    try:
        assert process.stdin and process.stdout
        async with asyncio.timeout(3 if action == "describe" else 12):
            process.stdin.write(json.dumps(module.source, ensure_ascii=False).encode() + b"\n")
            process.stdin.write(call.model_dump_json().encode() + b"\n")
            await process.stdin.drain()
            previous: list[bytes] = []
            remaining = 28
            budget = 12 * 1024 * 1024
            for index in range(13):
                line = await process.stdout.readline()
                if not line:
                    break
                packet = Packet.model_validate_json(line)
                if packet.failure:
                    # Optional requests can fail without breaking the plugin.
                    # Only classify a rejection of the entire final batch.
                    if packet.failure == "UPSTREAM_ERROR" and previous:
                        statuses = {json.loads(reply).get("status") for reply in previous}
                        if len(statuses) == 1 and statuses <= {403, 429, 451}:
                            raise SourceRefused(statuses.pop())
                    messages = {
                        "UPSTREAM_ERROR": "插件上游暂时不可用",
                        "AUTH_REQUIRED": "插件需要登录",
                        "RATE_LIMITED": "插件请求受到限流",
                        "CONTENT_LOCKED": "此线路暂不可用",
                        "UPSTREAM_CHANGED": "插件无法识别上游响应",
                        "UNSUPPORTED": "插件需要尚未支持的能力",
                        "NETWORK": "插件网络请求失败或不在授权范围内",
                    }
                    raise TvBoxError(messages.get(packet.failure, "插件未返回可用结果"))
                if packet.result is not None:
                    if packet.writes:
                        _store(module, packet.writes)
                    return packet.result
                if not packet.requests or index == 12 or action == "describe":
                    break
                # Preserve Promise.all order. A rejected lookup must not discard
                # successful siblings or prevent the module returning partial sections.
                batch = packet.requests[:remaining] if budget > 0 else []
                remaining -= len(batch)
                refresh = isinstance(params, ResolveParams) and params.reason == "refresh"
                replies = await asyncio.gather(*(_request(module, req, refresh) for req in batch))
                chunks: list[bytes] = []
                for reply in replies:
                    budget -= len(reply)
                    if budget < 0:
                        break
                    chunks.append(reply)
                chunks.extend([b'{"error":true}'] * (len(packet.requests) - len(chunks)))
                previous = chunks
                process.stdin.write(b"[" + b",".join(chunks) + b"]\n")
                await process.stdin.drain()
        raise TvBoxError("插件未返回可用结果")
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        await process.communicate()
