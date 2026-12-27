"""Work-based playback, separate from the site-only session scope."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import Field
from sqlalchemy.exc import IntegrityError
from starlette.background import BackgroundTask

from .db.models import SwipeWorkLink, Work
from .media.artwork import package_portrait
from .media.subtitle_validation import read_webvtt
from .services.openlist import build_openlist_d_url, normalize_openlist_path
from .services.pan import SourceChangedError
from .services.pan_common import PanApiError, PanNotConfiguredError
from .services.strm_relay import RelayError
from .services.swipe.catalog import PlayRequest
from .services.swipe.content import Detail, EpisodePage
from .services.swipe.feed import EpisodeRequest, FeedPage, ItemRequest
from .services.swipe.queue import (
    Location,
    QueuePlayback,
    QueueRequest,
    _associate,
    link_key,
    locations,
    queue_tracks,
)
from .swipe_api import _errors, _owner, _run

if TYPE_CHECKING:
    from .api import Runtime

_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class LinkRequest(ItemRequest):
    workId: str | None = Field(None, min_length=1, max_length=36)
    unlink: bool = False


def local_poster(rt: Runtime, work_id: str) -> FileResponse:
    # Only generated local artwork is exposed through the mobile contract.
    root = (rt.settings.data_dir / "artwork").resolve()
    if not re.fullmatch(r"[A-Za-z0-9-]+", work_id):
        raise HTTPException(404)
    directory = (root / work_id).resolve()
    if not directory.is_relative_to(root):
        raise HTTPException(404)
    with rt.database.session() as session:
        work = session.get(Work, work_id)
        artwork = list(work.artwork) if work is not None else []
        derived = package_portrait(work, directory) if work is not None else None
    if derived is not None:
        return FileResponse(derived, headers={"Cache-Control": "private, no-cache"})
    for item in artwork:
        local = item.get("local_path")
        if item.get("kind") not in {"poster", "thumb"} or not isinstance(local, str):
            continue
        path = Path(local).resolve()
        if (
            path.is_relative_to(directory)
            and path.is_file()
            and path.suffix.casefold() in {".jpg", ".jpeg", ".png", ".webp"}
        ):
            return FileResponse(path)
    for stem in ("thumb", "poster", "fanart"):
        for extension in (".jpg", ".jpeg", ".png", ".webp"):
            path = directory / f"{stem}{extension}"
            if path.is_file() and path.resolve().is_relative_to(directory):
                return FileResponse(path)
    raise HTTPException(404, "poster not available")


def _link(rt: Runtime, params: LinkRequest, item: Detail) -> dict[str, str | None]:
    item.site = params.site
    if item.kind != "video":
        raise HTTPException(422, "请关联影片")
    _, links = _associate(rt, {}, [item])
    current = links.get((params.site, item.id))
    if not params.workId:
        return {"workId": current}
    if (params.unlink and current != params.workId) or (current and current != params.workId):
        raise HTTPException(409, "作品关联已变化。请刷新后再试")
    key = (params.site, link_key(item.id))
    try:
        with rt.database.session() as db:
            if not db.get(Work, params.workId):
                raise HTTPException(404, "作品不存在")
            record = db.get(SwipeWorkLink, key)
            if record and record.work_id not in (None, params.workId):
                raise HTTPException(409, "该条目已关联其他作品")
            if not record:
                record = SwipeWorkLink(site=key[0], item_id=key[1])
                db.add(record)
            # A deliberate unlink also suppresses a future automatic match.
            record.work_id = None if params.unlink else params.workId
            safe = re.compile(r"[A-Za-z0-9_-]{1,128}")
            seasonal = (
                item.site.startswith("hpp:")
                and len(item.id) <= 128
                and re.fullmatch(r":mdc:s[0-9]{1,4}:[A-Za-z0-9_-]+", item.id)
            )
            record.stable_id = (
                item.id if not params.unlink and (safe.fullmatch(item.id) or seasonal) else None
            )
            first = next((ep.id for ep in item.episodes if not ep.playlistId), "")
            record.entry_episode = first if record.stable_id and safe.fullmatch(first) else None
            return {"workId": record.work_id}
    except IntegrityError as exc:
        raise HTTPException(409, "关联已更新。请刷新") from exc


async def _openlist(rt: Runtime, loc: Location, request: Request, ua: str) -> Response | str:
    pan = rt.pan_service
    cfg = pan.config_store.load()
    base = cfg.openlist_strm_base_url or cfg.openlist_base_url
    path = loc.identity
    if not base or normalize_openlist_path(path) != path or any(p in (".", "..") for p in path.split("/")):
        raise LookupError
    sign = await pan.read_after_check(lambda: pan.openlist.sign_for(path)) if cfg.openlist_strm_sign else None
    url = build_openlist_d_url(base, path, sign)
    headers = {"User-Agent": ua, "Accept-Encoding": "identity"}
    if byte_range := request.headers.get("range"):
        if not re.fullmatch(r"bytes=\d*-\d*", byte_range):
            return Response(status_code=416)
        headers["Range"] = byte_range
    # Only the configured OpenList origin may be private. Never forward its cookies
    # or pass an arbitrary redirect to a player that holds MDC credentials.
    upstream = await rt.http.send(
        httpx.Request(request.method, url, headers=headers), stream=True, follow_redirects=False
    )
    if upstream.is_redirect or upstream.status_code not in (200, 206):
        await upstream.aclose()
        if upstream.is_redirect and upstream.headers.get("location"):
            return str(upstream.url.join(upstream.headers["location"]))
        raise HTTPException(502, "网盘暂时不可用")
    response_headers = {
        k: v for k, v in upstream.headers.items() if k in {"content-length", "content-range", "accept-ranges"}
    }
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        media_type=loc.mime,
        headers={**response_headers, **_PRIVATE},
        background=BackgroundTask(upstream.aclose),
    )


async def _cloud(rt: Runtime, loc: Location, request: Request, prefix: str) -> Response:
    relay = rt.strm_relay
    ua = relay.effective_user_agent(request.headers.get("user-agent"))
    try:
        if loc.kind == "openlist":
            target = await _openlist(rt, loc, request, ua)
            if isinstance(target, Response):
                return target
            url = target
        else:
            url = (await relay.resolve(loc.identity, ua)).url
    except (PanApiError, PanNotConfiguredError, SourceChangedError, RelayError) as exc:
        raise HTTPException(502, "网盘来源暂时不可用") from exc
    stream = relay.streams.issue("queue", url, "", {"User-Agent": ua}, allow_http=True, prefix=prefix)
    key, resource = stream.rsplit("/", 2)[-2:]
    session = relay.streams.lookup(key, prefix)
    return await relay.streams.response(
        session,
        resource,
        request.headers.get("range"),
        method=request.method,
        manifest_prefix=f"../../stream/{key}/",
        timeout=20,
    )


def build_queue_router(runtime: Callable[[Request], Runtime], *, mobile: bool) -> APIRouter:
    prefix = "/api/media/v1/swipe" if mobile else "/api/swipe/v1"

    async def no_store(response: Response) -> None:
        response.headers.update(_PRIVATE)

    router = APIRouter(prefix=prefix + "/queue", tags=["swipe"], dependencies=[Depends(no_store)])
    stream_prefix = prefix + "/queue/stream"

    @router.post("/page")
    async def page(params: QueueRequest, request: Request) -> FeedPage:
        rt = runtime(request)
        return await _run(
            request, rt.queue.page(rt, request.app.state.swipe_http, params, prefix, owner=_owner(request))
        )

    @router.post("/episodes")
    async def episodes(params: EpisodeRequest, request: Request) -> EpisodePage:
        rt = runtime(request)
        return await _run(request, rt.queue.episodes(rt, prefix, params))

    @router.post("/detail")
    async def detail(params: PlayRequest, request: Request) -> Detail:
        rt = runtime(request)
        return await _run(request, rt.queue.detail(rt, request.app.state.swipe_http, prefix, params.ticket))

    @router.post("/resolve")
    async def resolve(params: PlayRequest, request: Request) -> QueuePlayback:
        rt = runtime(request)
        return await _run(request, rt.queue.resolve(rt, request.app.state.swipe_http, params, prefix))

    if not mobile:

        @router.post("/link")
        async def link(params: LinkRequest, request: Request) -> dict[str, str | None]:
            rt = runtime(request)
            item = await _run(
                request, rt.swipe.detail(request.app.state.swipe_http, rt.tvbox, params, prefix)
            )
            result = await run_in_threadpool(_link, rt, params, item)
            if params.workId:
                rt.queue.detach(params.site, item.id)
            rt.queue.remember(prefix, item, owner=_owner(request))
            return result

    @router.get("/poster/{ticket}")
    async def poster(ticket: str, request: Request) -> Response:
        rt = runtime(request)
        async with _errors():
            work = rt.queue.get(ticket, prefix)
            response = await run_in_threadpool(local_poster, rt, work.work_id)
            response.headers.update(_PRIVATE)
            return response

    @router.get("/subtitle/{ticket}/{source}/{key}.vtt")
    async def subtitle(ticket: str, source: str, key: str, request: Request) -> Response:
        rt = runtime(request)
        async with _errors():
            group = rt.queue.get(ticket, prefix)
            loc = next((row for row in group.locations if row.key == source and row.path), None)
            if loc is None or loc not in await run_in_threadpool(locations, rt, group.work_id):
                raise LookupError
            tracks = await run_in_threadpool(queue_tracks, rt, group.work_id, loc)
            track = next((row for row in tracks if row.key == key), None)
            if not track:
                raise LookupError
            text = await run_in_threadpool(read_webvtt, track.path)
            return Response(text, media_type="text/vtt", headers=_PRIVATE)

    @router.get("/file/{ticket}/{source}")
    @router.head("/file/{ticket}/{source}")
    async def file(ticket: str, source: str, request: Request) -> Response:
        rt = runtime(request)
        async with _errors():
            work = rt.queue.get(ticket, prefix)
            original = next((loc for loc in work.locations if loc.key == source), None)
            if not original or original not in await run_in_threadpool(locations, rt, work.work_id):
                raise LookupError
            if original.path:
                return FileResponse(original.path, media_type=original.mime, headers=_PRIVATE)
            return await _cloud(rt, original, request, stream_prefix)

    @router.get("/stream/{key}/{resource}")
    @router.head("/stream/{key}/{resource}")
    async def stream(key: str, resource: str, request: Request) -> Response:
        streams = runtime(request).strm_relay.streams
        async with _errors():
            session = streams.lookup(key, stream_prefix)
            return await streams.response(
                session, resource, request.headers.get("range"), method=request.method, timeout=20
            )

    return router
