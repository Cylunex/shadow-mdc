"""First-party swipe plugin endpoints. Registered before the legacy tube proxy."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from .services.swipe.catalog import Resolved
from .services.swipe.content import Card, Category, Detail, EpisodePage, Facets, Home, Page
from .services.swipe.feed import (
    BrowseRequest,
    FeedPage,
    FeedRequest,
    FilterRequest,
    ItemRequest,
    PluginEpisodes,
    ResolveRequest,
    SourceId,
    Sources,
    SuggestRequest,
)
from .services.swipe.host import SourceRefused
from .services.swipe.tube import ExternalPlayback
from .services.tvbox_http import TvBoxError

if TYPE_CHECKING:
    from .api import Runtime


@asynccontextmanager
async def _errors() -> AsyncIterator[None]:
    try:
        yield
    except LookupError as exc:
        raise HTTPException(404, "站点或卡片已失效。请重新加载") from exc
    except SourceRefused as exc:
        raise HTTPException(503, str(exc), headers={"Retry-After": "120"}) from exc
    except ExternalPlayback as exc:
        raise HTTPException(422, {"code": "external_playback", "message": str(exc), "page": exc.url}) from exc
    except TvBoxError as exc:
        raise HTTPException(502, str(exc)) from exc
    except (OSError, TimeoutError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise HTTPException(502, "站点暂时不可用或返回格式已变化") from exc


async def _run[T](request: Request, operation: Coroutine[Any, Any, T]) -> T:
    # Cancel the child and any current GET if the user has already swiped away.
    task = asyncio.create_task(operation)
    try:
        async with _errors():
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                if not task.done() and await request.is_disconnected():
                    raise HTTPException(499, "请求已取消")
            return await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _owner(request: Request) -> str:
    return sha256(request.headers.get("authorization", "").encode()).hexdigest()


def build_swipe_router(runtime: Callable[[Request], "Runtime"], *, mobile: bool) -> APIRouter:
    prefix = "/api/media/v1/swipe" if mobile else "/api/swipe/v1"
    router = APIRouter(prefix="/swipe" if mobile else prefix, tags=["swipe"])

    @router.get("/sites")
    async def sites(request: Request) -> Sources:
        rt = runtime(request)
        return await _run(request, rt.swipe.directory(request.app.state.swipe_http, rt.tvbox))

    @router.get("/categories")
    async def categories(site: SourceId, request: Request) -> list[Category]:
        rt = runtime(request)
        return await _run(request, rt.swipe.categories(request.app.state.swipe_http, rt.tvbox, site))

    @router.post("/home", response_model=Home)
    async def home(params: BrowseRequest, request: Request) -> Home | Page:
        return await _run(
            request, runtime(request).swipe.browse(params, prefix, articles=False, owner=_owner(request))
        )

    @router.post("/articles", response_model=Page)
    async def articles(params: BrowseRequest, request: Request) -> Home | Page:
        return await _run(
            request, runtime(request).swipe.browse(params, prefix, articles=True, owner=_owner(request))
        )

    @router.post("/filters")
    async def filters(params: FilterRequest, request: Request) -> Facets:
        return await _run(request, runtime(request).swipe.plugins.filters(params.key, params.category))

    @router.post("/suggest")
    async def suggest(params: SuggestRequest, request: Request) -> list[str]:
        return await _run(request, runtime(request).swipe.plugins.suggest(params.key, params.query.strip()))

    @router.post("/recover")
    async def recover(params: ItemRequest, request: Request, response: Response) -> Card:
        response.headers["Cache-Control"] = "private, no-store"
        if not params.site.startswith("hpp:"):
            raise HTTPException(404)
        return await _run(
            request,
            runtime(request).swipe.plugins.recover(
                params.site[4:],
                params.ticket,
                prefix + "/plugins",
            ),
        )

    @router.post("/detail")
    async def detail(params: ItemRequest, request: Request, response: Response) -> Detail:
        response.headers["Cache-Control"] = "private, no-store"
        rt = runtime(request)
        return await _run(request, rt.swipe.detail(request.app.state.swipe_http, rt.tvbox, params, prefix))

    @router.post("/episodes")
    async def episodes(params: PluginEpisodes, request: Request, response: Response) -> EpisodePage:
        response.headers["Cache-Control"] = "private, no-store"
        return await _run(
            request,
            runtime(request).swipe.plugins.episodes(
                params.key, params.ticket, params.playlistId, params.cursor, prefix=prefix + "/plugins"
            ),
        )

    @router.post("/feed")
    async def page(params: FeedRequest, request: Request, response: Response) -> FeedPage:
        response.headers["Cache-Control"] = "private, no-store"
        rt = runtime(request)
        data = await _run(
            request,
            rt.swipe.feed(request.app.state.swipe_http, rt.tvbox, params, prefix, owner=_owner(request)),
        )
        for card in data.items:
            rt.queue.remember(prefix, card, owner=_owner(request))
        return data

    @router.post("/resolve")
    async def resolve(params: ResolveRequest, request: Request, response: Response) -> Resolved:
        response.headers["Cache-Control"] = "private, no-store"
        rt = runtime(request)
        return await _run(request, rt.swipe.resolve(request.app.state.swipe_http, rt.tvbox, params, prefix))

    @router.get("/tvbox/sites/{site_id}/items/{item_id}/image")
    async def tvbox_image(site_id: str, item_id: str, request: Request) -> Response:
        service = runtime(request).tvbox
        async with _errors():
            if not any(s.id == site_id for s in await asyncio.to_thread(service.sites)):
                raise LookupError
            data, mime = await service.image(site_id, item_id)
        return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=300"})

    @router.get("/tvbox/stream/{key}/{resource}")
    async def tvbox_stream(key: str, resource: str, request: Request) -> Response:
        service = runtime(request).tvbox
        async with _errors():
            session = service.browser_streams.lookup(key, prefix + "/tvbox/stream")
            service.check_stream_site(session.site_id)
            return await service.browser_streams.response(session, resource, request.headers.get("range"))

    @router.get("/poster/{ticket}")
    async def poster(ticket: str, request: Request) -> Response:
        tube = runtime(request).swipe.tube
        return await _run(request, tube.poster(request.app.state.swipe_http, ticket))

    @router.get("/tube/{key}/{resource}")
    async def tube_stream(key: str, resource: str, request: Request) -> Response:
        tube = runtime(request).swipe.tube
        async with _errors():
            return await tube.stream(
                request.app.state.swipe_http, prefix, key, resource, request.headers.get("range")
            )

    @router.get("/plugins/{site_id}/subtitle/{ticket}.vtt")
    async def subtitle(site_id: str, ticket: str, request: Request) -> Response:
        catalog = runtime(request).swipe.plugins
        text = await _run(request, catalog.subtitle(site_id, ticket, prefix + "/plugins"))
        return Response(
            text,
            media_type="text/vtt",
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    @router.get("/plugins/{site_id}/cover/{ticket}")
    async def cover(site_id: str, ticket: str, request: Request) -> Response:
        data, mime = await _run(request, runtime(request).swipe.plugins.cover(site_id, ticket))
        return Response(
            data,
            media_type=mime,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=180",
            },
        )

    @router.get("/plugins/stream/{revision}/{key}/{resource}")
    async def stream(revision: str, key: str, resource: str, request: Request) -> Response:
        service = runtime(request).swipe.plugins
        async with _errors():
            session = service.streams.lookup(key, f"{prefix}/plugins/stream/{revision}")
            await service.check_revision(session.site_id, revision)
            return await service.streams.response(session, resource, request.headers.get("range"))

    return router
