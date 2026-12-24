"""Offline-only screening in a dedicated process, before any image publication."""

from __future__ import annotations

import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from .keyframe import Selected, Stop


@lru_cache(maxsize=1)
def prepare(screen: Path) -> tuple[Any, Any, Any]:
    if not screen.is_dir() or screen.stat().st_mode & 0o022:
        raise Stop("unsafe_screen_dir")
    sys.path.insert(0, str(screen.resolve()))
    import cv2  # type: ignore[import-not-found]
    import numpy as np  # type: ignore[import-not-found]
    from nudenet import NudeDetector  # type: ignore[import-not-found]

    return NudeDetector(), np, cv2


def approved(frame: Selected, screen: Path) -> bool:
    detector, np, cv2 = prepare(screen)
    image = np.frombuffer(frame.pixels, np.uint8).reshape(frame.height, frame.width, 3)
    side = min(frame.height, frame.width)
    tiles = [image]
    for fraction in (0, 0.5, 1):
        x = int((frame.width - side) * fraction)
        y = int((frame.height - side) * fraction)
        tiles.append(image[y : y + side, x : x + side])
    for tile in tiles:
        for detection in detector.detect(tile):
            if detection["class"] not in {
                "FACE_FEMALE",
                "FACE_MALE",
                "BELLY_COVERED",
                "FEMALE_BREAST_COVERED",
                "ARMPITS_COVERED",
                "FEET_COVERED",
            }:
                return False
    color = cv2.cvtColor(image, cv2.COLOR_BGR2YCrCb)
    warm = (color[:, :, 1] > 132) & (color[:, :, 1] < 175) & (color[:, :, 2] > 76) & (color[:, :, 2] < 128)
    return float(warm.mean()) < 0.30
