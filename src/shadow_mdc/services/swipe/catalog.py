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
from time import monotonic, time
from typing import Literal

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from ...config import Settings
from ..pan_common import SingleFlight
from ..playback import type_name_banned
from ..tvbox_http import TvBoxError
from ..tvbox_stream import HLS, BrowserStreams
from .content import (
    ArticleBody,
    Block,
    Card,
    Category,
    Detail,
    Episode,
    Facets,
    Home,
    Metadata,
    Page,
    Section,
)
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
    capabilities: list[
        Literal[
            "feed",
            "home",
            "catalog",
            "search",
            "sections",
            "articles",
            "suggest",
            "trending",
            "filters",
            "searchFilters",
        ]
    ] = Field(min_length=1, max_length=12)


class Directory(BaseModel):
    sites: list[Site] = Field(default_factory=list)
    unavailable: int = 0


class Listing(BaseModel):
    items: list[object]
    next: str | None = Field(default=None, max_length=2048)


class Media(Metadata):
    id: Identifier
    title: str = Field(min_length=1, max_length=500)
    cover: object = None
    summary: str = Field(default="", max_length=5000)
    entryEpisodeId: Identifier | None = None
    durationSec: int | float | None = Field(default=None, ge=0, le=864000)


@dataclass(frozen=True, slots=True)
class Ticket:
    revision: str
    card: Card
    episode: str | None


class RawDetail(BaseModel):
    id: Identifier
    episodes: list[Episode] = Field(max_length=501)
    related: list[object] = Field(default_factory=list)
    mediaId: Identifier | None = None
    contentText: str = Field(default="", max_length=200000)
    contentHtml: str = Field(default="", max_length=300000)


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


_PROXY_SITES = TypeAdapter(frozenset[PluginId])


_DESCRIBE_FAILURE_TTL = 60.0
_FACET_CACHE_TTL = 300.0


@lru_cache(maxsize=8)
def _load_registrations(
    path_str: str,
    mtime_ns: int,
    ctime_ns: int,
    size: int,
    ino: int,
    proxy_url: str | None,
) -> tuple[tuple[Registration, ...], int]:
    del mtime_ns, ctime_ns, size, ino
    try:
        content = json.loads(Path(path_str).read_text(encoding="utf-8-sig"))
        if not isinstance(content, dict):
            return (), 1
        entries = content.get("swipe_plugins", [])
        proxy_sites = _PROXY_SITES.validate_python(content.get("swipe_proxy_sites", []))
    except FileNotFoundError:
        return (), 0
    except (ValueError, OSError, RecursionError):
        return (), 1
    if not isinstance(entries, list):
        return (), 1
    entries_by_id: dict[str, Registration] = {}
    invalid: set[str] = set()
    failed = max(0, len(entries) - 100)
    for raw in entries[:100]:
        try:
            config = Registration.model_validate(raw)
            if config.id in proxy_sites:
                config = config.routed(proxy_url)
            if config.endpoint:
                config.address(config.endpoint)
            for url in config.read_post_urls:
                if str(config.address(url)) != url:
                    raise TvBoxError("查询接口需要完整规范地址")
        except (ValueError, httpx.InvalidURL):
            failed += 1
            continue
        if config.id in entries_by_id:
            invalid.add(config.id)
        entries_by_id[config.id] = config
    return (
        tuple(v for k, v in entries_by_id.items() if v.enabled and k not in invalid),
        failed + len(invalid),
    )


def _registrations(settings: Settings) -> tuple[list[Registration], int]:
    path = settings.playback_sites_path or settings.data_dir / "playback-sites.local.json"
    try:
        stat = path.stat()
    except FileNotFoundError:
        return [], 0
    except OSError:
        return [], 1
    items, failed = _load_registrations(
        str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino, settings.proxy_url
    )
    return list(items), failed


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
        config.id, str(config.allow_mature), config.endpoint or "", source, str(config.proxy or ""),
        json.dumps(config.settings, sort_keys=True), json.dumps(sorted(config.hosts)),
        json.dumps(sorted(config.media_hosts)), json.dumps(sorted(config.read_post_urls)),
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
        self._descriptions: OrderedDict[str, tuple[Site | None, float]] = OrderedDict()
        self._categories_cache: OrderedDict[str, tuple[float, list[Category]]] = OrderedDict()
        self._filters_cache: OrderedDict[tuple[str, str | None], tuple[float, Facets]] = OrderedDict()
        self._categories_flight: SingleFlight[list[Category]] = SingleFlight()
        self._filters_flight: SingleFlight[Facets] = SingleFlight()
        self._tickets: OrderedDict[str, Ticket] = OrderedDict()
        self._pictures: OrderedDict[str, tuple[str, Fetch]] = OrderedDict()

    async def directory(self) -> Directory:
        configs, failed = await asyncio.to_thread(_registrations, self.settings)

        async def describe(config: Registration) -> Site | None:
            try:
                async with self._slots:
                    module = await asyncio.to_thread(_module, self.settings, config)
                    now = monotonic()
                    cached = self._descriptions.get(module.revision)
                    if cached is not None and cached[1] > now:
                        self._descriptions.move_to_end(module.revision)
                        return cached[0]
                    # Cache failures briefly so a broken plugin does not fork on every
                    # pagination, while transient timeouts recover automatically.
                    try:
                        site = Site.model_validate(await invoke(module, "describe"))
                    except (ValueError, TimeoutError):
                        site = None
                    if site and site.id != config.id:
                        site = None
                    deadline = float("inf") if site is not None else monotonic() + _DESCRIBE_FAILURE_TTL
                    self._descriptions[module.revision] = (site, deadline)
                    self._descriptions.move_to_end(module.revision)
                    while len(self._descriptions) > 128:
                        self._descriptions.popitem(last=False)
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

    def current_tickets(self, cards: list[Card]) -> set[str]:
        """Check a recent batch against enabled modules, reading the registrations once."""
        ids = {c.site[4:] for c in cards if c.site.startswith("hpp:")}
        if not ids:
            return set()
        configs, _ = _registrations(self.settings)
        revisions: dict[str, str] = {}
        for config in configs:
            if config.id in ids:
                with suppress(OSError, LookupError, ValueError):
                    revisions["hpp:" + config.id] = _module(self.settings, config).revision
        return {
            card.ticket for card in cards
            if (ticket := self._tickets.get(card.ticket)) and ticket.revision == revisions.get(card.site)
        }

    async def categories(self, site_id: str) -> list[Category]:
        module = await asyncio.to_thread(self._get, site_id)
        now = monotonic()
        cached = self._categories_cache.get(module.revision)
        if cached is not None and cached[0] > now:
            self._categories_cache.move_to_end(module.revision)
            return list(cached[1])

        async def load() -> list[Category]:
            async with self._slots:
                result = Listing.model_validate(await invoke(module, "categories"))
            categories: list[Category] = []
            for raw in result.items[:200]:
                with suppress(ValidationError):
                    category = Category.model_validate(raw)
                    if not type_name_banned(category.label):
                        categories.append(
                            category.model_copy(
                                update={
                                    "children": [
                                        c for c in category.children if not type_name_banned(c.label)
                                    ]
                                }
                            )
                        )
            if result.items and not categories:
                raise TvBoxError("未找到可用分类")
            self._categories_cache[module.revision] = (monotonic() + _FACET_CACHE_TTL, categories)
            self._categories_cache.move_to_end(module.revision)
            while len(self._categories_cache) > 64:
                self._categories_cache.popitem(last=False)
            return list(categories)

        return await self._categories_flight.run(module.revision, load)

    async def filters(self, site_id: str, category: str | None) -> Facets:
        module = await asyncio.to_thread(self._get, site_id)
        key = (module.revision, category)
        now = monotonic()
        cached = self._filters_cache.get(key)
        if cached is not None and cached[0] > now:
            self._filters_cache.move_to_end(key)
            return cached[1]

        async def load() -> Facets:
            async with self._slots:
                result = await invoke(module, "filters", PageParams(categoryId=category))
            facets = Facets.model_validate(result)
            self._filters_cache[key] = (monotonic() + _FACET_CACHE_TTL, facets)
            self._filters_cache.move_to_end(key)
            while len(self._filters_cache) > 128:
                self._filters_cache.popitem(last=False)
            return facets

        flight_key = f"{module.revision}\0{category or ''}"
        return await self._filters_flight.run(flight_key, load)

    async def suggest(self, site_id: str, query: str) -> list[str]:
        module = await asyncio.to_thread(self._get, site_id)
        async with self._slots:
            result = Listing.model_validate(await invoke(module, "suggest", PageParams(query=query)))
        return list(
            dict.fromkeys(
                item.strip()
                for item in result.items
                if isinstance(item, str) and 0 < len(item.strip()) <= 160 and not type_name_banned(item)
            )
        )[:16]

    def _image(self, module: Module, raw: object, prefix: str) -> str | None:
        image = _poster(module.config, raw)
        if not image:
            return None
        key = secrets.token_urlsafe(18)
        self._pictures[key] = module.revision, image
        if len(self._pictures) > 4096:
            self._pictures.popitem(last=False)
        return f"{prefix}/{module.config.id}/cover/{key}"

    def _issue(self, module: Module, item: Media, prefix: str, article: bool = False) -> Card:
        key = secrets.token_urlsafe(18)
        metadata = Metadata.model_validate(item.model_dump())
        metadata.description = metadata.description or item.summary
        card = Card(
            **metadata.model_dump(),
            id=item.id,
            title=item.title,
            ticket=key,
            site="hpp:" + module.config.id,
            kind="article" if article else "video",
            cover=self._image(module, item.cover, prefix),
            duration=int(item.durationSec) if item.durationSec else None,
        )
        self._tickets[key] = Ticket(module.revision, card, item.entryEpisodeId)
        if len(self._tickets) > 2048:
            self._tickets.popitem(last=False)
        return card

    async def restore(
        self, site: str, media_id: str, title: str, episode: str | None, prefix: str,
    ) -> Card:
        module = await asyncio.to_thread(self._get, site)
        return self._issue(module, Media(id=media_id, title=title[:500], entryEpisodeId=episode), prefix)

    def _cards(
        self, module: Module, entries: Sequence[object], prefix: str, article: bool = False
    ) -> list[Card]:
        cards: dict[str, Card] = {}
        for raw in entries[:100]:
            with suppress(ValidationError):
                item = Media.model_validate(raw)
                if item.id not in cards and not item.excluded() and not type_name_banned(item.title):
                    cards[item.id] = self._issue(module, item, prefix, article)
        return list(cards.values())

    async def home(self, site_id: str, params: PageParams, *, prefix: str) -> Home:
        module = await asyncio.to_thread(self._get, site_id)
        async with self._slots:
            result = Listing.model_validate(await invoke(module, "home", params))
        sections: list[Section] = []
        remaining = 300
        for raw in result.items[:40]:
            if not isinstance(raw, dict) or not isinstance(raw.get("items"), list) or not remaining:
                continue
            with suppress(ValidationError):
                section = Section.model_validate({**raw, "items": []})
                if type_name_banned(section.title):
                    continue
                section.items = self._cards(module, raw["items"][:remaining], prefix)
                remaining -= len(section.items)
                if section.items or section.more:
                    sections.append(section)
        if result.items and not sections:
            raise TvBoxError("首页未返回可用分区")
        return Home(items=sections, nextCursor=result.next if result.next != params.cursor else None)

    async def page(self, site_id: str, params: PageParams, *, prefix: str, article: bool = False) -> Page:
        module = await asyncio.to_thread(self._get, site_id)
        async with self._slots:
            result = Listing.model_validate(await invoke(module, "articles" if article else "list", params))
        cards = self._cards(module, result.items, prefix, article)
        if result.items and not cards:
            raise TvBoxError("该页没有符合要求的卡片")
        return Page(items=cards, nextCursor=result.next if result.next != params.cursor else None)

    async def detail(self, site_id: str, key: str, *, prefix: str) -> Detail:
        module = await asyncio.to_thread(self._get, site_id)
        ticket = self._ticket(module, key)
        card = ticket.card
        article = card.kind == "article"
        params = ResolveParams(
            mediaId=card.id,
            entryEpisodeId=ticket.episode,
            reason="play",
            selection=None,
            article=article,
        )
        async with self._slots:
            raw = await invoke(module, "detail", params)
        extra = RawDetail.model_validate(raw)
        if extra.id != card.id or not isinstance(raw, dict):
            raise TvBoxError("详情与卡片不符")
        media = Media.model_validate(
            {
                **card.model_dump(exclude={"cover"}),
                **raw,
                "description": raw.get("description") or raw.get("summary") or card.description,
            }
        )
        if media.excluded() or type_name_banned(media.title):
            raise LookupError
        fields = Metadata.model_validate(media.model_dump()).model_dump()
        if media.cover:
            fields["cover"] = self._image(module, media.cover, prefix)
        blocks: list[Block] = []
        if article and extra.contentHtml:
            body = ArticleBody(lambda url: self._image(module, url, prefix))
            blocks = body.parse(extra.contentHtml)
        if article and not blocks and extra.contentText:
            blocks = [Block(kind="text", text=extra.contentText)]
        linked = None
        if article and extra.mediaId:
            linked = self._issue(module, Media(id=extra.mediaId, title="关联影片"), prefix)
        return Detail(
            **{**card.model_dump(), **fields, "title": media.title},
            episodes=extra.episodes,
            blocks=blocks,
            linked=linked,
            related=self._cards(module, extra.related[:36], prefix),
        )

    def _ticket(self, module: Module, key: str) -> Ticket:
        ticket = self._tickets.get(key)
        if not ticket or ticket.revision != module.revision:
            raise LookupError("来源已变更或卡片已过期。请重新加载")
        return ticket

    async def cover(self, site_id: str, key: str) -> tuple[bytes, str]:
        module = await asyncio.to_thread(self._get, site_id)
        revision, image = self._pictures[key]
        if revision == module.revision:
            async with self._images, asyncio.timeout(8):
                response = await read_resource(module.config, image)
                mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if response.status == 200 and mime in {"image/jpeg", "image/png", "image/webp", "image/avif"}:
                    return response.body, mime
        raise LookupError("封面不可用")

    async def resolve(self, site_id: str, request: PlayRequest, *, prefix: str) -> Resolved:
        module = await asyncio.to_thread(self._get, site_id)
        ticket = self._ticket(module, request.ticket)
        params = ResolveParams(
            mediaId=ticket.card.id,
            article=ticket.card.kind == "article",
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
                url = str(module.config.address(stream.url, playback=True))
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
                        proxy=module.config.proxy,
                        allowed_hosts=module.config.playback_hosts,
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
