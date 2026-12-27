"""One feed for tube sources, HPP modules and verified TVBox catalogs."""

import asyncio
import json
import logging
import os
import random
import secrets
from collections import OrderedDict
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from time import monotonic, time
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, Field, model_validator

from ...config import Settings
from ...media import atomicfile
from ..tvbox import Card as TvCard
from ..tvbox import Episode as TvEpisode
from ..tvbox import TvBoxService
from ..tvbox_http import TvBoxError
from .catalog import Checks, PlayRequest, PluginCatalog, Quality, Resolved, Site
from .content import Card, Category, Detail, Episode, Facets, Home, Page, Person, names
from .host import Filters, Identifier, PageParams, SourceRefused
from .tube import ExternalPlayback, Tube

SourceId = Annotated[str, Field(pattern=r"^(tube|hpp|tvbox):[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
_UPSTREAM_ERRORS = (OSError, TimeoutError, ValueError, LookupError, httpx.HTTPError, httpx.InvalidURL)
logger = logging.getLogger(__name__)


class Source(Site):
    id: SourceId
    kind: Literal["tube", "hpp", "tvbox"]


class ReadStats(BaseModel):
    pages: int = 0
    cancelled: int = 0
    empty: int = 0
    failed: int = 0
    elapsedMs: int = 0


class Sources(BaseModel):
    sites: list[Source]
    unavailable: int
    unsupported: dict[str, list[str]] = Field(default_factory=dict)
    stale: list[str] = Field(default_factory=list)
    checks: dict[str, Checks] = Field(default_factory=dict)
    rejectedChecks: dict[str, Checks] = Field(default_factory=dict)
    reads: dict[str, ReadStats] = Field(default_factory=dict)


class ItemRequest(BaseModel):
    site: SourceId
    recovery: str | None = Field(default=None, max_length=1100)
    ticket: str = Field(min_length=1, max_length=1100)


class PluginRequest(BaseModel):
    site: Annotated[SourceId, Field(pattern=r"^hpp:[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]

    @property
    def key(self) -> str:
        return self.site.split(":", 1)[1]


class EpisodeRequest(BaseModel):
    ticket: str = Field(min_length=1, max_length=1100)
    playlistId: Identifier
    cursor: str = Field(min_length=1, max_length=64)


class PluginEpisodes(PluginRequest, EpisodeRequest):
    pass


class BrowseRequest(PluginRequest):
    cursor: str | None = Field(default=None, max_length=64)


class FilterRequest(PluginRequest):
    category: Identifier | None = None


class SuggestRequest(PluginRequest):
    query: str = Field(default="", max_length=160)


def _tv_episode(row: TvEpisode) -> Episode:
    return Episode(
        id=row.id,
        playlistId=row.playlist_id,
        line=row.line[:128],
        title=row.title,
        season=row.season,
        episodeNumber=row.number,
        ambiguous_line=row.ambiguous_line,
        truncated_line=row.truncated_line,
    )


def _tv_card(site: str, row: TvCard, prefix: str) -> Card:
    people = [Person(name=name, role="演员") for name in names(row.actors)]
    people.extend(Person(name=name, role="导演") for name in names(row.director))
    return Card(
        id=row.id,
        title=row.title,
        ticket=row.id,
        site=f"tvbox:{site}",
        year=int(row.year)
        if row.year.isascii() and row.year.isdigit() and len(row.year) == 4 and int(row.year) > 0
        else None,
        description=row.overview,
        badge=row.remarks,
        people=people,
        tags=names(row.tags),
        cover=f"{prefix}/tvbox/sites/{site}/items/{row.id}/image" if row.image else None,
    )


class FeedRequest(BaseModel):
    retryPages: bool = False
    progressive: bool = False
    sites: list[SourceId] = Field(default_factory=list, max_length=512)
    query: str = Field(default="", max_length=160)
    category: Identifier | None = None
    cursor: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=12, ge=1, le=48)
    section: Identifier | None = None
    filters: Filters = Field(default_factory=dict)
    sort: Identifier | None = None

    @model_validator(mode="after")
    def validate_filters(self) -> "FeedRequest":
        self.sites = list(dict.fromkeys(self.sites))
        self.query = self.query.strip()
        if self.category and (len(self.sites) != 1 or self.query):
            raise ValueError("分类需要单独选择一个站点且不填写搜索词")
        if self.section or self.filters or self.sort:
            if len(self.sites) != 1 or not self.sites[0].startswith("hpp:"):
                raise ValueError("分区与筛选需要单选插件站点")
            if self.section and (self.query or self.category or self.sort or self.filters):
                raise ValueError("首页分区不能混用分类或搜索")
            if (self.filters and not self.category and not self.query) or (self.sort and not self.category):
                raise ValueError("筛选需要分类或搜索词。排序需要分类")
        return self


class ResolveRequest(PlayRequest):
    site: SourceId
    recovery: str | None = Field(default=None, max_length=1100)


class Retry(BaseModel):
    site: SourceId
    name: str
    cursor: str
    stage: Literal["page", "waiting"] = "page"
    retryable: bool = True
    message: str | None = None


class Stop(BaseModel):
    site: SourceId
    reason: Literal["cursor_cycle", "no_new_items", "page_limit", "source_changed"]


class FeedPage(Page):
    failures: list[str]
    hasMore: bool
    retries: list[Retry] = Field(default_factory=list)
    stops: list[Stop] = Field(default_factory=list)
    siteStates: dict[SourceId, Literal["queued", "waiting", "complete", "more", "failed", "stopped"]] = Field(
        default_factory=dict
    )


@dataclass(frozen=True, slots=True)
class Progress:
    consumed: frozenset[bytes] = frozenset()
    empty: int = 0

    def advance(
        self, cursor: str | None, following: str | None, added: bool, site: str
    ) -> tuple["Progress", Stop | None]:
        consumed = self.consumed
        if cursor:
            consumed = consumed | {sha256(cursor.encode()).digest()}
        progress = Progress(consumed, 0 if added else self.empty + 1)
        if following:
            if sha256(following.encode()).digest() in consumed:
                return progress, Stop(site=site, reason="cursor_cycle")
            if progress.empty >= 4:
                return progress, Stop(site=site, reason="no_new_items")
            if len(consumed) >= 512:
                return progress, Stop(site=site, reason="page_limit")
        return progress, None


@dataclass(frozen=True, slots=True)
class Lane:
    source: Source
    cursor: str | None = None
    pending: tuple[Card, ...] = ()
    progress: Progress = Progress()
    owner: str = ""
    waiting: asyncio.Task[Page | None] | None = None


@dataclass(frozen=True, slots=True)
class Continuation:
    scope: str
    lanes: list[Lane]
    seen: list[tuple[str, str]]
    deadline: float


@dataclass(frozen=True, slots=True)
class BrowsePosition:
    scope: str
    cursor: str
    deadline: float
    progress: Progress


class ClientSession(BaseModel):
    token: str
    ttlSec: int = 86400
    library: bool = False


class SwipeHub:
    def __init__(self, settings: Settings) -> None:
        self.plugins = PluginCatalog(settings)
        self.tube = Tube(settings.swipe_upstream_url)
        self.pages: OrderedDict[str, Continuation] = OrderedDict()
        self._slots = asyncio.Semaphore(12)
        self._refusals: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._external_only: dict[str, float] = {}
        self._inflight: set[asyncio.Task[Page | None]] = set()
        self._reads: OrderedDict[tuple[str, str, str], ReadStats] = OrderedDict()
        self._browsing: OrderedDict[str, BrowsePosition] = OrderedDict()
        self._sessions_path: Path = settings.data_dir / "swipe-sessions.json"
        self._sessions: OrderedDict[bytes, tuple[float, float, bool]] = OrderedDict()
        self._load_sessions()

    def _load_sessions(self) -> None:
        try:
            if not self._sessions_path.is_file() or self._sessions_path.is_symlink():
                return
            payload = json.loads(self._sessions_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        now = time()
        mono_now = monotonic()
        for key_hex, item in payload.items():
            if not isinstance(key_hex, str) or not isinstance(item, dict):
                continue
            expires = item.get("expires_at")
            library = item.get("library")
            if isinstance(expires, (int, float)) and isinstance(library, bool) and expires > now:
                try:
                    raw = bytes.fromhex(key_hex)
                except ValueError:
                    continue
                if len(raw) == 32:
                    remaining = min(float(expires) - now, 86400.0)
                    self._sessions[raw] = (float(expires), mono_now + remaining, library)
        while len(self._sessions) > 64:
            self._sessions.popitem(last=False)

    def _save_sessions(self) -> None:
        now = time()
        mono_now = monotonic()
        for expired in [
            k for k, (wall, mono, _) in self._sessions.items() if wall <= now or mono <= mono_now
        ]:
            self._sessions.pop(expired, None)
        data = {
            key.hex(): {"expires_at": wall, "library": allowed}
            for key, (wall, _, allowed) in self._sessions.items()
        }
        try:
            self._sessions_path.parent.mkdir(parents=True, exist_ok=True)
            atomicfile.write_bytes(
                self._sessions_path,
                json.dumps(data, separators=(",", ":")).encode("utf-8"),
                fsync=False,
            )
            os.chmod(self._sessions_path, 0o600)
        except OSError:
            logger.debug("could not persist swipe sessions", exc_info=True)

    def login(self, owner: str, *, library: bool = False) -> ClientSession:
        session = ClientSession(token=secrets.token_urlsafe(32), library=library)
        key = self._session_key(owner, "Bearer " + session.token)
        self._sessions[key] = time() + session.ttlSec, monotonic() + session.ttlSec, library
        self._sessions.move_to_end(key)
        while len(self._sessions) > 64:
            self._sessions.popitem(last=False)
        self._save_sessions()
        return session

    @staticmethod
    def _session_key(owner: str, authorization: str) -> bytes:
        return sha256((owner + "\0" + authorization).encode()).digest()

    def authenticated(self, owner: str, authorization: str, *, library: bool = False) -> bool:
        wall, mono, allowed = self._sessions.get(self._session_key(owner, authorization), (0.0, 0.0, False))
        return wall > time() and mono > monotonic() and (not library or allowed)

    def logout(self, owner: str, authorization: str) -> None:
        if self._sessions.pop(self._session_key(owner, authorization), None) is not None:
            self._save_sessions()

    async def directory(self, client: httpx.AsyncClient, tvbox: TvBoxService) -> Sources:
        async def legacy() -> tuple[list[Site], int]:
            if not self.tube.base:
                return [], 0
            try:
                async with asyncio.timeout(3):
                    return await self.tube.sites(client), 0
            except _UPSTREAM_ERRORS:
                return [], 1

        (tube, failed), plugins, catalogs = await asyncio.gather(
            legacy(), self.plugins.directory(), asyncio.to_thread(tvbox.sites)
        )
        sites = [
            Source(
                id=f"{kind}:{row.id}",
                sourceId=getattr(row, "sourceId", None),
                name=row.name,
                version=row.version,
                revision=row.revision,
                capabilities=row.capabilities,
                kind="hpp" if kind == "hpp" else "tube",
            )
            for kind, rows in (("hpp", plugins.sites), ("tube", tube))
            for row in rows
        ]
        sites.extend(
            Source(
                id=f"tvbox:{row.id}",
                name=row.name,
                version="tvbox",
                revision=row.active_revision or "",
                kind="tvbox",
                capabilities=["feed", "catalog", "search"] if row.searchable else ["feed", "catalog"],
            )
            for row in catalogs
        )
        return Sources(
            sites=sites,
            unavailable=failed + plugins.unavailable,
            unsupported=plugins.unsupported,
            stale=plugins.stale,
            checks=plugins.checks,
            rejectedChecks=plugins.rejectedChecks,
            reads={
                site.id: stats
                for site in sites
                if (stats := self._reads.get((site.id, site.version, site.revision))) is not None
            },
        )

    async def categories(self, client: httpx.AsyncClient, tvbox: TvBoxService, site: str) -> list[Category]:
        kind, key = site.split(":", 1)
        if kind == "hpp":
            return await self.plugins.categories(key)
        if kind == "tvbox":
            if not any(s.id == key for s in tvbox.sites()):
                raise LookupError
            return [Category(id=row.id, label=row.name) for row in tvbox.categories(key)]
        async with asyncio.timeout(10):
            if not any(s.id == key for s in await self.tube.sites(client)):
                raise LookupError
            return await self.tube.categories(client, key)

    def _remember_refusal(self, identity: tuple[str, str]) -> None:
        self._refusals[identity] = monotonic() + 120
        self._refusals.move_to_end(identity)
        if len(self._refusals) > 128:
            self._refusals.popitem(last=False)

    async def browse(
        self, request: BrowseRequest, prefix: str, *, articles: bool, owner: str = ""
    ) -> Home | Page:
        module = await asyncio.to_thread(self.plugins._get, request.key)
        scope = f"{prefix}|{owner}|{request.site}|{articles}|{module.revision}"
        cursor = None
        progress = Progress()
        if request.cursor:
            position = self._browsing[request.cursor]
            if position.scope != scope or position.deadline <= monotonic():
                raise LookupError
            cursor, progress = position.cursor, position.progress
        params = PageParams(cursor=cursor)
        namespace = prefix + "/plugins"
        page: Page | Home
        if articles:
            page = await self.plugins.page(request.key, params, prefix=namespace, article=True)
        else:
            identity = (request.site, module.revision)
            try:
                page = await self.plugins.home(request.key, params, prefix=namespace)
            except SourceRefused:
                if not cursor:
                    self._remember_refusal(identity)
                raise
            if not cursor:
                self._refusals.pop(identity, None)
        progress, stop = progress.advance(cursor, page.nextCursor, bool(page.items), request.site)
        if stop:
            page.nextCursor = None
        elif page.nextCursor:
            ticket = secrets.token_urlsafe(24)
            self._browsing[ticket] = BrowsePosition(scope, page.nextCursor, monotonic() + 3600, progress)
            page.nextCursor = ticket
            if len(self._browsing) > 256:
                self._browsing.popitem(last=False)
        return page

    async def detail(
        self, client: httpx.AsyncClient, tvbox: TvBoxService, request: ItemRequest, prefix: str
    ) -> Detail:
        kind, key = request.site.split(":", 1)
        if kind == "hpp":
            ticket = request.ticket
            if request.recovery:
                ticket = await self.plugins.renew(key, ticket, request.recovery, prefix + "/plugins")
            return await self.plugins.detail(key, ticket, prefix=prefix + "/plugins")
        if kind == "tube":
            return await self.tube.detail(client, key, request.ticket, prefix)
        if not any(s.id == key for s in await asyncio.to_thread(tvbox.sites)):
            raise LookupError
        info = await tvbox.detail(key, request.ticket, scope=prefix)
        return Detail(
            **_tv_card(key, info, prefix).model_dump(),
            episodes=[_tv_episode(e) for e in info.episodes],
        )

    async def _validate_facets(self, site: Source, query: FeedRequest) -> None:
        key = site.id.split(":", 1)[1]
        spec: Facets
        if query.category and "filters" not in site.capabilities:
            categories = await self.plugins.categories(key)
            rows = [row for root in categories for row in (root, *root.children)]
            category = next((c for c in rows if c.id == query.category), None)
            if not category:
                raise LookupError
            spec = category
        elif ("filters" if query.category else "searchFilters") in site.capabilities:
            spec = await self.plugins.filters(key, query.category)
        else:
            raise ValueError("不支持筛选")
        if query.sort and query.sort not in {s.id for s in spec.sorts}:
            raise ValueError("不支持排序")
        for field, values in query.filters.items():
            group = next((g for g in spec.filters if g.id == field), None)
            if (
                not group
                or (not group.multiple and len(values) > 1)
                or not set(values).issubset({opt.id for opt in group.options})
            ):
                raise ValueError("无效的筛选项")

    async def _read(
        self, lane: Lane, query: FeedRequest, client: httpx.AsyncClient, tvbox: TvBoxService, prefix: str
    ) -> Page | None:
        source = lane.source
        key = source.id, source.version, source.revision
        started = monotonic()
        page: Page | None = None
        cancelled = False
        try:
            page = await self._provider_page(lane, query, client, tvbox, prefix)
            return page
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            stats = self._reads.setdefault(key, ReadStats())
            stats.pages += 1
            stats.cancelled += int(cancelled)
            stats.empty += int(page is not None and not page.items)
            stats.failed += int(page is None and not cancelled)
            stats.elapsedMs += round((monotonic() - started) * 1000)
            self._reads.move_to_end(key)
            while len(self._reads) > 512:
                self._reads.popitem(last=False)

    async def _provider_page(
        self, lane: Lane, query: FeedRequest, client: httpx.AsyncClient, tvbox: TvBoxService, prefix: str
    ) -> Page | None:
        source = lane.source
        _, key = source.id.split(":", 1)
        try:
            async with asyncio.timeout(20 if source.kind == "tube" else 13), self._slots:
                params = PageParams(
                    cursor=lane.cursor,
                    query=query.query,
                    categoryId=query.category,
                    filters=query.filters,
                    sort=query.sort,
                    sectionId=query.section,
                )
                if source.kind == "tube":
                    return await self.tube.page(client, key, params, prefix)
                if source.kind == "hpp":
                    homepage = not (lane.cursor or query.category or query.query or query.section)
                    identity = (source.id, source.revision)
                    try:
                        plugin_page = await self.plugins.page(key, params, prefix=prefix + "/plugins")
                    except SourceRefused:
                        if homepage:
                            self._remember_refusal(identity)
                        raise
                    if homepage:
                        self._refusals.pop(identity, None)
                    return plugin_page
                page_no = int(lane.cursor or "1")
                result = await tvbox.page(
                    key, query.category, query.query, page_no, scope=prefix + lane.owner
                )
                return Page(
                    items=[_tv_card(key, c, prefix) for c in result.items],
                    nextCursor=str(result.next_page) if result.next_page else None,
                )
        except SourceRefused:
            raise
        except _UPSTREAM_ERRORS:
            return None

    async def _batch(
        self,
        lanes: list[Lane],
        query: FeedRequest,
        client: httpx.AsyncClient,
        tvbox: TvBoxService,
        prefix: str,
        deferred: dict[str, asyncio.Task[Page | None]] | None = None,
        *,
        refusals: dict[str, int] | None = None,
    ) -> list[tuple[Page | None, bool]]:
        # Keep the original order. Once one site has cards, allow a short grace
        # period for the others instead of blocking on the slowest upstream.
        async def read(lane: Lane) -> Page | None:
            if lane.waiting is not None:
                return await asyncio.shield(lane.waiting)
            if lane.pending:
                return Page(items=list(lane.pending), nextCursor=lane.cursor)
            try:
                return await self._read(lane, query, client, tvbox, prefix)
            except SourceRefused as exc:
                if refusals is not None:
                    refusals[lane.source.id] = exc.status
                return None
            except Exception:
                # One misbehaving source must not discard the cards of every other lane.
                logger.warning("swipe source %s failed", lane.source.id, exc_info=True)
                return None

        tasks = [asyncio.create_task(read(lane)) for lane in lanes]
        kept: set[asyncio.Task[Page | None]] = set()
        try:
            pending = set(tasks)
            # A single explicitly selected browser source may need a cold start.
            single_timeout = 20 if lanes and lanes[0].source.kind == "tube" else 13
            deadline = monotonic() + (single_timeout if len(tasks) == 1 else 7)
            while pending and monotonic() < deadline:
                ready, pending = await asyncio.wait(
                    pending,
                    timeout=max(0, deadline - monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if any((page := task.result()) and page.items for task in ready):
                    # Targeted searches can merge several stations into one work.
                    # Give slower matches a chance to arrive before issuing its ticket.
                    grace = 0.15 if deferred is not None else 4 if query.query else 1
                    deadline = min(deadline, monotonic() + grace)
            if deferred is not None:
                for lane, task in zip(lanes, tasks, strict=True):
                    if task.done() or lane.waiting is not None or len(self._inflight) >= 36:
                        continue
                    deferred[lane.source.id] = task
                    kept.add(task)
                    self._inflight.add(task)
                    task.add_done_callback(self._inflight.discard)
            return [(task.result(), False) if task.done() else (None, True) for task in tasks]
        finally:
            for task in tasks:
                if task not in kept and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in tasks if task not in kept), return_exceptions=True)

    def _save_page(self, scope: str, lanes: list[Lane], seen: list[tuple[str, str]]) -> str:
        cursor = secrets.token_urlsafe(24)
        self.pages[cursor] = Continuation(scope, lanes, seen[-1024:], monotonic() + 3600)
        while len(self.pages) > 256:
            self.pages.popitem(last=False)
        return cursor

    async def feed(
        self,
        client: httpx.AsyncClient,
        tvbox: TvBoxService,
        query: FeedRequest,
        prefix: str,
        *,
        owner: str = "",
    ) -> FeedPage:
        scope = (
            prefix + owner + query.model_dump_json(exclude={"cursor", "limit", "progressive", "retryPages"})
        )
        listing = await self.directory(client, tvbox)
        available = {s.id: s for s in listing.sites}
        failures: list[str] = []
        failed: list[Lane] = []
        refusals: dict[str, int] = {}
        return_retries = query.retryPages
        stops: list[Stop] = []
        if query.cursor:
            state = self.pages.get(query.cursor)
            if not state or state.scope != scope or state.deadline < monotonic():
                raise LookupError
            return_retries |= any(lane.waiting is not None for lane in state.lanes)
            lanes = []
            for lane in state.lanes:
                current = available.get(lane.source.id)
                if not current or (
                    (current.revision, current.version) != (lane.source.revision, lane.source.version)
                    or (query.query and "search" not in current.capabilities)
                ):
                    stops.append(Stop(site=lane.source.id, reason="source_changed"))
                    continue
                lanes.append(lane)
            if not lanes:
                raise LookupError
            seen = state.seen.copy()
        else:
            sources = (
                [available[k] for k in query.sites if k in available]
                if query.sites
                else [site for site in listing.sites if site.kind != "tvbox"]
            )
            if not query.sites:
                # Suppress only default recommendations for a short period.
                # A manual selection, retry, or search always reaches its source.
                if not query.query:
                    sources = [
                        site
                        for site in sources
                        if self._refusals.get((site.id, site.revision), 0) <= monotonic()
                        and self._external_only.get(site.id, 0) <= monotonic()
                    ] or sources
                random.SystemRandom().shuffle(sources)
            lanes = []
            for source in sources:
                needs = {"search"} if query.query else {"catalog"} if query.category else {"home", "feed"}
                if query.section:
                    needs = {"sections"}
                if needs.intersection(source.capabilities):
                    if query.sort or query.filters:
                        await self._validate_facets(source, query)
                    lanes.append(Lane(source, owner=owner))
                elif query.sites:
                    failures.append(source.name)
            failures.extend(key for key in query.sites if key not in available)
            seen = []
        # Rotate sources after each response, retaining each site's unconsumed
        # cards. A long first page must not starve sites further down the list.
        items: list[Card] = []
        known = set(seen)
        states: dict[str, Literal["queued", "waiting", "complete", "more", "failed", "stopped"]] = {}
        success = False
        for _ in range(2):
            if items or not lanes:
                break
            if len(lanes) <= 6 and any(lane.pending for lane in lanes):
                group = [lane for lane in lanes if lane.pending]
                lanes = [lane for lane in lanes if not lane.pending]
            else:
                group, lanes = lanes[:6], lanes[6:]
            deferred: dict[str, asyncio.Task[Page | None]] = {}
            pages = await self._batch(
                group,
                query,
                client,
                tvbox,
                prefix,
                deferred if query.progressive and query.query and len(group) > 1 else None,
                refusals=refusals,
            )
            buckets: list[Lane] = []
            for lane, (page, _) in zip(group, pages, strict=True):
                lane = replace(lane, waiting=deferred.get(lane.source.id))
                if page is None:
                    states[lane.source.id] = "waiting" if lane.waiting is not None else "failed"
                    if lane.waiting is None:
                        failures.append(lane.source.name)
                    failed.append(lane)
                    continue
                success = True
                states[lane.source.id] = "complete"
                bucket: list[Card] = []
                for card in page.items:
                    key = (lane.source.id, card.id)
                    if key in known:
                        continue
                    known.add(key)
                    bucket.append(card.model_copy(update={"site": key[0], "siteName": lane.source.name}))
                if not lane.pending:
                    progress, stop = lane.progress.advance(
                        lane.cursor, page.nextCursor, bool(bucket), lane.source.id
                    )
                    if stop:
                        stops.append(stop)
                    lane = replace(lane, cursor=None if stop else page.nextCursor, progress=progress)
                if bucket:
                    buckets.append(replace(lane, pending=tuple(bucket)))
                elif lane.cursor:
                    lanes.append(replace(lane, pending=()))
            while buckets and len(items) < query.limit:
                lane = buckets.pop(0)
                card = lane.pending[0]
                items.append(card)
                seen.append((card.site, card.id))
                if len(lane.pending) > 1:
                    buckets.append(replace(lane, pending=lane.pending[1:]))
                elif lane.cursor:
                    lanes.append(replace(lane, pending=()))
            lanes.extend(buckets)
        if not success and failures and not lanes and not (failed and return_retries):
            if len(failures) == len(refusals) and len(set(refusals.values())) == 1:
                raise SourceRefused(next(iter(refusals.values())))
            raise TvBoxError("所选来源暂时不可用。请重试或切换来源")
        retries = [
            Retry(
                site=lane.source.id,
                name=lane.source.name,
                cursor=self._save_page(scope, [lane], seen),
                stage="waiting" if lane.waiting is not None else "page",
                message=str(SourceRefused(refusals[lane.source.id]))
                if lane.source.id in refusals and lane.waiting is None
                else None,
            )
            for lane in failed
        ]
        cursor = self._save_page(scope, lanes, seen) if lanes else None
        for lane in lanes:
            states[lane.source.id] = "more" if lane.cursor or lane.pending else "queued"
        for reason in stops:
            states[reason.site] = "stopped"
        return FeedPage(
            items=items,
            nextCursor=cursor,
            hasMore=bool(cursor),
            failures=failures,
            retries=retries,
            stops=stops,
            siteStates=states,
        )

    async def resolve(
        self, client: httpx.AsyncClient, tvbox: TvBoxService, request: ResolveRequest, prefix: str
    ) -> Resolved:
        kind, key = request.site.split(":", 1)
        if kind == "tube":
            try:
                resolved = await self.tube.resolve(client, key, request, prefix)
            except ExternalPlayback:
                self._external_only[request.site] = monotonic() + 120
                raise
            if resolved.official_page:
                # The default feed prefers automatic playback. An explicitly
                # selected provider still offers its own opt-in player.
                self._external_only[request.site] = monotonic() + 120
            else:
                self._external_only.pop(request.site, None)
            return resolved
        if kind == "hpp":
            if request.recovery and request.reason != "preload":
                ticket = await self.plugins.renew(key, request.ticket, request.recovery, prefix + "/plugins")
                if ticket != request.ticket:
                    request = request.model_copy(update={"ticket": ticket, "relocate": True})
            return await self.plugins.resolve(key, request, prefix=prefix + "/plugins")
        if not any(s.id == key for s in tvbox.sites()):
            raise LookupError
        detail = await tvbox.detail(key, request.ticket, scope=prefix)
        episodes = [_tv_episode(e) for e in detail.episodes]
        selected = request.selection
        chosen = next((e for e in episodes if not selected or e.id == selected.id), None)
        if not chosen or (selected and selected.playlistId and selected.playlistId != chosen.playlistId):
            raise TvBoxError("分集或线路不可用")
        base = prefix + "/tvbox"
        stream = await tvbox.watch(
            key,
            request.ticket,
            chosen.id,
            stream_prefix=base + "/stream",
            policy=request.policy or ("locked" if selected else "auto"),
            playlist_id=chosen.playlistId,
        )
        actual = next((ep for ep in episodes if ep.id == stream.chosen.id), None)
        if actual is None or actual.playlistId != stream.chosen.playlist_id:
            raise TvBoxError("播放列表已变化。请重新选择")
        return Resolved(
            episodes=episodes,
            chosen=actual,
            requested_episode_id=stream.requested_episode_id,
            actual_source_id=stream.actual_source_id,
            fallback_reason=stream.fallback_reason,
            attempt_id=stream.attempt_id,
            expiresAt=None,
            qualities=[
                Quality(
                    url=stream.url,
                    mime_type=stream.mime_type,
                    source_id=stream.actual_source_id,
                    label=actual.line or actual.title,
                ),
            ],
        )
