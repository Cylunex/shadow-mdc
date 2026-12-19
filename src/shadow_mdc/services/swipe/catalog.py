"""Discover local swipe plugins and expose validated, site-scoped cards and playback."""

import asyncio
import json
import secrets
from collections import OrderedDict
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from ...config import Settings
from ..playback import type_name_banned
from ..tvbox_http import TvBoxError
from ..tvbox_stream import HLS, BrowserStreams
from .host import (
    Fetch,
    Identifier,
    Module,
    PageParams,
    PluginId,
    Registration,
    ResolveParams,
    Resource,
    Selection,
    invoke,
    read_resource,
)


class Site(BaseModel):
    id: PluginId
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=64)
    capabilities: list[Literal["feed", "home", "catalog", "search"]] = Field(min_length=1, max_length=4)


class Directory(BaseModel):
    sites: list[Site] = Field(default_factory=list)
    unavailable: int = 0


class Category(BaseModel):
    id: Identifier
    label: str = Field(min_length=1, max_length=200)


class Listing(BaseModel):
    items: list[object]
    next: str | None = Field(default=None, max_length=2048)


class Media(BaseModel):
    id: Identifier
    title: str = Field(min_length=1, max_length=500)
    cover: object = None
    tags: list[str] = Field(default_factory=list, max_length=64)
    entryEpisodeId: Identifier | None = None
    durationSec: int | float | None = Field(default=None, ge=0, le=864000)


@dataclass(frozen=True, slots=True)
class Ticket:
    revision: str
    media_id: str
    episode: str | None
    cover: Fetch | None


class Card(BaseModel):
    id: str
    title: str
    ticket: str
    cover: str | None
    duration: int | str | None = None
    views: str | None = None
    site: str = ""
    siteName: str = ""


class Page(BaseModel):
    items: list[Card]
    nextCursor: str | None


class Episode(Selection):
    line: str | None = Field(default=None, max_length=128)
    title: str = Field(max_length=200)


class Stream(Resource):
    format: Literal["hls", "progressive"]
    label: str | None = Field(default=None, max_length=100)
    serverId: Identifier | None = None


class Playback(BaseModel):
    chosen: Episode
    episodes: list[Episode] = Field(min_length=1, max_length=500)
    streams: list[object]
    expiresAt: int | None = None


class Quality(BaseModel):
    url: str
    label: str
    mime_type: str
    source_id: str


class Resolved(BaseModel):
    episodes: list[Episode]
    chosen: Episode
    qualities: list[Quality]
    expiresAt: int | None


class PlayRequest(BaseModel):
    ticket: str = Field(max_length=1100)
    selection: Selection | None = None
    reason: Literal["play", "preload", "refresh"] = "play"


def _digest(*parts: str) -> str:
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _registrations(settings: Settings) -> tuple[list[Registration], int]:
    path = settings.playback_sites_path or settings.data_dir / "playback-sites.local.json"
    try:
        content = json.loads(path.read_text(encoding="utf-8-sig"))
        entries = content.get("swipe_plugins", []) if isinstance(content, dict) else None
    except FileNotFoundError:
        return [], 0
    except (ValueError, OSError, RecursionError):
        return [], 1
    if not isinstance(entries, list):
        return [], 1
    entries_by_id: dict[str, Registration] = {}
    invalid: set[str] = set()
    failed = max(0, len(entries) - 100)
    for raw in entries[:100]:
        try:
            config = Registration.model_validate(raw)
            if config.endpoint:
                config.address(config.endpoint)
        except (ValueError, httpx.InvalidURL):
            failed += 1
            continue
        if config.id in entries_by_id:
            invalid.add(config.id)
        entries_by_id[config.id] = config
    return [v for k, v in entries_by_id.items() if v.enabled and k not in invalid], failed + len(invalid)


def _module(settings: Settings, config: Registration) -> Module:
    directory = (settings.data_dir / "swipe-plugins").resolve()
    path = directory / (config.id + ".js")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2**21:
        raise LookupError("插件文件不可用")
    stat = path.stat()
    return _read(config, path, stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=16)
def _read(config: Registration, path: Path, mtime: int, ctime: int) -> Module:
    source = path.read_text(encoding="utf-8-sig")
    revision = _digest(
        config.id, str(config.allow_mature), config.endpoint or "", source, *sorted(config.hosts)
    )
    return Module(config, source, revision)


def _poster(config: Registration, cover: object) -> Fetch | None:
    with suppress(ValueError, httpx.InvalidURL):
        resource = Resource(url=cover) if isinstance(cover, str) else Resource.model_validate(cover)
        config.address(resource.url)
        return Fetch(url=resource.url, headers=resource.safe_headers(), maxBytes=1024 * 1024)
    return None


class PluginCatalog:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.streams = BrowserStreams()
        self._slots = asyncio.Semaphore(4)
        self._images = asyncio.Semaphore(6)
        self._descriptions: dict[str, Site | None] = {}
        self._tickets: OrderedDict[str, Ticket] = OrderedDict()

    async def directory(self) -> Directory:
        configs, failed = await asyncio.to_thread(_registrations, self.settings)

        async def describe(config: Registration) -> Site | None:
            try:
                async with self._slots:
                    module = await asyncio.to_thread(_module, self.settings, config)
                    if module.revision in self._descriptions:
                        return self._descriptions[module.revision]
                    # Cache failures by file and configuration revision too. A broken
                    # plugin must not start another process on every pagination.
                    try:
                        site = Site.model_validate(await invoke(module, "describe"))
                    except (ValueError, TimeoutError):
                        site = None
                    if site and site.id != config.id:
                        site = None
                    if len(self._descriptions) >= 128:
                        self._descriptions.clear()
                    self._descriptions[module.revision] = site
                    return site
            except (OSError, ValueError, LookupError, TimeoutError):
                return None

        sites = await asyncio.gather(*(describe(config) for config in configs))
        return Directory(sites=[s for s in sites if s], unavailable=failed + sites.count(None))

    def _get(self, site_id: str) -> Module:
        configs, _ = _registrations(self.settings)
        config = next((row for row in configs if row.id == site_id), None)
        if not config:
            raise LookupError("站点未启用")
        return _module(self.settings, config)

    async def categories(self, site_id: str) -> list[Category]:
        module = await asyncio.to_thread(self._get, site_id)
        async with self._slots:
            result = Listing.model_validate(await invoke(module, "categories"))
        categories: list[Category] = []
        for raw in result.items[:200]:
            with suppress(ValidationError):
                category = Category.model_validate(raw)
                if not type_name_banned(category.label):
                    categories.append(category)
        if result.items and not categories:
            raise TvBoxError("未找到可用分类")
        return categories

    async def page(self, site_id: str, params: PageParams, *, prefix: str) -> Page:
        module = await asyncio.to_thread(self._get, site_id)
        async with self._slots:
            result = Listing.model_validate(await invoke(module, "list", params))
        cards: dict[str, Card] = {}
        for raw in result.items[:100]:
            try:
                item = Media.model_validate(raw)
            except ValidationError:
                continue
            if item.id in cards or any(type_name_banned(t) for t in [item.title, *item.tags]):
                continue
            key = secrets.token_urlsafe(18)
            cover = _poster(module.config, item.cover)
            self._tickets[key] = Ticket(module.revision, item.id, item.entryEpisodeId, cover)
            if len(self._tickets) > 2048:
                self._tickets.popitem(last=False)
            cards[item.id] = Card(
                id=item.id,
                title=item.title,
                ticket=key,
                cover=f"{prefix}/{site_id}/cover/{key}" if cover else None,
                duration=int(item.durationSec) if item.durationSec else None,
            )
        if result.items and not cards:
            raise TvBoxError("该页没有符合要求的卡片")
        return Page(
            items=list(cards.values()), nextCursor=result.next if result.next != params.cursor else None
        )

    def _ticket(self, module: Module, key: str) -> Ticket:
        ticket = self._tickets.get(key)
        if not ticket or ticket.revision != module.revision:
            raise LookupError("来源已变更或卡片已过期。请重新加载")
        return ticket

    async def cover(self, site_id: str, key: str) -> tuple[bytes, str]:
        module = await asyncio.to_thread(self._get, site_id)
        image = self._ticket(module, key).cover
        if image:
            async with self._images, asyncio.timeout(8):
                _, status, mime, data = await read_resource(module.config, image)
                if status == 200 and mime in {"image/jpeg", "image/png", "image/webp", "image/avif"}:
                    return data, mime
        raise LookupError("封面不可用")

    async def resolve(self, site_id: str, request: PlayRequest, *, prefix: str) -> Resolved:
        module = await asyncio.to_thread(self._get, site_id)
        ticket = self._ticket(module, request.ticket)
        params = ResolveParams(
            mediaId=ticket.media_id,
            entryEpisodeId=ticket.episode,
            selection=request.selection,
            reason=request.reason,
        )
        async with self._slots:
            data = Playback.model_validate(await invoke(module, "resolve", params))
        if data.expiresAt is not None and data.expiresAt <= time() * 1000:
            raise TvBoxError("播放地址已过期")
        qualities = self._qualities(module, data.streams, prefix)
        if not qualities:
            raise TvBoxError("没有符合站点配置的可播放线路")
        return Resolved(
            episodes=data.episodes, chosen=data.chosen, qualities=qualities, expiresAt=data.expiresAt
        )

    def _qualities(self, module: Module, streams: Sequence[object], prefix: str) -> list[Quality]:
        result: list[Quality] = []
        seen: set[str] = set()
        for raw in streams[:32]:
            try:
                stream = Stream.model_validate(raw)
                url = str(module.config.address(stream.url))
            except (ValueError, httpx.InvalidURL):
                continue
            if url in seen:
                continue
            seen.add(url)
            mime = HLS if stream.format == "hls" else "video/mp4"
            label = stream.label or stream.serverId or f"线路 {len(result) + 1}"
            result.append(
                Quality(
                    label=label,
                    mime_type=mime,
                    source_id=_digest(stream.serverId or "", label, stream.format, str(len(result))),
                    url=self.streams.issue(
                        module.config.id,
                        url,
                        mime,
                        stream.safe_headers(),
                        allow_http=False,
                        prefix=f"{prefix}/stream/{module.revision}",
                        allowed_hosts=module.config.hosts,
                    ),
                )
            )
            if len(result) >= 6:
                break
        return result

    async def check_revision(self, site_id: str, revision: str) -> None:
        current = await asyncio.to_thread(self._get, site_id)
        if current.revision != revision:
            raise LookupError("站点已变更")
