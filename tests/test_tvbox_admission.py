from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi.responses import StreamingResponse

from shadow_mdc.services import tvbox_http, tvbox_stream
from shadow_mdc.services.tvbox_http import TvBoxError, playback_mime

HOST = "https://example.com"
HLS = "application/vnd.apple.mpegurl"
PLAYLIST = b"#EXTM3U\n#EXTINF:3,\nvideo.ts\n"
PACKET = b"\x47" + bytes(187)
TRACK = b'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",DEFAULT=YES,NAME="Main"'
VARIANT = b'#EXT-X-STREAM-INF:BANDWIDTH=123,AUDIO="aud"\nvideo.m3u8\n'


class Media:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {
            "/main": b"#EXTM3U\n" + TRACK + b"\n" + VARIANT,
            "/video.m3u8": PLAYLIST,
            "/video.ts": PACKET,
        }
        self.calls: list[tuple[str, str | None]] = []
        self.content_range: str | None = None

    @asynccontextmanager
    async def remote(
        self,
        url: str,
        *,
        headers: dict[str, str],
        **kwargs: object,
    ) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        address = httpx.URL(url)
        self.calls.append((address.path, headers.get("Range")))
        status = 200 if address.path in self.files else 404
        body = self.files.get(address.path, b"")
        response_headers = {"content-length": str(len(body)), "content-type": "application/octet-stream"}
        if address.path == "/video.ts" and self.content_range:
            status = 206
            response_headers["content-range"] = self.content_range
        if address.path == "/ordinary" and headers.get("Range"):
            start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
            status = 206
            response_headers["content-range"] = f"bytes {start}-{end}/{len(body)}"
            body = body[start : end + 1]
            response_headers["content-length"] = str(len(body))
        yield (
            address,
            httpx.Response(
                status,
                headers=response_headers,
                stream=httpx.ByteStream(body),
                request=httpx.Request("GET", url),
            ),
        )

    async def probe(self) -> str:
        return await playback_mime(HOST + "/main", allow_http=False, headers={"Referer": HOST})


@pytest.fixture
def media(monkeypatch: pytest.MonkeyPatch) -> Media:
    fixture = Media()
    monkeypatch.setattr(tvbox_http, "open_remote", fixture.remote)
    monkeypatch.setattr(tvbox_stream, "open_remote", fixture.remote)
    return fixture


async def test_hls_audio_and_variant_fallback(media: Media) -> None:
    assert await media.probe() == HLS
    media.files["/main"] = b"#EXTM3U\n" + VARIANT
    with pytest.raises(TvBoxError):
        await media.probe()
    media.files["/main"] = b"#EXTM3U\n" + TRACK + b',URI="audio.m3u8"\n' + VARIANT
    with pytest.raises(TvBoxError):
        await media.probe()
    media.files["/audio.m3u8"] = PLAYLIST.replace(b"video.ts", b"audio.ts")
    media.files["/audio.ts"] = PACKET
    assert await media.probe() == HLS
    assert ("/audio.ts", None) in media.calls
    media.files["/main"] = (
        b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\ndead\n#EXT-X-STREAM-INF:BANDWIDTH=200\nvideo.m3u8\n"
    )
    assert await media.probe() == HLS


async def test_hls_requires_init_and_media_bytes(media: Media) -> None:
    media.files["/main"] = b'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:3,\nvideo.ts\n'
    with pytest.raises(TvBoxError):
        await media.probe()
    media.files["/init.mp4"] = b"\x00\x00\x00\x18ftypisom" + bytes(12)
    assert await media.probe() == HLS
    for bad in (b"service unavailable", b"<html>oops</html>", b'{"error":403}', b""):
        media.files["/video.ts"] = bad
        with pytest.raises(TvBoxError):
            await media.probe()
    media.files["/main"] = b"\x00\x00\x00\x20ftypisom0000"
    with pytest.raises(TvBoxError):
        await media.probe()
    media.files["/main"] = b"\x00\x00\x00\x18ftypisom" + bytes(12) + b"\x00\x00\x00\x10mdat" + bytes(8)
    assert await media.probe() == "video/mp4"


async def test_hls_byte_range_requires_correct_offset_and_extent(media: Media) -> None:
    media.files["/main"] = b"#EXTM3U\n#EXTINF:3,\n#EXT-X-BYTERANGE:188@4096\nvideo.ts\n"
    for invalid in (None, "bytes 0-187/5000", "bytes 4096-4283/4200", "bytes 4096-4284/5000"):
        media.content_range = invalid
        with pytest.raises(TvBoxError):
            await media.probe()
    media.content_range = "bytes 4096-4283/5000"
    assert await media.probe() == HLS
    assert media.calls[-1] == ("/video.ts", "bytes=4096-4283")
    media.files["/video.ts"] = PACKET[:20]
    with pytest.raises(TvBoxError):
        await media.probe()


async def test_stream_rejects_misaligned_206_without_losing_connection_slot(media: Media) -> None:
    streams = tvbox_stream.BrowserStreams(max_connections=1)
    url = streams.issue("demo", HOST + "/video.ts", "video/mp2t", {}, allow_http=False, prefix="/stream")
    _, key, resource = url.rsplit("/", 2)
    session = streams.lookup(key, "/stream")
    media.content_range = "bytes 0-187/4096"
    with pytest.raises(TvBoxError):
        await streams.response(session, resource, "bytes=188-375")
    assert not streams.connections.locked()


async def test_range_round_trip_verifies_each_read_and_releases_slot(media: Media) -> None:
    streams = tvbox_stream.BrowserStreams(max_connections=1)
    media.files["/ordinary"] = b"ABCDEFGHIJKL"
    url = streams.issue("demo", HOST + "/ordinary", "video/mp4", {}, allow_http=False, prefix="/stream")
    _, key, resource = url.rsplit("/", 2)
    session = streams.lookup(key, "/stream")
    for byte_range, expected in [("0-3", b"ABCD"), ("8-11", b"IJKL"), ("0-3", b"ABCD")]:
        response = await streams.response(session, resource, "bytes=" + byte_range)
        assert isinstance(response, StreamingResponse)
        assert response.status_code == 206
        assert response.headers["Content-Range"] == f"bytes {byte_range}/12"
        chunks = [chunk async for chunk in response.body_iterator]
        assert chunks == [expected] and not streams.connections.locked()


async def test_stream_forwards_first_packet_before_tail_and_sniffs_split_manifests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tail_read = False

    class Packets(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal tail_read
            yield PACKET
            tail_read = True
            yield PACKET

    class SplitManifest(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"\xef\xbb"
            yield b"\xbf #EX"
            yield PLAYLIST[3:]

    @asynccontextmanager
    async def remote(url: str, **options: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        yield (
            httpx.URL(url),
            httpx.Response(
                200,
                request=httpx.Request("GET", url),
                stream=Packets() if url.endswith("ts") else SplitManifest(),
            ),
        )

    monkeypatch.setattr(tvbox_stream, "open_remote", remote)
    streams = tvbox_stream.BrowserStreams(max_connections=1)
    url = streams.issue("demo", HOST + "/video.ts", "video/mp2t", {}, allow_http=False, prefix="/stream")
    _, key, resource = url.rsplit("/", 2)
    session = streams.lookup(key, "/stream")
    response = await streams.response(session, resource, None)
    assert isinstance(response, StreamingResponse)
    assert not tail_read
    assert [chunk async for chunk in response.body_iterator] == [PACKET, PACKET]
    assert tail_read
    manifest = await streams.response(session, session.register(HOST + "/child"), None)
    assert manifest.media_type == HLS and b"video.ts" not in bytes(manifest.body)
    assert not streams.connections.locked()
