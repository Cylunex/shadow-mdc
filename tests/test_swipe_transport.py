"""Offline HPP wire contracts and playlist regressions."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from shadow_mdc.services import tvbox_http
from shadow_mdc.services.swipe import host
from shadow_mdc.services.tvbox_http import TvBoxError
from shadow_mdc.services.tvbox_stream import HLS, BrowserStreams

QUERY = "https://example.com/catalog?mode=list"
MEDIA = "https://video.example.com/stream"
CONFIG = host.Registration(
    id="probe",
    hosts=frozenset({"example.com"}),
    media_hosts=frozenset({"video.example.com"}),
    read_post_urls=frozenset({QUERY}),
)


async def test_hpp_query_head_and_byte_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    @asynccontextmanager
    async def upstream(url: str, **opts: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        calls.append(opts["method"])
        if opts["method"] == "POST":
            assert url == QUERY and opts["content"] == b"q=A+B"
            assert opts["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}
            assert opts["allowed_hosts"] == CONFIG.hosts
            body = b'{"ok":true}'
        else:
            assert url == MEDIA
            assert opts["allowed_hosts"] == CONFIG.playback_hosts
            if opts["method"] == "GET":
                assert opts["headers"] == {"Range": "bytes=0-1"}
                body = b"ab"
            else:
                body = b""
        yield (
            httpx.URL(url),
            httpx.Response(
                200, stream=httpx.ByteStream(body), headers={"Content-Length": "2", "Set-Cookie": "hidden"}
            ),
        )

    monkeypatch.setattr(host, "open_remote", upstream)
    module = host.Module(
        CONFIG,
        """
        export const meta = {id: "probe", name: "Test", version: "1", protocol: 1};
        export default hg => ({
          feed: {async list() {
            const url = "https://video.example.com/stream";
            const result = await hg.http.fetch({
              url: "https://example.com/catalog?mode=list", method: "POST", responseType: "json",
              body: {form: {q: "A B"}}, headers: {Authorization:"secret", Cookie:"hidden"}
            });
            const head = await hg.http.fetch({url, method:"HEAD"});
            const sample = await hg.http.fetch({url, responseType:"bytes", headers:{Range:"bytes=0-1"}});
            return [result.data.ok, head.headers["content-length"], head.headers["set-cookie"],
                    hg.codec.utf8Decode(sample.data)];
          }},
          media: {resolvePlayback() {}}
        });
    """,
        "revision",
    )
    assert await host.invoke(module, "list", host.PageParams()) == [True, "2", None, "ab"]
    assert calls == ["POST", "HEAD", "GET"]


@pytest.mark.parametrize(
    "request_data",
    [
        {"url": "https://example.com/catalog", "method": "POST", "body": "q=x"},
        {"url": QUERY, "method": "POST", "query": {"mode": "other"}, "body": "q=x"},
        {"url": QUERY, "method": "POST", "body": "x" * 65537},
        {"url": QUERY, "body": "ignored"},
        {"url": MEDIA},
        {"url": MEDIA, "headers": {"Range": "bytes=12-"}},
        {"url": MEDIA, "headers": {"Range": "bytes=0-99"}, "maxBytes": 5},
        {"url": "https://elsewhere.example.com/file", "method": "HEAD"},
    ],
    ids=["route", "query", "oversize", "get-body", "cdn-get", "seek", "range", "outside"],
)
async def test_refuse_unregistered_requests(request_data: dict[str, object]) -> None:
    with pytest.raises(TvBoxError):
        await host.read_resource(CONFIG, host.Fetch.model_validate(request_data))


@pytest.mark.parametrize("status", [303, 307, 308])
async def test_post_does_not_replay_content(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    seen = []

    async def address(url: httpx.URL, proxy: httpx.URL | None) -> str:
        return "192.0.2.1"

    async def send(client: httpx.AsyncClient, req: httpx.Request, *, stream: bool) -> httpx.Response:
        seen.append(req.method)
        if req.method == "POST":
            assert json.loads(req.content) == {"q": "ok"}
            return httpx.Response(status, headers={"location": "/result"}, request=req)
        assert "content-type" not in req.headers and not req.content
        return httpx.Response(200, request=req, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(tvbox_http, "_public_address", address)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    query = host.Fetch(url=QUERY, method="POST", body=host.JsonBody(json={"q": "ok"}))
    if status == 303:
        assert (await host.read_resource(CONFIG, query)).body == b"ok"
        assert seen == ["POST", "GET"]
    else:
        with pytest.raises(TvBoxError):
            await host.read_resource(CONFIG, query)
        assert seen == ["POST"]


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="Requires process CPU timer")
async def test_hpp_native_primitives_in_worker() -> None:
    source = """
        export const meta = {id:"probe", protocol:1, name:"Test", version:"1"};
        export default hg => ({
          feed:{list:() => [hg.codec.hexEncode(hg.crypto.digest("sha256", hg.codec.utf8Encode("abc"))),
                           hg.crypto.randomUUID().length, typeof globalThis.hostDigest]},
          media:{resolvePlayback() {}}
        });
    """
    result = await host.invoke(host.Module(CONFIG, source, "r"), "list", host.PageParams())
    assert result == ["ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad", 36, "undefined"]


def test_child_playlists_keep_hls_type_but_segments_do_not() -> None:
    streams = BrowserStreams()
    streams.issue("test", MEDIA, HLS, {}, allow_http=False, prefix="/test")
    session = next(iter(streams.sessions.values()))
    session.rewrite_manifest(
        MEDIA,
        """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,URI="audio"
#EXT-X-STREAM-INF:BANDWIDTH=80000
# comment
variant
#EXT-X-MAP:URI="init"
#EXTINF:3,
segment
""",
    )
    by_name = {item.url.rsplit("/", 1)[-1]: item.mime for item in session.resources.values()}
    assert by_name == {"stream": HLS, "audio": HLS, "variant": HLS, "init": "", "segment": ""}


async def test_batch_limit_order_and_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    active = total = peak = 0

    async def fetch(config: host.Registration, request: host.Fetch) -> bytes:
        nonlocal active, total, peak
        active += 1
        peak = max(peak, active)
        total += 1
        idx = int(request.url.rsplit("/", 1)[-1])
        await asyncio.sleep((4 - idx % 4) / 1000)
        active -= 1
        return json.dumps({"data": idx} if idx != 3 else {"error": True}).encode()

    monkeypatch.setattr(host, "_fetch", fetch)
    source = """
        export const meta = {id:"probe", protocol:1, name:"Test", version:"1"};
        export default hg => ({
          feed:{list:() => Promise.all(Array.from({length: 31}, (_, i) =>
            hg.http.fetch({url:"https://example.com/" + i}).then(v => v.data).catch(() => -1)))},
          media:{resolvePlayback() {}}
        });
    """
    result = await host.invoke(host.Module(CONFIG, source, "r"), "list", host.PageParams())
    assert result == [0, 1, 2, -1, *range(4, 28), -1, -1, -1]
    assert total == 28 and peak == 4


async def test_isolated_worker_cpu_limit() -> None:
    source = """
        export const meta = {id:"probe", protocol:1, name:"Test", version:"1"};
        export default hg => ({
          feed:{list:() => { while (true) {} }},
          media:{resolvePlayback() {}}
        });
    """
    with pytest.raises(TvBoxError):
        await asyncio.wait_for(host.invoke(host.Module(CONFIG, source, "r"), "list", host.PageParams()), 5)


def test_media_authority_is_explicit_and_limited_to_playback() -> None:
    registration = host.Registration(
        id="probe", hosts=frozenset({"example.com"}), media_hosts=frozenset({"video.example.com:8443"})
    )
    address = "https://video.example.com:8443/video"
    assert registration.address(address, playback=True).port == 8443
    with pytest.raises(TvBoxError):
        registration.address(address)
    for candidate in (MEDIA, address.replace("8443", "8444"), address.replace("https:", "http:")):
        with pytest.raises(TvBoxError):
            registration.address(candidate, playback=True)
    for value in ("example.com:8443", "example.com/name", "a@example.com", "example.com:abc"):
        with pytest.raises(ValueError):
            host.Registration(id="probe", hosts=frozenset({value}))


async def test_scoped_get_cache_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def read(config: host.Registration, request: host.Fetch) -> host.ResourceResponse:
        nonlocal calls
        calls += 1
        if calls == 1 or request.method == "POST":
            raise httpx.ReadTimeout("test")
        return host.ResourceResponse(httpx.URL(QUERY), 200, {}, b"data")

    monkeypatch.setattr(host, "read_resource", read)
    module = host.Module(CONFIG, "", "v1")
    req = host.Fetch(url=QUERY, cache=host.CacheHint(ttlSec=30))
    assert not json.loads(await host._request(module, req, False))["fromCache"]
    assert calls == 2
    assert json.loads(await host._request(module, req, False))["fromCache"]
    assert calls == 2
    # Different ttlSec on the same request should still reuse the cached response.
    same_with_longer_ttl = req.model_copy(update={"cache": host.CacheHint(ttlSec=60)})
    assert json.loads(await host._request(module, same_with_longer_ttl, False))["fromCache"]
    assert calls == 2
    assert not json.loads(await host._request(module, req, True))["fromCache"]
    assert calls == 3
    await host._request(host.Module(CONFIG, "", "v2"), req, False)
    await host._request(module, req.model_copy(update={"query": {"page": "2"}}), False)
    assert calls == 5
    post = host.Fetch(url=QUERY, method="POST", body="q=x", cache=req.cache)
    assert json.loads(await host._request(module, post, False)) == {"error": True}
    assert calls == 6


async def test_stream_rechecks_dns_after_timeout_and_never_replays_an_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    addresses = ["93.184.216.34", "93.184.216.35"]
    origin = "video.example.com"
    attempts: list[str] = []
    now = 100.0
    monkeypatch.setattr(tvbox_http, "monotonic", lambda: now)
    tvbox_http._routes.cache_clear()

    async def resolve(hostname: str, port: int, **kwargs: object) -> list[tuple[object, ...]]:
        assert hostname == origin
        return [(0, 0, 0, "", (ip, port)) for ip in addresses]

    async def send(client: httpx.AsyncClient, req: httpx.Request, *, stream: bool) -> httpx.Response:
        assert req.extensions["sni_hostname"] == req.headers["Host"] == origin
        attempts.append(req.url.host)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(403, request=req)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    streams = BrowserStreams()
    url = streams.issue(
        "probe",
        MEDIA,
        HLS,
        {},
        allow_http=False,
        prefix="/p",
        allowed_hosts=CONFIG.media_hosts,
    )
    key, item = url.split("/")[-2:]
    session = streams.lookup(key, "/p")
    with pytest.raises(httpx.HTTPStatusError):
        await streams.response(session, item, None)
    assert attempts == addresses
    assert await tvbox_http._public_address(httpx.URL(MEDIA), None) == addresses[1]
    now += 61
    assert await tvbox_http._public_address(httpx.URL(MEDIA), None) == addresses[0]
    addresses.append("127.0.0.1")
    with pytest.raises(TvBoxError, match="非公网"):
        await streams.response(session, item, None)
    assert len(attempts) == 2
    tvbox_http._routes.cache_clear()
