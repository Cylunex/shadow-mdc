"""Resolve current, locally owned inputs before indexing or returning any excerpt."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import load_only

from ..db.models import Library, MediaAsset, Work
from ..db.repository import Database
from ..domain import LocalMediaFile
from ..media.local_playback import LocalPlayback, local_media_path, local_playback
from ..media.parts import VIDEO_EXTENSIONS, SubtitleDirectory
from ..media.subtitle_validation import checked_webvtt, srt_to_webvtt, webvtt_cues
from .library_search import normalize_query, source_names
from .scene_images import IMAGE_BYTES, IMAGE_FORMAT, Fingerprint, fingerprint_image
from .subtitle_search import track_revision
from .work_samples import content_revision, sample_gallery

_CUTS = 4
_TRACKS = 6
_FRAMES = 6
_CUES = 6000
_SUBTITLE_BYTES = 2 * 1024 * 1024
_FRAME_BYTES = 10 * 1024 * 1024
_PLOT_CHARS = 24_000


def _digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Origin:
    key: str
    kind: Literal["plot", "subtitle", "frame"]
    work_id: str
    label: str
    path: Path | None = None
    asset_id: str | None = None
    version_id: str | None = None
    content_revision: str | None = None
    track_id: str | None = None
    track_revision: str | None = None
    duration_seconds: float | None = None
    sample_url: str | None = None
    frame_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Materials:
    work_id: str
    title: str
    original: str | None
    code: str | None
    plots: tuple[str, ...]
    origins: tuple[Origin, ...]
    partial: bool
    actors: tuple[str, ...]
    providers: tuple[str, ...]

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(item.key for item in self.origins)


@dataclass(frozen=True, slots=True)
class LocalSources:
    database: Database
    artwork: Path
    playable: Collection[str]

    def read(self, work_id: str, *, frames_only: bool = False) -> Materials | None:
        return self.read_many([work_id], frames_only=frames_only).get(work_id)

    def read_many(self, ids: Collection[str], *, frames_only: bool = False) -> dict[str, Materials]:
        """Load the current work and cut snapshots before touching the filesystem."""
        if not ids:
            return {}
        by_work: dict[str, list[tuple[MediaAsset, str]]] = defaultdict(list)
        with self.database.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            works = session.scalars(
                select(Work)
                .where(Work.id.in_(ids))
                .order_by(Work.id)
                .options(
                    load_only(
                        Work.id,
                        Work.title,
                        Work.original_title,
                        Work.primary_code,
                        Work.plot,
                        Work.original_plot,
                        Work.artwork,
                        Work.actors,
                        Work.field_sources,
                    )
                )
            ).all()
            # Limit each work independently, plus one row to signal truncation.
            # Rank only ids so discarded cuts never load large media_info or hints.
            ranked = (
                select(
                    MediaAsset.id,
                    func.row_number()
                    .over(
                        partition_by=MediaAsset.work_id,
                        order_by=MediaAsset.path,
                    )
                    .label("pos"),
                )
                .where(
                    MediaAsset.visible,
                    MediaAsset.work_id.in_(ids),
                    ~MediaAsset.path.ilike("%.strm"),
                )
                .subquery()
            )
            statement = (
                select(MediaAsset, Library.root_path)
                .join(ranked, ranked.c.id == MediaAsset.id)
                .join(Library, Library.id == MediaAsset.library_id)
                .where(ranked.c.pos <= _CUTS + 1)
                .order_by(MediaAsset.work_id, ranked.c.pos)
                .options(
                    load_only(
                        MediaAsset.id,
                        MediaAsset.work_id,
                        MediaAsset.library_id,
                        MediaAsset.path,
                        MediaAsset.size,
                        MediaAsset.modified_ns,
                        MediaAsset.duration_seconds,
                        MediaAsset.oshash,
                        MediaAsset.state,
                    )
                )
            )
            for asset, root in session.execute(statement):
                if asset.work_id is not None:
                    by_work[asset.work_id].append((asset, root))

        results: dict[str, Materials] = {}
        # Request-local only. Rebuild, resolve and subsequent queries always rescan.
        read_directory = lru_cache(maxsize=8)(SubtitleDirectory.read)
        for work in works:
            try:
                results[work.id] = self._materials(work, by_work[work.id], frames_only, read_directory)
            except (OSError, ValueError):
                # A disappearing path must not hide other works.
                continue
        return results

    def _materials(
        self,
        work: Work,
        rows: list[tuple[MediaAsset, str]],
        frames_only: bool,
        read_directory: Callable[[Path], SubtitleDirectory],
    ) -> Materials:
        plots = tuple(dict.fromkeys(p for p in (work.plot, work.original_plot) if p))
        actors = tuple(actor for actor in work.actors or () if isinstance(actor, str))
        providers = source_names(work.field_sources)
        metadata = _digest(
            work.id,
            work.title,
            work.original_title,
            work.primary_code,
            plots,
            actors,
            providers,
        )
        origins = [Origin(metadata, "plot", work.id, "简介")]
        partial = any(len(plot) > _PLOT_CHARS for plot in plots)
        partial |= len(rows) > _CUTS
        files = [LocalMediaFile(asset.id, asset.path, root) for asset, root in rows[:_CUTS]]
        assets = {asset.id: asset for asset, _ in rows[:_CUTS]}
        if frames_only:
            # Image-only requests do not need to enumerate subtitle directories.
            cuts = [
                LocalPlayback(item.asset_id, path, ())
                for item in files
                if (path := local_media_path(item.root, item.path, VIDEO_EXTENSIONS)) is not None
            ]
        else:
            cuts = local_playback(files, work.primary_code, VIDEO_EXTENSIONS, read_directory=read_directory)
        verified: dict[str, tuple[MediaAsset, str]] = {}
        tracks = 0
        for cut in cuts:
            asset = assets[cut.asset_id]
            revision = content_revision(asset)
            if revision is None:
                continue
            version = asset.id if cut.path.suffix.casefold() in self.playable else None
            verified[asset.id] = (asset, revision)
            for track in cut.subtitles:
                tracks += 1
                if tracks > _TRACKS:
                    partial = True
                    break
                stamp = track_revision(track.path)
                if not stamp:
                    partial = True
                    continue
                origins.append(
                    Origin(
                        _digest(work.id, revision, track.key, stamp),
                        "subtitle",
                        work.id,
                        track.path.name,
                        track.path,
                        asset.id,
                        version,
                        revision,
                        track.key,
                        stamp,
                        asset.duration_seconds,
                    )
                )
        if verified and work.artwork:
            partial |= self._frames(work, verified, origins)
        return Materials(
            work.id,
            work.title,
            work.original_title,
            work.primary_code,
            tuple(p[:_PLOT_CHARS] for p in plots),
            tuple(origins),
            partial,
            actors,
            providers,
        )

    def _frames(
        self,
        work: Work,
        verified: dict[str, tuple[MediaAsset, str]],
        origins: list[Origin],
    ) -> bool:
        root = self.artwork.resolve()
        folder = (root / work.id).resolve()
        if folder.parent != root or (root / work.id).is_symlink():
            return True
        count = 0
        for frame in sample_gallery(work, verified_assets=verified):
            if (
                not frame.asset
                or not frame.path
                or not frame.sample_id
                or not frame.revision
                or frame.timestamp_seconds is None
            ):
                continue
            if not frame.path.resolve().is_relative_to(folder) or not (stamp := track_revision(frame.path)):
                continue
            if count >= _FRAMES:
                return True
            count += 1
            at = round(frame.timestamp_seconds * 1000)
            playable = Path(frame.asset.path).suffix.casefold() in self.playable
            origins.append(
                Origin(
                    _digest(IMAGE_FORMAT, work.id, frame.revision, frame.sample_id, at, stamp),
                    "frame",
                    work.id,
                    Path(frame.asset.path).name,
                    frame.path,
                    frame.asset.id,
                    frame.asset.id if playable else None,
                    frame.revision,
                    duration_seconds=frame.asset.duration_seconds,
                    sample_url=frame.url,
                    frame_ms=at,
                )
            )
        return False


@dataclass(frozen=True, slots=True)
class Line:
    key: str
    text: str
    normalized: str
    start_ms: int | None = None
    end_ms: int | None = None


@dataclass(frozen=True, slots=True)
class PreparedWork:
    keys: tuple[str, ...]
    lines: list[Line]
    images: dict[str, Fingerprint]
    partial: bool
    read_bytes: int
    media_seconds: float | None


def prepare_work(work: Materials) -> PreparedWork:
    """Decode only the files named in the snapshot, with separate image and text budgets."""
    lines: list[Line] = []
    images: dict[str, Fingerprint] = {}
    keys: list[str] = []
    partial = work.partial
    read_bytes = 0
    durations: dict[str, float] = {}
    subtitle_bytes, frame_bytes, remaining = _SUBTITLE_BYTES, _FRAME_BYTES, _CUES
    for item in work.origins:
        if item.kind == "plot":
            keys.append(item.key)
            lines.extend(Line(item.key, p, normalize_query(p)) for p in work.plots)
            continue
        if not item.path:
            continue
        try:
            if item.path.is_symlink() or not item.path.is_file():
                partial = True
                continue
            limit = min(IMAGE_BYTES, frame_bytes) if item.kind == "frame" else subtitle_bytes
            size = item.path.stat().st_size
            if size > limit or (item.kind == "subtitle" and not remaining):
                partial = True
                continue
            with item.path.open("rb") as stream:
                payload = stream.read(size + 1)
            read_bytes += len(payload)
            if item.asset_id:
                durations[item.asset_id] = item.duration_seconds or 0
            if len(payload) != size:
                partial = True
                continue
            if item.kind == "frame":
                frame_bytes -= size
                images[item.key] = fingerprint_image(payload)
            else:
                subtitle_bytes -= size
                cues: list[Line] = []
                decode = checked_webvtt if item.path.suffix.casefold() == ".vtt" else srt_to_webvtt
                vtt = decode(payload)
                for cue in webvtt_cues(vtt):
                    if not remaining:
                        partial = True
                        break
                    remaining -= 1
                    if item.duration_seconds and cue.start_ms >= 1000 * item.duration_seconds:
                        continue
                    if len(cue.text) > 2048:
                        partial = True
                    value = cue.text[:2048]
                    cues.append(Line(item.key, value, normalize_query(value), cue.start_ms, cue.end_ms))
                lines.extend(cues)
            keys.append(item.key)
        except (ValueError, OSError):
            partial = True
    seconds = sum(durations.values()) if all(s > 0 for s in durations.values()) else None
    return PreparedWork(tuple(keys), lines, images, partial, read_bytes, seconds)
