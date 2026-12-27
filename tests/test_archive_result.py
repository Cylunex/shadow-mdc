from io import BytesIO
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from shadow_mdc.media.keyframe import Transfer
from shadow_mdc.services.archive_result import archive_stage, content_title, zip_result


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("cover.JPG", "archive_images:2"),
        ("main.mp4", "archive_videos:1"),
        ("data.bin", "archive_other"),
    ],
)
def test_index_only(name: str, expected: str) -> None:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("dir/photo.jpg", b"x" * 120000)
        archive.writestr(name, b"x")
    raw = bytearray(buffer.getvalue())
    reader = Mock(spec=Transfer)
    reader.read.side_effect = lambda pos, length: bytes(raw[pos : pos + length])
    assert zip_result(reader, len(raw)) == expected
    reader.read.assert_called_once_with(len(raw) - 65557, 65557)
    raw[raw.index(b"PK\x01\x02") + 8] |= 1
    assert zip_result(reader, len(raw)) == "archive_locked"
    assert zip_result(reader, len(raw) - 1) == "archive_unverified"


def test_archive_fallback_and_placeholder() -> None:
    assert archive_stage("no video files found under /sample.ZIP") == "archive_unverified"
    assert archive_stage("no video files found under /unknown") is None
    assert content_title("A title.zip", "A" * 40) == "A title"
    for name in ("../test.zip", "magnet-aaaaaaaaaaaa", "999999.zip", "bad\nname.zip"):
        assert content_title(name, "A" * 40) is None
