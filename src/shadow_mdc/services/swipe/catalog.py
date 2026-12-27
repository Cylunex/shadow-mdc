"""Discover local swipe plugins and expose validated, site-scoped cards and playback."""

import asyncio
import base64
import hmac
import json
import re
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from time import monotonic, time
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from ...config import Settings
from ...media.local_playback import WorkSubtitle
from ...media.subtitle_validation import checked_webvtt, srt_to_webvtt
from ..pan_common import SingleFlight
from ..playback import type_name_banned
from ..tvbox_http import TvBoxError, open_remote
from ..tvbox_stream import HLS, BrowserStreams, playback_account
from .content import (
    ArticleBody,
    Block,
    Card,
    Category,
    Counts,
    Detail,
    Episode,
    EpisodePage,
    Facets,
    Home,
    Metadata,
    Page,
    Playlist,
    Section,
)
from .host import (
    EpisodeParams,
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
from .posters import PosterCache


class Site(BaseModel):
    id: PluginId
    sourceId: PluginId | None = None
    revision: str = Field(default="", exclude=True)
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
            "episodes",
        ]
    ] = Field(min_length=1, max_length=12)


type CheckResult = Literal["untested", "passed", "failed"]


class Checks(BaseModel):
    home: CheckResult = "untested"
    search: CheckResult = "untested"
    detail: CheckResult = "untested"
    episodes: CheckResult = "untested"
    resolve: CheckResult = "untested"


@dataclass(frozen=True, slots=True)
class ActivePlugin:
    module: Module
    site: Site
    rejected: str | None = None


class Directory(BaseModel):
    sites: list[Site] = Field(default_factory=list)
    unavailable: int = 0
    unsupported: dict[str, list[str]] = Field(default_factory=dict)
    stale: list[str] = Field(default_factory=list)
    checks: dict[str, Checks] = Field(default_factory=dict)
    rejectedChecks: dict[str, Checks] = Field(default_factory=dict)


class Missing(BaseModel):
    missing: list[Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]{0,95}$")]] = Field(
        min_length=1, max_length=32
    )


class Listing(BaseModel):
    items: list[object]
    next: str | None = Field(default=None, max_length=2048)


class Media(Metadata):
    id: Identifier
    season: int | None = Field(default=None, ge=0, le=9999)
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
    native_id: str
    account: str = field(default_factory=playback_account.get)


class Locator(BaseModel):
    media_id: Identifier
    season: int | None
    entry: Identifier | None
    article: bool
    expires: int


def _public_id(item: Media) -> str:
    if item.season is not None:
        return f":mdc:s{item.season}:{item.id}"
    return ":mdc:raw:" + item.id if item.id.startswith(":mdc:") else item.id


class RawPlaylist(Counts):
    id: Identifier
    season: int | None = Field(default=None, ge=0)
    label: str | None = Field(default=None, max_length=128)
    next: str | None = Field(default=None, max_length=2048)
    offset: int | None = Field(default=None, ge=0)
    incomplete: bool = False
    complete: bool | None = None


class RawEpisodePage(BaseModel):
    episodes: list[Episode] = Field(max_length=500)
    playlist: RawPlaylist


@dataclass(frozen=True, slots=True)
class EpisodePosition:
    prefix: str
    ticket: str
    params: EpisodeParams
    seen: frozenset[str]
    consumed: frozenset[tuple[str | None, int]]
    deadline: float
    playlist: Playlist
    empty: int


class RawDetail(Counts):
    id: Identifier
    episodes: list[Episode] = Field(max_length=501)
    playlists: list[RawPlaylist] = Field(default_factory=list, max_length=128)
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
    episodes: list[Episode] = Field(min_length=1, max_length=501)
    streams: list[object]
    subtitles: list[object] = Field(default_factory=list)
    expiresAt: int | None = None


class Quality(BaseModel):
    url: str
    label: str
    mime_type: str
    source_id: str


class Resolved(BaseModel):
    official_page: str | None = None
    episodes: list[Episode]
    chosen: Episode
    qualities: list[Quality]
    subtitles: list[WorkSubtitle] = Field(default_factory=list)
    expiresAt: int | None
    requested_episode_id: str | None = None
    actual_source_id: str | None = None
    fallback_reason: str | None = None
    attempt_id: str | None = None


class Caption(Resource):
    id: Identifier | None = None
    format: Literal["srt", "webvtt", "vtt"] | None = None
    label: str | None = Field(default=None, max_length=128)
    language: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,35}$")
    default: bool = False
    forced: bool = False
    hearing_impaired: bool = False


@dataclass(frozen=True, slots=True)
class CaptionTicket:
    revision: str
    prefix: str
    deadline: float
    track: Caption
    account: str = field(default_factory=playback_account.get)


class PlayRequest(BaseModel):
    ticket: str = Field(max_length=1100)
    relocate: bool = False
    selection: Selection | None = None
    reason: Literal["play", "preload", "refresh"] = "play"
    policy: Literal["auto", "prefer", "locked"] | None = None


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
    if config.source_id:
        source = directory / config.source_id
        if source.is_symlink() or source.resolve().parent != directory:
            raise LookupError("插件来源不可用")
        directory = source
    path = directory / (config.id + ".js")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2**21:
        raise LookupError("插件文件不可用")
    stat = path.stat()
    return _read(config, path, stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=16)
def _read(config: Registration, path: Path, mtime: int, ctime: int) -> Module:
    source = path.read_text(encoding="utf-8-sig")
    revision = _digest(
        f"{config.source_id}/{config.id}" if config.source_id else config.id,
        str(config.allow_mature),
        config.endpoint or "",
        source,
        str(config.proxy or ""),
        json.dumps(config.settings, sort_keys=True),
        json.dumps(sorted(config.hosts)),
        json.dumps(sorted(config.media_hosts)),
        json.dumps(sorted(config.read_post_urls)),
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
        self._web_key = secrets.token_bytes(32)
        self._directory_lock = asyncio.Lock()
        self.streams = BrowserStreams()
        self._slots = asyncio.Semaphore(4)
        self._images = asyncio.Semaphore(6)
        self._poster_cache = PosterCache()
        self._descriptions: OrderedDict[str, tuple[Site | Missing | None, float]] = OrderedDict()
        self._active: dict[str, ActivePlugin] = {}
        self._previous: dict[str, ActivePlugin] = {}
        self._checks: OrderedDict[str, Checks] = OrderedDict()
        self._episodes: OrderedDict[str, EpisodePosition] = OrderedDict()
        self._issued: OrderedDict[tuple[str, str, str, str], tuple[float, Episode]] = OrderedDict()
        self._categories_cache: OrderedDict[str, tuple[float, list[Category]]] = OrderedDict()
        self._filters_cache: OrderedDict[tuple[str, str | None], tuple[float, Facets]] = OrderedDict()
        self._categories_flight: SingleFlight[list[Category]] = SingleFlight()
        self._filters_flight: SingleFlight[Facets] = SingleFlight()
        self._tickets: OrderedDict[str, Ticket] = OrderedDict()
        self._pictures: OrderedDict[str, tuple[str, str, Fetch]] = OrderedDict()
        self._captions: OrderedDict[str, CaptionTicket] = OrderedDict()

    async def directory(self) -> Directory:
        async with self._directory_lock:
            return await self._directory()

    async def _directory(self) -> Directory:
        configs, failed = await asyncio.to_thread(_registrations, self.settings)
        candidates: dict[str, Module] = {}

        async def describe(config: Registration) -> Site | Missing | None:
            try:
                async with self._slots:
                    module = await asyncio.to_thread(_module, self.settings, config)
                    candidates[config.id] = module
                    now = monotonic()
                    cached = self._descriptions.get(module.revision)
                    if cached is not None and cached[1] > now:
                        self._descriptions.move_to_end(module.revision)
                        return cached[0]
                    # Cache failures briefly so a broken plugin does not fork on every
                    # pagination, while transient timeouts recover automatically.
                    try:
                        raw = await invoke(module, "describe")
                        if isinstance(raw, dict) and "missing" in raw:
                            missing = Missing.model_validate(raw)
                            self._descriptions[module.revision] = (missing, float("inf"))
                            while len(self._descriptions) > 128:
                                self._descriptions.popitem(last=False)
                            return missing
                        site = Site.model_validate(raw)
                    except (ValueError, TimeoutError):
                        site = None
                    if site and site.id != config.id:
                        site = None
                    if site:
                        site.revision = module.revision
                        site.sourceId = config.source_id
                    deadline = float("inf") if site is not None else monotonic() + _DESCRIBE_FAILURE_TTL
                    self._descriptions[module.revision] = (site, deadline)
                    self._descriptions.move_to_end(module.revision)
                    while len(self._descriptions) > 128:
                        self._descriptions.popitem(last=False)
                    return site
            except (OSError, ValueError, LookupError, TimeoutError):
                return None

        sites = await asyncio.gather(*(describe(config) for config in configs))
        current, _ = await asyncio.to_thread(_registrations, self.settings)
        if current != configs:
            raise LookupError("插件配置已变化。请重新读取")
        active: dict[str, ActivePlugin] = {}
        for config, site in zip(configs, sites, strict=True):
            candidate = candidates.get(config.id)
            if not candidate:
                continue
            previous = self._active.get(config.id)
            if previous and previous.module.config != config:
                previous = None
                self._previous.pop(config.id, None)
            if isinstance(site, Site):
                if (
                    previous
                    and previous.rejected == candidate.revision
                    and "failed" in self._checks.get(candidate.revision, Checks()).model_dump().values()
                ):
                    active[config.id] = previous
                else:
                    if previous and previous.module.revision != candidate.revision:
                        self._previous[config.id] = previous
                    active[config.id] = ActivePlugin(candidate, site)
            elif (
                previous
                and previous.module.config == config
                and previous.module.revision != candidate.revision
            ):
                # Only a replacement file may fall back. Never revive a removed file or an old allowlist.
                active[config.id] = ActivePlugin(previous.module, previous.site, candidate.revision)
        self._active = active
        self._previous = {key: value for key, value in self._previous.items() if key in active}
        return Directory(
            sites=[plugin.site for plugin in active.values()],
            unavailable=failed + len(sites) - len(active),
            stale=["hpp:" + key for key, plugin in active.items() if plugin.rejected],
            rejectedChecks={
                "hpp:" + key: self._checks[plugin.rejected]
                for key, plugin in active.items()
                if plugin.rejected and plugin.rejected in self._checks
            },
            checks={
                "hpp:" + key: self._checks.get(plugin.module.revision, Checks())
                for key, plugin in active.items()
            },
            unsupported={
                "hpp:" + c.id: s.missing
                for c, s in zip(configs, sites, strict=True)
                if isinstance(s, Missing)
            },
        )

    def _get(self, site_id: str) -> Module:
        configs, _ = _registrations(self.settings)
        config = next((row for row in configs if row.id == site_id), None)
        if not config:
            raise LookupError("站点未启用")
        return self._selected(config)

    def _selected(self, config: Registration) -> Module:
        candidate = _module(self.settings, config)
        previous = self._active.get(config.id)
        if previous and previous.rejected == candidate.revision and previous.module.config == config:
            return previous.module
        return candidate

    @asynccontextmanager
    async def _observe(self, module: Module, stage: str | None) -> AsyncIterator[None]:
        # Mark success only after the entire public response has passed validation.
        async with self._slots:
            try:
                yield
                await self.check_revision(module.config.id, module.revision)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._record(module, stage, "failed")
                raise
            else:
                self._record(module, stage, "passed")

    def _record(self, module: Module, stage: str | None, result: CheckResult) -> None:
        if not stage:
            return
        checks = self._checks.get(module.revision, Checks())
        if result == "failed" and checks.model_dump().get(stage) == "untested":
            current = self._active.get(module.config.id)
            previous = self._previous.get(module.config.id)
            if (
                current
                and previous
                and current.module.revision == module.revision
                and previous.module.config == module.config
                and self._checks.get(previous.module.revision, Checks()).model_dump().get(stage) == "passed"
            ):
                # Never replay an old request with a different module. New browsing will use
                # the last revision that demonstrated this capability under identical grants.
                self._active[module.config.id] = ActivePlugin(previous.module, previous.site, module.revision)
                self._previous.pop(module.config.id, None)
        self._checks[module.revision] = checks.model_copy(update={stage: result})
        self._checks.move_to_end(module.revision)
        while len(self._checks) > 128:
            self._checks.popitem(last=False)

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
                    revisions["hpp:" + config.id] = self._selected(config).revision
        return {
            card.ticket
            for card in cards
            if (ticket := self._tickets.get(card.ticket))
            and ticket.revision == revisions.get(card.site)
            and ticket.account == playback_account.get()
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
        self._pictures[key] = module.revision, playback_account.get(), image
        if len(self._pictures) > 4096:
            self._pictures.popitem(last=False)
        return f"{prefix}/{module.config.id}/cover/{key}"

    def _signature(self, module: Module, prefix: str, payload: str) -> str:
        owner = playback_account.get()
        secret = bytes.fromhex(owner) if owner else self._web_key
        data = f"swipe-card-v1|{prefix}|{module.revision}|{payload}".encode()
        return hmac.digest(secret, data, "sha256").hex()

    async def renew(self, site: str, key: str, handle: str, prefix: str) -> str:
        if key in self._tickets:
            return key
        return (await self.recover(site, handle, prefix)).ticket

    async def recover(self, site: str, handle: str, prefix: str) -> Card:
        module = await asyncio.to_thread(self._get, site)
        encoded, _, signature = handle.partition(".")
        if not re.fullmatch("[0-9a-f]{64}", signature) or not hmac.compare_digest(
            signature, self._signature(module, prefix, encoded)
        ):
            raise LookupError
        locator = Locator.model_validate_json(base64.urlsafe_b64decode(encoded))
        if locator.expires <= time():
            raise LookupError
        media = Media(
            id=locator.media_id,
            title=locator.media_id[:200],
            season=locator.season,
            entryEpisodeId=locator.entry,
        )
        return self._issue(module, media, prefix, locator.article)

    def _issue(self, module: Module, item: Media, prefix: str, article: bool = False) -> Card:
        key = secrets.token_urlsafe(18)
        metadata = Metadata.model_validate(item.model_dump())
        metadata.description = metadata.description or item.summary
        recovery = None
        # Only plain catalogue identifiers are portable. URLs, headers and module state
        # never leave the current in-memory ticket.
        if all(
            re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value)
            for value in (item.id, item.entryEpisodeId or "none")
        ):
            locator = Locator(
                media_id=item.id,
                season=item.season,
                entry=item.entryEpisodeId,
                article=article,
                expires=int(time()) + 86400,
            )
            encoded = base64.urlsafe_b64encode(locator.model_dump_json().encode()).decode()
            recovery = encoded + "." + self._signature(module, prefix, encoded)
        card = Card(
            **metadata.model_dump(),
            id=_public_id(item),
            season=item.season,
            recovery=recovery,
            title=item.title,
            ticket=key,
            site="hpp:" + module.config.id,
            kind="article" if article else "video",
            cover=self._image(module, item.cover, prefix),
            duration=int(item.durationSec) if item.durationSec else None,
        )
        self._tickets[key] = Ticket(module.revision, card, item.entryEpisodeId, item.id)
        if len(self._tickets) > 2048:
            self._tickets.popitem(last=False)
        return card

    async def restore(
        self,
        site: str,
        media_id: str,
        title: str,
        episode: str | None,
        prefix: str,
    ) -> Card:
        module = await asyncio.to_thread(self._get, site)
        season = None
        if match := re.fullmatch(r":mdc:s([0-9]{1,4}):([A-Za-z0-9_-]+)", media_id):
            season, media_id = int(match[1]), match[2]
        return self._issue(
            module,
            Media(
                id=media_id,
                title=title[:500],
                entryEpisodeId=episode,
                season=season,
            ),
            prefix,
        )

    def _cards(
        self, module: Module, entries: Sequence[object], prefix: str, article: bool = False
    ) -> list[Card]:
        cards: dict[str, Card] = {}
        for raw in entries[:100]:
            with suppress(ValidationError):
                item = Media.model_validate(raw)
                key = _public_id(item)
                if key not in cards and not item.excluded() and not type_name_banned(item.title):
                    cards[key] = self._issue(module, item, prefix, article)
        return list(cards.values())

    async def home(self, site_id: str, params: PageParams, *, prefix: str) -> Home:
        module = await asyncio.to_thread(self._get, site_id)
        async with self._observe(module, "home"):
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
        home = not params.categoryId and not params.sectionId
        stage = "search" if params.query else "home" if home else None
        async with self._observe(module, None if article else stage):
            raw = await invoke(module, "articles" if article else "list", params)
            result = Listing.model_validate(raw)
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
            mediaId=ticket.native_id,
            season=card.season,
            entryEpisodeId=ticket.episode,
            reason="play",
            selection=None,
            article=article,
        )
        async with self._observe(module, "detail"):
            raw = await invoke(module, "detail", params)
            extra = RawDetail.model_validate(raw)
            if extra.id != ticket.native_id or not isinstance(raw, dict):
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
                episodeCount=extra.episodeCount,
                totalEpisodes=extra.totalEpisodes,
                playlists=[
                    self._playlist(
                        prefix, card, line, [e for e in extra.episodes if e.playlistId == line.id], extra
                    )
                    for line in extra.playlists
                ],
                blocks=blocks,
                linked=linked,
                related=self._cards(module, extra.related[:36], prefix),
            )

    def _playlist(
        self,
        prefix: str,
        card: Card,
        raw: RawPlaylist,
        rows: list[Episode],
        counts: Counts,
        previous: EpisodePosition | None = None,
    ) -> Playlist:
        seen = (previous.seen if previous else frozenset()) | frozenset(ep.id for ep in rows)
        consumed = previous.consumed if previous else frozenset()
        empty = 0 if rows else (previous.empty if previous else 0) + 1
        if previous:
            consumed = consumed | {(previous.params.cursor, previous.params.offset)}
        count = raw.episodeCount if raw.episodeCount is not None else counts.episodeCount
        total = raw.totalEpisodes if raw.totalEpisodes is not None else counts.totalEpisodes
        more = raw.offset is not None or bool(raw.next)
        cursor = (previous.params.cursor if previous else None) if raw.offset is not None else raw.next
        params = EpisodeParams(
            mediaId=self._tickets[card.ticket].native_id,
            playlistId=raw.id,
            cursor=cursor,
            offset=raw.offset or 0,
            label=raw.label,
            season=raw.season if raw.season is not None else card.season,
        )
        can_load = (
            more
            and empty < 4
            and len(seen) < 10000
            and len(consumed) < 256
            and (params.cursor, params.offset) not in consumed
        )
        page = Playlist(
            season=params.season,
            id=raw.id,
            label=raw.label,
            loaded=len(seen),
            episodeCount=count,
            totalEpisodes=total,
            complete=not more
            and not raw.incomplete
            and (count == len(seen) if count is not None else raw.complete is True),
            nextCursor=secrets.token_urlsafe(24) if can_load else None,
        )
        if page.nextCursor:
            self._episodes[page.nextCursor] = EpisodePosition(
                prefix,
                card.ticket,
                params,
                seen,
                consumed,
                monotonic() + 3600,
                page,
                empty,
            )
            while len(self._episodes) > 256:
                self._episodes.popitem(last=False)
        return page

    async def episodes(
        self,
        site_id: str,
        key: str,
        playlist_id: str,
        cursor: str,
        *,
        prefix: str,
    ) -> EpisodePage:
        module = await asyncio.to_thread(self._get, site_id)
        card = self._ticket(module, key).card
        pos = self._episodes[cursor]
        if pos.deadline < monotonic() or (pos.ticket, pos.prefix, pos.playlist.id) != (
            key,
            prefix,
            playlist_id,
        ):
            raise LookupError
        async with self._observe(module, "episodes"):
            result = RawEpisodePage.model_validate(await invoke(module, "episodes", pos.params))
            if pos.params.season is not None and pos.params.season != result.playlist.season:
                raise TvBoxError("分集季号已变化。请重新加载")
            if result.playlist.id != playlist_id or any(e.playlistId != playlist_id for e in result.episodes):
                raise TvBoxError("分集与播放列表不符")
            rows = [e for e in result.episodes if e.id not in pos.seen]
            line = self._playlist(prefix, card, result.playlist, rows, pos.playlist, pos)
            # Only accept selections issued for this ticket, never client-supplied metadata.
            for ep in rows:
                self._issued[prefix, key, playlist_id, ep.id] = monotonic() + 86400, ep
            while len(self._issued) > 10000:
                self._issued.popitem(last=False)
            return EpisodePage(episodes=rows, playlist=line)

    def _ticket(self, module: Module, key: str) -> Ticket:
        ticket = self._tickets.get(key)
        if not ticket or ticket.revision != module.revision or ticket.account != playback_account.get():
            raise LookupError("来源已变更或卡片已过期。请重新加载")
        self._tickets.move_to_end(key)
        return ticket

    async def cover(self, site_id: str, key: str) -> tuple[bytes, str]:
        module = await asyncio.to_thread(self._get, site_id)
        revision, account, image = self._pictures[key]
        if revision != module.revision or account != playback_account.get():
            raise LookupError("封面不可用")

        async def fetch() -> tuple[bytes, str]:
            async with self._images, asyncio.timeout(8):
                response = await read_resource(module.config, image)
                mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if (
                    response.status == 200
                    and response.body
                    and mime in {"image/jpeg", "image/png", "image/webp", "image/avif"}
                ):
                    return response.body, mime
            raise LookupError("封面不可用")

        return await self._poster_cache.get(site_id, revision, image.model_dump_json(), fetch)

    async def resolve(self, site_id: str, request: PlayRequest, *, prefix: str) -> Resolved:
        module = await asyncio.to_thread(self._get, site_id)
        ticket = self._ticket(module, request.ticket)
        issued = None
        selected = request.selection
        if selected and selected.playlistId:
            saved = self._issued.get((prefix, request.ticket, selected.playlistId, selected.id))
            if saved and saved[0] > monotonic():
                issued = saved[1]
            elif request.relocate and request.reason != "preload":
                # A renewed ticket has no record of previously issued pages. Only
                # trust an exact match fetched again from the current provider.
                async with asyncio.timeout(10):
                    detail = await self.detail(site_id, request.ticket, prefix=prefix)
                    line = next((p for p in detail.playlists if p.id == selected.playlistId), None)
                    rows = detail.episodes
                    for depth in range(5):
                        issued = next(
                            (
                                ep
                                for ep in rows
                                if ep.playlistId == selected.playlistId and ep.id == selected.id
                            ),
                            None,
                        )
                        if issued or not line or not line.nextCursor or depth == 4:
                            break
                        page = await self.episodes(
                            site_id,
                            request.ticket,
                            line.id,
                            line.nextCursor,
                            prefix=prefix,
                        )
                        line, rows = page.playlist, page.episodes
                    if not issued:
                        raise LookupError("分集已变化或超出恢复范围。请重新选择")
        params = ResolveParams(
            mediaId=ticket.native_id,
            season=ticket.card.season,
            article=ticket.card.kind == "article",
            entryEpisodeId=ticket.episode,
            selection=request.selection,
            issued=issued,
            reason=request.reason,
        )
        async with self._observe(module, "resolve"):
            data = Playback.model_validate(await invoke(module, "resolve", params))
            if data.expiresAt is not None and data.expiresAt <= time() * 1000:
                raise TvBoxError("播放地址已过期")
            qualities = self._qualities(module, data.streams, prefix)
            if not qualities:
                raise TvBoxError("没有符合站点配置的可播放线路")
            return Resolved(
                episodes=data.episodes,
                chosen=data.chosen,
                qualities=qualities,
                expiresAt=data.expiresAt,
                subtitles=self._tracks(module, data, prefix),
            )

    def _tracks(self, module: Module, data: Playback, prefix: str) -> list[WorkSubtitle]:
        result: list[WorkSubtitle] = []
        seen: set[str] = set()
        ttl = min(3600.0, data.expiresAt / 1000 - time()) if data.expiresAt else 3600.0
        for raw in data.subtitles[:24]:
            try:
                track = Caption.model_validate(raw)
                uri = module.config.address(track.url, playback=True)
            except (ValueError, httpx.InvalidURL):
                continue
            if str(uri) in seen:
                continue
            seen.add(str(uri))
            key = secrets.token_urlsafe(24)
            self._captions[key] = CaptionTicket(module.revision, prefix, monotonic() + ttl, track)
            result.append(
                WorkSubtitle(
                    url=f"{prefix}/{module.config.id}/subtitle/{key}.vtt",
                    track_id=_digest(module.revision, track.id) if track.id else None,
                    label=track.label or track.language or f"字幕 {len(result) + 1}",
                    language=track.language,
                    default=track.default,
                    forced=track.forced,
                    hearing_impaired=track.hearing_impaired,
                )
            )
        while len(self._captions) > 2048:
            self._captions.popitem(last=False)
        return result

    async def subtitle(self, site_id: str, key: str, prefix: str) -> str:
        ticket = self._captions[key]
        if (
            ticket.prefix != prefix
            or ticket.deadline <= monotonic()
            or ticket.account != playback_account.get()
        ):
            raise LookupError
        module = await asyncio.to_thread(self._get, site_id)
        if ticket.revision != module.revision:
            raise LookupError
        track = ticket.track
        address = module.config.address(track.url, playback=True)
        body = bytearray()
        async with (
            asyncio.timeout(8),
            self._images,
            open_remote(
                str(address),
                headers=track.safe_headers(),
                allow_http=False,
                allowed_hosts=frozenset({address.netloc.decode()}),
                proxy=module.config.proxy,
            ) as (_, response),
        ):
            if response.status_code != 200:
                raise TvBoxError("字幕暂不可用")
            async for chunk in response.aiter_raw(chunk_size=16384):
                if len(body) + len(chunk) > 2**21:
                    raise TvBoxError("字幕超出大小限制")
                body.extend(chunk)
        vtt = track.format in {"vtt", "webvtt"} or (
            track.format is None and body.startswith((b"WEBVTT", b"\xef\xbb\xbfWEBVTT"))
        )
        text = await asyncio.to_thread(checked_webvtt if vtt else srt_to_webvtt, bytes(body))
        await self.check_revision(site_id, module.revision)
        return text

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
