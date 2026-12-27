import os
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

VIDEO_EXTENSIONS = frozenset(
    {
        ".3gp",
        ".avi",
        ".f4v",
        ".flv",
        ".iso",
        ".m2ts",
        ".m4v",
        ".mkv",
        ".mov",
        ".mp4",
        ".mpeg",
        ".mpg",
        ".rm",
        ".rmvb",
        ".ts",
        ".vob",
        ".webm",
        ".wmv",
    }
)
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | {".strm"}
SUBTITLE_EXTENSIONS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub"})

_EXPLICIT_PART = re.compile(r"(?i)(?:^|[-_. ])(?:cd|part|pt)0*(?P<number>[1-9]\d*)$")
_VERSION_PART = re.compile(r"(?i)(?:^|[-_. ])v0*(?P<number>[1-9]\d*)$")
_LETTER_PART = re.compile(r"(?i)(?:^|[-_. ])(?P<letter>[a-i])$")
_TRAILING_PART = re.compile(r"(?:^|[-_. ])(?P<number>[1-9])$")


@dataclass(frozen=True, slots=True)
class MediaPart:
    index: int

    @property
    def suffix(self) -> str:
        return f"-CD{self.index}"


def detect_media_part(path: Path, code: str | None) -> MediaPart | None:
    stem = path.stem.strip()
    match = _EXPLICIT_PART.search(stem)
    if match:
        return MediaPart(index=int(match.group("number")))

    parent_match = _EXPLICIT_PART.fullmatch(path.parent.name.strip())
    if parent_match:
        return MediaPart(index=int(parent_match.group("number")))

    if code is None or re.fullmatch(_code_pattern(code), stem, re.IGNORECASE):
        return None
    match = _VERSION_PART.search(stem) or _TRAILING_PART.search(stem)
    if match:
        return MediaPart(index=int(match.group("number")))
    letter = _LETTER_PART.search(stem)
    if letter:
        return MediaPart(index=ord(letter.group("letter").upper()) - ord("A") + 1)
    return None


# Strip only recognized language/accessibility tags, never release names or part numbers.
_CHINESE_TAG = r"zh(?:[-_](?:cn|tw|hk|sg|hans|hant))?|chs|cht|chi|zho|简体|繁体|简中|繁中|中文|双语"
_OTHER_LANGUAGE_TAG = (
    r"en|eng|ja|jpn|jp|ko|kor|fr|fra|fre|de|deu|ger|es|spa|it|ita|"
    r"pt(?:[-_]br)?|por|ru|rus|ar|ara|th|tha|vi|vie|id|ind"
)
_SUBTITLE_TAGS = re.compile(
    rf"(?i)(?:[. _-](?:{_CHINESE_TAG}|{_OTHER_LANGUAGE_TAG}|forced|foreign|sdh|cc|default))+$"
)
_CHINESE_LANGUAGE = re.compile(rf"(?i)[. _-](?:{_CHINESE_TAG})(?=$|[. _-])")
_OTHER_LANGUAGE = re.compile(rf"(?i)[. _-](?:{_OTHER_LANGUAGE_TAG})(?=$|[. _-])")


def _subtitle_name(subtitle: Path) -> tuple[str, str]:
    match = _SUBTITLE_TAGS.search(subtitle.stem)
    if match is None:
        return subtitle.stem, ""
    return subtitle.stem[: match.start()], match.group()


def subtitle_media_stem(subtitle: Path) -> str:
    return _subtitle_name(subtitle)[0]


def subtitle_matches_stem(subtitle: Path, stem: str) -> bool:
    """Whether a sidecar names this media stem plus recognized subtitle tags."""
    return _exact_subtitle_tail(subtitle, stem) is not None


def media_stem_is_ambiguous(siblings: Sequence[Path], stem: str) -> bool:
    folded = _fold_name(stem)
    matches = sum(
        1
        for peer in siblings
        if peer.suffix.casefold() in MEDIA_EXTENSIONS
        and _fold_name(peer.stem) == folded
        and (peer.is_symlink() or peer.is_file())
    )
    return matches > 1


def subtitle_satisfies_chinese_backfill(
    subtitle: Path,
    stem: str,
    siblings: Sequence[Path] = (),
) -> bool:
    """Keep matching Chinese, bilingual and language-unspecified sidecars."""
    tail = _exact_subtitle_tail(subtitle, stem)
    if tail is None or (_OTHER_LANGUAGE.search(tail) and not _CHINESE_LANGUAGE.search(tail)):
        return False
    # Film.en.zh.srt belongs to Film.en when Film and Film.en coexist.
    return not any(
        peer.suffix.casefold() in MEDIA_EXTENSIONS
        and len(_fold_name(peer.stem)) > len(_fold_name(stem))
        and subtitle_matches_stem(subtitle, peer.stem)
        and (peer.is_symlink() or peer.is_file())
        for peer in siblings
    )


def _exact_subtitle_tail(subtitle: Path, stem: str) -> str | None:
    if _fold_name(subtitle.stem) == _fold_name(stem):
        return ""
    for separator in re.finditer(r"[. _-]", subtitle.stem):
        base, tail = subtitle.stem[: separator.start()], subtitle.stem[separator.start() :]
        if _fold_name(base) == _fold_name(stem) and _SUBTITLE_TAGS.fullmatch(tail):
            return tail
    return None


def _fold_name(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def _code_pattern(code: str) -> str:
    # Accept delimiter differences, but never a prefix of a longer code.
    return r"[-_. ]*".join(re.escape(piece) for piece in re.split(r"[-_. ]+", code))


def _code_part(base: str, code: str) -> int | None:
    match = re.fullmatch(
        _code_pattern(code) + r"(?:[-_. ]+(?:cd|part|pt|v)?0*([1-9]\d*)|[-_. ]+([a-i]))?",
        base,
        re.IGNORECASE,
    )
    if match is None:
        return None
    if match.group(1):
        return int(match.group(1))
    if match.group(2):
        return ord(match.group(2).upper()) - ord("A") + 1
    return 0


def _exact_owner(subtitle: Path, stems: dict[str, list[Path]]) -> list[Path]:
    """Prefer the longest matching filename, even if it ends in a language tag."""
    name = subtitle.stem
    exact = stems.get(_fold_name(name))
    if exact:
        return exact
    for separator in reversed(list(re.finditer(r"[. _-]", name))):
        start = separator.start()
        owners = stems.get(_fold_name(name[:start]))
        if owners and _SUBTITLE_TAGS.fullmatch(name[start:]):
            return owners
    return []


@dataclass(frozen=True)
class SubtitleDirectory:
    """One directory snapshot. Only filename ownership is independent of the work code."""

    videos: frozenset[Path]
    candidates: tuple[Path, ...]

    @classmethod
    def read(cls, folder: Path) -> "SubtitleDirectory":
        videos: set[Path] = set()
        candidates: list[Path] = []
        with os.scandir(folder) as entries:
            for entry in entries:
                path = folder / entry.name
                ext = path.suffix.casefold()
                if ext in MEDIA_EXTENSIONS and (entry.is_symlink() or entry.is_file()):
                    videos.add(path)
                elif ext in SUBTITLE_EXTENSIONS and entry.is_file(follow_symlinks=False):
                    candidates.append(path)
        candidates.sort(key=lambda item: (item.name.casefold(), item.name))
        return cls(frozenset(videos), tuple(candidates))

    @cached_property
    def owners(self) -> dict[Path, list[Path]]:
        stems: dict[str, list[Path]] = defaultdict(list)
        for video in self.videos:
            stems[_fold_name(video.stem)].append(video)
        return {path: _exact_owner(path, stems) for path in self.candidates}


def pair_subtitles(
    media: Sequence[Path],
    code: str | None,
    *,
    read_directory: Callable[[Path], SubtitleDirectory] = SubtitleDirectory.read,
) -> dict[Path, tuple[Path, ...]]:
    """Non-selected videos still reserve their names, even when sharing a snapshot."""
    by_folder: dict[Path, set[Path]] = defaultdict(set)
    for path in media:
        by_folder[path.parent].add(path)
    result: dict[Path, list[Path]] = {path: [] for path in media}
    for folder, selected in by_folder.items():
        try:
            directory = read_directory(folder)
        except OSError:
            continue
        if not directory.candidates:
            continue
        if not selected.issubset(directory.videos):
            # Also allow checking a destination before a move.
            directory = SubtitleDirectory(directory.videos.union(selected), directory.candidates)
        parts: dict[int, list[Path]] = defaultdict(list)
        for subtitle, owners in directory.owners.items():
            if not owners and code:
                number = _code_part(subtitle_media_stem(subtitle), code)
                if number is not None:
                    if not parts:
                        for video in directory.videos:
                            part = detect_media_part(video, code)
                            parts[part.index if part else 0].append(video)
                    owners = parts.get(number, [])
            if len(owners) == 1 and owners[0] in selected:
                result[owners[0]].append(subtitle)
    return {video: tuple(files) for video, files in result.items()}


def find_subtitles(media: Path, code: str | None) -> tuple[Path, ...]:
    """Pair an asset with exact or unambiguous same-part subtitles, without following subtitle links."""
    return pair_subtitles([media], code)[media]


def subtitle_language(tags: str) -> str | None:
    """Return a language tag from the suffix belonging to the actual media stem."""
    if match := _CHINESE_LANGUAGE.search(tags):
        value = match[0][1:].casefold().replace("_", "-")
        if value in {"zh-hans", "zh-cn", "zh-sg", "chs", "简中", "简体"}:
            return "zh-Hans"
        if value in {"zh-hant", "zh-tw", "zh-hk", "cht", "繁中", "繁体"}:
            return "zh-Hant"
        return "zh"
    if match := _OTHER_LANGUAGE.search(tags):
        value = match[0][1:].casefold().replace("_", "-")
        return {"eng": "en", "jp": "ja", "jpn": "ja", "kor": "ko", "pt-br": "pt-BR"}.get(value, value)
    return None


def subtitle_tags(subtitle: Path, media: Path) -> str:
    tail = _exact_subtitle_tail(subtitle, media.stem)
    return _subtitle_name(subtitle)[1] if tail is None else tail


def subtitle_destination(subtitle: Path, media: Path, destination: Path) -> Path:
    """Preserve language/forced/SDH tags even when paired by code or part."""
    tail = subtitle_tags(subtitle, media)
    if tail and tail[0] not in ".-_":
        tail = f".{tail.lstrip()}"
    return destination.with_name(f"{destination.stem}{tail}{subtitle.suffix.casefold()}")


def _compact(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def part_group_key(path: Path, code: str | None) -> str:
    """Stable key so CD1/CD2 (and lettered parts) collapse to one Work group."""

    if code:
        return f"code:{_compact(code)}"
    stem = path.stem.strip()
    for pattern in (_EXPLICIT_PART, _VERSION_PART, _LETTER_PART, _TRAILING_PART):
        match = pattern.search(stem)
        if match:
            stem = stem[: match.start()].rstrip("-_. ")
            break
    return f"stem:{_compact(stem) or path.name.casefold()}"


# --- Directory letter-volume merge (miyabi-inspired; ideas only / no GPL copy) ---

_GENERIC_SIDECAR_STEMS = frozenset(
    {
        "movie",
        "tvshow",
        "album",
        "artist",
        "extrafanart",
        "poster",
        "fanart",
        "landscape",
        "folder",
    }
)


@dataclass(frozen=True, slots=True)
class LetterVolume:
    """One lettered CD part: exact stem prefix (incl. separators) + A-Z letter."""

    prefix: str
    letter: str
    base: str

    @property
    def index(self) -> int:
        return ord(self.letter) - ord("A") + 1


def parse_letter_volume(stem: str) -> LetterVolume | None:
    """Parse ``…A`` / ``…-B`` / bare ``C`` letter volume markers from a file stem."""

    name = unicodedata.normalize("NFKC", stem).strip().upper()
    if len(name) < 1:
        return None
    letter = name[-1]
    if letter < "A" or letter > "Z":
        return None
    prefix = name[:-1]
    base = prefix.rstrip("-_. ")
    return LetterVolume(prefix=prefix, letter=letter, base=base)


def _directory_catalogue_code(directory_name: str) -> str | None:
    """Basename must itself be a catalogue code (format-tolerant), not merely contain one."""

    from ..identity import extract_code
    from ..normalize_code import is_format_equivalent, normalize_code

    code, _family = extract_code(directory_name)
    if code and is_format_equivalent(normalize_code(directory_name) or directory_name, code):
        return code
    # Bare uncensored date folders (060326_001) are valid directory identities.
    match = re.fullmatch(r"(\d{6})[-_](\d{2,4})", unicodedata.normalize("NFKC", directory_name).strip())
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return None


def directory_volume_merge_code(
    directory: str | Path,
    video_names: Sequence[str],
    sidecar_names: Sequence[str] = (),
    *,
    sizes: Sequence[int | None] | None = None,
    min_video_bytes: int = 0,
) -> str | None:
    """Return the directory 番号 when videos form a contiguous letter-volume set.

    Requires:
    * directory basename is itself a valid catalogue code (not merely containing one)
    * ≥2 eligible videos share one exact stem prefix + letters A,B,… with no gaps/dupes
    * each non-empty stem base is format-equivalent to the directory code (padding OK)
    * bare letters (``a.mp4`` / ``B.mkv``) are allowed
    * conflicting / per-part sidecars veto the whole group
    Undersized files (when ``min_video_bytes`` > 0) are ignored as trailers.
    """

    from ..normalize_code import is_format_equivalent

    directory_name = Path(directory).name.strip()
    if not directory_name:
        return None
    code = _directory_catalogue_code(directory_name)
    if not code:
        return None

    if sizes is not None and len(sizes) != len(video_names):
        raise ValueError("sizes must align with video_names")

    stem: str | None = None
    parts: dict[str, bool] = {}
    for index, raw_name in enumerate(video_names):
        size = sizes[index] if sizes is not None else None
        if min_video_bytes > 0 and size is not None and size < min_video_bytes:
            continue
        name = Path(raw_name).name
        suffix = Path(name).suffix.casefold()
        file_stem = Path(name).stem if suffix in MEDIA_EXTENSIONS or suffix == "" else name
        volume = parse_letter_volume(file_stem)
        if volume is None:
            return None
        if volume.base and not is_format_equivalent(volume.base, code):
            return None
        if volume.letter in parts:
            return None
        if stem is None:
            stem = volume.prefix
        elif volume.prefix != stem:
            return None
        parts[volume.letter] = True

    if len(parts) < 2:
        return None
    for offset in range(len(parts)):
        expected = chr(ord("A") + offset)
        if expected not in parts:
            return None

    for sidecar in sidecar_names:
        if _sidecar_conflicts_volume_merge(code, sidecar):
            return None
    return code


def _sidecar_conflicts_volume_merge(directory_code: str, sidecar_name: str) -> bool:
    from ..identity import extract_code
    from ..normalize_code import is_format_equivalent

    stem = Path(sidecar_name).stem.strip()
    if not stem or stem.casefold() in _GENERIC_SIDECAR_STEMS:
        return False
    volume = parse_letter_volume(stem)
    if volume is not None and volume.base and is_format_equivalent(volume.base, directory_code):
        # Per-part sidecar (e.g. FJIN-106A.nfo) outweighs the directory convention.
        return True
    other, _family = extract_code(stem)
    return bool(other and not is_format_equivalent(other, directory_code))


def volume_merge_identity_blocks(directory_code: str, existing_code: str | None, *, confirmed: bool) -> bool:
    """True when a confirmed manual/scraped identity vetoes directory volume merge."""

    from ..normalize_code import is_format_equivalent

    if not confirmed or not existing_code:
        return False
    return not is_format_equivalent(existing_code, directory_code)


def _sidecar_part(stem: str) -> tuple[str, int] | None:
    match = _EXPLICIT_PART.search(stem)
    if match and match.start() and len(match["number"]) <= 4:
        return stem[: match.start()], int(match["number"])
    return None


def _explicit_stack(names: Sequence[str]) -> bool:
    base: str | None = None
    numbers: set[int] = set()
    for name in names:
        part = _sidecar_part(Path(name).stem)
        if part is None:
            return False
        prefix = _fold_name(part[0])
        if base is not None and prefix != base:
            return False
        base = prefix
        numbers.add(part[1])
    return numbers == set(range(1, len(names) + 1))


SIDECAR_EXTENSIONS = frozenset({".nfo", ".txt", ".jpg", ".jpeg", ".png", ".webp", ".gif"})


@dataclass(frozen=True, slots=True)
class SidecarDirectory:
    """Ownership snapshot for one enumeration; media symlinks reserve their filenames."""

    complete: bool = False
    shared: bool = False
    volume_code: str | None = None
    letter_stack: str | None = None
    duplicate_stems: frozenset[str] = frozenset()
    filenames: Mapping[str, str | None] = field(default_factory=dict)

    @classmethod
    def from_names(
        cls,
        directory: Path,
        media: Sequence[str],
        sidecars: Sequence[str],
        *,
        linked_media: bool = False,
    ) -> "SidecarDirectory":
        filenames: dict[str, str | None] = {}
        for name in sidecars:
            key = _fold_name(name)
            if filenames.setdefault(key, name) != name:
                filenames[key] = None
        if len(media) <= 1:
            return cls(complete=True, shared=not linked_media, filenames=filenames)
        metadata = [name for name in sidecars if name.casefold().endswith((".nfo", ".txt"))]
        volume_code = None if linked_media else directory_volume_merge_code(directory, media, metadata)
        # Preserve the filename convention in generic folders without granting
        # permission to import shared artwork or NFOs from them.
        letter_stack = None
        if not linked_media and not volume_code and not _directory_catalogue_code(directory.name):
            first = parse_letter_volume(Path(media[0]).stem)
            if first and first.base:
                letter_stack = directory_volume_merge_code(first.base, media, metadata)
        counts = Counter(_fold_name(Path(name).stem) for name in media)
        return cls(
            complete=True,
            shared=volume_code is not None or (not linked_media and _explicit_stack(media)),
            volume_code=volume_code,
            letter_stack=letter_stack,
            filenames=filenames,
            duplicate_stems=frozenset(stem for stem, count in counts.items() if count > 1),
        )

    @classmethod
    def inspect(cls, directory: Path) -> "SidecarDirectory":
        media: list[str] = []
        sidecars: list[str] = []
        linked_media = False
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    suffix = Path(entry.name).suffix.casefold()
                    if suffix in MEDIA_EXTENSIONS and (
                        entry.is_symlink() or entry.is_file(follow_symlinks=False)
                    ):
                        media.append(entry.name)
                        linked_media |= entry.is_symlink()
                    elif suffix in SIDECAR_EXTENSIONS and entry.is_file():
                        sidecars.append(entry.name)
        except OSError:
            return cls()
        return cls.from_names(directory, media, sidecars, linked_media=linked_media)

    def first_file(self, directory: Path, candidates: Iterable[str]) -> Path | None:
        """Use the spelling on disk. An ambiguous specific name vetoes generic fallbacks."""
        for name in candidates:
            key = _fold_name(name)
            if key not in self.filenames:
                continue
            actual = self.filenames[key]
            if actual is None:
                return None
            path = directory / actual
            if path.is_file():
                return path
        return None

    def owns_stem(self, stem: str) -> bool:
        key = _fold_name(stem)
        return self.complete and key not in self.duplicate_stems and (self.shared or key != "movie")

    def part_stem(self, stem: str) -> str | None:
        if not self.shared:
            return None
        if part := _sidecar_part(stem):
            return part[0]
        # Existing single-title folders may use these older part suffixes.
        if stem.casefold().endswith(("_1", "_2", "-a", "-b")):
            return stem[:-2] or None
        return None
