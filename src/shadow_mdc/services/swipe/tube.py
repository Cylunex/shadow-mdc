"""Convert sidecar results to swipe cards without accepting client-supplied upstream URLs."""

import json
import re
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import suppress
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.background import BackgroundTask

from ..playback import type_name_banned
from ..tvbox_http import TvBoxError
from ..tvbox_stream import HLS, BrowserStreams, playback_account
from .catalog import PlayRequest, Quality, Resolved, Site
from .content import Card, Category, Detail, Episode, Page, Person
from .host import PageParams
from .posters import PosterCache


class ExternalPlayback(TvBoxError):
    """Only an original, publicly navigable watch page is available."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__("该来源只支持在原站观看。可打开原站或滑到下一条")


class TubeResponse(BaseModel):
    officialEmbed: bool = False
    sites: list[object] = Field(default_factory=list)
    categories: list[object] = Field(default_factory=list)
    items: list[object] = Field(default_factory=list)
    nextCursor: object = None
    hasMore: bool = True
    qualities: list[object] | None = None
    url: str | None = None
    type: str | None = None


class TubeItem(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True)
    id: str = Field(min_length=1, max_length=512)
    pageUrl: str | None = Field(default=None, max_length=8192)
    title: str | None = Field(default=None, max_length=1024)
    cover: str | None = Field(default=None, max_length=8192)
    duration: str | None = None
    views: str | None = None
    author: object = None
    tags: object = None
    actors: object = None
    description: object = None

    def card(self, site: str, key: str, prefix: str) -> Card:
        labels = self.tags if isinstance(self.tags, list) else []
        names = self.actors if isinstance(self.actors, list) else []
        people = [
            Person(name=x[:100], role="演员")
            for x in names[:30]
            if isinstance(x, str) and x.strip() and not type_name_banned(x)
        ]
        if isinstance(self.author, str) and self.author.strip() and not type_name_banned(self.author):
            people.append(Person(name=self.author[:100], role="作者"))
        return Card(
            id=self.id,
            site="tube:" + site,
            title=self.title or self.id,
            ticket=key,
            cover=f"{prefix}/poster/{key}" if self.cover else None,
            duration=self.duration,
            views=self.views,
            description=self.description[:5000] if isinstance(self.description, str) else "",
            tags=[x[:100] for x in labels[:40] if isinstance(x, str) and x and not type_name_banned(x)],
            people=people,
        )


class Tube:
    def __init__(self, upstream: str | None) -> None:
        self.base = (upstream or "").rstrip("/")
        self.cards: OrderedDict[str, tuple[str, str, TubeItem]] = OrderedDict()
        self.sessions = BrowserStreams()
        self._poster_cache = PosterCache()

    async def _call(
        self, client: httpx.AsyncClient, path: str, body: dict[str, object] | None = None
    ) -> TubeResponse:
        if not self.base:
            raise TvBoxError("未配置刷流服务")
        req = httpx.Request("POST" if body else "GET", self.base + "/api/" + path, json=body)
        response = await client.send(req)
        response.raise_for_status()
        return TubeResponse.model_validate_json(response.content)

    async def sites(self, client: httpx.AsyncClient) -> list[Site]:
        payload = await self._call(client, "sites")
        sites: list[Site] = []
        for row in payload.sites:
            if not isinstance(row, dict) or row.get("id") in (None, "demo") or not row.get("enabled", True):
                continue
            with suppress(ValidationError):
                sites.append(
                    Site(
                        id=row["id"],
                        name=row.get("displayName") or row.get("name") or row["id"],
                        version="tube",
                        capabilities=["feed", "catalog", "search"],
                    )
                )
        return sites

    async def categories(self, client: httpx.AsyncClient, site: str) -> list[Category]:
        payload = await self._call(client, "browse/" + site)
        return [
            Category(id=str(c["id"]), label=c.get("displayName") or str(c["id"]))
            for c in payload.categories
            if isinstance(c, dict)
            and c.get("id")
            and not type_name_banned(c.get("displayName") or str(c["id"]))
        ]

    def issue(self, site: str, item: TubeItem, prefix: str) -> Card:
        key = secrets.token_urlsafe(18)
        self.cards[key] = playback_account.get(), site, item
        if len(self.cards) > 4096:
            self.cards.popitem(last=False)
        return item.card(site, key, prefix)

    async def page(self, client: httpx.AsyncClient, site: str, params: PageParams, prefix: str) -> Page:
        query = {"site": site}
        if params.cursor:
            query["cursor"] = params.cursor
        if params.query:
            query["q"] = params.query
        else:
            query["mode"] = "browse"
            if params.categoryId:
                query["category"] = params.categoryId
        route = "search?" if params.query else "feed?"
        payload = await self._call(client, route + urlencode(query))
        result: list[Card] = []
        for row in payload.items[:100]:
            try:
                item = TubeItem.model_validate(row)
            except ValidationError:
                continue
            if type_name_banned(item.title):
                continue
            result.append(self.issue(site, item, prefix))
        cursor = payload.nextCursor
        more = cursor is not None and payload.hasMore
        return Page(items=result, nextCursor=json.dumps(cursor) if more else None)

    async def detail(self, client: httpx.AsyncClient, site: str, key: str, prefix: str) -> Detail:
        account, owner, item = self.cards[key]
        if (
            account != playback_account.get()
            or owner != site
            or not any(entry.id == site for entry in await self.sites(client))
        ):
            raise LookupError
        card = item.card(site, key, prefix)
        return Detail(**card.model_dump(), episodes=[Episode(id="main", title="正片")])

    async def poster(self, client: httpx.AsyncClient, key: str) -> Response:
        account, site, card = self.cards[key]
        if account != playback_account.get() or not card.cover:
            raise LookupError
        query = urlencode({"u": card.cover, "r": card.pageUrl or ""})

        async def fetch() -> tuple[bytes, str]:
            res = await client.send(httpx.Request("GET", self.base + "/api/img?" + query))
            mime = res.headers.get("content-type", "").split(";")[0].lower()
            if (
                res.status_code != 200
                or not res.content
                or mime not in {"image/jpeg", "image/webp", "image/png", "image/avif", "image/gif"}
            ):
                raise LookupError
            return res.content, mime

        body, mime = await self._poster_cache.get(site, self.base, query, fetch)
        return Response(
            body,
            media_type=mime,
            headers={
                "Cache-Control": "private, max-age=180",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def _target(self, raw: str) -> str:
        # The sidecar can serve under different public prefixes. Never forward
        # arbitrary paths (including its settings, tools or session endpoints).
        path = urlsplit(raw)
        operation = path.path.rsplit("/", 1)[-1]
        if operation not in {"stream", "hls", "png-hls", "hj-hls", "hj-key"} or not path.query:
            raise TvBoxError("未知播放资源")
        return self.base + "/api/" + operation + "?" + path.query

    async def resolve(
        self, client: httpx.AsyncClient, site: str, request: PlayRequest, prefix: str
    ) -> Resolved:
        account, owner, item = self.cards[request.ticket]
        if account != playback_account.get() or owner != site:
            raise LookupError
        try:
            payload = await self._call(
                client,
                "resolve",
                {
                    "id": item.id,
                    "site": owner,
                    "pageUrl": item.pageUrl,
                    "refresh": request.reason == "refresh",
                },
            )
        except httpx.HTTPStatusError as exc:
            # The adapter validates the origin and item ID before offering
            # this fallback. Never trust a URL returned by an error response.
            if (
                exc.response.status_code == 422
                and item.pageUrl
                and exc.response.headers.get("X-Swipe-Playback") == "external"
            ):
                page = urlsplit(item.pageUrl)
                if (
                    page.scheme == "https"
                    and page.hostname
                    and not page.username
                    and not page.password
                    and not page.query
                    and not page.fragment
                    and "\\" not in item.pageUrl
                ):
                    raise ExternalPlayback(item.pageUrl) from exc
            raise
        chosen = Episode(id="main", title="正片")
        if payload.officialEmbed:
            # The adapter verifies the registered origin. Bind its capability
            # to the already issued ticket, never to a URL in a response body.
            page = urlsplit(item.pageUrl or "")
            if (
                not item.pageUrl
                or page.scheme != "https"
                or not page.hostname
                or page.netloc != page.hostname
                or not re.fullmatch(r"[a-zA-Z0-9_-]+", item.id)
                or item.pageUrl != f"https://{page.hostname}/videos/{item.id}"
            ):
                raise TvBoxError("原站播放器地址不匹配")
            return Resolved(
                episodes=[chosen], chosen=chosen, qualities=[], expiresAt=None, official_page=item.pageUrl
            )
        rows = payload.qualities or []
        seen: set[str] = set()
        qualities: list[Quality] = []
        for row in [*rows[:12], {"url": payload.url, "label": payload.type}]:
            if not isinstance(row, dict) or not isinstance(row.get("url"), str):
                continue
            try:
                url = self._target(row["url"])
            except ValueError:
                continue
            if url in seen:
                continue
            seen.add(url)
            mime = "video/mp4" if urlsplit(url).path.endswith("/stream") else HLS
            label = str(row.get("label") or row.get("quality") or "默认")[:100]
            media = self.sessions.issue(owner, url, mime, {}, allow_http=True, prefix=prefix + "/tube")
            qualities.append(
                Quality(url=media, mime_type=mime, label=label, source_id=f"{label}:{len(qualities)}")
            )
        if not qualities:
            raise TvBoxError("站点未返回可播放的线路")
        return Resolved(episodes=[chosen], chosen=chosen, qualities=qualities, expiresAt=None)

    async def stream(
        self, client: httpx.AsyncClient, prefix: str, key: str, resource: str, byte_range: str | None
    ) -> Response:
        session = self.sessions.lookup(key, prefix + "/tube")
        target = session.resources[resource]
        # Some master manifests mix sidecar paths and public CDN playlists.
        # Only server-issued entries can get here. Public children use the
        # normal DNS/redirect checks and receive no sidecar credentials.
        if urlsplit(target.url).netloc != urlsplit(self.base).netloc:
            return await self.sessions.response(session, resource, byte_range, timeout=12)
        headers = {"Range": byte_range} if byte_range and target.mime != HLS else {}
        req = httpx.Request("GET", self._target(target.url), headers=headers)
        upstream = await client.send(req, stream=True)
        try:
            if upstream.status_code == 416:
                await upstream.aclose()
                return Response(status_code=416)
            upstream.raise_for_status()
            mime = upstream.headers.get("content-type", "").split(";", 1)[0].lower()
            safe = {
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            }
            if "mpegurl" in mime:
                body = bytearray()
                async for chunk in upstream.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 2**21:
                        raise TvBoxError("清单过大")
                text = body.decode("utf-8-sig")
                if not text.lstrip().startswith("#EXTM3U"):
                    raise TvBoxError("无效的播放清单")
                content = session.rewrite_manifest(target.url, text)
                await upstream.aclose()
                return Response(content, media_type=HLS, headers=safe)
            for header in ("content-length", "content-range", "accept-ranges"):
                if header in upstream.headers:
                    safe[header] = upstream.headers[header]
            if not mime.startswith(("audio/", "video/")):
                mime = "application/octet-stream"

            async def chunks() -> AsyncIterator[bytes]:
                try:
                    async for block in upstream.aiter_raw():
                        yield block
                finally:
                    await upstream.aclose()

            return StreamingResponse(
                chunks(),
                status_code=upstream.status_code,
                media_type=mime,
                headers=safe,
                background=BackgroundTask(upstream.aclose),
            )
        except BaseException:
            await upstream.aclose()
            raise
