"""Small image fingerprints for local, revision-checked stills and user-supplied examples."""

import base64
import binascii
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps

IMAGE_BYTES = 3 * 1024 * 1024
IMAGE_FORMAT = "luma-gradient-8x8-rgb-4x4-v1"


@dataclass(frozen=True, slots=True)
class Fingerprint:
    gradient: int
    colors: bytes

    def distance(self, other: "Fingerprint") -> float:
        # Edge order is resistant to exposure changes. Color blocks disambiguate
        # different scenes with similar outlines. This is not a probability.
        edges = (self.gradient ^ other.gradient).bit_count() / 64
        channels = zip(self.colors, other.colors, strict=True)
        color = sum(abs(a - b) for a, b in channels) / (len(self.colors) * 255)
        return 0.65 * edges + 0.35 * color


def fingerprint_image(payload: bytes) -> Fingerprint:
    if not payload or len(payload) > IMAGE_BYTES:
        raise ValueError("图片为空或超过 3 MiB")
    try:
        with Image.open(BytesIO(payload), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 12_000_000:
                raise ValueError("仅支持不超过 1200 万像素的静态图片")
            # Static JPEG decoders do not all expose animation metadata.
            try:
                image.seek(1)
            except EOFError:
                image.seek(0)
            else:
                raise ValueError("仅支持静态图片")
            image.draft("RGB", (256, 256))
            rgb = ImageOps.exif_transpose(image).convert("RGB")
            grey = rgb.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes()
            colors = rgb.resize((4, 4), Image.Resampling.BOX).tobytes()
    except (Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise ValueError("请使用有效的 JPEG、PNG 或 WebP 静态图片") from exc
    gradient = 0
    for y in range(8):
        for x in range(8):
            i = y * 9 + x
            gradient = (gradient << 1) | int(grey[i] > grey[i + 1])
    return Fingerprint(gradient, colors)


def fingerprint_query(encoded: str) -> Fingerprint:
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("图片编码无效") from exc
    return fingerprint_image(raw)
