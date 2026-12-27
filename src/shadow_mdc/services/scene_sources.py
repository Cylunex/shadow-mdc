"""Resolve current, locally owned inputs before indexing or returning any excerpt."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import load_only

from ..db.models import Library, MediaAsset, Work
from ..db.repository import Database, Repository
from ..domain import LocalMediaFile
from ..media.local_playback import LocalPlayback, local_media_path, local_playback
from ..media.parts import VIDEO_EXTENSIONS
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
        """Use the same visible asset and subtitle ownership rules as the local player."""
        with self.database.session() as session:
            work = session.get(Work, work_id, options=[load_only(
                Work.id, Work.title, Work.original_title, Work.primary_code, Work.plot, Work.original_plot,
                Work.artwork, Work.actors, Work.field_sources,
            )])
            if work is None:
                return None
            plots = tuple(dict.fromkeys(p for p in (work.plot, work.original_plot) if p))
            actors = tuple(actor for actor in work.actors or () if isinstance(actor, str))
            providers = source_names(work.field_sources)
            metadata = _digest(
                work.id, work.title, work.original_title, work.primary_code, plots, actors, providers,
            )
            origins = [Origin(metadata, "plot", work.id, "简介")]
            partial = any(len(plot) > _PLOT_CHARS for plot in plots)
            rows = session.execute(
                select(MediaAsset, Library.root_path).join(Library, Library.id == MediaAsset.library_id)
                .where(MediaAsset.visible, MediaAsset.work_id == work.id, ~MediaAsset.path.ilike("%.strm"))
                .order_by(MediaAsset.path).limit(_CUTS + 1)
            ).all()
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
                cuts = local_playback(files, work.primary_code, VIDEO_EXTENSIONS)
            versions: dict[str, str | None] = {}
            tracks = 0
            for cut in cuts:
                asset = assets[cut.asset_id]
                revision = content_revision(asset)
                if revision is None:
                    continue
                version = asset.id if cut.path.suffix.casefold() in self.playable else None
                versions[asset.id] = version
                for track in cut.subtitles:
                    tracks += 1
                    if tracks > _TRACKS:
                        partial = True
                        break
                    stamp = track_revision(track.path)
                    if not stamp:
                        partial = True
                        continue
                    origins.append(Origin(
                        _digest(work.id, revision, track.key, stamp), "subtitle", work.id,
                        track.path.name, track.path, asset.id, version, revision, track.key, stamp,
                        asset.duration_seconds,
                    ))
            if versions:
                partial |= self._frames(Repository(session), work, versions, origins)
            return Materials(
                work.id, work.title, work.original_title, work.primary_code,
                tuple(p[:_PLOT_CHARS] for p in plots), tuple(origins), partial, actors, providers,
            )

    def _frames(
        self, repo: Repository, work: Work, versions: dict[str, str | None], origins: list[Origin],
    ) -> bool:
        root = self.artwork.resolve()
        folder = (root / work.id).resolve()
        if folder.parent != root or (root / work.id).is_symlink():
            return True
        count = 0
        for frame in sample_gallery(work, repo):
            if (
                not frame.asset or frame.asset.id not in versions or not frame.path
                or not frame.sample_id or not frame.revision or frame.timestamp_seconds is None
            ):
                continue
            if not frame.path.resolve().is_relative_to(folder) or not (stamp := track_revision(frame.path)):
                continue
            if count >= _FRAMES:
                return True
            count += 1
            at = round(frame.timestamp_seconds * 1000)
            origins.append(Origin(
                _digest(IMAGE_FORMAT, work.id, frame.revision, frame.sample_id, at, stamp),
                "frame", work.id, Path(frame.asset.path).name, frame.path,
                frame.asset.id, versions[frame.asset.id], frame.revision,
                duration_seconds=frame.asset.duration_seconds, sample_url=frame.url, frame_ms=at,
            ))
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
                vtt = checked_webvtt(payload) if item.path.suffix.casefold() == ".vtt" else srt_to_webvtt(payload)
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
