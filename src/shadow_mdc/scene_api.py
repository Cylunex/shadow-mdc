"""Opt-in local metadata, dialogue and screenshot search for the Web library."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from threading import Lock
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from .catalog_management import playlist_owner
from .services.scene_images import IMAGE_BYTES, fingerprint_query
from .services.scene_index import (
    MAX_BATCH,
    MAX_WORKS,
    IndexState,
    IndexUpdate,
    SceneHit,
    SceneIndex,
    ScenePage,
)
from .services.scene_sources import LocalSources

if TYPE_CHECKING:
    from .api import Runtime


class WorkSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        min_length=1,
        max_length=MAX_WORKS,
    )


class SceneQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: str = Field(default="", max_length=200, pattern=r"^[^\x00]*$")
    image_base64: str | None = Field(default=None, max_length=IMAGE_BYTES // 3 * 4)
    frame_key: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class ScenePoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_id: str = Field(min_length=1, max_length=64)
    origin_key: str = Field(pattern="^[a-f0-9]{64}$")
    start_ms: int = Field(ge=0, lt=2**53)
    end_ms: int | None = Field(default=None, gt=0, lt=2**53)


def build_scene_router(
    runtime: Callable[[Request], Runtime],
    playable: Collection[str],
) -> APIRouter:
    router = APIRouter(prefix="/api/local-search", tags=["local-search"])
    writer = Lock()
    reader = Lock()

    @contextmanager
    def index(request: Request, response: Response, *, write: bool = False) -> Iterator[SceneIndex]:
        rt = runtime(request)
        response.headers["Cache-Control"] = "private, no-store"
        owner = playlist_owner(request.headers.get("x-catalog-owner"))
        # The device namespace is a preference, not a credential. Never persist
        # the authorization header, a query image, or the full path of a movie.
        with rt.database.session() as session:
            library = session.execute(
                text("SELECT library FROM mdc_library_revisions WHERE id=1")
            ).scalar_one()
        scope = "\0".join((str(library), request.headers.get("authorization", ""), owner))
        key = hashlib.sha256(scope.encode()).hexdigest()
        directory = rt.settings.data_dir / "local-search-v1"
        if directory.is_symlink():
            raise HTTPException(409, "索引目录不可用")
        lock = writer if write else reader
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "本地索引正在处理其他请求。请稍后重试")
        try:
            sources = LocalSources(rt.database, rt.settings.data_dir / "artwork", playable)
            yield SceneIndex(directory / f"{key}.sqlite", sources)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "本地检索索引暂不可用。请稍后重试") from exc
        finally:
            lock.release()

    @router.get("/state")
    def state(request: Request, response: Response) -> IndexState:
        with index(request, response) as store:
            return store.state()

    @router.post("/rebuild")
    def rebuild(params: WorkSelection, request: Request, response: Response) -> IndexUpdate:
        if len(params.work_ids) > MAX_BATCH:
            raise HTTPException(422, f"每次最多处理 {MAX_BATCH} 部作品")
        with index(request, response, write=True) as store:
            return store.rebuild(list(dict.fromkeys(params.work_ids)))

    @router.post("/remove")
    def remove(params: WorkSelection, request: Request, response: Response) -> IndexState:
        """Only derived search rows can be removed here."""
        with index(request, response, write=True) as store:
            return store.remove(params.work_ids)

    @router.post("/query")
    def query(params: SceneQuery, request: Request, response: Response) -> ScenePage:
        if params.image_base64 and params.frame_key:
            raise HTTPException(422, "请选择一张参考图")
        with index(request, response) as store:
            image = fingerprint_query(params.image_base64) if params.image_base64 else None
            return store.search(params.q, image, params.frame_key)

    @router.post("/resolve")
    def resolve(params: ScenePoint, request: Request, response: Response) -> SceneHit:
        with index(request, response) as store:
            hit = store.resolve(params.work_id, params.origin_key, params.start_ms, params.end_ms)
            if not hit:
                raise HTTPException(409, "作品、文件或检索记录已变化。请更新索引后重新检索")
            return hit

    return router
