"""Recognize a completed archive without unpacking it or exposing filenames."""

from __future__ import annotations

import asyncio
import re
import struct
from http.client import HTTPException
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from ..media.keyframe import Skip, Stop, Transfer
from .pan_common import is_video_name

ARCHIVES = {".zip", ".rar", ".7z", ".tar", ".tgz", ".gz"}
PHOTOS = {".jpeg", ".jpg", ".png", ".webp", ".avif", ".gif", ".heic", ".bmp"}
ARCHIVE_STAGES = {"archive_images", "archive_videos", "archive_locked", "archive_other", "archive_unverified"}


def archive_stage(error: object) -> str | None:
    if not isinstance(error, str) or not error:
        return None
    stage = error.partition(":")[0]
    if stage in ARCHIVE_STAGES:
        return stage
    if error.startswith("no video files found under ") and PurePosixPath(error).suffix.lower() in ARCHIVES:
        return "archive_unverified"
    return None


def archive_count(result: object) -> int | None:
    if not isinstance(result, str) or archive_stage(result) not in {"archive_images", "archive_videos"}:
        return None
    count = result.partition(":")[2]
    return int(count) if 0 < len(count) <= 4 and count.isdecimal() and 0 < int(count) <= 4096 else None


def zip_result(transfer: Transfer, size: int) -> str:
    """Fetch only a bounded tail and central directory. Do not touch member contents."""
    if size < 22:
        return "archive_unverified"
    start = max(0, size - 65557)
    data = transfer.read(start, size - start)
    pos = data.rfind(b"PK\x05\x06")
    if pos < 0 or len(data) - pos < 22:
        return "archive_unverified"
    disk, root, local_count, count, length, offset, comment = struct.unpack_from("<4H2IH", data, pos + 4)
    if (
        disk
        or root
        or count != local_count
        or not 0 < count <= 4096
        or length > 2 * 1024**2
        or offset + length != start + pos
        or pos + 22 + comment != len(data)
    ):
        return "archive_unverified"
    central = data[offset - start :] if offset >= start else transfer.read(offset, size - offset)
    with ZipFile(BytesIO(central)) as archive:
        entries = archive.infolist()
        if len(entries) != count:
            return "archive_unverified"
        files = [item for item in entries if not item.is_dir() and item.file_size > 0]
        if any(item.flag_bits & 1 for item in files):
            return "archive_locked"
        videos = sum(is_video_name(item.filename) for item in files)
        images = sum(PurePosixPath(item.filename).suffix.lower() in PHOTOS for item in files)
        if videos:
            return f"archive_videos:{videos}"
        if images and images == len(files):
            return f"archive_images:{images}"
        return "archive_other"


async def inspect_archive(url: str, name: str, size: int | None) -> str:
    if not name.lower().endswith(".zip") or not size:
        return "archive_unverified"
    try:
        async with asyncio.timeout(20):
            return await asyncio.to_thread(zip_result, Transfer(url, size=size, archive=True), size)
    except (Skip, Stop, OSError, HTTPException, BadZipFile, ValueError, struct.error, NotImplementedError):
        return "archive_unverified"


def content_title(name: str, digest: str) -> str | None:
    """Use a meaningful result basename only for the exact system placeholder."""
    path = PurePosixPath(name)
    title = path.stem if path.suffix.lower() in ARCHIVES or is_video_name(name) else name
    title = title.strip()
    if (
        not 2 <= len(title) <= 200
        or name != path.name
        or not any(c.isalpha() for c in title)
        or digest[:12].lower() in title.lower()
        or re.search(r"[\x00-\x1f\\]|(?:https?|magnet)[:\uff1a]|[0-9a-f]{16}|密码|加群|扫码", title, re.I)
    ):
        return None
    return title
