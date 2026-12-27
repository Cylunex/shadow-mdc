import asyncio
import hashlib
import ipaddress
import json
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageChops, ImageOps, ImageStat
from pydantic import BaseModel, ConfigDict

from ..db.models import Work
from . import directory_index

_CONTENT_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _path_is_file(path: Path) -> bool:
    """``path.is_file()`` answered from the cached directory listing."""

    return directory_index.has_file(path.parent, path.name)


class ArtworkDownloadResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    work_id: str
    downloaded: int
    cached: int
    failed: int
    errors: tuple[str, ...]


_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
# Cap any server-requested wait so a CDN Retry-After cannot stall an export.
_MAX_RETRY_WAIT_SECONDS = 5.0


def _is_retryable_fetch_error(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS
    return isinstance(exc, httpx.TransportError)


def _retry_wait(exc: BaseException, attempt: int) -> float:
    if isinstance(exc, httpx.HTTPStatusError):
        raw = str(exc.response.headers.get("Retry-After") or "")
        if raw:
            try:
                wait: float = float(raw)
                return min(_MAX_RETRY_WAIT_SECONDS, max(0.0, wait))
            except ValueError:
                pass
    backoff: float = 0.5 * (2.0**attempt)
    return min(_MAX_RETRY_WAIT_SECONDS, backoff)


class ArtworkStore:
    def __init__(
        self,
        root: Path,
        client: httpx.AsyncClient | None,
        *,
        max_bytes: int,
        timeout: float | None = None,
        retries: int = 0,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ):
        """``timeout`` / ``retries`` opt into the short, bounded media-fetch path.

        Small CDN images (poster / fanart before a STRM export) use a per-request
        timeout and retry only transient failures (transport errors, 408/429/5xx)
        a bounded number of times; they never share a pan API rate gate.
        """

        self._root = root
        self._client = client
        self._max_bytes = max_bytes
        self._timeout = timeout
        self._retries = max(0, int(retries))
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep

    async def acquire(self, work: Work) -> tuple[ArtworkDownloadResult, dict[str, str]]:
        work_root = self._root / work.id
        work_root.mkdir(parents=True, exist_ok=True)
        jacket_url = _dmm_jacket_url(work)
        jacket_path = next(
            (
                Path(raw)
                for item in work.artwork
                if jacket_url
                and item.get("url") == jacket_url
                and isinstance(raw := item.get("local_path"), str)
            ),
            None,
        )
        local_paths = self.adopt_cached(work)
        downloaded = 0
        cached = len(local_paths)
        failed = 0
        errors: list[str] = []
        for item in work.artwork:
            url = item.get("url")
            if not isinstance(url, str) or url in local_paths:
                continue
            try:
                kind = _artwork_kind(str(item.get("kind", "thumb")))
                local_path = item.get("local_path")
                existing = Path(local_path) if isinstance(local_path, str) else None
                path, was_cached = await self._acquire_url(
                    work_root,
                    kind,
                    url,
                    existing=existing,
                )
                local_paths[url] = str(path)
                if url == jacket_url and not was_cached:
                    jacket_path = path
                if kind != "sample":
                    ensure_list_thumbnail(work_root, path)
                cached += int(was_cached)
                downloaded += int(not was_cached)
            except (ValueError, OSError, httpx.HTTPError) as exc:
                failed += 1
                if len(errors) < 20:
                    errors.append(f"{url}: {type(exc).__name__}: {exc}")
        if directory_index.file_with_stem(work_root, "fanart") is not None:
            await asyncio.to_thread(_derive_package_portrait, work, work_root, jacket_url, jacket_path)
        return (
            ArtworkDownloadResult(
                work_id=work.id,
                downloaded=downloaded,
                cached=cached,
                failed=failed,
                errors=tuple(errors),
            ),
            local_paths,
        )

    def adopt_cached(self, work: Work) -> dict[str, str]:
        """Copy legacy cached files into the stable per-work artwork directory."""

        adopted: dict[str, str] = {}
        work_root = self._root / work.id
        for item in work.artwork:
            url = item.get("url")
            local_path = item.get("local_path")
            if not isinstance(url, str) or not isinstance(local_path, str):
                continue
            existing = Path(local_path)
            if not existing.is_file():
                continue
            kind = _artwork_kind(str(item.get("kind", "thumb")))
            if kind == "sample":
                samples_root = work_root / "samples"
                samples_root.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256(url.encode()).hexdigest()[:12]
                cached = samples_root / f"sample_{digest}{_safe_extension(existing.suffix)}"
                if existing.resolve() != cached.resolve():
                    shutil.copy2(existing, cached)
                    directory_index.invalidate(samples_root)
                adopted[url] = str(cached)
                continue
            sampled = directory_index.file_with_stem(work_root, kind)
            if sampled is None:
                work_root.mkdir(parents=True, exist_ok=True)
                cached = work_root / f"{kind}{_safe_extension(existing.suffix)}"
                if existing.resolve() != cached.resolve():
                    shutil.copy2(existing, cached)
                    directory_index.invalidate(work_root)
            else:
                cached = sampled
            adopted[url] = str(cached)
        return adopted

    async def _acquire_url(
        self,
        work_root: Path,
        kind: str,
        url: str,
        *,
        existing: Path | None,
    ) -> tuple[Path, bool]:
        _validate_remote_url(url)
        attempt = 0
        while True:
            try:
                if kind == "sample":
                    return await self._acquire_sample(work_root, url, existing=existing)
                return await self._acquire_image(work_root, kind, url, existing=existing)
            except (httpx.HTTPError, OSError) as exc:
                if attempt >= self._retries or not _is_retryable_fetch_error(exc):
                    raise
                await self._sleep(_retry_wait(exc, attempt))
                attempt += 1

    def _stream(self, url: str) -> AbstractAsyncContextManager[httpx.Response]:
        assert self._client is not None
        if self._timeout is not None:
            return self._client.stream("GET", url, timeout=self._timeout)
        return self._client.stream("GET", url)

    async def _acquire_image(
        self,
        work_root: Path,
        kind: str,
        url: str,
        *,
        existing: Path | None,
    ) -> tuple[Path, bool]:

        cached = directory_index.file_with_stem(work_root, kind)
        if cached is not None:
            return cached, True
        if existing is not None and existing.is_file():
            extension = _safe_extension(existing.suffix)
            destination = work_root / f"{kind}{extension}"
            if existing.resolve() != destination.resolve():
                shutil.copy2(existing, destination)
                directory_index.invalidate(work_root)
            return destination, True

        if self._client is None:
            raise RuntimeError("artwork download client is unavailable")
        upgraded = dmm_awsimgsrc_url(url)
        if upgraded is not None:
            try:
                return await self._download_image(work_root, kind, upgraded), False
            except (httpx.HTTPError, ValueError):
                pass  # not mirrored (404), unreachable, or a placeholder: keep the original CDN url
        return await self._download_image(work_root, kind, url), False

    async def _download_image(self, work_root: Path, kind: str, url: str) -> Path:
        async with self._stream(url) as response:
            response.raise_for_status()
            _validate_remote_url(str(response.url))
            if _is_dmm_placeholder(str(response.url)):
                raise ValueError("artwork is a DMM now_printing placeholder")
            content_type = response.headers.get("content-type", "").split(";", 1)[0].casefold()
            downloaded_extension = _CONTENT_EXTENSIONS.get(content_type)
            if downloaded_extension is None:
                raise ValueError(f"unsupported artwork content type: {content_type or 'missing'}")
            declared = response.headers.get("content-length")
            if declared and int(declared) > self._max_bytes:
                raise ValueError("artwork exceeds configured size limit")
            destination = work_root / f"{kind}{downloaded_extension}"
            digest = hashlib.sha256(url.encode()).hexdigest()[:12]
            descriptor, temporary = tempfile.mkstemp(
                prefix=f"{kind}.{digest}.",
                suffix=".tmp",
                dir=work_root,
            )
            size = 0
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self._max_bytes:
                            raise ValueError("artwork exceeds configured size limit")
                        stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
                directory_index.invalidate(work_root)
            except Exception:
                Path(temporary).unlink(missing_ok=True)
                raise
        return destination

    async def _acquire_sample(
        self,
        work_root: Path,
        url: str,
        *,
        existing: Path | None,
    ) -> tuple[Path, bool]:
        samples_root = work_root / "samples"
        samples_root.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(url.encode()).hexdigest()[:12]
        cached = directory_index.file_with_stem(samples_root, f"sample_{digest}")
        if cached is not None:
            return cached, True
        if existing is not None and existing.is_file():
            extension = _safe_extension(existing.suffix)
            destination = samples_root / f"sample_{digest}{extension}"
            if existing.resolve() != destination.resolve():
                shutil.copy2(existing, destination)
                directory_index.invalidate(samples_root)
            return destination, True

        if self._client is None:
            raise RuntimeError("artwork download client is unavailable")
        async with self._stream(url) as response:
            response.raise_for_status()
            _validate_remote_url(str(response.url))
            content_type = response.headers.get("content-type", "").split(";", 1)[0].casefold()
            downloaded_extension = _CONTENT_EXTENSIONS.get(content_type)
            if downloaded_extension is None:
                raise ValueError(f"unsupported artwork content type: {content_type or 'missing'}")
            declared = response.headers.get("content-length")
            if declared and int(declared) > self._max_bytes:
                raise ValueError("artwork exceeds configured size limit")
            destination = samples_root / f"sample_{digest}{downloaded_extension}"
            descriptor, temporary = tempfile.mkstemp(
                prefix=f"sample.{digest}.",
                suffix=".tmp",
                dir=samples_root,
            )
            size = 0
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self._max_bytes:
                            raise ValueError("artwork exceeds configured size limit")
                        stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
                directory_index.invalidate(samples_root)
            except Exception:
                Path(temporary).unlink(missing_ok=True)
                raise
        return destination, False


_DMM_PICS_PATH = re.compile(r"^/(digital/video|digital/amateur|mono/movie/adult)/([^/]+)/([^/]+\.jpg)$")


def dmm_awsimgsrc_url(url: str) -> str | None:
    """Map a ``pics.dmm.co.jp`` cover to its full-size ``awsimgsrc.dmm.com`` mirror.

    The awsimgsrc origin serves the uncompressed jacket (often 4-5x the bytes of the
    pics CDN copy). Port of javinizer-go ``scraper/dmm`` awsimgsrc upgrade (MIT).
    Returns ``None`` for anything that is not a DMM jacket/sample path.
    """

    parts = urlsplit(url)
    if parts.hostname != "pics.dmm.co.jp":
        return None
    matched = _DMM_PICS_PATH.match(parts.path)
    if matched is None:
        return None
    section, content_id, filename = matched.groups()
    mirror = {
        "digital/video": "digital/video",
        "digital/amateur": "digital/amateur",
        "mono/movie/adult": "mono/movie",
    }[section]
    return f"https://awsimgsrc.dmm.com/dig/{mirror}/{content_id}/{filename}"


def _is_dmm_placeholder(url: str) -> bool:
    return "now_printing" in url.casefold()


def _artwork_kind(value: str) -> str:
    lowered = value.casefold()
    if lowered in {"fanart", "background", "backdrop"}:
        return "fanart"
    if lowered == "sample":
        return "sample"
    return "poster"


def _safe_extension(value: str) -> str:
    normalized = value.casefold()
    return normalized if normalized in {".jpg", ".jpeg", ".png", ".webp", ".gif"} else ".jpg"


def _validate_remote_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("artwork URL must use HTTP or HTTPS")
    hostname = parsed.hostname.casefold().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".local"):
        raise ValueError("local artwork hosts are not allowed")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if not address.is_global:
        raise ValueError("private artwork addresses are not allowed")


LIST_THUMB_MAX_WIDTH = 480


def ensure_list_thumbnail(
    work_root: Path, source: Path, *, max_width: int = LIST_THUMB_MAX_WIDTH, refresh: bool = False
) -> Path | None:
    """Create data/artwork/<work>/thumb.jpg for faster works-grid rendering."""

    if not source.is_file():
        return None
    existing = directory_index.file_with_stem(work_root, "thumb")
    if existing is not None and (not refresh or existing.name != "thumb.jpg" or existing.is_symlink()):
        return existing
    try:
        with Image.open(source) as opened:
            image = opened.convert("RGB")
            width, height = image.size
            if width > max_width:
                ratio = max_width / float(width)
                image = image.resize((max_width, max(1, int(height * ratio))), Image.Resampling.LANCZOS)
            destination = work_root / "thumb.jpg"
            with tempfile.NamedTemporaryFile(dir=work_root, prefix=".thumb-", delete=False) as stream:
                temporary = Path(stream.name)
            try:
                image.save(temporary, format="JPEG", quality=85, optimize=True)
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
            directory_index.invalidate(work_root)
            return destination
    except OSError:
        return None


_FANART_KINDS = frozenset({"fanart", "background", "backdrop"})
_SAMPLE_KINDS = frozenset({"sample"})
_PACKAGE_PORTRAIT = "package-portrait"
_PACKAGE_RULE = 1


def _manual_poster(work: Work) -> bool:
    return "artwork" in (getattr(work, "field_locks", None) or []) or any(
        item.get("preferred") is True
        and str(item.get("kind", "poster")).casefold() not in _FANART_KINDS | _SAMPLE_KINDS
        for item in work.artwork
    )


def _original_revision(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_ino, stat.st_dev, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _dmm_jacket_url(work: Work) -> str | None:
    # ArtworkStore binds the first fanart to the cache's fanart stem.
    for item in work.artwork:
        url = item.get("url")
        if str(item.get("kind", "")).casefold() not in _FANART_KINDS or not isinstance(url, str):
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        match = _DMM_PICS_PATH.fullmatch(parts.path)
        if parts.hostname != "pics.dmm.co.jp" or match is None:
            return None
        _, content_id, filename = match.groups()
        return url if filename == f"{content_id}pl.jpg" else None
    return None


def package_portrait(work: Work, root: Path) -> Path | None:
    image = root / f"{_PACKAGE_PORTRAIT}.jpg"
    if not _path_is_file(image) or _manual_poster(work):
        return None
    try:
        data = json.loads((root / f"{_PACKAGE_PORTRAIT}.json").read_bytes())
        if data["rule"] != _PACKAGE_RULE or image.is_symlink() or _original_revision(image) != data["output"]:
            return None
        if data.get("fallback_url") and (
            data["fallback_url"] != _dmm_jacket_url(work) or directory_index.file_with_stem(root, "poster")
        ):
            return None
        for name, expected in data["inputs"].items():
            if Path(name).name != name or _original_revision(root / name) != expected:
                return None
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return None
    return image


def _derive_package_portrait(
    work: Work,
    root: Path,
    jacket_url: str | None,
    jacket_path: Path | None,
) -> None:
    if _manual_poster(work) or package_portrait(work, root):
        return
    reference = directory_index.file_with_stem(root, "poster")
    package = directory_index.file_with_stem(root, "fanart")
    if package is None or package.is_symlink() or (reference is not None and reference.is_symlink()):
        return
    fallback_url = jacket_url if reference is None else None
    if reference is None and (fallback_url is None or jacket_path != package):
        return
    inputs = (reference, package) if reference is not None else (package,)
    image_path = root / f"{_PACKAGE_PORTRAIT}.jpg"
    temporary = None
    try:
        revisions = {path.name: _original_revision(path) for path in inputs}
        with Image.open(package) as wide:
            artwork = ImageOps.exif_transpose(wide).convert("RGB")
        box = _reference_crop(reference, artwork) if reference is not None else _dmm_front_crop(artwork)
        if box is None:
            return
        with tempfile.NamedTemporaryFile(dir=root, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            artwork.crop(box).save(stream, format="JPEG", quality=92, optimize=True)
        with package.open("rb") as stream:
            signature = hashlib.file_digest(stream, "sha256").hexdigest()
        if revisions != {path.name: _original_revision(path) for path in inputs}:
            return
        os.replace(temporary, image_path)
        temporary = None
        metadata = {
            "rule": _PACKAGE_RULE,
            "inputs": revisions,
            "source_sha256": signature,
            "box": box,
            "output": _original_revision(image_path),
            "fallback_url": fallback_url,
        }
        with tempfile.NamedTemporaryFile(
            dir=root,
            suffix=".tmp",
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(metadata, stream)
        os.replace(temporary, root / f"{_PACKAGE_PORTRAIT}.json")
        directory_index.invalidate(root)
    except (ValueError, OSError, Image.DecompressionBombError):
        pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _reference_crop(reference: Path, artwork: Image.Image) -> tuple[int, int, int, int] | None:
    with Image.open(reference) as thumb:
        front = ImageOps.exif_transpose(thumb).convert("RGB")
    if not (
        0.5 <= front.width / front.height <= 0.85
        and 100 <= front.width < 360
        and artwork.width / artwork.height >= 1.25
        and artwork.height >= front.height * 1.5
    ):
        return None
    width = round(artwork.height * front.width / front.height)
    sample_size = (32, 48)
    standard = front.resize(sample_size, Image.Resampling.LANCZOS)
    if max(ImageStat.Stat(standard).stddev) < 12:
        return None
    ranked = []
    for left in (0, artwork.width - width):
        box = (left, 0, left + width, artwork.height)
        sample = artwork.crop(box).resize(sample_size, Image.Resampling.LANCZOS)
        error = sum(ImageStat.Stat(ImageChops.difference(standard, sample)).mean) / 3
        ranked.append((error, box))
    ranked.sort()
    (error, box), (other, _) = ranked
    return box if error <= 18 and other - error >= 12 else None


def _dmm_front_crop(artwork: Image.Image) -> tuple[int, int, int, int] | None:
    width, height = artwork.size
    if height < 450 or not 4 / 3 <= width / height <= 1.85:
        return None
    return (width - round(height * 2 / 3), 0, width, height)


def artwork_dir_for_work(work: Work, data_dir: Path | None = None) -> Path | None:
    """Resolve ``data/artwork/<work_id>`` without mistaking ``samples/`` for the root."""

    if data_dir is not None:
        return data_dir / "artwork" / work.id
    for item in work.artwork:
        local = item.get("local_path")
        if not isinstance(local, str) or not local:
            continue
        path = Path(local)
        if not directory_index.has_file(path.parent, path.name):
            continue
        candidate = path.parent.parent if path.parent.name == "samples" else path.parent
        if candidate.name == work.id:
            return candidate
    return None


def _stem_exists(root: Path, stem: str) -> bool:
    return _existing_stem(root, (stem,)) is not None


def _remote_cover_urls(work: Work, *, fanart_only: bool) -> list[str]:
    urls: list[str] = []
    for item in work.artwork:
        kind = str(item.get("kind", "thumb")).casefold()
        if kind in _SAMPLE_KINDS:
            continue
        is_fanart = kind in _FANART_KINDS
        if fanart_only and not is_fanart:
            continue
        if not fanart_only and is_fanart:
            continue
        url = item.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            urls.append(url)
    return urls


def _resolve_artwork_root(work: Work, data_dir: Path | None) -> Path | None:
    """``data/artwork/<work_id>`` only when it actually exists.

    The existence check is a single ``is_dir`` — cheap everywhere, and it keeps a
    freshly written cover visible on the very next request.
    """

    if data_dir is not None:
        candidate = data_dir / "artwork" / work.id
        return candidate if candidate.is_dir() else None
    return artwork_dir_for_work(work)


def _stem_candidate(
    snapshot: directory_index.DirectoryListing, order: tuple[str, ...]
) -> tuple[str, str] | None:
    for stem in order:
        if stem not in snapshot.stems:
            continue
        name = directory_index.name_with_stem(snapshot.files, stem)
        if name is not None:
            return stem, name
    return None


def _existing_stem(root: Path, order: tuple[str, ...]) -> str | None:
    """First ``order`` stem that exists in ``root``; the listing narrows the search.

    The listing answers "which stems exist" and the winner is confirmed with one
    ``is_file``. A snapshot that disagrees (file created or removed behind the
    cache) is refreshed once — that keeps a just-downloaded cover visible on the
    next request without paying a rescan for every work.
    """

    generation = directory_index.generation()
    snapshot = directory_index.listing(root)
    # A snapshot scanned inside this very call is authoritative; anything older
    # still gets one ``is_file`` confirmation so a deleted cover stops being served.
    just_scanned = snapshot.generation > generation
    candidate = _stem_candidate(snapshot, order)
    if candidate is not None and (just_scanned or (root / candidate[1]).is_file()):
        return candidate[0]
    snapshot = directory_index.refresh(root)
    candidate = _stem_candidate(snapshot, order)
    if candidate is not None and (root / candidate[1]).is_file():
        return candidate[0]
    return None


def resolve_work_display_image(
    work: Work,
    kind: str = "poster",
    *,
    data_dir: Path | None = None,
) -> str | None:
    """Browser-usable cover URL for list/detail cards.

    Prefer on-disk ``thumb`` / ``poster`` / ``fanart`` under ``data/artwork/<id>``.
    Cached **sample** frames must not count as a poster — that caused lists to emit
    ``/api/works/.../artwork/poster`` (404) when only samples/fanart/thumb existed.
    """

    return _work_display_image(work, kind, _resolve_artwork_root(work, data_dir))


def resolve_work_display_images(
    works: Iterable[Work], *, data_dir: Path, kind: str = "poster"
) -> dict[str, str | None]:
    """Bound paged reads to the requested works; retain one root scan for full exports."""
    root = data_dir / "artwork"
    unique: dict[str, Work] = {}
    for work in works:
        unique.setdefault(work.id, work)
    if not unique:
        return {}
    # A catalog page has at most 100 cards. Scanning the entire artwork tree's
    # top level for each page is costly on network filesystems. Reuse the same
    # per-work listing as the stem checks, without caching absent directories.
    if len(unique) <= 100:
        resolved: dict[str, str | None] = {}
        for key, work in unique.items():
            candidate = root / key
            direct_child = candidate.name == key and key not in ("", "..")
            available = direct_child and directory_index.existing_listing(candidate) is not None
            resolved[key] = _work_display_image(work, kind, candidate if available else None)
        return resolved
    names: set[str] | None
    try:
        with os.scandir(root) as entries:
            names = {entry.name for entry in entries if entry.is_dir()}
    except FileNotFoundError:
        names = set()
    except OSError:
        names = None
    resolved = {}
    for work in unique.values():
        work_root = (
            _resolve_artwork_root(work, data_dir)
            if names is None
            else (root / work.id if work.id in names else None)
        )
        resolved[work.id] = _work_display_image(work, kind, work_root)
    return resolved


def _work_display_image(work: Work, kind: str, root: Path | None) -> str | None:
    if kind == "fanart":
        if root is not None and _existing_stem(root, ("fanart",)):
            return f"/api/works/{work.id}/artwork/fanart"
        return next(iter(_remote_cover_urls(work, fanart_only=True)), None)

    if root is not None:
        if package_portrait(work, root) is not None:
            return f"/api/works/{work.id}/artwork/package-portrait"
        stem = _existing_stem(root, ("thumb", "poster", "fanart"))
        if stem is not None:
            return f"/api/works/{work.id}/artwork/{stem}"

    preferred = [
        item
        for item in work.artwork
        if item.get("preferred") is True
        and str(item.get("kind", "thumb")).casefold() not in _FANART_KINDS | _SAMPLE_KINDS
        and isinstance(item.get("local_path"), str)
        and _path_is_file(Path(str(item["local_path"])))
    ]
    if preferred:
        parent = Path(str(preferred[0]["local_path"])).parent
        if parent.name == "samples":
            parent = parent.parent
        if _stem_exists(parent, "poster"):
            return f"/api/works/{work.id}/artwork/poster"
        if _stem_exists(parent, "thumb"):
            return f"/api/works/{work.id}/artwork/thumb"

    for item in work.artwork:
        kind_name = str(item.get("kind", "thumb")).casefold()
        if kind_name in _FANART_KINDS | _SAMPLE_KINDS:
            continue
        local = item.get("local_path")
        if not isinstance(local, str):
            continue
        path = Path(local)
        if not _path_is_file(path):
            continue
        parent = path.parent.parent if path.parent.name == "samples" else path.parent
        if _stem_exists(parent, "thumb"):
            return f"/api/works/{work.id}/artwork/thumb"
        if _stem_exists(parent, "poster"):
            return f"/api/works/{work.id}/artwork/poster"

    return next(
        iter(_remote_cover_urls(work, fanart_only=False) or _remote_cover_urls(work, fanart_only=True)),
        None,
    )
