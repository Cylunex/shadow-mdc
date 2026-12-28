"""Small, authenticated mobile catalog and verified Emby playback contract."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Annotated

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import Select, and_, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, load_only

from .catalog_api import build_catalog_router, catalog_credit_names, catalog_text_match
from .db.models import MediaEmbyBinding, Work, WorkTaxonomy
from .db.repository import Repository
from .media.local_playback import LocalSubtitle, WorkSubtitle, local_playback
from .media.subtitle_validation import read_webvtt
from .queue_api import build_queue_router, local_poster
from .services.playback import (
    PlaybackSettings,
    PlaySource,
    load_sites_from_settings,
    matches_work_code,
    resolve_play,
)
from .services.scanner import MEDIA_EXTENSIONS
from .services.swipe.feed import ClientSession
from .services.swipe.queue import MIMES, Group, Location, local_locations
from .services.tvbox_stream import playback_account
from .swipe_api import build_swipe_router
from .tvbox_api import build_tvbox_router

if TYPE_CHECKING:
    from .api import Runtime


class MediaCard(BaseModel):
    id: str
    title: str
    code: str | None
    overview: str | None = None
    actors: list[str]
    duration_ms: int | None
    poster: str | None = None
    year: int | None = None
    rating_value: float | None = None
    rating_max: float | None = None


class MediaPage(BaseModel):
    items: list[MediaCard]
    next_cursor: str | None


class EmbyTarget(BaseModel):
    server_id: str
    item_id: str


def _card_query(*, detail: bool = False) -> Select[tuple[Work, int | None]]:
    return (
        select(Work, WorkTaxonomy.release_year)
        .outerjoin(WorkTaxonomy, WorkTaxonomy.work_id == Work.id)
        .options(
            load_only(
                Work.id,
                Work.title,
                Work.primary_code,
                Work.actors,
                Work.release_date,
                Work.rating_value,
                Work.rating_max,
                Work.runtime_seconds,
                Work.plot if detail else Work.created_at,
                raiseload=True,
            )
        )
    )


def _work_sidecars(session: Session, work_id: str) -> dict[str, LocalSubtitle]:
    work = session.get(Work, work_id, options=[load_only(Work.primary_code)])
    if work is None:
        return {}
    files = Repository(session).playback_files(work_id)
    assets = local_playback(files, work.primary_code, MEDIA_EXTENSIONS)
    return {track.key: track for media in assets for track in media.subtitles}


class OnlinePlan(BaseModel):
    emby: EmbyTarget | None = None
    sources: list[PlaySource] = Field(default_factory=list)
    subtitles: list[WorkSubtitle] = Field(default_factory=list)


def _cue_files(app: Runtime, work_id: str, version_id: str | None) -> tuple[Group, list[WorkSubtitle]]:
    with app.database.session() as session:
        work = session.get(Work, work_id, options=[load_only(Work.primary_code, Work.title)])
        if work is None:
            raise HTTPException(404, "work not found")
        title, code = work.title, work.primary_code
        files = Repository(session).playback_files(work_id)
    # Pair against every cut before filtering formats, so an ambiguous subtitle stays ambiguous.
    cuts = local_playback(files, code, MEDIA_EXTENSIONS)
    available = {
        loc.key: loc
        for loc in local_locations(
            (cut.asset_id, cut.path) for cut in cuts if cut.path.suffix.lower() in MIMES
        )
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", loc.key)
    }
    group = Group(work_id, title, [])
    tracks: list[WorkSubtitle] = []
    for cut in cuts:
        # A previously played cut can resume even after its subtitle is removed.
        if not cut.subtitles and version_id is None:
            continue
        loc = available.get(cut.asset_id)
        revision = _cue_revision(loc) if loc else None
        version = f"local-{revision}" if revision else None
        if version_id is not None and version_id != version:
            continue
        if loc:
            group.locations.append(loc)
        for track in cut.subtitles:
            public = track.public(f"/api/media/v1/works/{work_id}/subtitles/{track.key}")
            public.version_id = version
            public.asset_revision = revision
            tracks.append(public)
    return group, tracks


def _cue_revision(loc: Location) -> str:
    return hashlib.sha256(f"{loc.identity}:{loc.revision}".encode()).hexdigest()[:32]


class BindingChoice(BaseModel):
    item_id: str


class EmbyItem(BaseModel):
    id: str = Field(alias="Id", min_length=1, pattern=r"^[A-Za-z0-9-]{1,100}$")
    name: str = Field(default="", alias="Name")
    type: str = Field(default="", alias="Type")


class EmbyPage(BaseModel):
    items: list[EmbyItem] = Field(default_factory=list, alias="Items")
    total: int = Field(default=0, alias="TotalRecordCount")


class EmbyCandidate(BaseModel):
    id: str
    title: str


def _emby_page(payload: object) -> EmbyPage:
    try:
        return EmbyPage.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(502, "invalid Emby response") from exc


def build_media_router(runtime: Callable[[Request], Runtime]) -> APIRouter:
    """Build routes without importing the application singleton."""

    def configured_token(request: Request) -> str:
        token = runtime(request).media_server_store.load().media_client_token
        if not token:
            raise HTTPException(503, "mobile access is not configured")
        return token

    def verify(token: str, authorization: str) -> str:
        if not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "invalid mobile token")
        return token

    def authorize(request: Request, authorization: Annotated[str | None, Header()] = None) -> str:
        return verify(configured_token(request), authorization or "")

    async def authorize_swipe(request: Request, authorization: Annotated[str | None, Header()] = None) -> str:
        token = await run_in_threadpool(configured_token, request)
        if runtime(request).swipe.authenticated(token, authorization or ""):
            return token
        return verify(token, authorization or "")

    async def authorize_queue(request: Request, authorization: Annotated[str | None, Header()] = None) -> str:
        token = await run_in_threadpool(configured_token, request)
        if runtime(request).swipe.authenticated(token, authorization or "", library=True):
            return token
        return verify(token, authorization or "")

    def scoped(check: Callable[..., object]) -> Callable[[], AsyncIterator[None]]:
        # Session tokens and the mobile owner may play the same authorized card.
        # Rotating the owner credential invalidates all old temporary media.
        async def bind(owner: str = Depends(check)) -> AsyncIterator[None]:
            token = playback_account.set(hashlib.sha256(owner.encode()).hexdigest())
            try:
                yield
            finally:
                playback_account.reset(token)

        return bind

    router = APIRouter(prefix="/api/media/v1", dependencies=[Depends(scoped(authorize))])

    @router.post("/swipe/session")
    async def login(
        request: Request, response: Response, library: bool = False, owner: str = Depends(authorize)
    ) -> ClientSession:
        response.headers["Cache-Control"] = "no-store"
        return runtime(request).swipe.login(owner, library=library)

    def card(work: Work, explicit_year: int | None, *, detail: bool = False) -> MediaCard:
        return MediaCard(
            id=work.id,
            title=work.title,
            code=work.primary_code,
            overview=work.plot if detail else None,
            actors=work.actors,
            year=explicit_year or (work.release_date.year if work.release_date else None),
            rating_value=work.rating_value,
            rating_max=work.rating_max,
            duration_ms=work.runtime_seconds * 1000 if work.runtime_seconds else None,
            poster=f"/api/media/v1/works/{work.id}/poster",
        )

    @router.get("/capabilities")
    def capabilities() -> dict[str, object]:
        return {
            "api_version": 1,
            "features": [
                "browse",
                "search",
                "detail",
                "emby",
                "binding",
                "catalog",
                "playback_plan",
                "people_v2",
                "people_cards_paged",
                "playlists",
                "organizations",
                "media_mime",
                "tvbox_v1",
                "tvbox_groups",
                "tvbox_stream",
                "work_filters",
                "work_subtitles",
                "playlist_pages_v1",
                "swipe_v1",
                "queue_v1",
                "swipe_episodes_v1",
                "swipe_feed_retries_v1",
                "tvbox_playback_policy_v1",
            ],
        }

    @router.get("/works", response_model=MediaPage)
    def works(
        request: Request,
        q: Annotated[str, Query(max_length=200)] = "",
        cursor: Annotated[str | None, Query(max_length=2048)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 60,
    ) -> MediaPage:
        query = q.strip()[:200]
        statement = _card_query()
        query_hash = hashlib.sha256(query.encode()).hexdigest()
        if cursor:
            try:
                stamp, work_id, scope = json.loads(base64.urlsafe_b64decode(cursor))
                if not isinstance(stamp, str) or not isinstance(work_id, str) or scope != query_hash:
                    raise ValueError("query changed")
                created = datetime.fromisoformat(stamp)
                statement = statement.where(
                    or_(
                        Work.created_at < created,
                        and_(Work.created_at == created, Work.id < work_id),
                    )
                )
            except (ValueError, TypeError, KeyError) as exc:
                raise HTTPException(400, "invalid cursor") from exc
        statement = statement.order_by(Work.created_at.desc(), Work.id.desc()).limit(limit + 1)
        with runtime(request).database.session() as session:
            if query:
                statement = statement.where(catalog_text_match(runtime(request), session, query))
            rows = session.execute(statement).all()
            page = rows[:limit]
            names = catalog_credit_names(runtime(request), session, [work for work, _ in page])
            items = [card(work, year) for work, year in page]
            for item in items:
                if item.id in names:
                    item.actors = names[item.id]
            next_cursor = None
            if len(rows) > limit:
                last = page[-1][0]
                next_cursor = base64.urlsafe_b64encode(
                    json.dumps(
                        [last.created_at.isoformat(), last.id, query_hash],
                    ).encode()
                ).decode()
            return MediaPage(items=items, next_cursor=next_cursor)

    @router.get("/works/{work_id}", response_model=MediaCard)
    def detail(work_id: str, request: Request) -> MediaCard:
        with runtime(request).database.session() as session:
            row = session.execute(_card_query(detail=True).where(Work.id == work_id)).one_or_none()
            if row is None:
                raise HTTPException(404, "work not found")
            work, year = row
            names = catalog_credit_names(runtime(request), session, [work])
            result = card(work, year, detail=True)
            if work_id in names:
                result.actors = names[work_id]
            return result

    @router.get("/works/{work_id}/poster")
    def poster(work_id: str, request: Request) -> FileResponse:
        return local_poster(runtime(request), work_id)

    async def emby_get(request: Request, path: str, params: dict[str, str] | None = None) -> object:
        app = runtime(request)
        settings = app.media_server_store.load()
        if not settings.enabled or not settings.base_url or not settings.api_key:
            raise HTTPException(409, "Emby connection is not configured")
        try:
            response = await app.http.get(
                f"{settings.base_url.rstrip('/')}/{path}",
                headers={"X-Emby-Token": settings.api_key},
                params=params,
                timeout=12,
            )
            if response.status_code == 404:
                raise HTTPException(404, "Emby item no longer exists")
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(502, "Emby is temporarily unavailable") from exc

    async def server_id(request: Request) -> str:
        info = await emby_get(request, "System/Info/Public")
        if not isinstance(info, dict) or not isinstance(info.get("Id"), str):
            raise HTTPException(502, "Emby server identity is unavailable")
        return str(info["Id"])

    async def emby_item(request: Request, item_id: str) -> EmbyItem:
        # Emby exposes account-independent exact lookup through GET /Items?Ids=...
        # GET /Items/{id} is not the user-item detail endpoint.
        payload = await emby_get(
            request,
            "Items",
            {
                "Ids": item_id,
                "Recursive": "true",
                "Limit": "2",
            },
        )
        matches = [item for item in _emby_page(payload).items if item.id == item_id]
        if len(matches) != 1:
            raise HTTPException(404, "Emby item no longer exists")
        return matches[0]

    @router.post("/works/{work_id}/resolve", response_model=EmbyTarget)
    async def resolve(work_id: str, request: Request) -> EmbyTarget:
        instance = await server_id(request)
        with runtime(request).database.session() as session:
            work = session.get(Work, work_id)
            if work is None:
                raise HTTPException(404, "work not found")
            primary_code = work.primary_code
            binding = session.get(MediaEmbyBinding, work_id)
            original_binding = (binding.server_id, binding.item_id) if binding is not None else None
        if original_binding is not None and original_binding[0] == instance:
            bound_item_id = original_binding[1]
            try:
                item = await emby_item(request, bound_item_id)
                if item.type not in ("Movie", "Video", "Episode"):
                    raise HTTPException(409, "已关联的 Emby 条目不可播放, 请重新关联")
                return EmbyTarget(server_id=instance, item_id=bound_item_id)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
        if not primary_code:
            raise HTTPException(409, "请选择一次 Emby 条目以建立关联")
        payload = await emby_get(
            request,
            "Items",
            {
                "SearchTerm": primary_code,
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Video,Episode",
                "Fields": "Path",
                "Limit": "100",
            },
        )
        page = _emby_page(payload)
        matches = [
            item
            for item in page.items
            if item.type in ("Movie", "Video", "Episode") and matches_work_code(item.name, primary_code)
        ]
        with runtime(request).database.session() as session:
            # Take the writer lock only after remote I/O, then check for a newer binding.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            work = session.get(Work, work_id)
            if work is None:
                raise HTTPException(404, "work not found")
            binding = session.get(MediaEmbyBinding, work_id)
            current_binding = (binding.server_id, binding.item_id) if binding is not None else None
            if current_binding != original_binding:
                if current_binding is not None and current_binding[0] == instance:
                    return EmbyTarget(server_id=instance, item_id=current_binding[1])
                raise HTTPException(409, "Emby 关联已变更。请重新打开作品")
            if work.primary_code != primary_code:
                raise HTTPException(409, "作品番号已变更。请重新打开作品")
            if len(matches) != 1 or page.total > 100:
                raise HTTPException(409, "Emby 匹配不唯一, 请选择一次对应条目")
            target = EmbyTarget(server_id=instance, item_id=matches[0].id)
            session.merge(MediaEmbyBinding(work_id=work_id, **target.model_dump()))
        return target

    @router.get("/works/{work_id}/emby-candidates")
    async def candidates(
        work_id: str,
        request: Request,
        q: Annotated[str, Query(max_length=200)] = "",
    ) -> list[EmbyCandidate]:
        with runtime(request).database.session() as session:
            work = session.get(Work, work_id)
            if work is None:
                raise HTTPException(404, "work not found")
            query = q.strip()[:200] or work.primary_code or work.title
        payload = await emby_get(
            request,
            "Items",
            {
                "SearchTerm": query,
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Video,Episode",
                "Limit": "50",
            },
        )
        return [
            EmbyCandidate(id=item.id, title=item.name)
            for item in _emby_page(payload).items
            if item.type in ("Movie", "Video", "Episode")
        ]

    @router.put("/works/{work_id}/binding", response_model=EmbyTarget)
    async def bind(work_id: str, choice: BindingChoice, request: Request) -> EmbyTarget:
        if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", choice.item_id):
            raise HTTPException(400, "invalid item id")
        instance = await server_id(request)
        item = await emby_item(request, choice.item_id)
        if item.type not in ("Movie", "Video", "Episode"):
            raise HTTPException(409, "请选择可播放的 Emby 条目")
        with runtime(request).database.session() as session:
            if session.get(Work, work_id) is None:
                raise HTTPException(404, "work not found")
            target = EmbyTarget(server_id=instance, item_id=choice.item_id)
            statement = insert(MediaEmbyBinding).values(work_id=work_id, **target.model_dump())
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=["work_id"],
                    set_=target.model_dump(),
                )
            )
        return target

    def subtitles(app: Runtime, work_id: str) -> list[WorkSubtitle]:
        with app.database.session() as session:
            return [
                track.public(f"/api/media/v1/works/{work_id}/subtitles/{key}")
                for key, track in _work_sidecars(session, work_id).items()
            ]

    @router.get("/works/{work_id}/subtitles/{key}")
    def subtitle(work_id: str, key: str, request: Request) -> Response:
        with runtime(request).database.session() as session:
            track = _work_sidecars(session, work_id).get(key)
        if track is not None:
            try:
                content = read_webvtt(track.path)
                return Response(
                    content, media_type="text/vtt", headers={"Cache-Control": "private, no-store"}
                )
            except (OSError, ValueError):
                pass
        raise HTTPException(404, "subtitle unavailable")

    @router.post("/works/{work_id}/plan", response_model=OnlinePlan)
    async def playback_plan(
        work_id: str,
        request: Request,
        online: bool = False,
        local_subtitles: bool = False,
        version_id: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_-]{1,128}$")] = None,
    ) -> OnlinePlan:
        if local_subtitles or (version_id and version_id.startswith("local-")):
            app = runtime(request)
            group, tracks = await run_in_threadpool(_cue_files, app, work_id, version_id)
            plan = OnlinePlan(subtitles=tracks)
            if group.locations:
                prefix = "/api/media/v1/swipe"
                token = app.queue.issue_ticket(prefix, group)
                for loc in group.locations:
                    revision = _cue_revision(loc)
                    plan.sources.append(
                        PlaySource(
                            kind="direct_video",
                            label=loc.name,
                            mime_type=loc.mime,
                            playable_in_app=True,
                            source_id=loc.key,
                            version_id=f"local-{revision}",
                            asset_revision=revision,
                            url=f"{prefix}/queue/file/{token}/{loc.key}",
                        )
                    )
            return plan
        if not online and version_id is None:
            with runtime(request).database.session() as session:
                has_binding = session.get(MediaEmbyBinding, work_id) is not None
            try:
                return OnlinePlan(emby=await resolve(work_id, request))
            except HTTPException as exc:
                if has_binding or exc.status_code not in (409, 502):
                    raise
        app = runtime(request)
        with app.database.session() as session:
            work = session.get(Work, work_id, options=[load_only(Work.primary_code, Work.title)])
            if work is None:
                raise HTTPException(404, "work not found")
            code, title = work.primary_code, work.title
        media = app.media_server_store.load().model_copy(update={"enabled": False})
        sites_path = app.settings.playback_sites_path
        result = await resolve_play(
            work_id=work_id,
            code=code,
            title=title,
            media=media,
            sites=load_sites_from_settings(
                PlaybackSettings(sites_path=str(sites_path) if sites_path else None),
                data_dir=app.settings.data_dir,
            ),
            client=app.http,
            version_id=version_id,
        )
        sources = [
            source for source in result.sources if source.playable_in_app and source.probe_ok is not False
        ]
        tracks = await run_in_threadpool(subtitles, app, work_id) if sources else []
        return OnlinePlan(sources=sources, subtitles=tracks)

    router.include_router(build_catalog_router(runtime, prefix="/catalog"))
    router.include_router(build_tvbox_router(runtime, management=False))
    # Temporary plugin sessions are accepted only by this separate set of routes.
    swipe = build_swipe_router(runtime, mobile=True)

    @swipe.delete("/session")
    async def logout(request: Request, owner: str = Depends(authorize_swipe)) -> Response:
        runtime(request).swipe.logout(owner, request.headers.get("authorization", ""))
        return Response(status_code=204)

    combined = APIRouter()
    combined.include_router(router)
    combined.include_router(swipe, prefix="/api/media/v1", dependencies=[Depends(scoped(authorize_swipe))])
    combined.include_router(
        build_queue_router(runtime, mobile=True), dependencies=[Depends(scoped(authorize_queue))]
    )
    return combined
