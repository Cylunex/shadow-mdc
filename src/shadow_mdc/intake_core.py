"""Supported code/magnet intake, subscriptions, metadata and playback HTTP API.

Uses the existing offline queue and completion pipeline; no MCP transport.
"""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import parse_qs, unquote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from .api_models import (
    ActorSubscriptionEdit,
    DiscoverSeedRequest,
    OfflineDirectory,
    PlayProbeFailureOut,
    PlayResolveOut,
    PlaySourceOut,
    WorkLookupRequest,
    WorkRefreshRequest,
)
from .db.models import PanOfflineTask, Work, WorkMagnet
from .db.repository import Repository
from .domain import IdentityHints, ProviderRecord
from .enums import ContentFamily, LibraryPresence, MatchDecision, MediaCategory, OfflineStatus, QueryMode
from .identity import extract_code, parse_catalog_code
from .matching import rank_candidates
from .media.magnets import (
    MagnetLink,
    format_size_bytes,
    info_hash_from_uri,
    magnet_quality_flags,
    parse_size_label_to_bytes,
    rank_magnets,
)
from .media.parts import find_subtitles
from .providers.base import ProviderRegistry, ProviderSelection, SearchBatch, normalize_provider_selection
from .services.archive_result import archive_count, archive_stage
from .services.discover import DiscoverService
from .services.offline_recovery import project_offline
from .services.openlist import magnet_display_name
from .services.pan import PanService
from .services.pan_offline_enqueue import (
    OfflineEnqueueError,
    check_offline_directory,
    default_work_directory,
    enqueue_work_offline,
    resolve_offline_directory,
)
from .services.post_ingest import translate_after_ingest
from .services.r18_dump import PROVIDER_ID as R18_PROVIDER_ID
from .services.seed_auto_offline import enqueue_seeded_offline

if TYPE_CHECKING:
    from .api import Runtime

logger = logging.getLogger(__name__)


def _runtime(request: Request) -> Runtime:
    # Late import: api.py includes this router at import time.
    from .api import runtime

    return runtime(request)


def _repository(request: Request) -> Iterator[Repository]:
    with _runtime(request).database.session() as session:
        yield Repository(session)


IntakeRepo = Annotated[Repository, Depends(_repository)]


def require_service_token(request: Request) -> None:
    expected = _runtime(request).settings.mcp_token
    if not expected:
        raise HTTPException(status_code=503, detail="MDC service credential is not configured")
    header = request.headers.get("authorization") or ""
    scheme, _, supplied = header.partition(" ")
    if scheme.lower() != "bearer" or not supplied.strip():
        raise HTTPException(
            status_code=401, detail="missing bearer token", headers={"WWW-Authenticate": "Bearer"}
        )
    if not hmac.compare_digest(expected.encode("utf-8"), supplied.strip().encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid token", headers={"WWW-Authenticate": "Bearer"})


router = APIRouter(prefix="/api/intake/v1", tags=["intake"], dependencies=[Depends(require_service_token)])


# ---------------------------------------------------------------- models


class MagnetBrief(BaseModel):
    name: str | None = None
    info_hash: str | None = None
    size: str | None = None
    has_subtitle: bool = False
    hd: bool = False
    provider: str | None = None
    uri: str | None = None


class MetadataBrief(BaseModel):
    code: str | None = None
    title: str | None = None
    original_title: str | None = None
    release_date: date | None = None
    runtime_minutes: int | None = None
    studio: str | None = None
    label: str | None = None
    series: str | None = None
    actors: list[str] = Field(default_factory=list)
    directors: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    plot: str | None = None
    cover: str | None = None
    source: str | None = None


class JobOut(BaseModel):
    job_id: str
    work_id: str
    code: str | None = None
    status: str
    stage: str
    archive_count: int | None = None
    progress: float = 0.0
    download_state: str | None = None
    info_hash: str | None = None
    directory_id: str
    backend: str
    remote_name: str | None = None
    strm_path: str | None = None
    subtitle: bool = False
    error: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class LibraryOut(BaseModel):
    code: str
    in_catalog: bool
    in_library: bool
    work_id: str | None = None
    strm_path: str | None = None
    local_path: str | None = None
    subtitle: bool = False
    want_list: bool = False
    metadata: MetadataBrief | None = None
    jobs: list[JobOut] = Field(default_factory=list)


class OfflineAddRequest(BaseModel):
    code: str = Field(min_length=2, max_length=100)
    magnet: str | None = Field(default=None, max_length=4000, description="override: magnet/http URL")
    dry_run: bool = False
    directory_id: OfflineDirectory | None = None
    providers: ProviderSelection | None = None


class MagnetQualityHints(BaseModel):
    has_subtitle: bool = False
    hd: bool = False
    uhd_4k: bool = False
    vr: bool = False
    size: str | None = None
    size_bytes: int | None = None
    labels: list[str] = Field(default_factory=list)


class MagnetInspectRequest(BaseModel):
    magnet: str = Field(min_length=20, max_length=4000)
    title: str | None = Field(default=None, max_length=500)
    code: str | None = Field(default=None, max_length=100)


class MagnetInspectOut(BaseModel):
    magnet: str
    info_hash: str | None = None
    display_name: str | None = None
    title: str | None = None
    code: str | None = None
    likely_non_jav: bool = False
    family: str | None = None
    quality: MagnetQualityHints = Field(default_factory=MagnetQualityHints)
    library_state: Literal["absent", "in_catalog", "in_library", "running", "done"] = Field(
        default="absent",
        deprecated=True,
        description="旧版复合状态。新调用方分别读取 presence 与 offline_status。",
    )
    presence: LibraryPresence = LibraryPresence.ABSENT
    offline_status: OfflineStatus | None = None
    work_id: str | None = None
    job_id: str | None = None
    metadata: MetadataBrief | None = None
    preview_url: str | None = Field(default=None, description="poster/cover URL when known; may be absent")
    trackers: list[str] = Field(default_factory=list)
    message: str = ""


OfflineAction = Literal["exists", "running", "submitted", "planned", "hunting", "error"]


class OfflineAddOut(BaseModel):
    code: str | None = None
    action: OfflineAction
    dry_run: bool
    work_id: str | None = None
    job_id: str | None = None
    job: JobOut | None = None
    directory_id: str | None = None
    metadata: MetadataBrief | None = None
    magnet: MagnetBrief | None = None
    candidates: list[MagnetBrief] = Field(default_factory=list)
    inspect: MagnetInspectOut | None = None
    message: str = ""


class OfflineMagnetAddRequest(BaseModel):
    magnet: str = Field(min_length=20, max_length=4000, description="magnet:? URI (required)")
    title: str | None = Field(default=None, max_length=500, description="display title override")
    code: str | None = Field(default=None, max_length=100, description="optional 番号 override")
    dry_run: bool = True
    directory_id: OfflineDirectory | None = None
    providers: ProviderSelection | None = None


MAGNET_INGEST_PROVIDER = "magnet-ingest"
MAGNET_INGEST_TAGS = ("magnet-ingest", "non-jav-magnet")


def _try_extract_code(*texts: str | None) -> str | None:
    for text in texts:
        if not text or not text.strip():
            continue
        code, _family = extract_code(text.strip())
        if code:
            return code
    return None


def _magnet_title(*, title: str | None, dn: str | None, info_hash: str) -> str:
    for candidate in (title, dn):
        if candidate and candidate.strip():
            return candidate.strip()[:500]
    return f"magnet-{info_hash[:12].lower()}"


def _hash_dedup_out(
    repo: Repository,
    *,
    info_hash: str,
    magnet: str,
    dry_run: bool,
    dn: str | None,
) -> OfflineAddOut | None:
    """Return exists/running when this info_hash already has a task or library work."""

    task = repo.find_pan_offline_task_by_info_hash(info_hash)
    if task is not None:
        work = repo.get_work(task.work_id)
        job = job_out(task, work)
        brief = MagnetBrief(
            uri=magnet if dry_run else None,
            info_hash=info_hash,
            name=dn or task.remote_name,
            provider=MAGNET_INGEST_PROVIDER,
        )
        if task.status == "running":
            return OfflineAddOut(
                code=work.primary_code if work is not None else None,
                action="running",
                dry_run=dry_run,
                work_id=task.work_id,
                job_id=job.job_id,
                job=job,
                metadata=brief_from_work(work) if work is not None else None,
                magnet=brief,
                message="offline download already running for this info_hash",
            )
        if task.status in {"done", "completed"}:
            return OfflineAddOut(
                code=work.primary_code if work is not None else None,
                action="exists",
                dry_run=dry_run,
                work_id=task.work_id,
                job_id=job.job_id,
                job=job,
                metadata=brief_from_work(work) if work is not None else None,
                magnet=brief,
                message="already offline-done for this info_hash",
            )

    magnet_row = repo.find_work_magnet_by_info_hash(info_hash)
    if magnet_row is not None:
        work = repo.get_work(magnet_row.work_id)
        if work is not None:
            jobs = _jobs_for(repo, work)
            done = next((item for item in jobs if item.stage == "in_library"), None)
            asset = repo.first_asset_for_work(work.id)
            if done is not None or asset is not None:
                return OfflineAddOut(
                    code=work.primary_code,
                    action="exists",
                    dry_run=dry_run,
                    work_id=work.id,
                    job_id=done.job_id if done else (jobs[0].job_id if jobs else None),
                    job=done or (jobs[0] if jobs else None),
                    metadata=brief_from_work(work),
                    magnet=MagnetBrief(
                        uri=magnet if dry_run else None,
                        info_hash=info_hash,
                        name=dn or magnet_row.name,
                        provider=magnet_row.provider,
                    ),
                    message="work already in library for this info_hash",
                )
            running = next((item for item in jobs if item.status == "running"), None)
            if running is not None:
                return OfflineAddOut(
                    code=work.primary_code,
                    action="running",
                    dry_run=dry_run,
                    work_id=work.id,
                    job_id=running.job_id,
                    job=running,
                    metadata=brief_from_work(work),
                    magnet=MagnetBrief(
                        uri=magnet if dry_run else None,
                        info_hash=info_hash,
                        name=dn or magnet_row.name,
                        provider=magnet_row.provider,
                    ),
                    message="offline download already running for this info_hash",
                )
    return None


def _ensure_magnet_ingest_work(
    repo: Repository, *, info_hash: str, title: str, dn: str | None, magnet: str
) -> Work:
    existing = repo.find_work_by_provider_identity(MAGNET_INGEST_PROVIDER, info_hash)
    if existing is not None:
        work = existing
    else:
        work = repo.upsert_provider_record(
            ProviderRecord(
                provider=MAGNET_INGEST_PROVIDER,
                external_id=info_hash,
                title=title,
                family=ContentFamily.UNKNOWN,
                category=MediaCategory.OTHER,
                tags=MAGNET_INGEST_TAGS,
                fingerprints={"btih": info_hash},
            ),
            overwrite=False,
        )
    repo.save_work_magnets(
        work,
        [
            {
                "uri": magnet,
                "info_hash": info_hash,
                "name": dn,
            }
        ],
        provider=MAGNET_INGEST_PROVIDER,
    )
    return work


_VR_NAME = re.compile(r"(?i)(?:\bvr\b|virtual[\s._-]?reality)")
_RES_4K_HINT = re.compile(r"(?i)(?:\b4k\b|2160p|\buhd\b)")
_SIZE_IN_NAME = re.compile(r"(?i)(?<![A-Z0-9])(\d+(?:\.\d+)?)\s*(GiB|MiB|GB|MB|G|M)(?![A-Z0-9])")


def _magnet_trackers(magnet: str) -> list[str]:
    try:
        query = parse_qs(urlparse(magnet).query)
    except Exception:
        return []
    out: list[str] = []
    for key in ("tr", "tracker"):
        for value in query.get(key) or []:
            item = unquote(value).strip()
            if item and item not in out:
                out.append(item)
    return out[:12]


def _magnet_xl_bytes(magnet: str) -> int | None:
    try:
        query = parse_qs(urlparse(magnet).query)
    except Exception:
        return None
    for value in query.get("xl") or []:
        try:
            size = int(value)
        except ValueError:
            continue
        if size > 0:
            return size
    return None


def _size_hint_from_name(name: str | None) -> int | None:
    text = (name or "").strip()
    if not text:
        return None
    match = _SIZE_IN_NAME.search(text)
    if match is None:
        return None
    return parse_size_label_to_bytes(match.group(0))


def _quality_hints(*, magnet: str, dn: str | None, title: str | None) -> MagnetQualityHints:
    text = " ".join(part for part in (dn, title) if part)
    subtitle, hd = magnet_quality_flags(text)
    uhd = bool(_RES_4K_HINT.search(text))
    vr = bool(_VR_NAME.search(text))
    size_bytes = _magnet_xl_bytes(magnet) or _size_hint_from_name(dn) or _size_hint_from_name(title)
    labels: list[str] = []
    if subtitle:
        labels.append("中字/字幕")
    if uhd:
        labels.append("4K")
    elif hd:
        labels.append("HD")
    if vr:
        labels.append("VR")
    size = format_size_bytes(size_bytes) if size_bytes else None
    if size is not None:
        labels.append(size)
    return MagnetQualityHints(
        has_subtitle=subtitle,
        hd=hd or uhd,
        uhd_4k=uhd,
        vr=vr,
        size=size,
        size_bytes=size_bytes,
        labels=labels,
    )


def _preview_url_for_work(work: Work | None) -> str | None:
    if work is None:
        return None
    return _cover(work.artwork)


def _find_work_by_title_ci(repo: Repository, title: str | None) -> Work | None:
    cleaned = (title or "").strip()
    if not cleaned or cleaned.startswith("magnet-"):
        return None
    # Prefer exact, then case-insensitive via Python (catalog is small for tests).
    exact = repo._session.scalar(select(Work).where(Work.title == cleaned).limit(1))
    if exact is not None:
        return exact
    needle = cleaned.casefold()
    for work in repo._session.scalars(select(Work).where(Work.title.is_not(None)).limit(500)).all():
        if (work.title or "").casefold() == needle:
            return work
    return None


class MetadataOut(BaseModel):
    code: str
    in_catalog: bool
    work_id: str | None = None
    r18dump: MetadataBrief | None = None
    providers: list[MetadataBrief] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)


class SubscribeRequest(BaseModel):
    code: str | None = Field(default=None, max_length=100)
    actor: str | None = Field(default=None, max_length=200)
    start_date: date | None = None
    max_cast: int = Field(default=3, ge=1, le=50)


class SubscribeOut(BaseModel):
    kind: Literal["code", "actor"]
    target: str
    work_id: str | None = None
    created: bool
    message: str = ""


class RescrapeRequest(BaseModel):
    code: str = Field(min_length=2, max_length=100)
    providers: ProviderSelection | None = None


class RescrapeOut(BaseModel):
    code: str
    work_id: str
    updated: bool
    accepted: list[str] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    metadata: MetadataBrief | None = None


# ---------------------------------------------------------------- helpers


def select_metadata_providers(
    registry: ProviderRegistry,
    providers: ProviderSelection | None,
) -> tuple[str, ...] | None:
    try:
        return registry.select_ids(providers)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def normalize_code_or_422(raw: str) -> str:
    code, _family = parse_catalog_code(raw)
    if code is None:
        raise HTTPException(status_code=422, detail=f"not a recognised 番号: {raw!r}")
    return code


def _cover(artwork: Any) -> str | None:
    for item in artwork or ():
        if isinstance(item, dict):
            kind, url = item.get("kind"), item.get("url")
        else:
            kind, url = getattr(item, "kind", None), getattr(item, "url", None)
        kind = getattr(kind, "value", kind)
        if url and kind in {"poster", "cover", "fanart", None}:
            return str(url)
    return None


def _plot(text: str | None) -> str | None:
    if not text:
        return None
    return text if len(text) <= 400 else text[:400] + "…"


def brief_from_record(record: ProviderRecord) -> MetadataBrief:
    return MetadataBrief(
        code=record.code,
        title=record.title,
        original_title=record.original_title,
        release_date=record.release_date,
        runtime_minutes=(record.runtime_seconds // 60) if record.runtime_seconds else None,
        studio=record.studio,
        label=record.label,
        series=record.series,
        actors=list(record.actors),
        directors=list(record.directors),
        tags=list(record.tags)[:30],
        plot=_plot(record.plot),
        cover=_cover(record.artwork),
        source=record.provider,
    )


def brief_from_work(work: Work) -> MetadataBrief:
    return MetadataBrief(
        code=work.primary_code,
        title=work.title,
        original_title=work.original_title,
        release_date=work.release_date,
        runtime_minutes=(work.runtime_seconds // 60) if work.runtime_seconds else None,
        studio=work.studio,
        label=work.label,
        series=work.series,
        actors=list(work.actors or []),
        directors=list(work.directors or []),
        tags=[t for t in (work.tags or []) if not str(t).startswith(("daily-", "weekly-"))][:30],
        plot=_plot(work.plot),
        cover=_cover(work.artwork),
        source="catalog",
    )


def _magnet_brief(item: Any, *, with_uri: bool = False) -> MagnetBrief:
    uri = getattr(item, "uri", None)
    info_hash = getattr(item, "info_hash", None) or (info_hash_from_uri(uri) if uri else None)
    return MagnetBrief(
        name=getattr(item, "name", None),
        info_hash=info_hash,
        size=format_size_bytes(getattr(item, "size_bytes", None)),
        has_subtitle=bool(getattr(item, "has_subtitle", False)),
        hd=bool(getattr(item, "hd", False)),
        provider=getattr(item, "provider", None),
        uri=uri if with_uri else None,
    )


def _has_subtitle(strm_path: str | None) -> bool:
    if not strm_path:
        return False
    return bool(find_subtitles(Path(strm_path), code=None))


def has_valid_strm(strm_path: str | None) -> bool:
    if not strm_path:
        return False
    try:
        path = Path(strm_path)
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def offline_stage(task: PanOfflineTask) -> str:
    if task.status in {"running", "done"} and (task.recovery_json or {}).get("existing_result_pending"):
        return "verifying"
    if task.status == "running":
        return "downloading"
    if task.error and not task.strm_path and "no matching result" in task.error:
        return "result_missing"
    if (
        task.status in {"done", "completed"}
        and not task.strm_path
        and (archive := archive_stage(task.error or (task.recovery_json or {}).get("archive_result")))
    ):
        return archive
    if (
        task.error
        and task.status in {"done", "completed"}
        and not (task.strm_path and task.error.startswith("reused existing ("))
    ):
        return "export_failed"
    if task.status in {"done", "completed"}:
        if not task.strm_path:
            return "organizing"
        return "in_library" if has_valid_strm(task.strm_path) else "export_missing"
    return task.status


def _stage(task: PanOfflineTask) -> str:
    return offline_stage(task)


def job_out(task: PanOfflineTask, work: Work | None) -> JobOut:
    projection = project_offline(task)
    stage = _stage(task)
    return JobOut(
        job_id=task.id,
        work_id=task.work_id,
        code=work.primary_code if work is not None else None,
        status="failed" if stage == "result_missing" else task.status,
        stage=stage,
        archive_count=archive_count((task.recovery_json or {}).get("archive_result"))
        if stage.startswith("archive_")
        else None,
        progress=float(task.progress or 0.0),
        download_state="result_missing" if stage == "result_missing" else projection.download_state or None,
        info_hash=task.info_hash or None,
        directory_id=task.directory_id,
        backend=task.backend or "115_open",
        remote_name=task.remote_name,
        strm_path=task.strm_path,
        subtitle=_has_subtitle(task.strm_path),
        error=task.error,
        created_at=task.created_at.isoformat() if task.created_at else None,
        updated_at=task.updated_at.isoformat() if task.updated_at else None,
    )


def _jobs_for(repo: Repository, work: Work) -> list[JobOut]:
    return [job_out(task, work) for task in repo.list_pan_offline_tasks(work_id=work.id, limit=20)]


def library_state(repo: Repository, code: str, *, want_list: set[str]) -> LibraryOut:
    work = repo.find_work_by_code(code)
    if work is None:
        return LibraryOut(code=code, in_catalog=False, in_library=False)
    jobs = _jobs_for(repo, work)
    done = next((job for job in jobs if job.stage == "in_library"), None)
    asset = repo.first_asset_for_work(work.id)
    return LibraryOut(
        code=code,
        in_catalog=True,
        in_library=done is not None or asset is not None,
        work_id=work.id,
        strm_path=done.strm_path if done else None,
        local_path=asset.path if asset is not None else None,
        subtitle=bool(done and done.subtitle),
        want_list=work.id in want_list,
        metadata=brief_from_work(work),
        jobs=jobs,
    )


def _jav_hints(code: str) -> IdentityHints:
    parsed, family = parse_catalog_code(code)
    return IdentityHints(
        term=parsed or code,
        mode=QueryMode.CODE,
        family=family,
        category=MediaCategory.JAPAN if family is ContentFamily.JAV else MediaCategory.OTHER,
        code=parsed or code,
    )


async def _preview_magnets(
    app_runtime: Runtime, repo: Repository, code: str, work: Work | None
) -> list[MagnetLink] | list[WorkMagnet]:
    """Read-only magnet discovery (dry run): stored → javdb → sukebei; nothing persisted."""

    if work is not None:
        stored = repo.list_work_magnets(work.id)
        if stored:
            return stored
    discover = app_runtime.discover
    found: list[MagnetLink] = []
    try:
        batch = await app_runtime.providers.search(_jav_hints(code), provider_ids=("javdb",))
        for record in batch.records:
            if record.provider == "javdb":
                found.extend(
                    await discover.list_magnets(
                        provider="javdb", external_id=record.external_id, source_url=record.source_url
                    )
                )
                break
    except Exception as exc:
        logger.info("intake dry-run javdb magnets %s: %s", code, type(exc).__name__)
    if not found and discover.sukebei_available:
        try:
            found.extend(await discover.list_magnets(provider="sukebei", external_id=code))
        except Exception as exc:
            logger.info("intake dry-run sukebei magnets %s: %s", code, type(exc).__name__)
    return found


def _rank(items: list[Any], code: str) -> list[Any]:
    links = [item for item in items if isinstance(item, MagnetLink)]
    if links and len(links) == len(items):
        return rank_magnets(links, expected_code=code)
    from .media.magnets import magnet_sort_key

    return sorted(
        items,
        key=lambda item: magnet_sort_key(
            name=item.name,
            size_bytes=item.size_bytes,
            has_subtitle=bool(item.has_subtitle),
            hd=bool(item.hd),
            expected_code=code,
        ),
        reverse=True,
    )


# ---------------------------------------------------------------- routes


@router.get("/health")
def intake_health(request: Request) -> dict[str, object]:
    app_runtime = _runtime(request)
    pan_status = app_runtime.pan_service.status()
    return {
        "ok": True,
        "pan_backend": app_runtime.pan_service.backend(),
        "pan_connected": bool(pan_status.get("connected")),
        "offline_target_set": bool(app_runtime.pan_service.offline_target()),
        "r18dump": app_runtime.discover.r18_fallback_available,
    }


@router.get("/library/{code}", response_model=LibraryOut)
def intake_library(code: str, request: Request, repo: IntakeRepo) -> LibraryOut:
    """Is 番号 in the catalog / library (STRM or local file)? Metadata + subtitle + jobs."""

    normalized = normalize_code_or_422(code)
    want = set(_runtime(request).library_prefs_store.load().want_list)
    return library_state(repo, normalized, want_list=want)


@router.get("/play/{code}", response_model=PlayResolveOut)
async def intake_play_resolve(code: str, request: Request, repo: IntakeRepo) -> PlayResolveOut:
    """Resolve Emby deep link + local play-sites / VOD m3u8 for a 番号 (no media byte proxy)."""

    from .services.playback import (
        PlaybackSettings,
        load_sites_from_settings,
        resolve_play,
    )

    normalized = normalize_code_or_422(code)
    app_runtime = _runtime(request)
    work = repo.find_work_by_code(normalized)
    work_id = work.id if work is not None else f"code:{normalized}"
    media = app_runtime.media_server_store.load()
    path = app_runtime.settings.playback_sites_path
    sites = load_sites_from_settings(
        PlaybackSettings(sites_path=str(path) if path else None),
        data_dir=app_runtime.settings.data_dir,
    )
    result = await resolve_play(
        work_id=work_id,
        code=normalized,
        title=work.title if work is not None else None,
        media=media,
        sites=sites,
        client=app_runtime.http,
    )
    chosen = result.chosen or result.preferred
    return PlayResolveOut(
        work_id=result.work_id,
        code=result.code,
        preferred=PlaySourceOut.model_validate(result.preferred.model_dump()) if result.preferred else None,
        chosen=PlaySourceOut.model_validate(chosen.model_dump()) if chosen else None,
        sources=[PlaySourceOut.model_validate(s.model_dump()) for s in result.sources],
        failures=[PlayProbeFailureOut.model_validate(f.model_dump()) for f in result.failures],
        emby_in_library=result.emby_in_library,
        sites_loaded=bool(sites.external_sites or sites.vod_providers),
        external_site_count=sum(1 for s in sites.external_sites if s.enabled),
        vod_provider_count=sum(1 for p in sites.vod_providers if p.enabled),
        resolve_ms=result.resolve_ms,
    )


@router.get("/metadata/{code}", response_model=MetadataOut)
async def intake_metadata(
    code: str,
    request: Request,
    repo: IntakeRepo,
    providers: str | None = Query(
        None, max_length=500, description="true/false or comma-separated provider IDs"
    ),
) -> MetadataOut:
    """Metadata by 番号 without adding anything: catalog + r18 dump (+ providers)."""

    normalized = normalize_code_or_422(code)
    app_runtime = _runtime(request)
    selection = normalize_provider_selection(providers)
    selected = select_metadata_providers(app_runtime.providers, selection)
    work = repo.find_work_by_code(normalized)
    hints = _jav_hints(normalized)
    batch = SearchBatch(records=(), failures=())
    dump = SearchBatch(records=(), failures=())
    if selection is None or selection is False:
        dump = await app_runtime.discover.r18_search(normalized)
        if selection is None and not dump.records and work is None:
            others = tuple(
                provider_id
                for provider_id in app_runtime.providers.eligible_ids(hints)
                if provider_id != R18_PROVIDER_ID
            )
            batch = await app_runtime.providers.search(hints, provider_ids=others)
    else:
        batch = await app_runtime.providers.search(hints, provider_ids=selected)

    record = next(
        (item for item in (*dump.records, *batch.records) if item.provider == R18_PROVIDER_ID), None
    )
    out = MetadataOut(
        code=normalized,
        in_catalog=work is not None,
        work_id=work.id if work is not None else None,
        r18dump=brief_from_record(record) if record is not None else None,
        providers=[brief_from_record(item.record) for item in rank_candidates(hints, batch.records)[:5]],
        failures=[f"{item.provider}: {item.reason}" for item in (*dump.failures, *batch.failures)],
    )
    if work is not None:
        out.providers.insert(0, brief_from_work(work))
    return out


@router.post("/offline", response_model=OfflineAddOut)
async def intake_offline_add(payload: OfflineAddRequest, request: Request, repo: IntakeRepo) -> OfflineAddOut:
    """番号 → (catalog seed) → best magnet → 115/OpenList offline → poller organizes STRM/NFO/subtitle.

    Idempotent: returns the existing library entry or running job instead of resubmitting.
    """

    app_runtime = _runtime(request)
    code = normalize_code_or_422(payload.code)
    selected = select_metadata_providers(app_runtime.providers, payload.providers)
    backend, target = _intake_directory(app_runtime.pan_service, payload.directory_id)
    want = set(app_runtime.library_prefs_store.load().want_list)
    state = library_state(repo, code, want_list=want)
    if state.in_library:
        completed = next((job for job in state.jobs if job.stage == "in_library"), None)
        _check_existing_job_target(completed, backend, target if payload.directory_id is not None else None)
        job = completed or (state.jobs[0] if state.jobs else None)
        return OfflineAddOut(
            code=code,
            action="exists",
            directory_id=job.directory_id if job else None,
            dry_run=payload.dry_run,
            work_id=state.work_id,
            job_id=job.job_id if job else None,
            job=job,
            metadata=state.metadata,
            message="already in library",
        )
    running = next((job for job in state.jobs if job.status == "running"), None)
    if running is not None and not payload.magnet:
        _check_existing_job_target(running, backend, target if payload.directory_id is not None else None)
        return OfflineAddOut(
            code=code,
            action="running",
            directory_id=running.directory_id,
            dry_run=payload.dry_run,
            work_id=state.work_id,
            job_id=running.job_id,
            job=running,
            metadata=state.metadata,
            message="offline download already running",
        )

    work = repo.find_work_by_code(code)
    pan_status = app_runtime.pan_service.status()
    pan_ready = bool(pan_status.get("connected")) and bool(target)

    if payload.dry_run:
        metadata = state.metadata
        family = work.family if work else parse_catalog_code(code)[1].value
        if metadata is None:
            record = await app_runtime.discover.r18_record(code) if payload.providers is None else None
            if record is None:
                hints = _jav_hints(code)
                provider_ids = selected
                if payload.providers is None:
                    provider_ids = tuple(
                        provider_id
                        for provider_id in app_runtime.providers.eligible_ids(hints)
                        if provider_id != R18_PROVIDER_ID
                    )
                batch = await app_runtime.providers.search(hints, provider_ids=provider_ids)
                record = next(
                    (
                        item.record
                        for item in rank_candidates(hints, batch.records)
                        if item.decision is MatchDecision.ACCEPT
                    ),
                    None,
                )
            metadata = brief_from_record(record) if record is not None else None
            if record is not None:
                family = record.family
        if target and payload.directory_id is None:
            try:
                target = default_work_directory(
                    target,
                    backend=backend,
                    family=family,
                    code=work.primary_code if work else code,
                    release_date=metadata.release_date if metadata else None,
                )
            except OfflineEnqueueError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        chosen: MagnetBrief | None
        if payload.magnet:
            chosen = MagnetBrief(
                uri=payload.magnet, info_hash=info_hash_from_uri(payload.magnet), provider="override"
            )
            ranked_briefs: list[MagnetBrief] = []
        else:
            ranked = _rank(await _preview_magnets(app_runtime, repo, code, work), code)
            ranked_briefs = [_magnet_brief(item) for item in ranked[:5]]
            chosen = _magnet_brief(ranked[0], with_uri=True) if ranked else None
        steps = []
        if work is None:
            steps.append("seed catalog work" + (" (metadata found)" if metadata else " (NO metadata found)"))
        if chosen:
            steps.append("submit offline")
        elif payload.directory_id is None:
            steps.append("no magnet → add to want_list (盯磁 keeps hunting)")
        else:
            steps.append("no magnet available for the selected directory")
        steps.append("poller on completion: STRM + NFO + artwork + subtitle + Emby notify")
        if not pan_ready:
            steps.append("WARNING: pan/offline target not ready")
        return OfflineAddOut(
            code=code,
            action="planned" if chosen else ("hunting" if payload.directory_id is None else "error"),
            dry_run=True,
            work_id=work.id if work is not None else None,
            metadata=metadata,
            magnet=chosen,
            directory_id=target,
            candidates=ranked_briefs,
            message="; ".join(steps),
        )

    if not pan_ready:
        raise HTTPException(
            status_code=400, detail="pan/OpenList offline not ready (login or offline target missing)"
        )

    if work is None:
        from .api import lookup_work_by_code

        lookup = await lookup_work_by_code(
            WorkLookupRequest(code=code, providers=payload.providers),
            request,
            repo,
        )
        if lookup.work is None:
            raise HTTPException(status_code=404, detail=f"no accepted metadata for {code}")
        work = repo.find_work_by_code(code)
        if work is None:
            raise HTTPException(status_code=500, detail="seed did not create a work")
    work_id = work.id
    repo._session.commit()

    if payload.magnet:
        try:
            result = await enqueue_work_offline(
                repo, app_runtime.pan_service, work_id, url=payload.magnet, directory_id=payload.directory_id
            )
        except OfflineEnqueueError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        repo._session.commit()
        app_runtime.task_events.notify()
        job = job_out(result.task, work)
        return OfflineAddOut(
            code=code,
            action=result.action,
            dry_run=False,
            directory_id=job.directory_id,
            work_id=work_id,
            job_id=job.job_id,
            job=job,
            metadata=brief_from_work(work),
            magnet=MagnetBrief(uri=payload.magnet, info_hash=result.task.info_hash, provider="override"),
        )

    stats = await enqueue_seeded_offline(
        database=app_runtime.database,
        pan=app_runtime.pan_service,
        discover=app_runtime.discover,
        work_ids=[work_id],
        pace_seconds=0,
        library_prefs_store=app_runtime.library_prefs_store,
        directory_id=payload.directory_id,
    )
    app_runtime.task_events.notify()
    row = stats.results[0] if stats.results else {}
    outcome = str(row.get("outcome") or "error")
    reason = str(row.get("reason") or "")
    repo._session.expire_all()
    work = repo.get_work(work_id) or work
    task_id = row.get("task_id")
    task = repo.get_pan_offline_task(task_id) if isinstance(task_id, str) else None
    job = job_out(task, work) if task is not None else None
    status_code = row.get("status_code")
    if payload.directory_id is not None and isinstance(status_code, int):
        raise HTTPException(status_code=status_code, detail=reason)
    actions: dict[str, OfflineAction] = {
        "submitted": "submitted",
        "reused": "running",
        "skipped": ("running" if job.status == "running" else "exists") if job is not None else "error",
        "hunting": "hunting",
    }
    action = actions.get(outcome, "error")
    if action == "hunting":
        if payload.directory_id is None:
            reason = (reason + "; added to want_list (盯磁)").strip("; ")
        else:
            action = "error"
    return OfflineAddOut(
        code=code,
        action=action,
        dry_run=False,
        work_id=work_id,
        job_id=job.job_id if job and action != "hunting" else None,
        job=job if action != "hunting" else None,
        metadata=brief_from_work(work),
        directory_id=job.directory_id if job else target,
        message=reason,
    )


def _intake_directory(pan: PanService, directory_id: str | None) -> tuple[str, str | None]:
    backend = pan.backend()
    try:
        return backend, resolve_offline_directory(pan, directory_id, backend=backend)
    except OfflineEnqueueError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _check_existing_job_target(job: JobOut | None, backend: str, target: str | None) -> None:
    if job is not None and target is not None:
        try:
            check_offline_directory(
                expected=target, backend=backend, actual=job.directory_id, actual_backend=job.backend
            )
        except OfflineEnqueueError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def analyze_magnet(
    repo: Repository,
    *,
    magnet: str,
    title: str | None = None,
    code: str | None = None,
) -> MagnetInspectOut:
    """Analyze the magnet and its local catalog state without submitting anything."""

    raw = magnet.strip()
    if not raw.lower().startswith("magnet:?"):
        raise HTTPException(status_code=422, detail="magnet must be a magnet:? URI")
    info_hash = info_hash_from_uri(raw)
    if not info_hash:
        raise HTTPException(status_code=422, detail="magnet URI missing btih info_hash")

    dn = magnet_display_name(raw)
    resolved_code: str | None = None
    if code and code.strip():
        resolved_code = normalize_code_or_422(code)
    if resolved_code is None:
        resolved_code = _try_extract_code(title, dn)

    display_title = _magnet_title(title=title, dn=dn, info_hash=info_hash)
    quality = _quality_hints(magnet=raw, dn=dn, title=title or display_title)
    trackers = _magnet_trackers(raw)

    library_state: Literal["absent", "in_catalog", "in_library", "running", "done"] = "absent"
    work: Work | None = None
    job_id: str | None = None
    family: str | None = None
    preview: str | None = None
    meta: MetadataBrief | None = None
    notes: list[str] = []

    offline = repo.find_pan_offline_task_by_info_hash(info_hash)
    if offline is not None:
        job_id = offline.id
        work = repo.get_work(offline.work_id)
        if offline.status == "running":
            library_state = "running"
        elif offline.status == "done":
            library_state = "done"
        else:
            library_state = "in_catalog"
        notes.append(f"offline task {offline.status}")

    wm = repo.find_work_magnet_by_info_hash(info_hash)
    if work is None and wm is not None:
        work = repo.get_work(wm.work_id)
        if library_state == "absent":
            library_state = "in_catalog"
        notes.append("info_hash already in work_magnets")

    ingest = repo.find_work_by_provider_identity(MAGNET_INGEST_PROVIDER, info_hash)
    if work is None and ingest is not None:
        work = ingest
        if library_state == "absent":
            library_state = "in_catalog"

    if resolved_code is not None:
        by_code = repo.find_work_by_code(resolved_code)
        if by_code is not None:
            if work is None:
                work = by_code
            if library_state == "absent":
                library_state = "in_library" if repo.list_assets_for_work(by_code.id) else "in_catalog"
            family = by_code.family
            notes.append(f"code {resolved_code} matched catalog")
        else:
            family = "jav"
            notes.append(f"code {resolved_code} not yet in catalog")
    else:
        notes.append("likely non-jav (no 番号 in dn/title)")
        if work is None:
            work = _find_work_by_title_ci(repo, title or dn)
            if work is not None and library_state == "absent":
                library_state = "in_library" if repo.list_assets_for_work(work.id) else "in_catalog"
                notes.append("title matched existing work")

    if work is not None:
        family = family or work.family
        if library_state == "absent":
            library_state = "in_library" if repo.list_assets_for_work(work.id) else "in_catalog"
        meta = brief_from_work(work)
        preview = _preview_url_for_work(work)

    has_media = work is not None and (
        repo.first_asset_for_work(work.id) is not None
        or (offline is not None and offline.work_id == work.id and _stage(offline) == "in_library")
    )
    presence = LibraryPresence.from_flags(in_catalog=work is not None, has_media=bool(has_media))

    if meta is None and resolved_code is None:
        meta = MetadataBrief(
            title=display_title,
            tags=list(MAGNET_INGEST_TAGS),
            source=MAGNET_INGEST_PROVIDER,
        )

    return MagnetInspectOut(
        magnet=raw,
        info_hash=info_hash,
        display_name=dn,
        title=display_title,
        code=resolved_code,
        likely_non_jav=resolved_code is None,
        family=family,
        quality=quality,
        library_state=library_state,
        presence=presence,
        offline_status=OfflineStatus.from_legacy(offline.status) if offline is not None else None,
        work_id=work.id if work is not None else None,
        job_id=job_id,
        metadata=meta,
        preview_url=preview,
        trackers=trackers,
        message="; ".join(notes) if notes else "parsed",
    )


async def _with_r18_magnet_metadata(
    inspected: MagnetInspectOut, discover: DiscoverService
) -> MagnetInspectOut:
    if inspected.metadata is not None or inspected.code is None:
        return inspected
    record = await discover.r18_record(inspected.code)
    if record is not None:
        meta = brief_from_record(record)
        inspected.metadata = meta
        inspected.preview_url = inspected.preview_url or meta.cover
        inspected.message += "; metadata from r18 dump"
        if inspected.title and inspected.title.startswith("magnet-") and meta.title:
            inspected.title = meta.title
    return inspected


@router.post("/magnet/inspect", response_model=MagnetInspectOut)
async def intake_magnet_inspect(
    payload: MagnetInspectRequest, request: Request, repo: IntakeRepo
) -> MagnetInspectOut:
    """Parse/analyze a magnet URI without submitting offline."""
    discover = _runtime(request).discover
    inspected = analyze_magnet(repo, magnet=payload.magnet, title=payload.title, code=payload.code)
    return await _with_r18_magnet_metadata(inspected, discover)


@router.post("/offline/magnet", response_model=OfflineAddOut)
async def intake_offline_add_magnet(
    payload: OfflineMagnetAddRequest, request: Request, repo: IntakeRepo
) -> OfflineAddOut:
    """Magnet-first offline: parse dn/title for 番号; else create non-JAV Work and enqueue.

    Dedupes by info_hash. dry_run defaults to true. Never invents JAV provider scrapes for
    code-less magnets — PanOfflinePoller still organizes + writes STRM on completion.
    """

    app_runtime = _runtime(request)
    magnet = payload.magnet.strip()
    if not magnet.lower().startswith("magnet:?"):
        raise HTTPException(status_code=422, detail="magnet must be a magnet:? URI")
    info_hash = info_hash_from_uri(magnet)
    if not info_hash:
        raise HTTPException(status_code=422, detail="magnet URI missing btih info_hash")

    dn = magnet_display_name(magnet)
    select_metadata_providers(app_runtime.providers, payload.providers)
    backend, target = _intake_directory(app_runtime.pan_service, payload.directory_id)
    inspected = analyze_magnet(
        repo,
        magnet=magnet,
        title=payload.title,
        code=payload.code,
    )
    dedup = _hash_dedup_out(repo, info_hash=info_hash, magnet=magnet, dry_run=payload.dry_run, dn=dn)
    if dedup is not None:
        _check_existing_job_target(dedup.job, backend, target if payload.directory_id is not None else None)
        if dedup.job is not None:
            dedup.directory_id = dedup.job.directory_id
        if payload.dry_run:
            dedup.inspect = await _with_r18_magnet_metadata(inspected, app_runtime.discover)
        return dedup

    code = inspected.code
    if code is not None:
        # Reuse the existing code-based offline path with magnet override.
        return await intake_offline_add(
            OfflineAddRequest(
                code=code,
                magnet=magnet,
                dry_run=payload.dry_run,
                directory_id=payload.directory_id,
                providers=payload.providers,
            ),
            request,
            repo,
        )
    if normalize_provider_selection(payload.providers) not in (None, True):
        raise HTTPException(status_code=422, detail="metadata provider selection requires a recognized code")

    title = _magnet_title(title=payload.title, dn=dn, info_hash=info_hash)
    existing = repo.find_work_by_provider_identity(MAGNET_INGEST_PROVIDER, info_hash)
    pan_status = app_runtime.pan_service.status()
    pan_ready = bool(pan_status.get("connected")) and bool(target)
    magnet_brief = MagnetBrief(
        uri=magnet,
        info_hash=info_hash,
        name=dn,
        provider=MAGNET_INGEST_PROVIDER,
    )

    if payload.dry_run:
        steps: list[str] = []
        if existing is None:
            steps.append(
                "create non-JAV Work (family=unknown, category=Other, tags=magnet-ingest/non-jav-magnet)"
            )
        else:
            steps.append("reuse existing magnet-ingest Work")
        steps.append(f"title={title!r}")
        if inspected.quality.labels:
            steps.append("quality=" + ",".join(inspected.quality.labels))
        steps.append("submit pan offline with magnet URL")
        steps.append("poller on completion: organize + STRM (no fake JAV scrape)")
        if title and not title.startswith("magnet-"):
            steps.append("post-ingest translation when title present")
        if not pan_ready:
            steps.append("WARNING: pan/offline target not ready")
        return OfflineAddOut(
            code=None,
            action="planned",
            dry_run=True,
            work_id=existing.id if existing is not None else None,
            metadata=(
                brief_from_work(existing)
                if existing is not None
                else MetadataBrief(
                    title=title,
                    tags=list(MAGNET_INGEST_TAGS),
                    source=MAGNET_INGEST_PROVIDER,
                )
            ),
            magnet=magnet_brief,
            directory_id=target,
            inspect=inspected,
            message="; ".join(steps),
        )

    if not pan_ready:
        raise HTTPException(
            status_code=400, detail="pan/OpenList offline not ready (login or offline target missing)"
        )

    work = _ensure_magnet_ingest_work(repo, info_hash=info_hash, title=title, dn=dn, magnet=magnet)
    work_id = work.id
    repo._session.commit()

    try:
        result = await enqueue_work_offline(
            repo, app_runtime.pan_service, work_id, url=magnet, directory_id=payload.directory_id
        )
    except OfflineEnqueueError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    repo._session.commit()
    app_runtime.task_events.notify()

    if title and not title.startswith("magnet-"):
        await translate_after_ingest(repo, work, getattr(app_runtime, "translator", None))
        repo._session.commit()
        work = repo.get_work(work_id) or work

    job = job_out(result.task, work)
    return OfflineAddOut(
        code=None,
        action=result.action,
        directory_id=job.directory_id,
        dry_run=False,
        work_id=work_id,
        job_id=job.job_id,
        job=job,
        metadata=brief_from_work(work),
        magnet=MagnetBrief(
            info_hash=result.task.info_hash or info_hash,
            name=dn,
            provider=MAGNET_INGEST_PROVIDER,
            uri=magnet,
        ),
        message="non-JAV magnet enqueued",
    )


@router.get("/jobs", response_model=list[JobOut])
def intake_jobs(
    repo: IntakeRepo,
    status: str | None = Query(None, pattern="^(running|done|failed|cancelled)$"),
    limit: int = Query(20, ge=1, le=100),
) -> list[JobOut]:
    tasks = repo.list_pan_offline_tasks(status=status, limit=limit)
    works: dict[str, Work | None] = {}
    out: list[JobOut] = []
    for task in tasks:
        if task.work_id not in works:
            works[task.work_id] = repo.get_work(task.work_id)
        out.append(job_out(task, works[task.work_id]))
    return out


@router.get("/jobs/{job_id}", response_model=JobOut)
def intake_job(job_id: str, repo: IntakeRepo) -> JobOut:
    task = repo.get_pan_offline_task(job_id)
    if task is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job_out(task, repo.get_work(task.work_id))


@router.post("/subscribe", response_model=SubscribeOut)
async def intake_subscribe(payload: SubscribeRequest, request: Request, repo: IntakeRepo) -> SubscribeOut:
    """盯磁: 番号 → want_list (watcher refreshes magnets & auto-offlines); 演员 → actor subscription."""

    from .api import discover_seed, put_actor_subscription

    app_runtime = _runtime(request)
    store = app_runtime.library_prefs_store
    if bool(payload.code) == bool(payload.actor):
        raise HTTPException(status_code=422, detail="pass exactly one of code / actor")
    if payload.code:
        code = normalize_code_or_422(payload.code)
        work = repo.find_work_by_code(code)
        if work is None:
            try:
                await discover_seed(
                    DiscoverSeedRequest(provider="javdb", code=code, auto_offline=False), request, repo
                )
            except HTTPException as exc:
                raise HTTPException(
                    status_code=exc.status_code, detail=f"cannot seed {code}: {exc.detail}"
                ) from exc
            work = repo.find_work_by_code(code)
            if work is None:
                raise HTTPException(status_code=500, detail="seed did not create a work")
        before = set(store.load().want_list)
        store.add_wants([work.id])
        return SubscribeOut(
            kind="code",
            target=code,
            work_id=work.id,
            created=work.id not in before,
            message="watched by 盯磁 (subscription watcher)",
        )
    actor = (payload.actor or "").strip()
    if not actor:
        raise HTTPException(status_code=422, detail="actor is empty")
    existing = next(
        (item for item in store.load().subscriptions if actor in {item.actor_name, item.actor_key}), None
    )
    if existing is not None:
        return SubscribeOut(kind="actor", target=actor, created=False, message="already subscribed")
    put_actor_subscription(
        ActorSubscriptionEdit(
            actor_key=actor,
            actor_name=actor,
            start_date=payload.start_date or date.today(),
            max_cast=payload.max_cast,
        ),
        request,
        repo,
    )
    return SubscribeOut(kind="actor", target=actor, created=True, message="actor subscribed")


@router.post("/rescrape", response_model=RescrapeOut)
async def intake_rescrape(payload: RescrapeRequest, request: Request, repo: IntakeRepo) -> RescrapeOut:
    """Forced rescrape by 番号 (respects field locks → 409 and daily quota → 429)."""

    code = normalize_code_or_422(payload.code)
    work = repo.find_work_by_code(code)
    if work is None:
        raise HTTPException(status_code=404, detail=f"{code} not in catalog")
    from .api import refresh_work_metadata

    result = await refresh_work_metadata(
        work.id,
        request,
        repo,
        WorkRefreshRequest(providers=payload.providers),
    )
    refreshed = repo.get_work(work.id) or work
    return RescrapeOut(
        code=code,
        work_id=work.id,
        updated=result.accepted_work_id is not None,
        accepted=list(result.candidate_ids),
        failures=[f"{item.provider}: {item.reason}" for item in result.failures],
        metadata=brief_from_work(refreshed),
    )
