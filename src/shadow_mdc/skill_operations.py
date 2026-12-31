"""Small, composable maintenance operations used by the operator CLI."""

from __future__ import annotations

import base64
import binascii
import tempfile
from collections.abc import Callable, Set
from io import BytesIO
from itertools import batched
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, case, delete, exists, func, or_, select, tuple_
from sqlalchemy.orm import Session, load_only

from .api_models import OfflineDirectory
from .catalog_gaps import gap_conditions
from .catalog_management import resolve_catalog_codes
from .classification import category_for_family
from .classifications import DURATION_FORM_IDS, ClassificationSelection
from .db.models import (
    CatalogClassificationTerm,
    CatalogPersonCredit,
    CatalogPlaylist,
    CatalogWorkOrganization,
    CatalogWorkSeries,
    ExternalIdentity,
    MediaAsset,
    MediaEmbyBinding,
    PanOfflineTask,
    SourceSnapshot,
    SwipeWorkLink,
    Work,
    WorkActor,
    WorkClassification,
    WorkMagnet,
    WorkTaxonomy,
)
from .db.repository import ProviderIdentityConflict, Repository, fill_missing_cover
from .domain import IdentityHints, ProviderRecord
from .enums import ContentFamily, IdentityKind, MatchDecision, MediaCategory, QueryMode
from .identity import legacy_catalog_code, normalize_identity_value, parse_catalog_code
from .intake_core import (
    MAGNET_INGEST_PROVIDER,
    MAGNET_INGEST_TAGS,
    OfflineAddRequest,
    OfflineMagnetAddRequest,
    has_valid_strm,
    intake_offline_add,
    intake_offline_add_magnet,
    job_out,
    normalize_code_or_422,
    offline_stage,
    require_service_token,
    select_metadata_providers,
)
from .matching import normalize_title, rank_candidates
from .media import atomicfile, directory_index
from .media.artwork import ArtworkStore, ensure_list_thumbnail
from .media.nfo_import import read_movie_element, resolve_sidecar_nfo
from .normalize_code import catalog_code_key, is_format_equivalent
from .providers.base import ProviderSelection
from .services.archive_result import archive_count, archive_stage
from .services.catalog_classifications import validate_selection, work_classifications
from .services.offline_recovery import load_recovery
from .services.pan_offline_enqueue import OfflineEnqueueError, enqueue_work_offline
from .services.work_samples import acquire_work_artwork
from .tag_models import fold_tag
from .tags import current_registry

if TYPE_CHECKING:
    from .api import Runtime


class OperationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkTarget(OperationInput):
    work_id: str = Field(min_length=1, max_length=240, pattern=r"^[A-Za-z0-9:_-]+$")


class CatalogHealthInput(OperationInput):
    work_id: str | None = Field(default=None, max_length=240)
    limit: int = Field(default=48, ge=1, le=100)
    after: str = Field(default="", max_length=240)


class TagsEdit(WorkTarget):
    add: list[str] = Field(default_factory=list, max_length=200)
    remove: list[str] = Field(default_factory=list, max_length=200)


class FillInput(WorkTarget):
    fields: list[
        Literal["title", "plot", "actors", "artwork", "translation", "runtime_seconds", "release_date"]
    ] = Field(default=["actors", "artwork", "translation"], min_length=1, max_length=7)
    providers: ProviderSelection | None = None


class ClassificationFill(ClassificationSelection, WorkTarget):
    pass


class RecoverInput(OperationInput):
    task_id: str = Field(min_length=1, max_length=240, pattern=r"^[A-Za-z0-9:_-]+$")


class RecoverResultInput(RecoverInput):
    result_name: str | None = Field(default=None, min_length=1, max_length=512)
    info_hash: str | None = Field(default=None, pattern=r"^[0-9A-Fa-f]{40}$")

    @model_validator(mode="after")
    def validate_result(self) -> RecoverResultInput:
        if (self.result_name is None) != (self.info_hash is None):
            raise ValueError("result_name and verified info_hash are required together")
        name = self.result_name
        if name is not None and (
            name != name.strip() or name in {".", ".."} or any(c in "/\\" or ord(c) < 32 for c in name)
        ):
            raise ValueError("result_name must be an exact child name")
        return self


class DiscardPlaceholderInput(WorkTarget, RecoverInput):
    dry_run: bool = True


Digest = Annotated[str, Field(pattern=r"^[0-9A-Fa-f]{40}$")]


class ReceiptsInput(OperationInput):
    info_hashes: list[Digest] = Field(min_length=1, max_length=200)
    code_hints: dict[Digest, Annotated[str, Field(pattern=r"^[A-Z]{2,10}-[0-9]{2,6}$")]] = Field(
        default_factory=dict,
        max_length=200,
    )


class Receipt(BaseModel):
    info_hash: str
    stage: str
    job_id: str | None = None
    work_id: str | None = None
    exported: bool = False
    needs_cover: bool = False
    archive_count: int | None = None


class CoverQuery(OperationInput):
    after: str = Field(default="", max_length=100)
    task_id: str | None = Field(default=None, max_length=100)


class CoverCandidate(WorkTarget):
    task_id: str
    info_hash: Digest
    remote_path: str
    strm_path: str


class ForwardedCover(WorkTarget):
    source: Literal["qq-forward", "openlist-frame"] = "qq-forward"
    task_id: str = Field(min_length=1, max_length=240)
    info_hash: Digest
    image_base64: str = Field(min_length=4, max_length=8 * 1024 * 1024)


def _needs_cover(work: Work) -> bool:
    return (
        not work.primary_code
        and work.family != ContentFamily.JAV
        and work.category != MediaCategory.JAPAN
        and not work.has_cover
        and not work.artwork_locked
    )


def _frame_candidate(task: PanOfflineTask, work: Work) -> bool:
    if not _needs_cover(work) or task.backend != "openlist" or task.error or not task.remote_path:
        return False
    if not task.strm_path or task.status != "done":
        return False
    if (task.recovery_json or {}).get("existing_result_pending"):
        return False
    if work.family == ContentFamily.UNKNOWN and MAGNET_INGEST_TAGS[1] not in (work.tags or []):
        return False
    return not any(
        parse_catalog_code(name)[1] == ContentFamily.JAV
        for name in (
            work.title,
            task.remote_name or "",
            Path(task.strm_path).stem,
        )
    )


def _cover_jpeg(encoded: str, limit: int) -> bytes:
    """Only store a decoded still image, without embedded metadata or transport bytes."""
    try:
        data = base64.b64decode(encoded, validate=True)
        if len(data) > limit:
            raise HTTPException(413, "image too large")
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 20_000_000:
                raise HTTPException(422, "expected a bounded still image")
            try:
                image.seek(1)
            except EOFError:
                image.seek(0)
            else:
                raise HTTPException(422, "expected a bounded still image")
            poster = ImageOps.exif_transpose(image).convert("RGB")
            poster.thumbnail((2048, 2048))
            output = BytesIO()
            poster.save(output, format="JPEG", quality=90)
            if output.tell() > limit:
                raise HTTPException(413, "image too large")
            return output.getvalue()
    except (OSError, ValueError, binascii.Error, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "invalid cover image") from exc


class FailedResult(RecoverInput):
    info_hash: Digest
    progress: float = Field(ge=0, lt=100)
    provider_status: Literal[-1]


class MergePlaceholder(DiscardPlaceholderInput):
    info_hash: Digest
    target_id: str = Field(min_length=1, max_length=240)


class LinkInput(WorkTarget):
    url: str = Field(min_length=3, max_length=4000, pattern=r"^(magnet:\?|https?://|ed2k://)")
    directory_id: OfflineDirectory | None = None


class IntakeItem(OperationInput):
    code: str | None = Field(default=None, min_length=2, max_length=100)
    source_url: str | None = Field(default=None, max_length=2000)
    external_ids: dict[str, str] = Field(default_factory=dict)
    magnet: str | None = Field(default=None, min_length=20, max_length=4000)
    title: str | None = Field(default=None, min_length=1, max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=200)
    download: bool = False
    directory_id: OfflineDirectory | None = None
    providers: ProviderSelection | None = None

    @model_validator(mode="after")
    def identity(self) -> IntakeItem:
        if self.magnet:
            if not self.download or self.source_url or self.external_ids:
                raise ValueError("magnet requires download=true and cannot combine with URL/external IDs")
        elif sum(bool(value) for value in (self.code, self.source_url, self.external_ids)) != 1:
            raise ValueError("provide exactly one identity")
        if self.download and not (self.code or self.magnet):
            raise ValueError("download needs code or magnet; source URLs only create metadata")
        if self.directory_id is not None and not self.download:
            raise ValueError("directory_id requires download=true")
        return self


def _external_target(repo: Repository, identities: dict[str, str]) -> Work | None:
    """Never apply user edits to the first hit of a contradictory provider list."""
    keys = [
        (provider, IdentityKind.PROVIDER_ID.value, normalize_identity_value(value))
        for provider, value in identities.items()
    ]
    if any(not provider.strip() or not value for provider, _, value in keys):
        raise HTTPException(422, "invalid provider identity")
    columns = (ExternalIdentity.provider, ExternalIdentity.kind, ExternalIdentity.normalized_value)
    owners: set[str] = set()
    for batch in batched(keys, 300):
        owners.update(
            repo._session.scalars(select(ExternalIdentity.work_id).where(tuple_(*columns).in_(batch)))
        )
        if len(owners) > 1:
            raise HTTPException(409, "provider identities refer to different works")
    return repo.get_work(owners.pop()) if owners else None


def _missing_metadata_fields(work: Work, fields: Set[str]) -> set[str]:
    return {
        key
        for key, value in {
            "title": work.title,
            "plot": work.plot,
            "actors": work.actors,
            "artwork": work.has_cover or work.artwork_locked,
            "runtime_seconds": work.runtime_seconds,
            "release_date": work.release_date,
        }.items()
        if key in fields and not value
    }


def _legacy_jav_code(work: Work) -> str:
    if work.family != ContentFamily.JAV or work.category != MediaCategory.JAPAN:
        return ""
    return legacy_catalog_code(work.primary_code)


def _require_unique_legacy_work(session: Session, work: Work, code: str) -> None:
    match = resolve_catalog_codes(session, [code])[0]
    if _legacy_jav_code(work) != code or not match.work or match.work.id != work.id:
        raise HTTPException(409, "legacy catalog code is ambiguous or changed")


def _verified_legacy_record(repo: Repository, work: Work, record: ProviderRecord) -> bool:
    """Short serials and bare numbers can be ambiguous. Require independent evidence."""
    code = legacy_catalog_code(work.primary_code)
    if not code or code != legacy_catalog_code(record.code):
        return False
    owner = repo.find_work_by_provider_identity(record.provider, record.external_id, exact=True)
    if owner is not None:
        return owner.id == work.id
    local = normalize_title(work.original_title or work.title)
    remote = normalize_title(record.original_title or record.title)
    return local == remote and catalog_code_key(local) != code and any(c.isalpha() for c in local)


def apply_tags(repo: Repository, work_id: str, add: list[str], remove: list[str]) -> list[str]:
    """Resolve aliases and preserve tags outside the explicitly requested delta."""
    work = repo.get_work(work_id)
    if work is None:
        raise HTTPException(404, "work not found")

    def identity(value: str) -> str:
        tag = current_registry().resolve(value)
        return tag.id if tag is not None else "source:" + fold_tag(value)

    removed = {identity(value) for value in remove}
    tags = [value for value in (work.tags or []) if identity(value) not in removed]
    present = {identity(value) for value in tags}
    for value in add:
        key = identity(value)
        if key not in present and value.strip():
            tag = current_registry().resolve(value)
            tags.append(tag.name if tag is not None else value.strip())
            present.add(key)
    if tags != work.tags:
        repo.update_work_fields(work, tags=tags)
    return tags


def build_operator_router(runtime: Callable[[Request], Runtime]) -> APIRouter:
    """Expose domain operations through the authenticated skill allowlist only."""
    router = APIRouter(prefix="/api/operator/v1", dependencies=[Depends(require_service_token)])

    @router.post("/catalog-health")
    def catalog_health(payload: CatalogHealthInput, request: Request) -> dict[str, object]:
        app_runtime = runtime(request)
        conditions = gap_conditions()
        with app_runtime.database.session() as session:
            scope = [] if payload.work_id is None else [Work.id == payload.work_id]
            if payload.work_id is not None and session.scalar(select(Work.id).where(*scope)) is None:
                raise HTTPException(404, "work not found")
            counts = session.execute(
                select(*(func.count(case((condition, 1))) for condition in conditions.values()))
                .select_from(Work)
                .where(*scope)
            ).one()
            counters = {key.value: total for key, total in zip(conditions, counts, strict=True)}
            matches = session.execute(
                select(Work.id, *conditions.values())
                .where(*scope, Work.id > payload.after)
                .order_by(Work.id)
                .limit(payload.limit + 1)
            ).all()
            page = matches[: payload.limit]
            ids = [row[0] for row in page]
            assets = session.execute(
                select(MediaAsset.id, MediaAsset.work_id, MediaAsset.path).where(
                    MediaAsset.work_id.in_(ids),
                    MediaAsset.visible,
                )
            ).all()
            tasks = [
                {"task_id": task_id, "work_id": work_id, "status": status}
                for task_id, work_id, status, strm_path, archive in session.execute(
                    select(
                        PanOfflineTask.id,
                        PanOfflineTask.work_id,
                        PanOfflineTask.status,
                        PanOfflineTask.strm_path,
                        PanOfflineTask.recovery_json["archive_result"].as_string(),
                    ).where(
                        PanOfflineTask.work_id.in_(ids),
                        PanOfflineTask.status.in_(("done", "completed")),
                    )
                )
                if archive_stage(archive) != "archive_images" and not has_valid_strm(strm_path)
            ]
        malformed = []
        for asset_id, work_id, location in assets:
            try:
                sidecar = resolve_sidecar_nfo(Path(location))
                if sidecar is not None:
                    read_movie_element(sidecar)
            except (OSError, ValueError):
                malformed.append({"asset_id": asset_id, "work_id": work_id})
        return {
            "missing": counters,
            "items": [
                {
                    "work_id": row[0],
                    "missing": [key.value for key, missed in zip(conditions, row[1:], strict=True) if missed],
                }
                for row in page
            ],
            "nfo_unreadable": malformed,
            "offline_without_export": tasks,
            "providers": app_runtime.providers.health_snapshot(),
            "next": page[-1][0] if len(matches) > payload.limit else None,
        }

    @router.post("/receipts")
    def receipts(payload: ReceiptsInput, request: Request) -> list[Receipt]:
        """Bounded, exact lookups. Never return paths, URLs or titles to the watcher."""
        with runtime(request).database.session() as session:
            digests = list(dict.fromkeys(h.upper() for h in payload.info_hashes))
            buckets: dict[str, list[PanOfflineTask]] = {}
            missing: set[str] = set()
            for row, work in session.execute(
                select(PanOfflineTask, Work)
                .join(Work, Work.id == PanOfflineTask.work_id)
                .options(
                    load_only(
                        Work.primary_code,
                        Work.category,
                        Work.family,
                        Work.artwork,
                        Work.field_sources,
                        Work.field_locks,
                    )
                )
                .where(func.upper(PanOfflineTask.info_hash).in_(digests))
            ):
                buckets.setdefault(row.info_hash.upper(), []).append(row)
                if row.status in {"running", "done", "completed"} and _needs_cover(work):
                    missing.add(row.id)
            # Only an unambiguous catalog association can reuse another version.
            # Never attribute its STRM, cover or download to the requested hash.
            links: dict[str, set[str]] = {}
            unknown = set(digests).difference(buckets)
            if unknown:
                for digest_key, work_id in session.execute(
                    select(func.upper(WorkMagnet.info_hash), WorkMagnet.work_id).where(
                        func.upper(WorkMagnet.info_hash).in_(unknown)
                    )
                ):
                    links.setdefault(digest_key, set()).add(work_id)
            # A code explicitly embedded in dn is weaker than a hash link.
            # It is only a lookup hint, never persisted as an association.
            hints = {
                key: code for key, code in payload.code_hints.items() if key in unknown and key not in links
            }
            if hints:
                by_code: dict[str, set[str]] = {}
                for code_key, identity in session.execute(
                    select(Work.primary_code, Work.id).where(Work.primary_code.in_(set(hints.values())))
                ):
                    if code_key:
                        by_code.setdefault(code_key, set()).add(identity)
                for key, code in hints.items():
                    links[key] = by_code.get(code, set())
            unique = {key: next(iter(ids)) for key, ids in links.items() if len(ids) == 1}
            verified: dict[str, str] = {}
            if unique:
                for other in session.scalars(
                    select(PanOfflineTask)
                    .where(
                        PanOfflineTask.work_id.in_(set(unique.values())),
                        PanOfflineTask.status.in_(("done", "completed")),
                        PanOfflineTask.strm_path.is_not(None),
                    )
                    .order_by(PanOfflineTask.updated_at.desc(), PanOfflineTask.id)
                ):
                    if (
                        other.work_id
                        and other.work_id not in verified
                        and offline_stage(other) == "in_library"
                    ):
                        verified[other.work_id] = other.id
            result: list[Receipt] = []
            for digest in digests:
                rows = buckets.get(digest, [])
                linked = unique.get(digest)
                if linked and linked in verified:
                    result.append(
                        Receipt(
                            info_hash=digest,
                            stage="existing_code" if digest in hints else "existing_work",
                            work_id=linked,
                            job_id=verified[linked],
                        )
                    )
                    continue
                if len(rows) != 1:
                    ambiguous = rows or len(links.get(digest, set())) > 1
                    result.append(Receipt(info_hash=digest, stage="ambiguous" if ambiguous else "not_found"))
                    continue
                row = rows[0]
                stage = offline_stage(row)
                archive = (row.recovery_json or {}).get("archive_result")
                result.append(
                    Receipt(
                        info_hash=digest,
                        job_id=row.id,
                        work_id=row.work_id,
                        stage=stage,
                        exported=stage == "in_library",
                        needs_cover=row.id in missing,
                        archive_count=archive_count(archive) if stage.startswith("archive_") else None,
                    )
                )
            return result

    @router.post("/cover-candidates")
    def cover_candidates(payload: CoverQuery, request: Request) -> dict[str, object]:
        with runtime(request).database.session() as session:
            stmt = (
                select(PanOfflineTask, Work)
                .join(Work, Work.id == PanOfflineTask.work_id)
                .where(
                    PanOfflineTask.id > payload.after,
                    PanOfflineTask.status == "done",
                    PanOfflineTask.backend == "openlist",
                    PanOfflineTask.strm_path.is_not(None),
                    Work.primary_code.is_(None),
                    Work.family != ContentFamily.JAV,
                    Work.category != MediaCategory.JAPAN,
                    ~Work.has_cover,
                )
            )
            if payload.task_id:
                stmt = stmt.where(PanOfflineTask.id == payload.task_id)
            page = session.execute(stmt.order_by(PanOfflineTask.id).limit(101)).all()
            candidates = [
                CoverCandidate(
                    work_id=w.id,
                    task_id=t.id,
                    info_hash=t.info_hash,
                    remote_path=t.remote_path,
                    strm_path=t.strm_path,
                )
                for t, w in page[:100]
                if t.strm_path
                and t.remote_path
                and len(t.info_hash) == 40
                and all(ch in "0123456789abcdefABCDEF" for ch in t.info_hash)
                and _frame_candidate(t, w)
            ]
            return {"items": candidates, "next": page[99][0].id if len(page) > 100 else None}

    @router.post("/forwarded-cover")
    def forwarded_cover(payload: ForwardedCover, request: Request) -> dict[str, str]:
        """Recheck identity and locks inside the write transaction. Never fetch a URL."""
        state = runtime(request)
        image = _cover_jpeg(payload.image_base64, state.settings.artwork_max_bytes)
        with state.database.session() as session:
            if session.bind is not None and session.bind.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            tasks = session.scalars(
                select(PanOfflineTask)
                .where(func.upper(PanOfflineTask.info_hash) == payload.info_hash.upper())
                .limit(2)
            ).all()
            if len(tasks) != 1 or tasks[0].id != payload.task_id or tasks[0].work_id != payload.work_id:
                raise HTTPException(409, "ambiguous or changed intake identity")
            work = session.get(Work, payload.work_id)
            if not work or tasks[0].status not in {"running", "done", "completed"} or not _needs_cover(work):
                return {"outcome": "skipped"}
            if payload.source == "openlist-frame" and not _frame_candidate(tasks[0], work):
                return {"outcome": "skipped"}
            root = state.settings.data_dir / "artwork"
            folder = root / work.id
            if folder.is_symlink() or folder.resolve().parent != root.resolve():
                raise HTTPException(409, "invalid artwork directory")
            folder.mkdir(parents=True, exist_ok=True)
            if any(p.stem.lower() in {"poster", "thumb", "fanart"} for p in folder.iterdir()):
                return {"outcome": "skipped"}
            path = folder / "poster.jpg"
            with tempfile.NamedTemporaryFile(dir=folder, delete_on_close=False) as stream:
                stream.write(image)
                stream.close()
                work.artwork = [{"kind": "poster", "local_path": str(path)}, *(work.artwork or [])]
                work.field_sources = {**(work.field_sources or {}), "artwork": payload.source}
                session.flush()
                try:
                    atomicfile.publish_new(Path(stream.name), path)
                except FileExistsError:
                    session.rollback()
                    return {"outcome": "skipped"}
        directory_index.invalidate(folder)
        ensure_list_thumbnail(folder, path)
        state.response_cache.invalidate_prefix("works:list:", "categories:")
        return {"outcome": "filled", "work_id": work.id}

    @router.post("/failed-result")
    def failed_result(payload: FailedResult, request: Request) -> dict[str, str]:
        # Only correct legacy duplicates after a provider failure has been verified.
        with runtime(request).database.session() as session:
            if session.bind is not None and session.bind.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            task = session.scalar(
                select(PanOfflineTask).where(PanOfflineTask.id == payload.task_id).with_for_update()
            )
            if not task or task.backend != "openlist" or task.info_hash.upper() != payload.info_hash.upper():
                raise HTTPException(409, "original task mismatch")
            state = load_recovery(task)
            if (
                state.action
                or state.verified_result_name
                or state.existing_result_pending
                or any(
                    (
                        task.strm_path,
                        task.file_id,
                        task.remote_name,
                        task.remote_path,
                    )
                )
            ):
                raise HTTPException(409, "task has a result or operation in progress")
            reason = "115 offline failed, no complete result verified"
            if task.status == "failed" and task.error == reason:
                return {"outcome": "unchanged"}
            if task.status not in {"done", "failed"} or not (task.error or "").startswith(
                "OpenList offline task already exists (accepted); no matching result"
            ):
                raise HTTPException(409, "only an unmatched duplicate can be corrected")
            state.exhausted = True
            Repository(session).update_pan_offline_task(
                task, status="failed", progress=payload.progress, error=reason, recovery_json=state.to_dict()
            )
            return {"outcome": "corrected"}

    @router.post("/merge")
    def merge(payload: MergePlaceholder, request: Request) -> dict[str, str]:
        """Consolidate one exact duplicate without touching media or changing its export path."""
        rt = runtime(request)
        digest = payload.info_hash.upper()
        with rt.database.session() as session:
            if session.bind is not None and session.bind.dialect.name == "sqlite" and not payload.dry_run:
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            repo = Repository(session)
            source = repo.get_work(payload.work_id)
            target = repo.get_work(payload.target_id)
            task = repo.get_pan_offline_task(payload.task_id)
            result = {
                "source_id": payload.work_id,
                "target_id": payload.target_id,
                "task_id": payload.task_id,
            }
            if (
                not target
                or not task
                or task.info_hash.upper() != digest
                or (payload.work_id == payload.target_id)
            ):
                raise HTTPException(409, "task, digest or target mismatch")
            if not source and task.work_id == target.id:
                return {**result, "outcome": "already_merged"}
            if not source or task.work_id != source.id or task.status not in {"done", "failed"}:
                raise HTTPException(409, "source mismatch or task still active")
            state = load_recovery(task)
            if (
                state.action
                or state.existing_result_pending
                or len(repo.list_pan_offline_tasks(work_id=source.id, limit=2)) != 1
            ):
                raise HTTPException(409, "source has other operations")
            magnets = repo.list_work_magnets(source.id)
            keep = [m for m in repo.list_work_magnets(target.id) if m.info_hash.upper() == digest]
            if (
                len(keep) != 1
                or len(magnets) != 1
                or magnets[0].info_hash.upper() != digest
                or (
                    magnets[0].provider != MAGNET_INGEST_PROVIDER
                    or repo.find_pan_offline_by_hash(target.id, digest)
                )
            ):
                raise HTTPException(409, "requires one identical target magnet without competing tasks")
            identities = {(r.provider, r.value.upper()) for r in repo.identities_for_work(source.id)}
            if (
                identities != {(MAGNET_INGEST_PROVIDER, digest), ("btih", digest)}
                or source.primary_code
                or (
                    source.family != "unknown"
                    or source.field_locks
                    or source.actors
                    or source.directors
                    or set(source.tags or []) != set(MAGNET_INGEST_TAGS)
                    or set((source.field_sources or {}).values()) != {MAGNET_INGEST_PROVIDER}
                    or any(
                        (
                            source.original_title,
                            source.original_plot,
                            source.plot,
                            source.artwork,
                            source.nfo_details,
                            source.studio,
                            source.label,
                            source.series,
                            source.release_date,
                            source.runtime_seconds,
                            source.rating_value,
                            source.reviews,
                        )
                    )
                )
            ):
                raise HTTPException(409, "source has independent metadata")
            if (
                source.id in rt.library_prefs_store.load().want_list
                or repo.collections_for_work(source.id)
                or any(source.id in ids for ids in session.scalars(select(CatalogPlaylist.work_ids)))
                or any(
                    session.scalar(select(exists().where(model.work_id == source.id)))
                    for model in (
                        MediaAsset,
                        WorkActor,
                        SwipeWorkLink,
                        MediaEmbyBinding,
                        WorkClassification,
                        WorkTaxonomy,
                        CatalogPersonCredit,
                        CatalogWorkOrganization,
                        CatalogWorkSeries,
                    )
                )
            ):
                raise HTTPException(409, "source has independent references")
            snapshots = list(
                session.scalars(select(SourceSnapshot).where(SourceSnapshot.work_id == source.id))
            )
            if any(s.provider != MAGNET_INGEST_PROVIDER for s in snapshots):
                raise HTTPException(409, "additional source metadata")
            if session.scalar(
                select(
                    exists().where(
                        SourceSnapshot.work_id == target.id, SourceSnapshot.provider == MAGNET_INGEST_PROVIDER
                    )
                )
            ):
                raise HTTPException(409, "target already has magnet metadata")
            if payload.dry_run:
                return {**result, "outcome": "planned"}
            task.work_id = target.id
            task.magnet_id = keep[0].id
            for identity in repo.identities_for_work(source.id):
                identity.work_id = target.id
            for snapshot in snapshots:
                snapshot.work_id = target.id
            session.flush()
            repo.delete_work(source.id)
            return {**result, "outcome": "merged"}

    @router.post("/discard-placeholder")
    def discard_placeholder(payload: DiscardPlaceholderInput, request: Request) -> dict[str, str]:
        app_runtime = runtime(request)
        result = {"work_id": payload.work_id, "task_id": payload.task_id}
        with app_runtime.database.session() as session:
            if not payload.dry_run:
                # Protect the eligibility check and delete from concurrent poller/catalog writes.
                if session.bind is not None and session.bind.dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    session.scalar(select(Work).where(Work.id == payload.work_id).with_for_update())
                    session.scalar(
                        select(PanOfflineTask).where(PanOfflineTask.id == payload.task_id).with_for_update()
                    )
            repo = Repository(session)
            work = repo.get_work(payload.work_id)
            task = repo.get_pan_offline_task(payload.task_id)
            if work is None and task is None:
                return {**result, "outcome": "absent"}
            if work is None or task is None or task.work_id != work.id:
                raise HTTPException(409, "work and offline task do not match")
            if (
                task.status not in {"done", "failed", "cancelled"}
                or any(
                    (
                        task.file_id,
                        task.remote_path,
                        task.remote_name,
                        task.strm_path,
                        load_recovery(task).verified_result_name,
                    )
                )
                or (task.recovery_json or {}).get("action")
                or [row.id for row in repo.list_pan_offline_tasks(work_id=work.id, limit=2)] != [task.id]
            ):
                raise HTTPException(409, "offline task can still own results or active work")
            identities = {(row.provider, row.value.upper()) for row in repo.identities_for_work(work.id)}
            magnets = repo.list_work_magnets(work.id)
            digest = task.info_hash.upper()
            metadata = (
                work.plot,
                work.original_plot,
                work.original_title,
                work.studio,
                work.label,
                work.series,
                work.artwork,
                work.runtime_seconds,
                work.release_date,
                work.rating_value,
                work.reviews,
            )
            if (
                not digest
                or identities != {(MAGNET_INGEST_PROVIDER, digest), ("btih", digest)}
                or len(magnets) != 1
                or magnets[0].provider != MAGNET_INGEST_PROVIDER
                or magnets[0].info_hash.upper() != digest
                or work.family != "unknown"
                or work.primary_code
                or work.field_locks
                or set(work.tags or []) != set(MAGNET_INGEST_TAGS)
                or set((work.field_sources or {}).values()) != {MAGNET_INGEST_PROVIDER}
                or any(metadata)
            ):
                raise HTTPException(409, "work has catalog data beyond the original magnet placeholder")
            if (
                work.id in app_runtime.library_prefs_store.load().want_list
                or repo.list_assets_for_work(work.id, include_ignored=True)
                or repo.collections_for_work(work.id)
                or session.scalar(
                    select(
                        exists().where(
                            SourceSnapshot.work_id == work.id,
                            SourceSnapshot.provider != MAGNET_INGEST_PROVIDER,
                        )
                    )
                )
                or any(
                    session.scalar(select(exists().where(model.work_id == work.id)))
                    for model in (
                        MediaEmbyBinding,
                        WorkClassification,
                        WorkTaxonomy,
                        CatalogPersonCredit,
                        CatalogWorkOrganization,
                        CatalogWorkSeries,
                    )
                )
            ):
                raise HTTPException(409, "work has linked catalog or media data")
            if payload.dry_run:
                return {**result, "outcome": "planned"}
            # Older SQLite installations do not enforce cascades on these tables.
            for model in (PanOfflineTask, WorkMagnet, ExternalIdentity, SourceSnapshot, WorkActor):
                session.execute(delete(model).where(model.work_id == work.id))
            repo.delete_work(work.id)
        return {**result, "outcome": "removed"}

    # Library caches check the SQLite revision on read. Operator batches must
    # not scan the whole Redis namespace or evict independent rankings per item.
    @router.post("/tags")
    def tags(payload: TagsEdit, request: Request) -> dict[str, object]:
        with runtime(request).database.session() as session:
            result = apply_tags(Repository(session), payload.work_id, payload.add, payload.remove)
        return {"work_id": payload.work_id, "tags": result}

    @router.post("/classifications/fill")
    def classify(payload: ClassificationFill, request: Request) -> dict[str, object]:
        with runtime(request).database.session() as session:
            repo = Repository(session)
            work = repo.get_work(payload.work_id)
            if work is None:
                raise HTTPException(404, "work not found")
            validate_selection(session, payload)
            current = work_classifications(session, [work])[work.id]
            changed: list[str] = []
            for dimension, identities in payload.selections().items():
                if dimension not in payload.model_fields_set or not identities:
                    continue
                if any(term.id != f"{dimension}:unknown" for term in current.get(dimension, [])):
                    continue
                session.execute(
                    delete(WorkClassification).where(
                        WorkClassification.work_id == work.id,
                        WorkClassification.term_id.in_(
                            select(CatalogClassificationTerm.id).where(
                                CatalogClassificationTerm.dimension == dimension,
                                CatalogClassificationTerm.id.not_in(DURATION_FORM_IDS),
                            )
                        ),
                    )
                )
                session.add_all(
                    WorkClassification(work_id=work.id, term_id=identity)
                    for identity in dict.fromkeys(identities)
                )
                changed.append(dimension)
        return {
            "work_id": payload.work_id,
            "changed": changed,
            "outcome": "updated" if changed else "skipped",
        }

    @router.post("/fill")
    async def fill(payload: FillInput, request: Request) -> dict[str, object]:
        app_runtime = runtime(request)
        selected = select_metadata_providers(app_runtime.providers, payload.providers)
        changed: list[str] = []
        errors: list[str] = []
        with app_runtime.database.session() as session:
            repo = Repository(session)
            work = repo.get_work(payload.work_id)
            if work is None:
                raise HTTPException(404, "work not found")
            fields = set(payload.fields) - set(work.field_locks or [])
            missing = _missing_metadata_fields(work, fields)
            if missing:
                if not work.primary_code:
                    errors.append(
                        "missing fields need a refreshable code; provide verified fields with works.update"
                    )
                else:
                    code, family = parse_catalog_code(work.primary_code, MediaCategory(work.category))
                    legacy_code = _legacy_jav_code(work)
                    if legacy_code:
                        _require_unique_legacy_work(session, work, legacy_code)
                        code, family = legacy_code, ContentFamily.JAV
                    if not code:
                        errors.append("unrecognized catalog code; provide verified fields with works.update")
                    elif not is_format_equivalent(code, work.primary_code):
                        # Filename parsing may strip a part suffix from a stored identifier.
                        errors.append("incomplete catalog code match; use verified works.update fields")
                    else:
                        hints = IdentityHints(
                            term=code,
                            code=code,
                            mode=QueryMode.CODE,
                            family=family,
                            category=MediaCategory(work.category),
                        )
                        repo.commit()
                        batch = await app_runtime.providers.search(hints, provider_ids=selected)
                        work = repo.begin_work_update(payload.work_id)
                        if work is None:
                            raise HTTPException(404, "work not found")
                        if not work.primary_code or not is_format_equivalent(code, work.primary_code):
                            raise HTTPException(409, "work identity changed during lookup")
                        if legacy_code:
                            _require_unique_legacy_work(session, work, legacy_code)
                        fields = set(payload.fields) - set(work.field_locks or [])
                        missing = _missing_metadata_fields(work, fields)
                        for candidate in rank_candidates(hints, batch.records):
                            if not missing or candidate.decision is not MatchDecision.ACCEPT:
                                break
                            record = candidate.record
                            if legacy_code and not _verified_legacy_record(repo, work, record):
                                continue
                            if not repo.can_merge_provider_record(work, record):
                                continue
                            updates: dict[str, str] = {}
                            if "title" in missing and record.title:
                                updates["title"] = record.title
                            if "plot" in missing and record.plot:
                                updates["plot"] = record.plot
                            repo.update_work_fields(
                                work,
                                title=updates.get("title"),
                                plot=updates.get("plot"),
                                actors=list(record.actors) if "actors" in missing and record.actors else None,
                                release_date=record.release_date if "release_date" in missing else None,
                                runtime_seconds=(
                                    record.runtime_seconds
                                    if "runtime_seconds" in missing and record.runtime_seconds
                                    else None
                                ),
                                only_missing=True,
                                lock_edited=False,
                            )
                            written = list(updates)
                            if "actors" in missing and record.actors:
                                written.append("actors")
                            if "runtime_seconds" in missing and record.runtime_seconds:
                                written.append("runtime_seconds")
                            if "release_date" in missing and record.release_date is not None:
                                written.append("release_date")
                            if "artwork" in missing and fill_missing_cover(work, record):
                                written.append("artwork")
                            work.field_sources = {
                                **(work.field_sources or {}),
                                **dict.fromkeys(written, record.provider),
                            }
                            changed.extend(written)
                            missing -= set(written)
                        if missing:
                            errors.append("no accepted metadata for: " + ", ".join(sorted(missing)))
                        repo.commit()
            if "translation" in fields:
                translate_fields = tuple(
                    key
                    for key in ("title", "plot")
                    if key not in (work.field_locks or [])
                    and (work.field_sources or {}).get(key) not in {"manual", "local-manual", "local-path"}
                    and not (work.field_sources or {}).get(key, "").startswith("translation:")
                )
                results = (
                    await app_runtime.translator.translate_fields(repo, work, fields=translate_fields)
                    if translate_fields
                    else []
                )
                changed.extend(
                    "translation:" + item.field_name for item in results if item.status == "translated"
                )
                errors.extend(
                    item.detail or "translation failed" for item in results if item.status == "failed"
                )
            if "artwork" in fields and work.has_cover:
                _, result = await acquire_work_artwork(
                    repo,
                    ArtworkStore(
                        app_runtime.settings.data_dir / "artwork",
                        app_runtime.http,
                        max_bytes=app_runtime.settings.artwork_max_bytes,
                    ),
                    work,
                )
                if result.downloaded:
                    changed.append("artwork:cache")
                if result.failed:
                    errors.append(f"artwork downloads failed: {result.failed}")
        return {
            "work_id": payload.work_id,
            "changed": changed,
            "errors": errors,
            "outcome": "failed" if errors else "updated" if changed else "skipped",
        }

    @router.post("/recover")
    def recover(payload: RecoverResultInput, request: Request) -> dict[str, object]:
        # Re-adopt an existing remote result. Never submit a second remote download here.
        with runtime(request).database.session() as session:
            if (
                payload.result_name is not None
                and session.bind is not None
                and session.bind.dialect.name == "sqlite"
            ):
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            repo = Repository(session)
            task = repo.get_pan_offline_task(payload.task_id)
            if task is None:
                raise HTTPException(404, "offline task not found")
            if task.status == "cancelled":
                raise HTTPException(409, "cancelled task needs an explicit new intake")
            state = load_recovery(task)
            if payload.result_name is not None:
                if task.backend != "openlist" or task.info_hash.upper() != (payload.info_hash or "").upper():
                    raise HTTPException(409, "verified result does not belong to this OpenList magnet task")
                if state.action:
                    raise HTTPException(409, "offline task has another action in progress")
                path = str(PurePosixPath(task.directory_id) / payload.result_name)
                if task.remote_path not in (None, path) or state.verified_result_name not in (
                    None,
                    payload.result_name,
                ):
                    raise HTTPException(409, "offline task already has a different result")
                same_hint = PanOfflineTask.recovery_json["verified_result_name"].as_string()
                other = session.scalar(
                    select(PanOfflineTask.id)
                    .where(
                        PanOfflineTask.id != task.id,
                        or_(
                            PanOfflineTask.remote_path == path,
                            and_(
                                PanOfflineTask.directory_id == task.directory_id,
                                same_hint == payload.result_name,
                            ),
                        ),
                    )
                    .limit(1)
                )
                if other is not None:
                    raise HTTPException(409, "result already belongs to another offline task")
                state.verified_result_name = payload.result_name
            if has_valid_strm(task.strm_path) or offline_stage(task) == "archive_images":
                return {"outcome": "skipped", "job": job_out(task, repo.get_work(task.work_id)).model_dump()}
            task.strm_path = None
            if payload.result_name is None:
                repo.update_pan_offline_task(task, status="running", error=None)
            else:
                repo.update_pan_offline_task(
                    task,
                    status="running",
                    error=None,
                    recovery_json=state.to_dict(),
                )
            return {"outcome": "rechecking", "job": job_out(task, repo.get_work(task.work_id)).model_dump()}

    @router.post("/link")
    async def link(payload: LinkInput, request: Request) -> dict[str, object]:
        app_runtime = runtime(request)
        if payload.url.lower().startswith("ed2k:") and app_runtime.pan_service.backend() != "openlist":
            raise HTTPException(
                422, "ed2k is not supported by the direct 115 intake; catalog metadata separately"
            )
        with app_runtime.database.session() as session:
            repo = Repository(session)
            try:
                result = await enqueue_work_offline(
                    repo,
                    app_runtime.pan_service,
                    payload.work_id,
                    url=payload.url,
                    directory_id=payload.directory_id,
                )
            except OfflineEnqueueError as exc:
                raise HTTPException(exc.status_code, exc.message) from exc
            return {
                "outcome": result.action,
                "job": job_out(result.task, repo.get_work(payload.work_id)).model_dump(mode="json"),
            }

    @router.post("/intake")
    async def intake(payload: IntakeItem, request: Request) -> dict[str, object]:
        app_runtime = runtime(request)
        with app_runtime.database.session() as session:
            repo = Repository(session)
            if payload.download:
                if payload.magnet:
                    result = await intake_offline_add_magnet(
                        OfflineMagnetAddRequest(
                            magnet=payload.magnet,
                            code=payload.code,
                            title=payload.title,
                            dry_run=False,
                            directory_id=payload.directory_id,
                            providers=payload.providers,
                        ),
                        request,
                        repo,
                    )
                else:
                    result = await intake_offline_add(
                        OfflineAddRequest(
                            code=payload.code or "",
                            dry_run=False,
                            directory_id=payload.directory_id,
                            providers=payload.providers,
                        ),
                        request,
                        repo,
                    )
                if result.work_id:
                    apply_tags(repo, result.work_id, payload.tags, [])
                    work = repo.get_work(result.work_id)
                    if work is not None and payload.title and payload.title != work.title:
                        repo.update_work_fields(work, title=payload.title)
                return {"outcome": result.action, **result.model_dump(mode="json")}
            selected = select_metadata_providers(app_runtime.providers, payload.providers)
            if payload.code:
                code = normalize_code_or_422(payload.code)
                _, family = parse_catalog_code(code)
                work = repo.find_work_by_code(code)
                hints = IdentityHints(
                    term=code,
                    code=code,
                    mode=QueryMode.CODE,
                    family=family,
                    category=category_for_family(family),
                )
            elif payload.source_url:
                work = None
                hints = IdentityHints(
                    term=payload.source_url, source_url=payload.source_url, mode=QueryMode.URL
                )
            else:
                work = _external_target(repo, payload.external_ids)
                hints = IdentityHints(
                    term=next(iter(payload.external_ids.values())),
                    external_ids=payload.external_ids,
                    mode=QueryMode.EXTERNAL_ID,
                )
            created = False
            source = None
            if work is None:
                repo.commit()
                batch = await app_runtime.providers.search(hints, provider_ids=selected)
                record = next(
                    (
                        item.record
                        for item in rank_candidates(hints, batch.records)
                        if item.decision is MatchDecision.ACCEPT
                    ),
                    None,
                )
                if record is None:
                    return {
                        "outcome": "failed",
                        "reason": "no accepted metadata",
                        "failures": [item.model_dump(mode="json") for item in batch.failures],
                    }
                try:
                    target = repo.provider_import_target(record)
                except ProviderIdentityConflict as exc:
                    raise HTTPException(409, str(exc)) from exc
                created = target is None
                if target is None:
                    work = repo.upsert_provider_record(record, overwrite=False, ranked_cast=True)
                else:
                    work = repo.merge_provider_into_work(target, record, overwrite=False, ranked_cast=True)
                source = record.provider
            apply_tags(repo, work.id, payload.tags, [])
            if payload.title and payload.title != work.title:
                repo.update_work_fields(work, title=payload.title)
            return {
                "outcome": "created" if created else "skipped",
                "work_id": work.id,
                "code": work.primary_code,
                "title": work.title,
                "selected_provider": source,
            }

    return router
