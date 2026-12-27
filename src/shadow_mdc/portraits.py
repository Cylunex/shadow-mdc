"""Identify legacy portrait placeholders without decoding a file multiple times."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image


def _placeholder(image: Image.Image, *, check_identicon: bool) -> bool:
    # Legacy identicons are small, square PNGs with a limited palette.
    identicon = check_identicon and image.size == (256, 256)
    limit = 400 if identicon else 2
    return image.convert("RGB").getcolors(maxcolors=limit) is not None


def is_placeholder(path: Path, *, identicons: bool = True) -> bool:
    if not path.is_file():
        return True
    size = path.stat().st_size
    if size < 1200:
        return True
    check = identicons and path.suffix.lower() == ".png" and 1500 <= size <= 80_000
    with Image.open(path) as image:
        return _placeholder(image, check_identicon=check)


def usable_portrait(content: bytes) -> bool:
    """Reject unreadable or placeholder downloads before replacing an existing file."""
    if len(content) < 1200:
        return False
    try:
        with Image.open(BytesIO(content)) as image:
            check = image.format == "PNG" and 1500 <= len(content) <= 80_000
            return not _placeholder(image, check_identicon=check)
    except (OSError, ValueError, Image.DecompressionBombError):
        return False
