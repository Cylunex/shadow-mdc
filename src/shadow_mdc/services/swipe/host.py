"""Local HPP modules. Only the parent owns the network and the source allowlist."""

import asyncio
import contextlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from time import time
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..tvbox_http import TvBoxError, http_url, open_remote

PluginId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Identifier = Annotated[str, Field(min_length=1, max_length=256)]
Action = Literal[
    "describe", "list", "categories", "resolve", "home", "filters", "suggest", "articles", "detail"
]
Filters = Annotated[
    dict[Identifier, Annotated[list[Identifier], Field(min_length=1, max_length=40)]], Field(max_length=24)
]


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: PluginId
    hosts: frozenset[str] = Field(max_length=32)
    enabled: bool = True
    allow_mature: bool = False
    endpoint: str | None = None
    settings: dict[Identifier, str | int | bool | float] = Field(default_factory=dict, max_length=64)

    def __hash__(self) -> int:
        return hash(
            (
                self.id,
                self.hosts,
                self.enabled,
                self.allow_mature,
                self.endpoint,
                tuple(sorted(self.settings.items())),
            )
        )

    def address(self, raw: str) -> httpx.URL:
        if self.endpoint and not raw.startswith("https://"):
            raw = str(httpx.URL(self.endpoint).join(raw))
        url = http_url(raw, allow_http=False)
        if len(raw) > 8192 or url.host not in self.hosts or url.port is not None:
            raise TvBoxError("地址不在该站点的允许范围内")
        return url


@dataclass(frozen=True, slots=True)
class Module:
    config: Registration
    source: str
    revision: str
    cache: dict[str, tuple[float, object]] = field(default_factory=dict, compare=False, repr=False)


class Selection(BaseModel):
    id: Identifier
    playlistId: Identifier | None = None


class PageParams(BaseModel):
    cursor: str | None = Field(default=None, max_length=2048)
    query: str = Field(default="", max_length=160)
    categoryId: Identifier | None = None
    sectionId: Identifier | None = None
    filters: Filters = Field(default_factory=dict)
    sort: Identifier | None = None


class ResolveParams(BaseModel):
    mediaId: Identifier
    article: bool = False
    entryEpisodeId: Identifier | None
    reason: Literal["play", "preload", "refresh"]
    selection: Selection | None


class Invocation(BaseModel):
    id: PluginId
    mature: bool
    settings: dict[str, str | int | bool | float]
    endpoint: str | None
    action: Action
    params: PageParams | ResolveParams | None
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


class Fetch(Resource):
    method: Literal["GET"] = "GET"
    body: None = None
    responseType: Literal["json", "text"] = "text"
    query: dict[str, str | int | bool | float] = Field(default_factory=dict, max_length=64)
    maxBytes: int = Field(default=2**21, gt=0)


class CacheWrite(BaseModel):
    key: Identifier
    value: object = None
    ttl: float = Field(default=0, ge=0, le=86400)


class Packet(BaseModel):
    writes: list[CacheWrite] = Field(default_factory=list, max_length=256)
    fetch: Fetch | None = None
    result: object | None = None


async def read_resource(config: Registration, request: Fetch) -> tuple[httpx.URL, int, str, bytes]:
    url = config.address(request.url).copy_merge_params(request.query)
    async with open_remote(
        str(config.address(str(url))),
        allow_http=False,
        headers=request.safe_headers(),
        allowed_hosts=config.hosts,
    ) as (final, response):
        data = bytearray()
        async for chunk in response.aiter_raw(chunk_size=16384):
            data.extend(chunk)
            if len(data) > min(request.maxBytes, 2**21):
                raise TvBoxError("插件请求超过大小限制")
        mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
        return final, response.status_code, mime, bytes(data)


async def _fetch(config: Registration, request: Fetch) -> bytes:
    try:
        url, status, mime, data = await read_resource(config, request)
        text = data.decode("utf-8-sig", errors="replace")
        return json.dumps(
            {
                "ok": 200 <= status < 300,
                "status": status,
                "url": str(url),
                "headers": {"content-type": mime},
                "fromCache": False,
                "setCookies": [],
                "data": json.loads(text) if request.responseType == "json" else text,
            },
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    except (ValueError, RecursionError, TimeoutError, OSError, httpx.HTTPError, httpx.InvalidURL):
        return b'{"error":true}'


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


async def invoke(
    module: Module,
    action: Action,
    params: PageParams | ResolveParams | None = None,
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
            for index in range(13):
                line = await process.stdout.readline()
                if not line:
                    break
                packet = Packet.model_validate_json(line)
                if packet.result is not None:
                    if packet.writes:
                        _store(module, packet.writes)
                    return packet.result
                if not packet.fetch or index == 12 or action == "describe":
                    break
                process.stdin.write(await _fetch(config, packet.fetch) + b"\n")
                await process.stdin.drain()
        raise TvBoxError("插件未返回可用结果")
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        await process.communicate()
