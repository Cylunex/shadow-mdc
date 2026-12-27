"""Structural checks for SRT downloads and local SRT/WebVTT playback."""

import html
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

_MAX_BYTES = 8 * 1024 * 1024
_TIME = r"([0-9]{1,3}):([0-5][0-9]):([0-5][0-9])[,.]([0-9]{3})"
_TIMING = re.compile(rf"^{_TIME}\s+-->\s+{_TIME}(?:\s+.*)?$")
_HTML = re.compile(r"<!doctype\s+html|<html\b|<body\b|<script\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SrtTiming:
    cues: int
    end_seconds: float


def validate_srt(payload: bytes) -> str | None:
    result = inspect_srt(payload)
    return result if isinstance(result, str) else None


def inspect_srt(payload: bytes) -> SrtTiming | str:
    """Read cue timing or return a diagnostic for structurally invalid SRT."""
    return _parse_srt(payload, None)


def _parse_srt(payload: bytes, rendered: list[str] | None) -> SrtTiming | str:
    if len(payload) > _MAX_BYTES:
        return "srt payload exceeds 8 MiB"
    text = _decode_srt(payload)
    if text is None or "\x00" in text:
        return "srt payload cannot be decoded"
    if _HTML.search(text):
        return "srt payload contains an HTML page"
    previous_start = -1
    last_end = 0
    cues = 0
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip()):
        lines = block.strip().splitlines()
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        if not lines:
            return "srt cue has no timing"
        match = _TIMING.fullmatch(lines[0].strip())
        if match is None or len(lines) < 2 or not "".join(lines[1:]).strip():
            return "srt cue has invalid timing or empty text"
        values = [int(value) for value in match.groups()]
        start = ((values[0] * 60 + values[1]) * 60 + values[2]) * 1000 + values[3]
        end = ((values[4] * 60 + values[5]) * 60 + values[6]) * 1000 + values[7]
        if end <= start or start < previous_start:
            return "srt cue has reversed or unordered timing"
        if rendered is not None:
            h1, m1, s1, ms1, h2, m2, s2, ms2 = match.groups()
            timing = f"{h1.zfill(2)}:{m1}:{s1}.{ms1} --> {h2.zfill(2)}:{m2}:{s2}.{ms2}"
            body = "\n".join(html.escape(line, quote=False) for line in lines[1:])
            rendered.append(timing + "\n" + body)
        previous_start = start
        last_end = max(last_end, end)
        cues += 1
    return SrtTiming(cues, last_end / 1000) if cues else "srt payload has no cues"


def _decode_srt(payload: bytes) -> str | None:
    encodings = (
        ("utf-16",) if payload.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030", "big5")
    )
    for encoding in encodings:
        try:
            return payload.decode(encoding)
        except UnicodeError:
            continue
    return None


def srt_to_webvtt(payload: bytes) -> str:
    rendered: list[str] = []
    result = _parse_srt(payload, rendered)
    if isinstance(result, str):
        raise ValueError(result)
    return "WEBVTT\n\n" + "\n\n".join(rendered) + "\n"


_VTT_TIME = r"(?:(\d{2,}):)?([0-5][0-9]):([0-5][0-9])\.([0-9]{3})"
_VTT_TIMING = re.compile(rf"{_VTT_TIME}[ \t]+-->[ \t]+{_VTT_TIME}(?:[ \t]+.*)?")


@dataclass(frozen=True, slots=True)
class SubtitleCue:
    start_ms: int
    end_ms: int
    text: str


def webvtt_cues(text: str) -> Iterator[SubtitleCue]:
    """Read cue boundaries, ignoring style blocks, identifiers and inline VTT tags."""
    blocks = re.split(r"\n[ \t]*\n", text.strip())
    if (
        not re.fullmatch(r"WEBVTT(?:[ \t].*)?", blocks[0])
        or "-->" in blocks[0]
        or "\x00" in text
        or _HTML.search(text)
    ):
        raise ValueError("invalid WebVTT header or content")
    previous = -1
    for block in blocks[1:]:
        lines = block.strip().splitlines()
        if not lines or re.match(r"NOTE(?:[ \t]|$)", lines[0]) or lines[0] in {"STYLE", "REGION"}:
            continue
        index = 0 if "-->" in lines[0] else 1
        if len(lines) <= index + 1 or not (match := _VTT_TIMING.fullmatch(lines[index].strip())):
            raise ValueError("invalid WebVTT cue")
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(value) for value in match.groups("0"))
        start = ((h1 * 60 + m1) * 60 + s1) * 1000 + ms1
        end = ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
        if start < previous or start >= end:
            raise ValueError("invalid WebVTT cue order")
        previous = start
        body = " ".join(lines[index + 1 :])
        yield SubtitleCue(start, end, html.unescape(re.sub(r"<[^<>\n]*>", "", body)))
    if previous < 0:
        raise ValueError("no WebVTT cues")


def checked_webvtt(payload: bytes) -> str:
    """Check cue boundaries while preserving the original playback text."""
    text = payload.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    for _ in webvtt_cues(text):
        pass
    return text


def read_webvtt(path: Path) -> str:
    """Bound local track reads independently of the file size at discovery."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("not a local subtitle file")
    with path.open("rb") as stream:
        payload = stream.read(_MAX_BYTES + 1)
    if len(payload) > _MAX_BYTES:
        raise ValueError("subtitle exceeds 8 MiB")
    if path.suffix.casefold() == ".vtt":
        return checked_webvtt(payload)
    return srt_to_webvtt(payload)
