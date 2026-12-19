import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from shadow_mdc.api import app
from shadow_mdc.services import tvbox_http, tvbox_stream
from shadow_mdc.services.media_server import MediaServerSettings
from shadow_mdc.services.swipe import host

BASE = "/api/swipe/v1"
EXAMPLE = Path(__file__).parents[1] / "docs" / "dev" / "swipe-source.example.js"


def install(folder: Path, **sources: str) -> None:
    directory = folder / "swipe-plugins"
    directory.mkdir(exist_ok=True)
    registrations = []
    for key, source in sources.items():
        (directory / f"{key}.js").write_text(source, encoding="utf-8")
        registrations.append(
            {
                "id": key,
                "hosts": ["example.com", "cdn.example.com"],
                "endpoint": "https://example.com/catalog",
            }
        )
    (folder / "playback-sites.local.json").write_text(json.dumps({"swipe_plugins": registrations}))


@pytest.fixture
def mdc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'swipe.db'}")
    monkeypatch.setenv("SHADOW_MDC_PLAYBACK_SITES_PATH", str(tmp_path / "playback-sites.local.json"))
    monkeypatch.setenv("SHADOW_MDC_SWIPE_UPSTREAM_URL", "")
    with TestClient(app) as client:
        yield client


def test_plugin_example_through_browser_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mdc: TestClient
) -> None:
    install(tmp_path, **{"sample.cms": EXAMPLE.read_text()})
    path = BASE
    calls: list[httpx.URL] = []
    drift = False

    @asynccontextmanager
    async def upstream(url: str, **options: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        assert options["allowed_hosts"] == {"example.com", "cdn.example.com"}
        target = httpx.URL(url)
        calls.append(target)
        if target.path == "/catalog":
            film = {
                "vod_id": 7,
                "vod_name": "A",
                "vod_pic": "https://cdn.example.com/cover",
                "type_id": 2,
                "vod_play_from": "主线",
                "vod_play_url": "上$https://cdn.example.com/1.mp4#下$https://cdn.example.com/2.m3u8",
            }
            items = [film, film, {**film, "type_id": 9}, {**film, "vod_name": "未成年", "vod_id": 8}]
            mime = "application/json"
            body = json.dumps({} if drift else {"pagecount": 2, "list": items}).encode()
        elif target.path == "/cover":
            mime, body = "image/jpeg", b"poster"
        elif target.path == "/2.m3u8":
            mime, body = "application/vnd.apple.mpegurl", b"#EXTM3U\n#EXTINF:5,\ntest.ts\n"
        elif target.path == "/test.ts":
            mime, body = "video/mp2t", b"sample"
        else:
            raise AssertionError(target)
        yield (
            target,
            httpx.Response(
                200,
                headers={"content-type": mime},
                request=httpx.Request("GET", url),
                stream=httpx.ByteStream(body),
            ),
        )

    monkeypatch.setattr(host, "open_remote", upstream)
    monkeypatch.setattr(tvbox_stream, "open_remote", upstream)
    directory = mdc.get(BASE + "/sites").json()
    assert directory["sites"][0]["capabilities"] == ["feed", "home", "catalog", "search", "sections"]
    assert not calls
    assert mdc.get(path + "/categories?site=hpp:sample.cms").json()[1]["id"] == "2"
    page = mdc.post(path + "/feed", json={"sites": ["hpp:sample.cms"], "category": "2"}).json()
    assert calls[-1].params["t"] == "2"
    assert page["nextCursor"] and len(page["items"]) == 1
    card = page["items"][0]
    assert card["id"] == "7" and mdc.get(card["cover"]).content == b"poster"
    assert mdc.post(path + "/feed", json={"query": "关键词", "cursor": page["nextCursor"]}).status_code == 404
    search = mdc.post(path + "/feed", json={"query": "关键词"}).json()
    last = mdc.post(path + "/feed", json={"query": "关键词", "cursor": search["nextCursor"]}).json()
    assert last["nextCursor"] is None
    assert calls[-1].params["wd"] == "关键词" and calls[-1].params["pg"] == "2"
    assert mdc.post(path + "/feed", json={"cursor": "-1"}).status_code == 404
    play = {"ticket": card["ticket"], "site": card["site"]}
    first = mdc.post(path + "/resolve", json=play).json()
    assert first["chosen"]["title"] == "上"
    play["selection"] = {"playlistId": "1", "id": "2"}
    second = mdc.post(path + "/resolve", json=play)
    assert "cdn.example.com" not in second.text
    quality = second.json()["qualities"][0]
    assert quality["mime_type"].endswith("mpegurl")
    manifest = mdc.get(quality["url"])
    segment = manifest.text.splitlines()[-1]
    assert "example.com" not in manifest.text
    assert mdc.get(quality["url"].rsplit("/", 1)[0] + "/" + segment).content == b"sample"
    assert mdc.post(path + "/resolve", json={"ticket": "unknown", "site": card["site"]}).status_code == 404
    drift = True
    assert mdc.post(path + "/feed", json={}).status_code == 502
    install(tmp_path)
    assert mdc.get(quality["url"]).status_code == 404
    assert mdc.post(path + "/resolve", json=play).status_code == 404


PLUGIN = """
export const meta = {id:"fixture", protocol:1, version:"1", name:"Test"};
export default () => ({
  home: {getSections: ({cursor}) => ({items:[{items:[{}, {id:"x",title:"A", entryEpisodeId:"start"}]}],
                                      next:cursor ?? "q+/="})},
  media: {resolvePlayback({episodeId, reason}) {
    if(episodeId !== "start" || typeof process !== "undefined") throw Error();
    return {streams:[
      {url:"https://other.example.com/a",format:"hls"},
      {url:"https://example.com/b",format:"hls",kind:"page"},
      {url:"https://example.com/c",format:"hls",label:reason},
    ]};
  }}
});
"""


def test_isolation_entry_refresh_and_revision(tmp_path: Path, mdc: TestClient) -> None:
    install(
        tmp_path,
        fixture=PLUGIN,
        broken="throw new Error()",
        spin="for(;;){}",
        adult=PLUGIN.replace('id:"fixture"', 'id:"adult",mature:true'),
        mismatch=PLUGIN,
    )
    directory = mdc.get(BASE + "/sites").json()
    assert directory["unavailable"] == 4
    assert [s["id"] for s in directory["sites"]] == ["hpp:fixture"]
    path = BASE
    page = mdc.post(path + "/feed", json={}).json()
    assert len(page["items"]) == 1
    assert page["nextCursor"] and page["nextCursor"] != "q+/="
    assert mdc.post(path + "/feed", json={"cursor": page["nextCursor"]}).json()["nextCursor"] is None
    payload = {"site": "hpp:fixture", "ticket": page["items"][0]["ticket"], "reason": "refresh"}
    data = mdc.post(path + "/resolve", json=payload).json()
    assert len(data["qualities"]) == 1 and data["qualities"][0]["label"] == "refresh"
    payload["reason"] = "preload"
    assert mdc.post(path + "/resolve", json=payload).json()["qualities"][0]["label"] == "preload"
    install(tmp_path, fixture=PLUGIN.replace("Test", "Changed"))
    assert mdc.get(BASE + "/sites").json()["sites"][0]["name"] == "Changed"
    assert mdc.post(path + "/resolve", json=payload).status_code == 404


async def test_host_bounds() -> None:
    registration = host.Registration(id="site", hosts=frozenset({"example.com"}))
    for value in ("https://other.example.com", "file:///x", "https://example.com:444/", "http://example.com"):
        with pytest.raises(tvbox_http.TvBoxError):
            registration.address(value)
    request = host.Fetch(url="https://example.com", headers={"Cookie": "x", "Referer": "a\r\nx"})
    assert not request.safe_headers()
    with pytest.raises(tvbox_http.TvBoxError):
        async with tvbox_http.open_remote(
            "https://other.example.com",
            allow_http=False,
            allowed_hosts=registration.hosts,
        ):
            pytest.fail("outside allowlist")


def test_swipe_session_scope_expiry_and_revocation(mdc: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    store = app.state.runtime.media_server_store
    store.save(MediaServerSettings(media_client_token="REPLACE_MOBILE_TOKEN"))
    endpoint = "/api/media/v1/swipe"
    path = endpoint + "/session"
    auth = {"Authorization": "Bearer REPLACE_MOBILE_TOKEN"}

    def login() -> dict[str, str]:
        response = mdc.post(path, headers=auth).raise_for_status()
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["ttlSec"] == 86400
        return {"Authorization": "Bearer " + response.json()["token"]}

    assert mdc.post(path).status_code == 401
    limited = login()
    assert mdc.get(endpoint + "/sites", headers=limited).status_code == 200
    assert mdc.get("/api/media/v1/works", headers=limited).status_code == 401
    assert mdc.post(path, headers=limited).status_code == 401
    assert mdc.delete(path, headers=limited).status_code == 204
    assert mdc.get(endpoint + "/sites", headers=limited).status_code == 401
    limited = login()
    with monkeypatch.context() as context:
        context.setattr("shadow_mdc.services.swipe.feed.monotonic", lambda: 1e15)
        assert mdc.get(endpoint + "/sites", headers=limited).status_code == 401
    store.save(MediaServerSettings(media_client_token="REPLACE_NEW_TOKEN"))
    assert mdc.get(endpoint + "/sites", headers=limited).status_code == 401


def test_mixed_mobile_swipe_tracks_each_source_and_relays_only_issued_resources(
    mdc: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(tmp_path, fixture=PLUGIN)
    rt = app.state.runtime
    rt.media_server_store.save(MediaServerSettings(media_client_token="REPLACE_MOBILE_TOKEN"))
    mobile = "/api/media/v1/swipe"
    auth = {"Authorization": "Bearer REPLACE_MOBILE_TOKEN"}
    assert mdc.get(mobile + "/sites").status_code == 401
    assert "swipe_v1" in mdc.get("/api/media/v1/capabilities", headers=auth).json()["features"]
    rt.swipe.tube.base = "https://example.com"
    calls: list[str] = []

    async def sidecar(req: httpx.Request, **options: object) -> httpx.Response:
        assert "authorization" not in req.headers and "cookie" not in req.headers
        path = req.url.path
        calls.append(path)
        if path == "/api/sites":
            return httpx.Response(
                200,
                request=req,
                json={
                    "sites": [
                        {"id": "fixture"},
                        {"id": "slow"},
                        {"id": "disabled", "enabled": False},
                        {"id": "demo"},
                    ]
                },
            )
        if path == "/api/feed":
            if req.url.params["site"] == "slow":
                return httpx.Response(503, request=req)
            follow_up = "cursor" in req.url.params
            if follow_up:
                assert json.loads(req.url.params["cursor"]) == {"page": 2}
            return httpx.Response(
                200,
                request=req,
                json={
                    "items": [
                        {"id": "x", "pageUrl": "https://example.com/item"},
                        {"id": 2 if follow_up else 1},
                    ],
                    "nextCursor": None if follow_up else {"page": 2},
                },
            )
        if path == "/api/resolve":
            assert json.loads(req.content) == {
                "site": "fixture",
                "id": "x",
                "pageUrl": "https://example.com/item",
                "refresh": True,
            }
            return httpx.Response(
                200,
                request=req,
                json={
                    "url": "/old/api/hls?u=example",
                    "directUrl": "https://example.com/not-public",
                    "qualities": [
                        {"label": "A", "url": "/old/api/hls?u=example"},
                        {"label": "B", "url": "/api/site-settings?all=1"},
                    ],
                },
            )
        if path == "/api/hls":
            if req.url.params["u"] == "example":
                return httpx.Response(
                    200,
                    request=req,
                    headers={"content-type": "application/vnd.apple.mpegurl"},
                    stream=httpx.ByteStream(b"#EXTM3U\n#EXTINF:1,\n/mdc/api/swipe/hls?u=sample\n"),
                )
            assert req.headers["range"] == "bytes=0-2" and req.url.params["u"] == "sample"
            return httpx.Response(
                206, request=req, headers={"content-type": "video/mp2t"}, stream=httpx.ByteStream(b"abc")
            )
        raise AssertionError(path)

    monkeypatch.setattr(app.state.swipe_http, "send", sidecar)
    sites = mdc.get(mobile + "/sites", headers=auth).json()["sites"]
    assert {row["id"] for row in sites} == {"tube:fixture", "hpp:fixture", "tube:slow"}
    req = {"sites": ["tube:fixture", "hpp:fixture", "tube:slow"], "limit": 2}
    page = mdc.post(mobile + "/feed", headers=auth, json=req).json()
    assert [c["site"] for c in page["items"]] == ["tube:fixture", "hpp:fixture"]
    assert page["failures"] == ["slow"]
    next_request = {**req, "cursor": page["nextCursor"]}
    assert mdc.post(BASE + "/feed", json=next_request).status_code == 404
    page_two = mdc.post(mobile + "/feed", headers=auth, json=next_request).json()
    assert [c["id"] for c in page_two["items"]] == ["1"]
    assert calls.count("/api/feed") == 2
    page_three = mdc.post(
        mobile + "/feed", headers=auth, json={**req, "cursor": page_two["nextCursor"]}
    ).json()
    assert [c["id"] for c in page_three["items"]] == ["2"]
    assert not page_three["hasMore"]
    play = {"ticket": page["items"][0]["ticket"], "site": "tube:fixture", "reason": "refresh"}
    detail = mdc.post(mobile + "/detail", headers=auth, json=play).raise_for_status()
    assert detail.json()["episodes"][0]["id"] == "main" and "pageUrl" not in detail.text
    response = mdc.post(mobile + "/resolve", headers=auth, json=play)
    assert "example.com" not in response.text and len(response.json()["qualities"]) == 1
    href = response.json()["qualities"][0]["url"]
    assert href.startswith(mobile + "/tube/") and mdc.get(href).status_code == 401
    assert mdc.get(href.replace(mobile, BASE)).status_code == 404
    playlist = mdc.get(href, headers=auth).raise_for_status().text
    assert "sample" not in playlist
    segment = href.rsplit("/", 1)[0] + "/" + playlist.splitlines()[-1]
    assert mdc.get(segment, headers={**auth, "Range": "bytes=0-2"}).content == b"abc"
    assert mdc.post(BASE + "/feed", json={**req, "category": "1"}).status_code == 422
    assert mdc.post(BASE + "/feed", json={"sites": ["tube:disabled"]}).status_code == 502


def test_all_tube_sources_rotate_before_large_pages_are_drained(
    mdc: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.runtime.swipe.tube.base = "https://example.com"
    names = [f"site{n}" for n in range(51)]
    calls: list[str] = []

    async def catalog(req: httpx.Request, **options: object) -> httpx.Response:
        if req.url.path == "/api/sites":
            return httpx.Response(200, request=req, json={"sites": [{"id": name} for name in names]})
        calls.append(req.url.params["site"])
        return httpx.Response(200, request=req, json={"items": [{"id": n} for n in range(20)]})

    monkeypatch.setattr(app.state.swipe_http, "send", catalog)
    cursor = None
    seen: set[tuple[str, str]] = set()
    for _ in range(9):
        response = mdc.post(BASE + "/feed", json={"cursor": cursor}).raise_for_status().json()
        cursor = response["nextCursor"]
        for card in response["items"]:
            key = (card["site"], card["id"])
            assert key not in seen
            seen.add(key)
    assert {site for site, _ in seen} == {f"tube:{name}" for name in names}
    assert len(calls) == len(names)


def test_channel_home_catalog_search_and_detail(tmp_path: Path, mdc: TestClient) -> None:
    source = (Path(__file__).parent / "fixtures/swipe/sections.js").read_text()
    install(tmp_path, studio=source)
    site = "hpp:studio"
    request = {"site": site}
    caps = mdc.get(BASE + "/sites").json()["sites"][0]["capabilities"]
    assert {"home", "sections", "filters", "articles", "searchFilters", "suggest", "trending"} <= set(caps)
    home = mdc.post(BASE + "/home", json=request).raise_for_status().json()
    hero, row = home["items"]
    assert hero["layout"] == "banner" and hero["imageAspect"] == "landscape"
    assert row["more"] and row["title"] == "热门榜单"
    assert home["nextCursor"] and home["nextCursor"] != "second"
    nxt = {**request, "cursor": home["nextCursor"]}
    assert mdc.post(BASE + "/articles", json=nxt).status_code == 404
    assert mdc.post(BASE + "/home", json=nxt).json()["items"][0]["id"] == "archive"
    assert mdc.post(BASE + "/home", json={"site": "tube:studio"}).status_code == 422
    more = {"sites": [site], "section": "chart"}
    assert mdc.post(BASE + "/feed", json=more).json()["items"][0]["id"] == "c"
    assert mdc.post(BASE + "/feed", json={**more, "query": "a"}).status_code == 422
    categories = mdc.get(BASE + "/categories", params=request).json()
    assert categories[1]["children"][0]["label"] == "林雪"
    assert categories[2]["children"][0]["label"] == "旅行"
    params = {**request, "category": "short"}
    assert mdc.post(BASE + "/filters", json=params).json()["filters"][0]["multiple"]
    selected = {"sites": [site], "category": "short", "filters": {"place": ["hill", "coast"]}, "sort": "year"}
    picked = mdc.post(BASE + "/feed", json=selected).raise_for_status().json()["items"]
    assert picked[0]["title"] == "short/hill+coast/year"
    assert mdc.post(BASE + "/feed", json={**selected, "sort": "none"}).is_error
    assert mdc.post(BASE + "/feed", json={**selected, "sites": []}).status_code == 422
    assert mdc.post(BASE + "/suggest", json=request).json() == ["沿海", "群山"]
    assert mdc.post(BASE + "/suggest", json={**request, "query": "沿海"}).json() == ["沿海公路"]
    query = {"query": "海", "sites": [site], "filters": {"place": ["hill"]}}
    assert mdc.post(BASE + "/feed", json=query).json()["items"][0]["title"] == "海hill"
    card = {**request, "ticket": hero["items"][0]["ticket"]}
    entry = mdc.post(BASE + "/resolve", json=card).raise_for_status().json()["chosen"]
    refreshed = mdc.post(BASE + "/resolve", json={**card, "selection": entry, "reason": "refresh"})
    assert refreshed.raise_for_status().json()["qualities"][0]["label"] == "one"
    data = mdc.post(BASE + "/detail", json=card).raise_for_status().json()
    assert data["people"][0]["name"] == "林雪" and "旅行" in data["tags"] and data["score"] == 8.4
    assert len(data["episodes"]) == 2 and len(data["related"]) == 2
    play = {**card, "selection": {"id": "two", "playlistId": "main"}}
    assert mdc.post(BASE + "/resolve", json=play).json()["qualities"][0]["label"] == "two"


def test_mobile_article_blocks_media_and_revocation(mdc: TestClient, tmp_path: Path) -> None:
    source = (Path(__file__).parent / "fixtures/swipe/sections.js").read_text()
    install(tmp_path, studio=source)
    app.state.runtime.media_server_store.save(MediaServerSettings(media_client_token="REPLACE_MOBILE_TOKEN"))
    auth = {"Authorization": "Bearer REPLACE_MOBILE_TOKEN"}
    path = "/api/media/v1/swipe"
    request = {"site": "hpp:studio"}
    page = mdc.post(path + "/articles", headers=auth, json=request).raise_for_status().json()
    note = page["items"][0]
    assert note["kind"] == "article" and note["author"]["name"] == "小溪"
    card = {**request, "ticket": note["ticket"]}
    assert mdc.post(path + "/detail", json=card).status_code == 401
    response = mdc.post(path + "/detail", headers=auth, json=card).raise_for_status()
    assert all(value not in response.text for value in ("example.com", "bad()", "onclick", "contentHtml"))
    data = response.json()
    assert [b["kind"] for b in data["blocks"]] == ["heading", "text", "image", "quote"]
    assert data["blocks"][1]["text"] == "遇见大海"
    assert mdc.get(data["blocks"][2]["image"]).status_code == 401
    linked = {**request, "ticket": data["linked"]["ticket"]}
    assert mdc.post(path + "/detail", headers=auth, json=linked).json()["title"] == "沿海公路"
    quality = mdc.post(path + "/resolve", headers=auth, json=card).json()["qualities"][0]
    assert quality["url"].startswith(path + "/plugins/stream/")
    install(tmp_path)
    assert mdc.post(path + "/detail", headers=auth, json=card).status_code == 404
