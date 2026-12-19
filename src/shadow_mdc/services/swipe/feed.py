"""One feed for tube sources, HPP modules and verified TVBox catalogs."""

import asyncio
import random
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, Field, model_validator

from ...config import Settings
from ..tvbox import TvBoxService
from ..tvbox_http import TvBoxError
from .catalog import Card, Category, Episode, Page, PlayRequest, PluginCatalog, Quality, Resolved, Site
from .host import Identifier, PageParams
from .tube import Tube

SourceId = Annotated[str, Field(pattern=r"^(tube|hpp|tvbox):[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
_UPSTREAM_ERRORS = (OSError, TimeoutError, ValueError, LookupError, httpx.HTTPError, httpx.InvalidURL)


class Source(Site):
    id: SourceId
    kind: Literal["tube", "hpp", "tvbox"]


class Sources(BaseModel):
    sites: list[Source]
    unavailable: int


class FeedRequest(BaseModel):
    sites: list[SourceId] = Field(default_factory=list, max_length=512)
    query: str = Field(default="", max_length=160)
    category: Identifier | None = None
    cursor: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=12, ge=1, le=48)

    @model_validator(mode="after")
    def validate_filters(self) -> "FeedRequest":
        self.sites = list(dict.fromkeys(self.sites))
        self.query = self.query.strip()
        if self.category and (len(self.sites) != 1 or self.query):
            raise ValueError("分类需要单独选择一个站点且不填写搜索词")
        return self


class ResolveRequest(PlayRequest):
    site: SourceId


class FeedPage(Page):
    failures: list[str]
    hasMore: bool


@dataclass(frozen=True, slots=True)
class Lane:
    source: Source
    cursor: str | None = None
    pending: tuple[Card, ...] = ()
    deferred: bool = False


@dataclass(frozen=True, slots=True)
class Continuation:
    scope: str
    lanes: list[Lane]
    seen: list[tuple[str, str]]
    deadline: float


class ClientSession(BaseModel):
    token: str
    ttlSec: int = 86400


class SwipeHub:
    def __init__(self, settings: Settings) -> None:
        self.plugins = PluginCatalog(settings)
        self.tube = Tube(settings.swipe_upstream_url)
        self.pages: OrderedDict[str, Continuation] = OrderedDict()
        self._slots = asyncio.Semaphore(12)
        self._sessions: OrderedDict[bytes, float] = OrderedDict()

    def login(self, owner: str) -> ClientSession:
        session = ClientSession(token=secrets.token_urlsafe(32))
        key = self._session_key(owner, "Bearer " + session.token)
        self._sessions[key] = monotonic() + session.ttlSec
        if len(self._sessions) > 64:
            self._sessions.popitem(last=False)
        return session

    @staticmethod
    def _session_key(owner: str, authorization: str) -> bytes:
        return sha256((owner + "\0" + authorization).encode()).digest()

    def authenticated(self, owner: str, authorization: str) -> bool:
        return self._sessions.get(self._session_key(owner, authorization), 0) > monotonic()

    def logout(self, owner: str, authorization: str) -> None:
        self._sessions.pop(self._session_key(owner, authorization), None)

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
                name=row.name,
                version=row.version,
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
                kind="tvbox",
                capabilities=["feed", "catalog", "search"],
            )
            for row in catalogs
        )
        return Sources(sites=sites, unavailable=failed + plugins.unavailable)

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

    async def _read(
        self, lane: Lane, query: FeedRequest, client: httpx.AsyncClient, tvbox: TvBoxService, prefix: str
    ) -> Page | None:
        source = lane.source
        _, key = source.id.split(":", 1)
        try:
            async with asyncio.timeout(13), self._slots:
                params = PageParams(cursor=lane.cursor, query=query.query, categoryId=query.category)
                if source.kind == "tube":
                    return await self.tube.page(client, key, params, prefix)
                if source.kind == "hpp":
                    return await self.plugins.page(key, params, prefix=prefix + "/plugins")
                page_no = int(lane.cursor or "1")
                result = await tvbox.page(key, query.category, query.query, page_no)
                base = prefix + "/tvbox"
                return Page(
                    items=[
                        Card(
                            id=c.id,
                            title=c.title,
                            ticket=c.id,
                            cover=f"{base}/sites/{key}/items/{c.id}/image" if c.image else None,
                        )
                        for c in result.items
                    ],
                    nextCursor=str(result.next_page) if result.next_page else None,
                )
        except _UPSTREAM_ERRORS:
            return None

    async def _batch(
        self,
        lanes: list[Lane],
        query: FeedRequest,
        client: httpx.AsyncClient,
        tvbox: TvBoxService,
        prefix: str,
    ) -> list[tuple[Page | None, bool]]:
        # Keep the original order. Once one site has cards, allow a short grace
        # period for the others instead of blocking on the slowest upstream.
        async def read(lane: Lane) -> Page | None:
            if lane.pending:
                return Page(items=list(lane.pending), nextCursor=lane.cursor)
            return await self._read(lane, query, client, tvbox, prefix)

        tasks = [asyncio.create_task(read(lane)) for lane in lanes]
        try:
            pending = set(tasks)
            deadline = monotonic() + (13 if len(tasks) == 1 else 7)
            while pending and monotonic() < deadline:
                ready, pending = await asyncio.wait(
                    pending,
                    timeout=max(0, deadline - monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if any((page := task.result()) and page.items for task in ready):
                    deadline = min(deadline, monotonic() + 1)
            return [(task.result(), False) if task.done() else (None, True) for task in tasks]
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def feed(
        self, client: httpx.AsyncClient, tvbox: TvBoxService, query: FeedRequest, prefix: str
    ) -> FeedPage:
        scope = prefix + query.model_dump_json(exclude={"cursor", "limit"})
        listing = await self.directory(client, tvbox)
        available = {s.id: s for s in listing.sites}
        failures: list[str] = []
        if query.cursor:
            state = self.pages.get(query.cursor)
            if not state or state.scope != scope or state.deadline < monotonic():
                raise LookupError
            lanes = [lane for lane in state.lanes if lane.source.id in available]
            seen = state.seen.copy()
        else:
            sources = (
                [available[k] for k in query.sites if k in available]
                if query.sites
                else [site for site in listing.sites if site.kind != "tvbox"]
            )
            if not query.sites:
                random.SystemRandom().shuffle(sources)
            lanes = []
            for source in sources:
                needs = {"search"} if query.query else {"catalog"} if query.category else {"home", "feed"}
                if needs.intersection(source.capabilities):
                    lanes.append(Lane(source))
                elif query.sites:
                    failures.append(source.name)
            failures.extend(key for key in query.sites if key not in available)
            seen = []
        # Rotate sources after each response, retaining each site's unconsumed
        # cards. A long first page must not starve sites further down the list.
        items: list[Card] = []
        known = set(seen)
        for _ in range(2):
            if items or not lanes:
                break
            if len(lanes) <= 6 and any(lane.pending for lane in lanes):
                group = [lane for lane in lanes if lane.pending]
                lanes = [lane for lane in lanes if not lane.pending]
            else:
                group, lanes = lanes[:6], lanes[6:]
            pages = await self._batch(group, query, client, tvbox, prefix)
            buckets: list[Lane] = []
            for lane, (page, late) in zip(group, pages, strict=True):
                if page is None:
                    failures.append(lane.source.name)
                    if late and not lane.deferred and len(group) > 1:
                        lanes.append(Lane(lane.source, lane.cursor, deferred=True))
                    continue
                bucket: list[Card] = []
                for card in page.items:
                    key = (lane.source.id, card.id)
                    if key in known:
                        continue
                    known.add(key)
                    bucket.append(card.model_copy(update={"site": key[0], "siteName": lane.source.name}))
                if bucket:
                    cursor = page.nextCursor if lane.pending or page.nextCursor != lane.cursor else None
                    buckets.append(Lane(lane.source, cursor, tuple(bucket)))
                elif not page.items and page.nextCursor and page.nextCursor != lane.cursor:
                    lanes.append(Lane(lane.source, page.nextCursor))
            while buckets and len(items) < query.limit:
                lane = buckets.pop(0)
                card = lane.pending[0]
                items.append(card)
                seen.append((card.site, card.id))
                if len(lane.pending) > 1:
                    buckets.append(Lane(lane.source, lane.cursor, lane.pending[1:]))
                elif lane.cursor:
                    lanes.append(Lane(lane.source, lane.cursor))
            lanes.extend(buckets)
        if not items and failures and not lanes:
            raise TvBoxError("所选来源暂时不可用。请重试或切换来源")
        cursor = None
        if lanes:
            cursor = secrets.token_urlsafe(24)
            self.pages[cursor] = Continuation(scope, lanes, seen[-1024:], monotonic() + 3600)
            if len(self.pages) > 128:
                self.pages.popitem(last=False)
        return FeedPage(items=items, nextCursor=cursor, hasMore=bool(cursor), failures=failures)

    async def resolve(
        self, client: httpx.AsyncClient, tvbox: TvBoxService, request: ResolveRequest, prefix: str
    ) -> Resolved:
        kind, key = request.site.split(":", 1)
        if kind == "tube":
            return await self.tube.resolve(client, key, request, prefix)
        if kind == "hpp":
            return await self.plugins.resolve(key, request, prefix=prefix + "/plugins")
        if not any(s.id == key for s in tvbox.sites()):
            raise LookupError
        detail = await tvbox.detail(key, request.ticket)
        episodes = [Episode(id=e.id, line=e.line, title=e.title) for e in detail.episodes]
        selected = request.selection
        chosen = next((e for e in episodes if not selected or e.id == selected.id), None)
        if not chosen:
            raise TvBoxError("分集或线路不可用")
        base = prefix + "/tvbox"
        stream = await tvbox.watch(key, request.ticket, chosen.id, stream_prefix=base + "/stream")
        return Resolved(
            episodes=episodes,
            chosen=chosen,
            expiresAt=None,
            qualities=[
                Quality(
                    url=stream.url,
                    mime_type=stream.mime_type,
                    source_id=chosen.id,
                    label=chosen.line or chosen.title,
                ),
            ],
        )
