"""Enrich works with multi-frame samples: provider galleries first, local ffmpeg fallback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx

from ..db.models import MediaAsset, Work
from ..db.repository import Repository
from ..media.artwork import ArtworkDownloadResult, ArtworkStore
from ..media.screenshots import DEFAULT_SAMPLE_RATIOS, capture_sample_frames


@dataclass(frozen=True)
class SampleEnrichResult:
    work_id: str
    web_downloaded: int
    web_cached: int
    local_generated: int
    sample_count: int
    skipped_strm: bool = False
    skipped_no_media: bool = False
    errors: tuple[str, ...] = ()


def count_samples(work: Work) -> int:
    return sum(1 for item in work.artwork if str(item.get("kind", "")).casefold() == "sample")


def content_revision(asset: MediaAsset) -> str | None:
    """Bind a frame to both the scanner's revision and the file it actually read."""
    if not asset.visible:
        return None
    try:
        stat = Path(asset.path).stat()
    except OSError:
        return None
    fields = (
        asset.id,
        asset.library_id,
        asset.path,
        asset.size,
        asset.modified_ns,
        asset.duration_seconds,
        asset.oshash,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_dev,
        stat.st_ino,
        stat.st_ctime_ns,
    )
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Sample:
    url: str
    local_index: int | None = None
    path: Path | None = None
    sample_id: str | None = None
    asset: MediaAsset | None = None
    revision: str | None = None
    timestamp_seconds: float | None = None


def sample_gallery(
    work: Work,
    repo: Repository | None = None,
    *,
    verified_assets: Mapping[str, tuple[MediaAsset, str]] | None = None,
) -> list[Sample]:
    """Project URLs and local file indices together. Only verified frames can seek."""
    samples: list[Sample] = []
    index = 0
    revisions: dict[str, tuple[MediaAsset | None, str | None]] = dict(verified_assets or {})
    for item in work.artwork:
        if str(item.get("kind", "")).casefold() != "sample":
            continue
        local = item.get("local_path")
        if not isinstance(local, str) or not Path(local).is_file():
            remote = item.get("url")
            if isinstance(remote, str) and remote.startswith(("http://", "https://")):
                samples.append(Sample(remote))
            continue
        # Preserve the local slot for old URLs even if the revision has expired.
        slot = index
        index += 1
        url = f"/api/works/{work.id}/samples/{slot}"
        asset_id = item.get("asset_id")
        revision = item.get("content_revision")
        if item.get("source") != "local-sample" or not revision or (repo is None and verified_assets is None):
            samples.append(Sample(url, slot, Path(local)))
            continue
        if not isinstance(asset_id, str) or not isinstance(revision, str):
            continue
        # Scene search supplies a bounded selection. Do not load extra cuts.
        if verified_assets is None and repo is not None and asset_id not in revisions:
            asset = repo.get_asset(asset_id)
            current = content_revision(asset) if asset and asset.work_id == work.id else None
            revisions[asset_id] = (asset, current)
        asset, current = revisions.get(asset_id, (None, None))
        if not asset or asset.work_id != work.id or current != revision:
            continue
        sample_id = item.get("sample_id")
        if not isinstance(sample_id, str) or not sample_id.isalnum():
            sample_id = None
        if sample_id:
            url += f"?sample_id={sample_id}"
        stamp = item.get("timestamp_seconds")
        seconds = None
        if (
            isinstance(stamp, int | float)
            and not isinstance(stamp, bool)
            and math.isfinite(stamp)
            and stamp >= 0
            and (asset.duration_seconds is None or stamp < asset.duration_seconds)
        ):
            seconds = float(stamp)
        samples.append(Sample(url, slot, Path(local), sample_id, asset, revision, seconds))
    return samples


def sample_urls_for_work(work: Work, repo: Repository | None = None) -> list[str]:
    """Stable API paths for sample stills (local cache preferred)."""

    return [sample.url for sample in sample_gallery(work, repo)]


async def acquire_work_artwork(
    repo: Repository,
    store: ArtworkStore,
    work: Work,
) -> tuple[Work, ArtworkDownloadResult]:
    work_id = work.id
    snapshot = Work(id=work_id, artwork=[dict(item) for item in work.artwork])
    repo.commit()
    result, local_paths = await store.acquire(snapshot)
    if local_paths:
        latest = repo.begin_work_update(work_id)
        if latest is None:
            repo.rollback()
            raise ValueError("作品已被移除")
        original = {
            item.get("url"): item.get("local_path")
            for item in snapshot.artwork
            if isinstance(item.get("url"), str)
        }
        filtered = {
            url: path
            for url, path in local_paths.items()
            if any(
                item.get("url") == url and item.get("local_path") == original.get(url)
                for item in latest.artwork
            )
        }
        if filtered and "artwork" not in (latest.field_locks or []):
            repo.update_artwork_local_paths(latest, filtered)
        work = latest
        repo.commit()
    return work, result


async def enrich_work_samples(
    repo: Repository,
    work: Work,
    *,
    artwork_root: Path,
    http_client: httpx.AsyncClient | None,
    max_bytes: int,
    target_count: int = 5,
    ratios: tuple[float, ...] = DEFAULT_SAMPLE_RATIOS,
    asset: MediaAsset | None = None,
    local_only: bool = False,
) -> SampleEnrichResult:
    """
    Prefer provider sample/preview images already on the work (and download them).
    Only extract local ffmpeg frames when local media exists and samples are still short.
    """

    errors: list[str] = []
    work_id = work.id
    if local_only:
        if not asset or asset.work_id != work_id or not asset.visible:
            raise ValueError("请选择此作品的本地文件")
        result = ArtworkDownloadResult(work_id=work_id, downloaded=0, cached=0, failed=0, errors=())
    else:
        store = ArtworkStore(artwork_root, http_client, max_bytes=max_bytes)
        work, result = await acquire_work_artwork(repo, store, work)

    gallery = sample_gallery(work, repo)
    sample_total = len(gallery)
    have = sum(row.asset is asset for row in gallery) if local_only else sample_total
    local_generated = 0
    skipped_strm = False
    skipped_no_media = False

    if have >= target_count or work.artwork_locked:
        return SampleEnrichResult(
            work_id=work.id,
            web_downloaded=result.downloaded,
            web_cached=result.cached,
            local_generated=0,
            sample_count=sample_total,
            errors=result.errors,
        )

    # Pick a local media asset for ffmpeg fallback.
    chosen = asset
    if chosen is None:
        for candidate in repo.list_assets_for_work(work.id):
            suffix = Path(candidate.path).suffix.casefold()
            if suffix == ".strm":
                skipped_strm = True
                continue
            if Path(candidate.path).is_file():
                chosen = candidate
                break
    if chosen is None:
        skipped_no_media = True
        return SampleEnrichResult(
            work_id=work.id,
            web_downloaded=result.downloaded,
            web_cached=result.cached,
            local_generated=0,
            sample_count=sample_total,
            skipped_strm=skipped_strm,
            skipped_no_media=skipped_no_media,
            errors=tuple([*result.errors, *errors])[:20],
        )
    if Path(chosen.path).suffix.casefold() == ".strm":
        return SampleEnrichResult(
            work_id=work.id,
            web_downloaded=result.downloaded,
            web_cached=result.cached,
            local_generated=0,
            sample_count=sample_total,
            skipped_strm=True,
            errors=result.errors,
        )

    needed = max(0, target_count - have)
    if needed <= 0:
        return SampleEnrichResult(
            work_id=work.id,
            web_downloaded=result.downloaded,
            web_cached=result.cached,
            local_generated=0,
            sample_count=sample_total,
            errors=result.errors,
        )

    revision = content_revision(chosen)
    if revision is None or chosen.work_id != work_id:
        return SampleEnrichResult(
            work_id,
            result.downloaded,
            result.cached,
            0,
            sample_total,
            errors=(*result.errors, "抽帧文件不可用或归属已变化"),
        )
    if local_only:
        captured = {
            item.get("ratio")
            for item in work.artwork
            if item.get("content_revision") == revision
            and isinstance(item.get("ratio"), int | float)
            and isinstance(item.get("local_path"), str)
            and Path(str(item["local_path"])).is_file()
        }
        ratios = tuple(ratio for ratio in ratios if ratio not in captured)
    samples_root = artwork_root / work_id / "samples"
    if not samples_root.resolve().is_relative_to(artwork_root.resolve()):
        raise ValueError("无效的截图目录")
    samples_root.mkdir(parents=True, exist_ok=True)
    samples_dir = Path(tempfile.mkdtemp(prefix="frames-", dir=samples_root))
    asset_id, input_path, duration = chosen.id, chosen.path, chosen.duration_seconds
    repo.commit()
    try:
        frames = await asyncio.to_thread(
            capture_sample_frames,
            input_path,
            samples_dir,
            duration_seconds=duration,
            ratios=ratios,
            limit=needed,
        )
    except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
        shutil.rmtree(samples_dir, ignore_errors=True)
        errors.append(f"{input_path}: {exc}")
        return SampleEnrichResult(
            work_id=work.id,
            web_downloaded=result.downloaded,
            web_cached=result.cached,
            local_generated=0,
            sample_count=sample_total,
            errors=tuple([*result.errors, *errors])[:20],
        )

    payload = [
        {
            "kind": "sample",
            "local_path": str(frame.path),
            "source": "local-sample",
            "asset_id": asset_id,
            "sample_id": uuid4().hex,
            "content_revision": revision,
            "index": frame.index,
            "ratio": frame.ratio,
            "timestamp_seconds": frame.timestamp_seconds,
        }
        for frame in frames
    ]
    latest = repo.begin_work_update(work_id)
    current_asset = repo.get_asset(asset_id)
    if (
        not latest
        or not current_asset
        or current_asset.work_id != work_id
        or content_revision(current_asset) != revision
        or latest.artwork_locked
    ):
        repo.rollback()
        shutil.rmtree(samples_dir, ignore_errors=True)
        return SampleEnrichResult(
            work_id,
            result.downloaded,
            result.cached,
            0,
            sample_total,
            errors=(*result.errors, "抽帧期间文件内容、归属或作品锁已变化"),
        )
    current = sample_gallery(latest, repo)
    if local_only:
        positions = {sample.timestamp_seconds for sample in current if sample.revision == revision}
        payload = [item for item in payload if item["timestamp_seconds"] not in positions]
        have = len(positions)
    else:
        have = len(current)
    payload = payload[: max(0, target_count - have)]
    if payload:
        repo.set_sample_frames(latest, samples=payload)
    repo.commit()
    if not payload:
        shutil.rmtree(samples_dir, ignore_errors=True)
    local_generated = len(payload)
    sample_total = len(sample_gallery(latest, repo))
    return SampleEnrichResult(
        work_id=work.id,
        web_downloaded=result.downloaded,
        web_cached=result.cached,
        local_generated=local_generated,
        sample_count=sample_total,
        skipped_strm=skipped_strm,
        skipped_no_media=skipped_no_media,
        errors=tuple([*result.errors, *errors])[:20],
    )
