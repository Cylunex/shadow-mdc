from http.client import HTTPMessage
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from shadow_mdc.cover_worker import DAY, Client, Journal, batch, digest, locator
from shadow_mdc.media.keyframe import (
    HEAD,
    MIN_INTERVAL,
    Packet,
    Probe,
    Segment,
    Skip,
    Stop,
    Stream,
    Transfer,
    capture,
    nearest,
)
from shadow_mdc.services.pan import PanSettings
from shadow_mdc.skill_operations import CoverCandidate


def clip(root: Path) -> CoverCandidate:
    p = root / "a.strm"
    p.write_text("https://example.com/d/storage/one/a.mp4")
    return CoverCandidate(
        task_id="1", work_id="2", info_hash="d" * 40, strm_path=str(p), remote_path="/storage/one"
    )


def config(root: Path) -> PanSettings:
    return PanSettings(
        pan_backend="openlist",
        strm_enabled=True,
        strm_output_root=str(root),
        openlist_base_url="https://example.com",
        openlist_offline_path="/storage",
    )


def test_locator(tmp_path: Path) -> None:
    source = clip(tmp_path)
    cfg = config(tmp_path)
    assert locator(source, cfg, tmp_path)
    side = tmp_path / "poster.jpg"
    side.touch()
    assert not locator(source, cfg, tmp_path)
    side.unlink()
    for path in (
        "https://other.example.com/d/storage/one/a.mp4",
        "https://example.com/d/storage/one/%2e%2e/private.mp4",
        "https://example.com/d/storage/one/a.mkv",
        "https://example.com/d/storage/one2/a.mp4",
    ):
        Path(source.strm_path).write_text(path)
        assert not locator(source, cfg, tmp_path)


def test_closest_key_and_max_transfer() -> None:
    packets = [
        Packet(
            pts_time=i / 24,
            dts_time=i / 24,
            pos=HEAD + i * 10000,
            size=5000,
            flags="K" if not i % 240 else "_",
        )
        for i in range(320)
    ]
    seg = nearest(packets, 8, 10000000)
    assert seg.pts == 10 and seg.offset == HEAD + 2400000
    for packet in packets:
        packet.pos *= 4
    with pytest.raises(Skip, match="over_budget"):
        nearest(packets, 8, 30000000)
    with pytest.raises(Skip, match="no_keyframe"):
        nearest([], 8, 30000000)


def test_journal_is_durable(tmp_path: Path) -> None:
    path = tmp_path / "progress.json"
    item = clip(tmp_path)
    state = Journal()
    state.reserve(item, path)
    copy = Journal.model_validate_json(path.read_bytes())
    assert copy.entries[digest(item)].status == "reserved"
    with pytest.raises(Stop):
        copy.reserve(item, path)
    copy.resume_at = 0
    with pytest.raises(Skip):
        copy.reserve(item, path)


@pytest.mark.parametrize("status", [200, 401, 403, 405, 429, 503, 206])
def test_stop_before_unexpected_response_body(status: int) -> None:
    with patch("http.client.HTTPSConnection") as conn:
        resp = conn.return_value.getresponse.return_value.__enter__.return_value
        resp.status = status
        resp.getheader.return_value = "bytes 2-10/30"
        conn.return_value.sock.getpeername.return_value = ("93.184.216.34", 443)
        transfer = Transfer("https://example.com", requests=1)
        with pytest.raises(Stop):
            transfer.read(0, 9)
        resp.read.assert_not_called()
        assert transfer.requests == 2


def test_partial_response() -> None:
    with patch("http.client.HTTPSConnection") as conn:
        resp = conn.return_value.getresponse.return_value.__enter__.return_value
        resp.status = 206
        resp.headers = HTTPMessage()
        resp.headers["Content-Type"] = "video/mp4"
        resp.headers["Content-Length"] = "9"
        resp.headers["Content-Range"] = "bytes 0-8/30"
        resp.getheader.side_effect = resp.headers.get
        resp.read.return_value = b"123456789"
        conn.return_value.sock.getpeername.return_value = ("93.184.216.34", 443)
        transfer = Transfer("https://example.com", requests=1)
        assert transfer.read(0, 9) == b"123456789"
        assert transfer.size == 30 and transfer.received == 9


def test_risk_stops_entire_batch(tmp_path: Path) -> None:
    pan = tmp_path / "pan"
    pan.mkdir()
    (pan / "config.json").write_text(config(tmp_path).model_dump_json())
    client = Mock(spec=Client)
    item = clip(tmp_path)
    client.candidates.return_value = [item, item.model_copy(update={"work_id": "3", "info_hash": "A" * 40})]
    client.ready.return_value = True
    with (
        patch("shadow_mdc.cover_worker.prepare"),
        patch("shadow_mdc.cover_worker.shutil.which", return_value="/bin"),
        patch("shadow_mdc.cover_worker.capture", side_effect=Stop("http_429")) as capture,
    ):
        batch(client, tmp_path, tmp_path, 3, False)
        capture.assert_not_called()
        with pytest.raises(Stop, match="http_429"):
            batch(client, tmp_path, tmp_path, 3, True)
        state = Journal.model_validate_json((pan / "frame-covers.json").read_bytes())
        assert state.resume_at >= state.entries[digest(item)].started + DAY
        with pytest.raises(Stop, match="cooldown"):
            batch(client, tmp_path, tmp_path, 3, True)
        capture.assert_called_once()
        client.fill.assert_not_called()


def test_segment_gap_and_recheck() -> None:

    assert MIN_INTERVAL == 30
    data = Mock(spec=Transfer)
    data.size = 5000000
    data.read.side_effect = [b"....ftyp....moov", b"packet"]
    stream = Stream(width=640, height=360, duration=100, codec_name="h264")
    boundary = Mock(side_effect=Stop("busy"))
    with (
        patch("shadow_mdc.media.keyframe._probe", return_value=Probe(streams=[stream])),
        patch("shadow_mdc.media.keyframe.nearest", return_value=Segment(1400000, 6, 20)),
        patch("shadow_mdc.media.keyframe.time.sleep") as sleep,
        pytest.raises(Stop, match="busy"),
    ):
        capture(data, boundary)
    sleep.assert_called_once_with(30)
    boundary.assert_called_once()
    data.read.assert_called_once_with(0, HEAD)
