"""A single OpenList redirect and two bounded reads. FFmpeg only sees a sparse local file."""

from __future__ import annotations

import http.client
import ipaddress
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from typing import BinaryIO
from urllib.parse import urljoin, urlsplit

from pydantic import BaseModel, Field, ValidationError

HEAD = 1280 * 1024
BUDGET = 2 * 1024**2
FRAMES = 24
MIN_INTERVAL = 30


class Skip(Exception):
    """A local exclusion. Never try another position."""


class Stop(Exception):
    """Stop the batch and persist the cooldown."""


@dataclass
class Transfer:
    url: str
    requests: int = 0
    received: int = 0
    size: int = 0

    def read(self, start: int, length: int) -> bytes:
        if start < 0 or length <= 0 or self.received + length > BUDGET:
            raise Skip("over_budget")
        end = start + length - 1
        while self.requests < 3:
            self.requests += 1
            parsed = urlsplit(self.url)
            if parsed.scheme not in {"http", "https"} or parsed.username is not None or not parsed.hostname:
                raise Stop("invalid_redirect")
            cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
            conn = cls(parsed.hostname, parsed.port, timeout=12)
            try:
                conn.connect()
                if self.requests > 1 and (
                    not conn.sock or not ipaddress.ip_address(conn.sock.getpeername()[0]).is_global
                ):
                    raise Stop("non_public_redirect")
                path = parsed.path + ("?" + parsed.query if parsed.query else "")
                conn.request(
                    "GET",
                    path,
                    headers={
                        "Range": f"bytes={start}-{end}",
                        "Connection": "close",
                        "User-Agent": "ShadowMDC/0.1",
                        "Accept-Encoding": "identity",
                    },
                )
                with conn.getresponse() as reply:
                    if self.requests == 1 and reply.status in (302, 307) and reply.getheader("Location"):
                        self.url = urljoin(self.url, reply.getheader("Location") or "")
                        continue
                    if self.requests == 1 or reply.status != 206:
                        raise Stop(f"http_{reply.status}")
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", reply.getheader("Content-Range") or "")
                    if (
                        not match
                        or int(match[1]) != start
                        or int(match[2]) != end
                        or int(match[3]) <= end
                        or reply.getheader("Content-Length") != str(length)
                        or reply.getheader("Content-Encoding", "identity") != "identity"
                        or not reply.headers.get_content_type().startswith(
                            ("video/", "application/octet-stream", "binary/")
                        )
                    ):
                        raise Stop("invalid_range")
                    if self.size and self.size != int(match[3]):
                        raise Stop("file_changed")
                    self.size = int(match[3])
                    data = reply.read(length)
                    self.received += len(data)
                    if len(data) != length:
                        raise Stop("incomplete")
                    return data
            finally:
                conn.close()
        raise Stop("request_limit")


class Packet(BaseModel):
    pts_time: float
    dts_time: float
    size: int = Field(gt=0)
    pos: int = Field(ge=0)
    flags: str


class Stream(BaseModel):
    duration: float = Field(gt=3, lt=86400)
    width: int = Field(gt=0, le=4096)
    height: int = Field(gt=0, le=4096)
    codec_name: str


class Probe(BaseModel):
    streams: list[Stream] = []
    packets: list[Packet] = []


@dataclass(frozen=True)
class Segment:
    offset: int
    length: int
    pts: float


def nearest(packets: list[Packet], target: float, size: int) -> Segment:
    indices = [i for i, p in enumerate(packets) if "K" in p.flags]
    if not indices:
        raise Skip("no_keyframe")
    i = min(indices, key=lambda j: abs(packets[j].pts_time - target))
    first = packets[i]
    group = [p for p in packets[i:] if p.dts_time <= first.pts_time + 1.45]
    if (
        abs(first.pts_time - target) > 10
        or first.pos < HEAD
        or len(group) < FRAMES + 4
        or any(q.pos < p.pos + p.size for p, q in pairwise(group))
    ):
        raise Skip("unsuitable_index")
    end = group[-1].pos + group[-1].size
    if end > size or end - first.pos + HEAD > BUDGET:
        raise Skip("over_budget")
    return Segment(first.pos, end - first.pos, first.pts_time)


def _run(file: BinaryIO, args: list[str]) -> bytes:
    file.seek(0)
    proc = subprocess.run(
        args,
        pass_fds=(file.fileno(),),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
        check=False,
    )
    if proc.returncode:
        raise Skip("decode_failed")
    return proc.stdout


def _probe(file: BinaryIO, args: list[str]) -> Probe:
    data = _run(
        file,
        [
            "ffprobe",
            "-v",
            "quiet",
            "-fflags",
            "+noparse+nofillin",
            "-protocol_whitelist",
            "file",
            "-probesize",
            "16384",
            "-analyzeduration",
            "1",
            "-select_streams",
            "v:0",
            *args,
            "-of",
            "json",
            f"/proc/self/fd/{file.fileno()}",
        ],
    )
    try:
        return Probe.model_validate_json(data)
    except ValidationError:
        raise Skip("invalid_index") from None


@dataclass(frozen=True)
class Selected:
    pixels: bytes
    width: int
    height: int
    key_time: float
    selected_time: float
    frame: int
    luma: float


def _select(file: BinaryIO, stream: Stream, segment: Segment) -> Selected:
    # Verify input count and timestamp independently of thumbnail's partial-batch flush at EOF.
    args = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-probesize",
        "8192",
        "-analyzeduration",
        "1",
        "-threads",
        "1",
        "-fflags",
        "+noparse+nofillin",
        "-copyts",
        "-noaccurate_seek",
        "-ss",
        str(segment.pts + 0.15),
        "-i",
        f"/proc/self/fd/{file.fileno()}",
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-filter_threads",
        "1",
    ]
    metadata = "scale=480:-2,format=yuv420p,signalstats,metadata=mode=print:key=lavfi.signalstats.YAVG:file=-"

    def stats(selection: str) -> list[tuple[float, float]]:
        output = _run(
            file,
            [
                *args,
                "-vf",
                selection + metadata,
                "-frames:v",
                "24",
                "-fps_mode",
                "passthrough",
                "-f",
                "null",
                "-",
            ],
        )
        return [
            (float(t), float(y))
            for t, y in re.findall(rb"pts_time:([0-9.]+)\s+lavfi.signalstats.YAVG=([0-9.]+)", output)
        ]

    frames = stats("trim=end_frame=24,")
    if len(frames) != FRAMES or abs(frames[0][0] - segment.pts) > 0.004:
        raise Skip("short_decode")
    pick = "trim=end_frame=24,thumbnail=24,"
    chosen = stats(pick)
    if len(chosen) != 1 or chosen[0] not in frames:
        raise Skip("unverified_frame")
    pts, luma = chosen[0]
    if not 40 <= luma <= 215:
        raise Skip("exposure")
    pixels = _run(
        file,
        [
            *args,
            "-vf",
            pick + "format=bgr24",
            "-frames:v",
            "1",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
    )
    if len(pixels) != stream.width * stream.height * 3:
        raise Skip("frame_shape")
    return Selected(pixels, stream.width, stream.height, segment.pts, pts, frames.index(chosen[0]) + 1, luma)


def capture(transfer: Transfer, check_idle: Callable[[], None]) -> Selected:
    head = transfer.read(0, HEAD)
    if head[4:8] != b"ftyp":
        raise Stop("unexpected_media")
    if transfer.size > 64 * 1024**3 or b"moov" not in head:
        raise Skip("index_not_in_head")
    with tempfile.TemporaryFile() as file:
        file.truncate(transfer.size)
        file.write(head)
        file.flush()
        video = _probe(file, ["-show_entries", "stream=width,height,duration,codec_name"])
        if not video.streams or video.streams[0].codec_name not in ("h264", "hevc"):
            raise Skip("unsupported_video")
        stream = video.streams[0]
        target = stream.duration / 5
        packets = _probe(
            file,
            [
                "-show_packets",
                "-read_intervals",
                f"{target}%+#720",
                "-show_entries",
                "packet=pts_time,dts_time,pos,size,flags",
            ],
        )
        segment = nearest(packets.packets, target, transfer.size)
        time.sleep(MIN_INTERVAL)
        check_idle()
        file.seek(segment.offset)
        file.write(transfer.read(segment.offset, segment.length))
        file.flush()
        return _select(file, stream, segment)
