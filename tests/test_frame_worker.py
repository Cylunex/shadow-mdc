import struct
import time
from http.client import HTTPMessage
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from shadow_mdc.cover_worker import DAY, Client, Entry, Journal, batch, digest, locator
from shadow_mdc.media.keyframe import (
    BUDGET,
    HEAD,
    MIN_INTERVAL,
    PREFIX,
    IndexRead,
    Packet,
    Probe,
    Segment,
    Skip,
    Stop,
    Stream,
    Transfer,
    capture,
    index_read,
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
        packet.pos *= 24
    with pytest.raises(Skip, match="over_budget"):
        nearest(packets, 8, 300000000)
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
    data = Mock(wraps=Transfer("unused"), spec=Transfer)
    data.size = 5000000
    data.header_bytes = HEAD
    data.received = HEAD
    data.read.side_effect = [box(b"ftyp") + box(b"moov"), b"packet"]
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


def box(name: bytes, payload: bytes = b"1234") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), name) + payload


def test_walk_boxes() -> None:
    assert BUDGET == 8 * 1024**2
    head = box(b"ftyp") + box(b"free") + box(b"moov")
    assert index_read(head, len(head)) is None
    assert index_read(head[:-2], len(head) + 100) == IndexRead(len(head) - 2, 2, "continued")
    long_mdat = struct.pack(">I4sQ", 1, b"mdat", 50000) + b"moov"
    assert index_read(long_mdat, 50032) == IndexRead(50000, 32, "tail")
    assert index_read(box(b"ftyp") + box(b"mdat", b"moov") + box(b"free") + box(b"moov"), 60) is None


@pytest.mark.parametrize(
    "data",
    [
        b"",
        struct.pack(">I4s", 4, b"moov"),
        struct.pack(">I4s", 0, b"mdat"),
        struct.pack(">I4s", 1, b"mdat"),
        struct.pack(">I4s", 500, b"moov"),
    ],
)
def test_invalid_index(data: bytes) -> None:
    with pytest.raises(Skip):
        index_read(data, len(data))


def test_tail_reads_once_with_two_intervals() -> None:
    header = box(b"ftyp") + struct.pack(">I4s", 5000000, b"mdat")
    tail = box(b"free") + box(b"moov")
    data = Mock(spec=Transfer)
    data.header_bytes = PREFIX
    data.received = PREFIX
    data.size = 5000012 + len(tail)
    data.gaps = []
    data.read.side_effect = [header, tail, b"packet"]
    stream = Stream(width=640, height=360, duration=100, codec_name="h264")
    check = Mock()
    with (
        patch("shadow_mdc.media.keyframe._probe", return_value=Probe(streams=[stream])),
        patch("shadow_mdc.media.keyframe.nearest", return_value=Segment(1400000, 6, 20)),
        patch("shadow_mdc.media.keyframe._select"),
        patch("shadow_mdc.media.keyframe.time.sleep") as sleep,
    ):
        capture(data, check)
    assert data.read.call_args_list == [call(0, PREFIX), call(5000012, len(tail)), call(1400000, 6)]
    assert sleep.call_args_list == [call(30), call(30)]
    assert check.call_count == 2 and data.index_mode == "tail"


def test_no_read_on_oversize_tail() -> None:
    data = Mock(spec=Transfer)
    data.header_bytes = PREFIX
    data.received = PREFIX
    data.size = 5000000 + BUDGET
    data.read.return_value = box(b"ftyp") + struct.pack(">I4s", 5000000, b"mdat")
    with pytest.raises(Skip, match="over_budget"):
        capture(data, Mock())
    data.read.assert_called_once()


def test_only_legacy_retry_once_and_keep_quota(tmp_path: Path) -> None:
    item = clip(tmp_path)
    path = tmp_path / "progress"
    key = digest(item)
    state = Journal.model_validate(
        {"entries": {key: {"work_id": item.work_id, "started": time.time(), "status": "over_budget"}}}
    )
    assert state.retryable(item)
    assert not state.retryable(item.model_copy(update={"work_id": "different"}))
    assert not state.retryable(item.model_copy(update={"info_hash": "a" * 40}))
    state.history = [Entry(work_id="x", started=time.time()) for _ in range(11)]
    with pytest.raises(Stop, match="quota"):
        state.reserve(item, path, retry=True)
    state.history = []
    e = state.reserve(item, path, retry=True)
    e.status = "over_budget"
    state.resume_at = 0
    state.save(path)
    after = Journal.model_validate_json(path.read_bytes())
    assert len(after.history) == 1 and after.history[0].status == "over_budget"
    with pytest.raises(Skip, match="not_retryable"):
        after.reserve(item, path, retry=True)


def test_retry_never_substitutes_another_work(tmp_path: Path) -> None:
    pan = tmp_path / "pan"
    pan.mkdir()
    (pan / "config.json").write_text(config(tmp_path).model_dump_json())
    client = Mock(spec=Client)
    client.candidates.return_value = [clip(tmp_path)]
    batch(client, tmp_path, tmp_path, 3, False, frozenset({"other"}))
    client.ready.assert_not_called()
