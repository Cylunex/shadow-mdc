"""Bounded, on-demand dialogue search within the playable cuts of one work."""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG

from ..db.models import Work
from ..db.repository import Repository
from ..media.local_playback import local_playback
from ..media.subtitle_validation import SubtitleCue, read_webvtt, webvtt_cues
from .library_search import normalize_query
from .work_samples import content_revision

_MAX_TRACKS = 16
_MAX_BYTES = 12 * 1024 * 1024
_MAX_HITS = 80


@dataclass(frozen=True, slots=True)
class DialogueHit:
    asset_id: str
    version_id: str
    content_revision: str
    track_id: str
    track_revision: str
    label: str
    start_ms: int
    end_ms: int
    excerpt: str


@dataclass(frozen=True, slots=True)
class DialoguePage:
    hits: list[DialogueHit]
    partial: bool = False


def track_revision(path: Path) -> str | None:
    try:
        info = path.lstat()
        if not S_ISREG(info.st_mode):
            return None
    except OSError:
        return None
    key = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev)
    return hashlib.sha256(repr(key).encode()).hexdigest()


@lru_cache(maxsize=8)
def _index(path: Path, revision: str, media_revision: str) -> tuple[tuple[str, SubtitleCue], ...]:
    # Only small tracks use this process-local cache. Check ownership and both
    # revisions before every lookup, even when the sidecar name hasn't changed.
    return tuple((normalize_query(cue.text), cue) for cue in webvtt_cues(read_webvtt(path)))


def search_dialogue(
    repo: Repository,
    work: Work,
    query: str,
    extensions: Collection[str],
) -> DialoguePage:
    needle = normalize_query(query)
    if not needle:
        return DialoguePage([])
    hits: list[DialogueHit] = []
    remaining = _MAX_BYTES
    tracks = 0
    partial = False
    # STRM links and unsupported containers must not consume the local cut budget.
    files = [item for item in repo.playback_files(work.id) if Path(item.path).suffix.casefold() in extensions]
    for cut in local_playback(files[:_MAX_TRACKS], work.primary_code, extensions):
        asset = repo.get_asset(cut.asset_id)
        if not asset or asset.work_id != work.id or not (revision := content_revision(asset)):
            continue
        for track in cut.subtitles:
            tracks += 1
            if tracks > _MAX_TRACKS:
                return DialoguePage(hits, True)
            stamp = track_revision(track.path)
            if not stamp:
                partial = True
                continue
            try:
                size = track.path.stat().st_size
                if size > remaining:
                    partial = True
                    continue
                remaining -= size
                if size <= 512 * 1024:
                    rows = iter(_index(track.path, stamp, revision))
                else:
                    rows = ((normalize_query(c.text), c) for c in webvtt_cues(read_webvtt(track.path)))
                matches: list[DialogueHit] = []
                for text, cue in rows:
                    if needle not in text:
                        continue
                    if asset.duration_seconds and cue.start_ms >= asset.duration_seconds * 1000:
                        continue
                    if len(hits) + len(matches) >= _MAX_HITS:
                        partial = True
                        break
                    matches.append(
                        DialogueHit(
                            asset.id,
                            cut.asset_id,
                            revision,
                            track.key,
                            stamp,
                            track.path.name,
                            cue.start_ms,
                            cue.end_ms,
                            cue.text[:300],
                        )
                    )
            except (OSError, ValueError):
                partial = True
                continue
            if stamp == track_revision(track.path) and revision == content_revision(asset):
                hits.extend(matches)
            else:
                partial = True
    return DialoguePage(hits, partial or len(files) > _MAX_TRACKS)
