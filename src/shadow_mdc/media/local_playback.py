"""Local media and subtitle ownership shared by the Web and Media playback plans."""

import hashlib
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from ..domain import LocalMediaFile
from .parts import SubtitleDirectory, pair_subtitles, subtitle_language, subtitle_tags


class WorkSubtitle(BaseModel):
    url: str
    track_id: str | None = None
    version_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    asset_revision: str | None = Field(default=None, exclude_if=lambda value: value is None)
    label: str
    language: str | None = None
    default: bool = False
    forced: bool = False
    hearing_impaired: bool = False


@dataclass(frozen=True, slots=True)
class LocalSubtitle:
    key: str
    path: Path
    language: str | None
    default: bool
    forced: bool
    hearing_impaired: bool

    def public(self, url: str) -> WorkSubtitle:
        return WorkSubtitle(
            track_id=self.key,
            url=url,
            label=self.path.name,
            language=self.language,
            default=self.default,
            forced=self.forced,
            hearing_impaired=self.hearing_impaired,
        )


@dataclass(frozen=True, slots=True)
class LocalPlayback:
    asset_id: str
    path: Path
    subtitles: tuple[LocalSubtitle, ...]


def local_media_path(root: str, path: str, extensions: Collection[str]) -> Path | None:
    try:
        target = Path(path).resolve()
        if (
            target.suffix.casefold() in extensions
            and target.is_relative_to(Path(root).resolve())
            and target.is_file()
        ):
            return target
    except (OSError, RuntimeError):
        pass
    return None


def local_subtitles(asset_id: str, media: Path, paths: Sequence[Path]) -> tuple[LocalSubtitle, ...]:
    tracks = []
    for path in paths:
        if path.suffix.casefold() not in {".srt", ".vtt"}:
            continue
        tags = subtitle_tags(path, media)
        flags = set(re.split(r"[. _-]", tags.casefold()))
        tracks.append(
            LocalSubtitle(
                key=hashlib.sha256(f"{asset_id}\0{path.name}".encode()).hexdigest()[:32],
                path=path,
                language=subtitle_language(tags),
                default="default" in flags,
                forced=bool({"forced", "foreign"} & flags),
                hearing_impaired=bool({"sdh", "cc"} & flags),
            )
        )
    # Respect explicit defaults first. Prefer complete Chinese dialogue to partial forced captions.
    return tuple(
        sorted(
            tracks,
            key=lambda track: (
                not track.default,
                track.forced,
                not (track.language or "").startswith("zh"),
                track.language is None,
                track.hearing_impaired,
                track.path.name.casefold(),
            ),
        )
    )


def local_playback(
    files: Sequence[LocalMediaFile],
    code: str | None,
    extensions: Collection[str],
    *,
    read_directory: Callable[[Path], SubtitleDirectory] = SubtitleDirectory.read,
) -> list[LocalPlayback]:
    assets = [
        (item.asset_id, media)
        for item in files
        if (media := local_media_path(item.root, item.path, extensions)) is not None
    ]
    paired = pair_subtitles([media for _, media in assets], code, read_directory=read_directory)
    return [
        LocalPlayback(identity, path, local_subtitles(identity, path, paired[path]))
        for identity, path in assets
    ]
