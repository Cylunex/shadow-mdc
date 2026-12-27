import hashlib
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from xml.etree.ElementTree import (
    Element,
    ParseError,
    SubElement,
    TreeBuilder,
    XMLParser,
    fromstring,
    indent,
    tostring,
)

from ..db.models import ExternalIdentity, MediaAsset, Work
from ..domain import MediaTechnicalInfo, NfoActorCredit, NfoDetails
from ..enums import IdentityKind
from .nfo_import import NFO_COUNTRIES, WORK_TO_EMBY_LOCK, read_movie_element, safe_actor_thumb

_XML10_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _sanitize_xml_tree(root: Element) -> None:
    """Strip characters forbidden by XML 1.0 so Emby/Kodi and round-trip merges never fail."""
    for elem in root.iter():
        if elem.text:
            elem.text = _XML10_INVALID.sub("", elem.text)
        if elem.tail:
            elem.tail = _XML10_INVALID.sub("", elem.tail)
        if elem.attrib:
            for key, value in list(elem.attrib.items()):
                if value:
                    elem.attrib[key] = _XML10_INVALID.sub("", value)


def build_nfo(
    work: Work,
    identities: list[ExternalIdentity],
    asset: MediaAsset | None = None,
    *,
    local_artwork: Mapping[str, str] | None = None,
    series_names: tuple[str, ...] | None = None,
) -> str:
    """Build a Kodi/Emby movie.nfo.

    Artwork thumb/fanart entries reference **local sibling files** only
    (``poster.jpg`` / ``fanart.jpg`` next to the NFO/STRM). Remote http(s)
    URLs are never written — Emby should use the copied local images.
    """
    movie = Element("movie")
    title = _display_title(work.title, work.primary_code)
    SubElement(movie, "title").text = title
    if work.original_title:
        SubElement(movie, "originaltitle").text = work.original_title
    if work.primary_code:
        SubElement(movie, "id").text = work.primary_code
    if work.plot:
        SubElement(movie, "plot").text = work.plot
    if work.release_date:
        SubElement(movie, "premiered").text = work.release_date.isoformat()
        SubElement(movie, "year").text = str(work.release_date.year)
    media_info = _media_info(asset)
    actual_runtime = media_info.duration_seconds or work.runtime_seconds
    if actual_runtime:
        SubElement(movie, "runtime").text = str(round(actual_runtime / 60))
    SubElement(movie, "mpaa").text = "NC-17"
    if work.studio:
        SubElement(movie, "studio").text = work.studio
    label = getattr(work, "label", None)
    if label:
        SubElement(movie, "label").text = label
    if getattr(work, "rating_value", None) is not None and work.rating_max:
        rating = SubElement(
            SubElement(movie, "ratings"),
            "rating",
            {"name": work.rating_source or "default", "max": str(work.rating_max), "default": "true"},
        )
        _element(rating, "value", work.rating_value)
        _element(rating, "votes", work.rating_count)
    if work.category and work.category != "Other":
        SubElement(movie, "country").text = NFO_COUNTRIES.get(work.category, work.category)
    details = NfoDetails.model_validate(getattr(work, "nfo_details", None) or {})
    _append_series_and_cast(movie, work, details, series_names)
    for director in work.directors:
        SubElement(movie, "director").text = director
    for tag in _nfo_tags(work):
        SubElement(movie, "tag").text = tag
        SubElement(movie, "genre").text = tag
    if work.primary_code:
        unique = SubElement(movie, "uniqueid", {"type": "num", "default": "true"})
        unique.text = work.primary_code
    exported: set[str] = set()
    for identity in identities:
        if identity.kind == IdentityKind.SOURCE_URL or (
            identity.provider == "global" and identity.value == work.primary_code
        ):
            continue
        exported.add(identity.provider.casefold())
        SubElement(movie, "uniqueid", {"type": identity.provider}).text = identity.value
    # Imported provider IDs are sidecar metadata, not verified repository identities.
    for provider, value in details.provider_ids.items():
        if provider not in exported:
            SubElement(movie, "uniqueid", {"type": provider}).text = value
    locks = sorted(set(getattr(work, "field_locks", None) or []))
    if locks:
        # Round-trip manual markers: ours for re-import, Emby's so its own refresh keeps them too.
        SubElement(movie, "shadowmdc_locks").text = ",".join(locks)
        emby = [WORK_TO_EMBY_LOCK[name] for name in locks if name in WORK_TO_EMBY_LOCK]
        if emby:
            SubElement(movie, "lockedfields").text = "|".join(emby)
    poster_ref, fanart_ref = _nfo_local_artwork_refs(work, local_artwork)
    if poster_ref:
        SubElement(movie, "thumb", {"aspect": "poster"}).text = poster_ref
    if fanart_ref:
        fanart = SubElement(movie, "fanart")
        SubElement(fanart, "thumb").text = fanart_ref
    _append_file_info(movie, media_info)
    _sanitize_xml_tree(movie)
    indent(movie, space="  ")
    body = tostring(movie, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n' + body + "\n"


def _append_series_and_cast(
    movie: Element,
    work: Work,
    details: NfoDetails,
    series_names: tuple[str, ...] | None,
) -> None:
    def fold(value: str) -> str:
        return unicodedata.normalize("NFKC", value).casefold().strip()

    imported = details.series
    if series_names is None:
        series_names = imported
    canonical = {fold(name): name for name in series_names}
    ordered: dict[str, str] = {}
    if work.series:
        ordered[fold(work.series)] = canonical.get(fold(work.series), work.series)
    ordered.update((key, canonical[key]) for name in imported if (key := fold(name)) in canonical)
    ordered.update(canonical)
    if ordered:
        main, *additional = ordered.values()
        SubElement(movie, "set").text = main
        if additional:
            extension = SubElement(movie, "shadowmdc_series")
            for name in additional:
                SubElement(extension, "name").text = name

    credited: dict[str, list[NfoActorCredit]] = {}
    for recorded in details.cast:
        credited.setdefault(fold(recorded.name), []).append(recorded)
    for name in work.actors:
        for credit in credited.get(fold(name)) or (None,):
            actor = SubElement(movie, "actor")
            SubElement(actor, "name").text = name
            if credit is not None:
                _element(actor, "role", credit.role)
                _element(actor, "order", credit.order)
                _element(actor, "thumb", safe_actor_thumb(credit.thumb))


def _nfo_field_digest(nodes: list[Element]) -> str:
    # Root indentation is unrelated to the field value.
    serialized = []
    for node in nodes:
        raw = tostring(node, encoding="unicode")
        serialized.append(raw.rstrip())
    return hashlib.sha256("\0".join(serialized).encode()).hexdigest()


def nfo_export_fields(content: str) -> dict[str, str]:
    root = fromstring(content)
    return {tag: _nfo_field_digest(root.findall(tag)) for tag in sorted({node.tag for node in root})}


def merge_export_nfo(
    current: bytes | None,
    desired: str,
    baseline: Mapping[str, str],
) -> tuple[str, dict[str, str]] | None:
    """Merge owned XML fields and keep external edits, including cleared fields."""
    proposed = nfo_export_fields(desired)
    if current is None:
        return desired, proposed
    try:
        parser = XMLParser(target=TreeBuilder(insert_comments=True, insert_pis=True))
        existing = fromstring(current, parser=parser)
        incoming = fromstring(desired)
    except ParseError:
        return None
    if existing.tag != "movie" or incoming.tag != "movie":
        return None
    result: dict[str, str] = {}
    changed = False
    empty = _nfo_field_digest([])
    for tag in sorted(set(proposed) | {key for key in baseline if not key.startswith("manual_")}):
        nodes = existing.findall(tag)
        actual = _nfo_field_digest(nodes)
        target = proposed.get(tag, empty)
        was = baseline.get(tag, empty)
        if f"manual_{tag}" in baseline or actual not in (was, target):
            result[f"manual_{tag}"] = actual
            result[tag] = was
            continue
        if target != empty:
            result[tag] = target
        if actual == target:
            continue
        index = list(existing).index(nodes[0]) if nodes else len(existing)
        for node in nodes:
            existing.remove(node)
        for node in incoming.findall(tag):
            existing.insert(index, node)
            index += 1
        changed = True
    if not changed:
        try:
            return current.decode("utf-8"), result
        except UnicodeError:
            return None
    indent(existing, space="  ")
    output = tostring(existing, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n' + output + "\n", result


def _nfo_local_artwork_refs(
    work: Work,
    local_artwork: Mapping[str, str] | None,
) -> tuple[str | None, str | None]:
    """Return (poster, fanart) relative filenames for NFO — never remote URLs.

    Prefer explicit ``local_artwork`` (kind → filename written beside the NFO).
    Else derive conventional ``poster.*`` / ``fanart.*`` names from cached
    ``local_path`` entries that exist on disk. Remote ``url`` values are ignored.
    """

    # An explicit empty mapping means no artwork was published.
    if local_artwork is not None:
        return (
            _nonempty(local_artwork.get("poster") or local_artwork.get("fanart")),
            _nonempty(local_artwork.get("fanart") or local_artwork.get("poster")),
        )

    poster: str | None = None
    fanart: str | None = None
    for item in work.artwork or []:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("local_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        path = Path(raw_path)
        if not path.is_file():
            continue
        kind = str(item.get("kind", "thumb")).casefold()
        # Export/organize always rename to poster.* / fanart.*; mirror that here
        # so NFO paths match siblings even when the cache file is poster.jpg.
        extension = path.suffix if path.suffix else ".jpg"
        if extension.casefold() in {".jpeg"}:
            extension = ".jpg"
        if kind in {"fanart", "background", "backdrop"}:
            fanart = fanart or f"fanart{extension.casefold()}"
        elif kind != "sample":
            poster = poster or f"poster{extension.casefold()}"
    poster = poster or fanart
    fanart = fanart or poster
    return poster, fanart


def _nonempty(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _media_info(asset: MediaAsset | None) -> MediaTechnicalInfo:
    if asset is None:
        return MediaTechnicalInfo()
    return MediaTechnicalInfo.model_validate(asset.media_info or {})


def _append_file_info(movie: Element, info: MediaTechnicalInfo) -> None:
    if not any(
        (
            info.video_codec,
            info.audio_codec,
            info.width,
            info.height,
            info.frame_rate,
            info.overall_bitrate,
        )
    ):
        return
    file_info = SubElement(movie, "fileinfo")
    details = SubElement(file_info, "streamdetails")
    if any((info.video_codec, info.width, info.height, info.frame_rate, info.video_bitrate)):
        video = SubElement(details, "video")
        _element(video, "codec", info.video_codec)
        _element(video, "width", info.width)
        _element(video, "height", info.height)
        _element(video, "aspect", _aspect_ratio(info.width, info.height))
        _element(video, "framerate", _decimal(info.frame_rate))
        _element(video, "bitrate", info.video_bitrate)
        _element(video, "bitdepth", info.bit_depth)
        _element(video, "hdrtype", info.hdr_format)
    if any((info.audio_codec, info.audio_channels, info.audio_sample_rate, info.audio_bitrate)):
        audio = SubElement(details, "audio")
        _element(audio, "codec", info.audio_codec)
        _element(audio, "channels", info.audio_channels)
        _element(audio, "samplingrate", info.audio_sample_rate)
        _element(audio, "bitrate", info.audio_bitrate)


def _element(parent: Element, name: str, value: object | None) -> None:
    if value not in {None, ""}:
        SubElement(parent, name).text = str(value)


def _aspect_ratio(width: int | None, height: int | None) -> str | None:
    if not width or not height:
        return None
    return f"{width / height:.3f}".rstrip("0").rstrip(".")


def _decimal(value: float | None) -> str | None:
    return f"{value:.3f}".rstrip("0").rstrip(".") if value is not None else None


def _display_title(title: str, code: str | None) -> str:
    cleaned = title.strip()
    if not code:
        return cleaned
    normalized_code = "".join(character for character in code.casefold() if character.isalnum())
    normalized_title = "".join(character for character in cleaned.casefold() if character.isalnum())
    return cleaned if normalized_title.startswith(normalized_code) else f"{code} {cleaned}"


def _nfo_tags(work: Work) -> tuple[str, ...]:
    values: list[str] = []
    if work.category == "Japan":
        code = (work.primary_code or "").upper()
        text = " ".join((work.title, *work.tags)).casefold()
        if code.startswith("FC2-"):
            values.extend(("JAV", "FC2", "无码"))
        elif any(
            marker in text or code.startswith(marker.upper())
            for marker in ("无码", "無碼", "uncensored", "heyzo", "1pondo", "carib", "10musume")
        ):
            values.extend(("JAV", "无码"))
        else:
            values.extend(("JAV", "有码"))
    elif work.category == "China":
        values.append("国产")
    elif work.category == "Korea":
        values.append("韩国")
    elif work.category == "Europe":
        values.append("欧美")
    values.extend(work.tags)
    return tuple(dict.fromkeys(value.strip() for value in values if value.strip()))


def write_nfo(path: str | Path, content: str) -> None:
    """Atomically publish NFO (same-dir temp + rename; preserve prior file)."""

    from .atomicfile import write_text as atomic_write_text

    atomic_write_text(Path(path), content)


def parse_nfo(path: str | Path) -> dict[str, object]:
    """Parse a Kodi/Emby-style movie.nfo into a flat field dict for reverse import."""

    root = read_movie_element(Path(path), allow_wrapper=True)

    def text_of(tag: str) -> str | None:
        node = root.find(tag)
        if node is None or node.text is None:
            return None
        value = node.text.strip()
        return value or None

    actors: list[str] = []
    for actor in root.findall("actor"):
        name = actor.findtext("name")
        if name and name.strip():
            actors.append(name.strip())
    tags = [node.text.strip() for node in root.findall("tag") if node.text and node.text.strip()]
    genres = [node.text.strip() for node in root.findall("genre") if node.text and node.text.strip()]
    return {
        "title": text_of("title"),
        "original_title": text_of("originaltitle"),
        "plot": text_of("plot"),
        "studio": text_of("studio"),
        "label": text_of("label"),
        "series": text_of("set") or text_of("series"),
        "premiered": text_of("premiered") or text_of("releasedate"),
        "runtime": text_of("runtime"),
        "code": text_of("num") or text_of("id"),
        "actors": actors,
        "tags": list(dict.fromkeys([*tags, *genres])),
    }
