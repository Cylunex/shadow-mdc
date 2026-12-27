import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from shadow_mdc.api import app
from shadow_mdc.db.models import ExternalIdentity, Library, MediaAsset, PanOfflineTask, Work
from shadow_mdc.services import tvbox_http, tvbox_stream
from shadow_mdc.services.media_server import MediaServerSettings
from shadow_mdc.services.pan import PanSettings
from shadow_mdc.services.strm_export import StrmEntry, export_source_scope, write_sidecar
from shadow_mdc.services.strm_relay import RelayTarget
from shadow_mdc.services.swipe import host
from shadow_mdc.services.swipe.catalog import PlayRequest
from shadow_mdc.services.swipe.posters import PosterCache
from shadow_mdc.services.swipe.tube import ExternalPlayback, Tube, TubeItem
from shadow_mdc.services.tvbox_stream import playback_account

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


@pytest.mark.parametrize("routed", [False, True])
def test_plugin_example_through_browser_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mdc: TestClient, routed: bool
) -> None:
    install(tmp_path, **{"sample.cms": EXAMPLE.read_text()})
    proxy = "http://proxy.example.com:8080"
    app.state.runtime.swipe.plugins.settings.proxy_url = proxy
    config = tmp_path / "playback-sites.local.json"
    direct = config.read_text()
    if routed:
        config.write_text(json.dumps({**json.loads(direct), "swipe_proxy_sites": ["sample.cms"]}))
    path = BASE
    calls: list[httpx.URL] = []
    drift = False

    @asynccontextmanager
    async def upstream(url: str, **options: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        assert options["allowed_hosts"] == {"example.com", "cdn.example.com"}
        assert options["proxy"] == (httpx.URL(proxy) if routed else None)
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
    assert mdc.get(card["cover"]).content == b"poster"
    assert sum(url.path == "/cover" for url in calls) == 1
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
    if routed:
        config.write_text(direct)
        assert mdc.get(quality["url"]).status_code == 404
        assert mdc.post(path + "/resolve", json=play).status_code == 404
    install(tmp_path)
    assert mdc.get(quality["url"]).status_code == 404
    assert mdc.post(path + "/resolve", json=play).status_code == 404


def test_plugin_proxy_misconfiguration_is_isolated(tmp_path: Path, mdc: TestClient) -> None:
    install(tmp_path, **{"sample.cms": EXAMPLE.read_text(), "fixture": PLUGIN})
    config = tmp_path / "playback-sites.local.json"
    entries = json.loads(config.read_text())
    config.write_text(json.dumps({**entries, "swipe_proxy_sites": ["sample.cms"]}))
    app.state.runtime.swipe.plugins.settings.proxy_url = "http://user:password@proxy.example.com"
    directory = mdc.get(BASE + "/sites").json()
    assert [site["id"] for site in directory["sites"]] == ["hpp:fixture"]
    assert directory["unavailable"] == 1
    config.write_text(json.dumps({**entries, "swipe_proxy_sites": "sample.cms"}))
    assert mdc.get(BASE + "/sites").json()["sites"] == []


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


PAGED = """
export const meta = {id:"paged", name:"Series", version:"1", protocol:1,
  requires:[{type:"api", name:"html.parse"}]};
export default () => ({
  feed: {list: () => ({items:[{id:"show", title:"Series"}, {id:"long", title:"Long", entryEpisodeId:"go"}]})},
  media: {
    getDetail({id}) {
      const episodes = Array.from({length: id === "long" ? 501 : 2}, (_, i) =>
        ({id:"e"+(i+1), title:"E"+(i+1), season:0, episodeNumber:i+1}));
      return {id, type:"anime", episodeCount:episodes.length+1, totalEpisodes:episodes.length+2,
        playlists:[{id:"p", label:"P", episodes, next:id==="show" ? "opaque" : null},
          {id:"q", label:"Q", episodes:[{id:"e1", title:"Other"}]}]};
    },
    listEpisodes({mediaId, playlistId, cursor}) {
      if (mediaId !== "show" || playlistId !== "p" || cursor !== "opaque") throw Error("bad");
      return {items:[{id:"e2"}, {id:"locked", locked:true}, {id:"e3", index:3, episodeNumber:3}]};
    },
    resolvePlayback({episodeId, playlistId}) {
      return {streams:[{format:"progressive",url:"https://example.com/movie.mp4",label:playlistId+episodeId}]};
    }
  }
});
"""


def test_paged_lists_are_bound_to_card_and_revision(tmp_path: Path, mdc: TestClient) -> None:
    install(tmp_path, paged=PAGED)
    card, other = mdc.post(BASE + "/feed", json={}).raise_for_status().json()["items"]
    detail = mdc.post(BASE + "/detail", json=card).raise_for_status().json()
    assert detail["type"] == "anime" and detail["episodeCount"] == 3 and detail["totalEpisodes"] == 4
    assert detail["episodes"][0]["season"] == 0 and detail["episodes"][0]["episodeNumber"] == 1
    assert detail["episodes"][-1]["season"] is None
    line, second = detail["playlists"]
    assert not line["complete"] and line["loaded"] == 2 and line["nextCursor"] != "opaque"
    assert second["nextCursor"] is None
    play = {**card, "selection": {"playlistId": "p", "id": "e3"}}
    assert mdc.post(BASE + "/resolve", json=play).is_error
    req = {**card, "playlistId": "p", "cursor": line["nextCursor"]}
    for wrong in ({"playlistId": "q"}, {"ticket": other["ticket"]}, {"cursor": "opaque"}):
        assert mdc.post(BASE + "/episodes", json={**req, **wrong}).status_code == 404
    page = mdc.post(BASE + "/episodes", json=req).raise_for_status().json()
    assert [e["id"] for e in page["episodes"]] == ["e3"]
    assert page["playlist"]["loaded"] == 3 and page["playlist"]["complete"]
    assert mdc.post(BASE + "/resolve", json=play).json()["qualities"][0]["label"] == "pe3"
    for line_id, episode in (("q", "e3"), ("p", "locked")):
        bad = {**card, "selection": {"playlistId": line_id, "id": episode}}
        assert mdc.post(BASE + "/resolve", json=bad).is_error
    install(tmp_path, paged=PAGED + "\n// changed")
    assert mdc.post(BASE + "/episodes", json=req).status_code == 404
    assert mdc.post(BASE + "/resolve", json=play).status_code == 404


def test_default_entry_does_not_reduce_real_episode_budget(tmp_path: Path, mdc: TestClient) -> None:
    install(tmp_path, paged=PAGED)
    card = mdc.post(BASE + "/feed", json={}).json()["items"][1]
    detail = mdc.post(BASE + "/detail", json=card).raise_for_status().json()
    assert len(detail["episodes"]) == 501 and detail["episodes"][0]["id"] == "go"
    play = {**card, "selection": {"playlistId": "p", "id": "e1"}}
    assert mdc.post(BASE + "/resolve", json=play).raise_for_status().json()["chosen"]["id"] == "e1"
    cursor = detail["playlists"][0]["nextCursor"]
    req = {**card, "playlistId": "p", "cursor": cursor}
    assert mdc.post(BASE + "/episodes", json=req).raise_for_status().json()["episodes"][0]["id"] == "e501"


def test_missing_requirement_rejected_before_initialization(tmp_path: Path, mdc: TestClient) -> None:
    install(tmp_path, paged=PAGED.replace("html.parse", "fixture.noSuchApi"))
    directory = mdc.get(BASE + "/sites").json()
    assert not directory["sites"] and directory["unavailable"] == 1
    assert directory["unsupported"] == {"hpp:paged": ["fixture.noSuchApi"]}
    install(tmp_path, paged=PAGED)
    assert "episodes" in mdc.get(BASE + "/sites").json()["sites"][0]["capabilities"]


def test_revision_fallback_never_overrides_disabling_or_changed_permissions(
    tmp_path: Path,
    mdc: TestClient,
) -> None:
    install(tmp_path, paged=PAGED)
    card = mdc.post(BASE + "/feed", json={}).raise_for_status().json()["items"][0]
    assert mdc.post(BASE + "/detail", json=card).is_success
    assert mdc.post(BASE + "/resolve", json={**card, "selection": {"id": "missing"}}).is_error
    status = mdc.get(BASE + "/sites").json()["checks"]["hpp:paged"]
    assert status["detail"] == "passed" and status["resolve"] == "failed" and status["search"] == "untested"
    install(tmp_path, paged=PAGED.replace("html.parse", "fixture.unsupported"))
    stale = mdc.get(BASE + "/sites").json()
    assert stale["stale"] == ["hpp:paged"] and len(stale["sites"]) == 1
    assert mdc.post(BASE + "/detail", json=card).is_success
    path = tmp_path / "playback-sites.local.json"
    config = json.loads(path.read_text())
    config["swipe_plugins"][0]["hosts"] = ["example.com"]
    path.write_text(json.dumps(config))
    assert not mdc.get(BASE + "/sites").json()["sites"]
    assert mdc.post(BASE + "/detail", json=card).status_code == 404
    install(tmp_path)
    assert not mdc.get(BASE + "/sites").json()["sites"]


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


def test_markup_plugin_with_scoped_http_and_codec(
    tmp_path: Path, mdc: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = """
    export const meta = {id:"html", protocol:1, version:"1", name:"HTML",
      settings:[{key:"layout",default:"card"}], defaultHeaders:{"Accept":"text/html"}};
    export default hg => ({
      feed:{async list(){
        const address = new URL("../cards?q=a+b", hg.endpoint.url("/a/item"));
        if (address.pathname !== "/cards" || address.searchParams.get("q") !== "a b") throw Error();
        const {data} = await hg.http.fetch({url:address.pathname});
        const root = hg.html.parse(data);
        const row = root.first("#list > li." + hg.settings.get("layout") + "[data-id]");
        if (root.tag !== "#document" || row.parent().children().length !== 2 ||
            row.select("a[href^='/'], span").length !== 2 || row.ownText() !== "A" ||
            !row.html().includes("<span>") || row.first("img") !== null) throw Error();
        const code = hg.codec.base64Encode(row.attr("data-id"),{urlSafe:true,pad:false});
        const key = hg.codec.utf8Decode(hg.codec.base64Decode(code));
        return {items:[{id:key,title:row.first("a").text(),entryEpisodeId:"1"}]};
      }},
      media:{resolvePlayback:()=>({streams:[{url:"/a.mp4",format:"progressive"}]})}
    });
    """
    install(tmp_path, html=source)

    @asynccontextmanager
    async def fake(url: str, **kwargs: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        assert url == "https://example.com/cards"
        assert kwargs["headers"] == {"Accept": "text/html"}
        doc = '<ul id="list"><li class="card" data-id="片1">A<a href="/play">B  &amp; <span>C</span></a></li>'
        yield httpx.URL(url), httpx.Response(200, stream=httpx.ByteStream((doc + "<li></li></ul>").encode()))

    monkeypatch.setattr(host, "open_remote", fake)
    page = mdc.post(BASE + "/feed", json={"sites": ["hpp:html"]}).raise_for_status().json()
    assert page["items"][0]["title"] == "B & C"
    assert page["items"][0]["id"] == "片1"


def sample_files(tmp_path: Path) -> None:
    path = tmp_path / "A.mp4"
    path.write_bytes(b"abcdefgh")
    duplicate = tmp_path / "B.mp4"
    duplicate.hardlink_to(path)
    with app.state.runtime.database.session() as db:
        db.add(Library(id="library", name="Library", root_path=str(tmp_path)))
        db.add(Work(id="work", title="Movie", primary_code="ABC-123"))
        db.flush()
        for i, file in enumerate([path, duplicate]):
            db.add(
                MediaAsset(
                    id=f"asset{i}", library_id="library", path=str(file), hints={}, size=8, work_id="work"
                )
            )


def test_queue_paging_and_reordered_playlist(tmp_path: Path, mdc: TestClient) -> None:
    sample_files(tmp_path)
    install(tmp_path, paged=PAGED.replace('title:"Series"', 'title:"ABC-123"'))
    route = BASE + "/queue"
    payload = {"mode": "mixed", "sites": ["hpp:paged"]}
    cards = mdc.post(route + "/page", json=payload).raise_for_status().json()["items"]
    card = next(c for c in cards if c["site"] == "queue")
    detail = mdc.post(route + "/detail", json=card).raise_for_status().json()
    line = detail["playlists"][0]
    first = detail["episodes"][1]
    request = {**card, "playlistId": line["id"], "cursor": line["nextCursor"]}
    extra = mdc.post(route + "/episodes", json=request).raise_for_status().json()
    episode = extra["episodes"][0]
    assert episode["playlistId"] == line["id"] and episode["episodeNumber"] == 3
    for selected, label in [(episode, "pe3"), (first, "pe1")]:
        play = mdc.post(route + "/resolve", json={**card, "selection": selected}).raise_for_status().json()
        assert play["chosen"]["id"] == selected["id"]
        assert play["qualities"][0]["label"] == label
        assert len(play["episodes"]) == 5
    install(
        tmp_path,
        paged=PAGED.replace('title:"Series"', 'title:"ABC-123"').replace(
            'label:"P", episodes,', 'label:"P", episodes:episodes.reverse(),'
        ),
    )
    new_cards = mdc.post(route + "/page", json=payload).raise_for_status().json()["items"]
    renewed = next(c for c in new_cards if c["site"] == "queue")
    replay = mdc.post(route + "/resolve", json={**renewed, "selection": first}).raise_for_status().json()
    assert replay["qualities"][0]["label"] == "pe1" and replay["chosen"]["title"].endswith("E1")
    old = {"id": first["id"].rsplit("-", 1)[0]}
    assert mdc.post(route + "/resolve", json={**renewed, "selection": old}).status_code == 404


def test_queue_work_identity_and_scoped_range(tmp_path: Path, mdc: TestClient) -> None:
    sample_files(tmp_path)
    (tmp_path / "A.zh.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    source = PLUGIN.replace('title:"A"', 'title:"ABC-123"')
    install(tmp_path, fixture=source, other=source.replace('id:"fixture"', 'id:"other"'))
    payload = {"mode": "mixed", "sites": ["hpp:fixture", "hpp:other"], "seed": 3}
    page = mdc.post(BASE + "/queue/page", json=payload).raise_for_status().json()
    assert len(page["items"]) == 1
    card = page["items"][0]
    assert card["site"] == "queue" and card["id"] == "work"
    req = {"ticket": card["ticket"]}
    detail = mdc.post(BASE + "/queue/detail", json=req).raise_for_status().json()
    assert [ep["line"] for ep in detail["episodes"]] == ["本库", "在线", "在线"]
    play = mdc.post(BASE + "/queue/resolve", json=req).raise_for_status().json()
    url = play["qualities"][0]["url"]
    assert "Hi" in mdc.get(play["subtitles"][0]["url"]).text
    assert str(tmp_path) not in json.dumps(play)
    assert mdc.get(url, headers={"Range": "bytes=1-2"}).content == b"bc"
    remote = {**req, "selection": {"id": detail["episodes"][2]["id"]}}
    selected = mdc.post(BASE + "/queue/resolve", json=remote).raise_for_status().json()
    assert selected["qualities"][0]["url"].startswith(BASE + "/plugins/stream/")
    assert mdc.get(url + "extra").status_code == 404
    (tmp_path / "A.mp4").unlink()
    assert mdc.get(url).status_code == 404
    assert (
        mdc.post(BASE + "/queue/page", json={**payload, "cursor": page["nextCursor"], "seed": 4}).status_code
        == 404
    )


def test_link_unlink_and_reassociation(tmp_path: Path, mdc: TestClient) -> None:
    sample_files(tmp_path)
    install(tmp_path, fixture=PLUGIN)
    page = mdc.post(BASE + "/feed", json={}).json()
    item = page["items"][0]
    link = {"ticket": item["ticket"], "site": item["site"]}
    assert mdc.post(BASE + "/queue/link", json=link).json() == {"workId": None}
    assert mdc.post(BASE + "/queue/link", json={**link, "workId": "work"}).json() == {"workId": "work"}
    assert mdc.post(BASE + "/queue/link", json={**link, "workId": "other"}).status_code == 409
    assert (
        mdc.post(BASE + "/queue/link", json={**link, "ticket": "bogus", "workId": "work"}).status_code == 404
    )
    cards = mdc.post(BASE + "/queue/page", json={"workId": "work"}).raise_for_status().json()["items"]
    assert cards[0]["siteName"] == "本库 · 在线"
    assert len(mdc.post(BASE + "/queue/page", json={}).json()["items"]) == 1
    assert mdc.post(BASE + "/queue/link", json={**link, "workId": "work", "unlink": True}).json() == {
        "workId": None
    }
    assert len(mdc.post(BASE + "/queue/page", json={}).json()["items"]) == 2


@pytest.mark.parametrize(
    "title",
    ["ABC-123 Film", "【高清】\uff21\uff22\uff23\uff0d\uff11\uff12\uff13 正片", "[HD] abc_123: Movie"],
)
def test_queue_remembers_a_verified_number_across_mixes(
    tmp_path: Path,
    mdc: TestClient,
    title: str,
) -> None:
    sample_files(tmp_path)
    source = PLUGIN.replace(
        "  home:",
        '  search: {search: () => ({items:[{id:"search",title:'
        + json.dumps(title)
        + ',entryEpisodeId:"start"}]})}, home:',
    )
    install(tmp_path, fixture=source, other=source.replace('id:"fixture"', 'id:"other"'))
    path = BASE + "/queue"
    sites = ["hpp:fixture", "hpp:other"]
    found = mdc.post(path + "/page", json={"sites": sites, "query": "ABC-123"}).raise_for_status().json()
    assert [row["id"] for row in found["items"]] == ["work"]
    # The subsequent home page doesn't contain the search result.
    result = mdc.post(path + "/page", json={"sites": sites[:1]}).raise_for_status().json()
    assert {row["id"] for row in result["items"]} == {"work", "x"}
    ticket = next(row["ticket"] for row in result["items"] if row["id"] == "work")
    detail = mdc.post(path + "/detail", json={"ticket": ticket}).raise_for_status().json()
    assert [(row["site"], row["id"]) for row in detail["related"]] == [("hpp:fixture", "search")]
    library = mdc.post(path + "/page", json={"mode": "library"}).json()["items"]
    assert library[0]["siteName"] == "本库"
    # A single-card page may be full before the queue requests any online feed.
    first = mdc.post(path + "/page", json={"limit": 1}).raise_for_status().json()["items"][0]
    assert first["siteName"] == "本库 · 在线"
    # Neither a removed module nor a changed revision may reappear from the recent cache.
    install(tmp_path, fixture=source + "\n// new revision")
    focused = mdc.post(path + "/page", json={"workId": "work"}).raise_for_status().json()["items"]
    assert focused[0]["siteName"] == "本库"


@pytest.mark.parametrize("title", ["Text ABC-123", "ABC-1234", "ABC-123-A", "ABC-123 Movie XYZ-999"])
def test_queue_does_not_merge_partial_or_conflicting_numbers(
    tmp_path: Path,
    mdc: TestClient,
    title: str,
) -> None:
    sample_files(tmp_path)
    install(tmp_path, fixture=PLUGIN.replace('title:"A"', f'title:"{title}"'))
    page = mdc.post(BASE + "/queue/page", json={}).raise_for_status().json()
    assert {row["site"] for row in page["items"]} == {"queue", "hpp:fixture"}


def test_queue_token_boundary_and_cursor(tmp_path: Path, mdc: TestClient) -> None:
    sample_files(tmp_path)
    install(tmp_path, fixture=PLUGIN)
    mobile = "/api/media/v1/swipe"
    rt = app.state.runtime
    rt.media_server_store.save(MediaServerSettings(media_client_token="REPLACE_MOBILE_TOKEN"))
    owner = {"Authorization": "Bearer REPLACE_MOBILE_TOKEN"}

    def session(library: bool) -> dict[str, str]:
        res = (
            mdc.post(mobile + "/session", headers=owner, params={"library": library})
            .raise_for_status()
            .json()
        )
        return {"Authorization": "Bearer " + res["token"]}

    limited = session(False)
    authorized = session(True)
    route = mobile + "/queue/page"
    assert mdc.post(route, headers=limited, json={}).status_code == 401
    assert mdc.post(mobile + "/session?library=true", headers=limited).status_code == 401
    assert mdc.get("/api/media/v1/works", headers=authorized).status_code == 401
    assert mdc.post(mobile + "/queue/link", headers=authorized, json={}).status_code in (404, 405)
    first = mdc.post(route, headers=authorized, json={"limit": 1}).raise_for_status().json()
    assert len(first["items"]) == 1 and first["hasMore"]
    second = mdc.post(route, headers=authorized, json={"cursor": first["nextCursor"], "limit": 1}).json()
    assert [c["site"] for c in second["items"]] == ["hpp:fixture"]
    req = {"ticket": first["items"][0]["ticket"]}
    assert mdc.post(BASE + "/queue/resolve", json=req).status_code == 404
    src = mdc.post(mobile + "/queue/resolve", json=req, headers=owner).json()["qualities"][0]["url"]
    assert mdc.get(src, headers=limited).status_code == 401
    assert mdc.get(src, headers=authorized).content == b"abcdefgh"
    assert mdc.delete(mobile + "/session", headers=authorized).status_code == 204
    assert mdc.get(src, headers=authorized).status_code == 401


def test_queue_uses_only_matching_cloud_manifest(tmp_path: Path, mdc: TestClient) -> None:
    sample_files(tmp_path)
    rt = app.state.runtime
    cfg = PanSettings(strm_output_root=str(tmp_path), offline_directory_id="one")
    rt.pan_service.config_store.save(cfg)
    scope = export_source_scope(rt.pan_service.source_fingerprint())
    entries = [StrmEntry("A.strm", "12345"), StrmEntry("B.strm", "12345")]
    write_sidecar(tmp_path, "ABC-123", entries, work_id="work", source_scope=scope)
    with rt.database.session() as db:
        db.add(
            PanOfflineTask(
                work_id="work",
                info_hash="a" * 40,
                directory_id="one",
                status="done",
                strm_path=str(tmp_path / "A.strm"),
            )
        )

    def available() -> list[dict[str, str]]:
        row = mdc.post(BASE + "/queue/page", json={"mode": "library"}).json()["items"][0]
        return list(mdc.post(BASE + "/queue/detail", json={"ticket": row["ticket"]}).json()["episodes"])

    options = available()
    assert [ep["line"] for ep in options] == ["本库", "网盘"]
    assert "12345" not in options[1]["id"]
    rt.pan_service.config_store.save(cfg.model_copy(update={"offline_directory_id": "two"}))
    assert len(available()) == 1
    rt.pan_service.config_store.save(cfg)
    write_sidecar(tmp_path, "ABC-123", entries, work_id="other", source_scope=scope)
    assert len(available()) == 1


async def test_hpp_cache_isolation_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    script = """
    export const meta = {id:"demo",protocol:1,version:"1",name:"Demo"};
    export default hg => ({
      catalog:{async getCategories() {
        const count=(await hg.storage.get("count") || 0)+1;
        await hg.storage.set("count",count,{ttlSec:15});
        return [count];
      },list(){}}, media:{resolvePlayback(){}}
    });"""
    config = host.Registration(id="demo", hosts=frozenset())
    first = host.Module(config, script, "a")
    second = host.Module(config, script, "b")
    assert await host.invoke(first, "categories") == {"items": [1]}
    assert await host.invoke(first, "categories") == {"items": [2]}
    assert await host.invoke(second, "categories") == {"items": [1]}
    monkeypatch.setattr(host, "time", lambda: 1e12)
    assert await host.invoke(first, "categories") == {"items": [1]}


def test_explicit_link_restored_with_episodes_and_scoped_to_station(tmp_path: Path, mdc: TestClient) -> None:
    sample_files(tmp_path)
    source = (Path(__file__).parent / "fixtures/swipe/sections.js").read_text()
    install(tmp_path, studio=source)
    card = mdc.post(BASE + "/feed", json={}).json()["items"][0]
    req = {"ticket": card["ticket"], "site": card["site"], "workId": "work"}
    assert mdc.post(BASE + "/queue/link", json=req).raise_for_status().json()["workId"] == "work"
    rt = app.state.runtime
    rt.queue.recent.clear()
    rt.media_server_store.save(MediaServerSettings(media_client_token="REPLACE_TOKEN"))
    headers = {"Authorization": "Bearer REPLACE_TOKEN"}
    prefix = "/api/media/v1/swipe/queue"
    response = mdc.post(prefix + "/page", headers=headers, json={"workId": "work"}).raise_for_status().json()
    ticket = response["items"][0]["ticket"]
    detail = mdc.post(prefix + "/detail", headers=headers, json={"ticket": ticket}).raise_for_status().json()
    assert len(detail["episodes"]) == 3 and "下集" in detail["episodes"][2]["title"]
    pick = {"ticket": ticket, "selection": {"id": detail["episodes"][2]["id"]}}
    line = mdc.post(prefix + "/resolve", headers=headers, json=pick).raise_for_status().json()
    assert line["qualities"][0]["label"] == "two"
    assert line["qualities"][0]["url"].startswith("/api/media/v1/swipe/plugins/")
    restricted = mdc.post(BASE + "/queue/page", json={"workId": "work", "sites": ["tube:other"]}).json()
    assert restricted["items"][0]["siteName"] == "本库"
    assert mdc.post(BASE + "/queue/link", json={**req, "unlink": True}).status_code == 200
    assert mdc.post(prefix + "/resolve", headers=headers, json=pick).status_code == 404


def test_ambiguous_codes_and_similar_titles_remain_separate(tmp_path: Path, mdc: TestClient) -> None:
    sample_files(tmp_path)
    with app.state.runtime.database.session() as db:
        db.add(Work(id="duplicate", title="Movie", primary_code="ABC-123"))
    source = PLUGIN.replace('title:"A"', 'title:"ABC-123"')
    other = PLUGIN.replace('id:"fixture"', 'id:"other"').replace('title:"A"', 'title:"Movie"')
    install(tmp_path, fixture=source, other=other)
    payload = {"mode": "mixed", "sites": ["hpp:fixture", "hpp:other"]}
    result = mdc.post(BASE + "/queue/page", json=payload).raise_for_status().json()
    assert {row["site"] for row in result["items"]} == {"queue", "hpp:fixture", "hpp:other"}


@pytest.mark.parametrize("backend", ["115_open", "openlist"])
def test_queue_relays_cloud_bytes_without_leaking_credentials(
    tmp_path: Path,
    mdc: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    sample_files(tmp_path)
    rt = app.state.runtime
    cfg = PanSettings(
        strm_output_root=str(tmp_path),
        pan_backend=backend,
        openlist_base_url="https://example.com",
        openlist_offline_path="/files",
    )
    rt.pan_service.config_store.save(cfg)
    file = "/files/movie.mp4" if backend == "openlist" else "12345"
    write_sidecar(
        tmp_path,
        "ABC-123",
        [StrmEntry("Movie.strm", file)],
        work_id="work",
        source_scope=export_source_scope(rt.pan_service.source_fingerprint()),
    )
    with rt.database.session() as db:
        db.add(
            PanOfflineTask(
                work_id="work",
                info_hash="b" * 40,
                directory_id="one",
                status="done",
                strm_path=str(tmp_path / "Movie.strm"),
                backend=backend,
            )
        )

    async def relay(file_id: str, ua: str) -> RelayTarget:
        assert file_id == file
        return RelayTarget("https://cdn.example.com/file", "download")

    async def redirect(req: httpx.Request, **kwargs: object) -> httpx.Response:
        assert req.url.path == "/d/files/movie.mp4"
        assert req.headers["range"] == "bytes=2-3" and "authorization" not in req.headers
        return httpx.Response(302, request=req, headers={"Location": "https://cdn.example.com/file"})

    @asynccontextmanager
    async def remote(url: str, **options: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        assert url == "https://cdn.example.com/file"
        assert options["headers"] == {"User-Agent": "player", "Range": "bytes=2-3"}
        yield (
            httpx.URL(url),
            httpx.Response(
                206,
                request=httpx.Request("GET", url),
                headers={"content-range": "bytes 2-3/4", "content-type": "video/mp4"},
                stream=httpx.ByteStream(b"cd"),
            ),
        )

    monkeypatch.setattr(rt.strm_relay, "resolve", relay)
    monkeypatch.setattr(rt.http, "send", redirect)
    monkeypatch.setattr(tvbox_stream, "open_remote", remote)
    mobile = "/api/media/v1/swipe/queue"
    rt.media_server_store.save(MediaServerSettings(media_client_token="REPLACE_TOKEN"))
    auth = {"Authorization": "Bearer REPLACE_TOKEN"}
    card = mdc.post(mobile + "/page", json={"mode": "library"}, headers=auth).json()["items"][0]
    detail = mdc.post(mobile + "/detail", headers=auth, json={"ticket": card["ticket"]}).json()
    req = {"ticket": card["ticket"], "selection": {"id": detail["episodes"][1]["id"]}}
    line = mdc.post(mobile + "/resolve", json=req, headers=auth).raise_for_status().json()
    url = line["qualities"][0]["url"]
    assert file not in url and "example.com" not in url
    data = mdc.get(url, headers={**auth, "User-Agent": "player", "Range": "bytes=2-3"})
    assert data.status_code == 206 and data.content == b"cd"
    assert data.headers["content-range"] == "bytes 2-3/4"
    assert "location" not in data.headers
    write_sidecar(tmp_path, "ABC-123", [], work_id="work")
    assert mdc.get(url, headers=auth).status_code == 404


def test_tube_external_variant_uses_checked_transport(
    mdc: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tube = app.state.runtime.swipe.tube
    monkeypatch.setattr(tube, "base", "https://example.com")
    root = tube.sessions.issue(
        "fixture", "https://example.com/api/hls?u=abc", "", {}, allow_http=True, prefix=BASE + "/tube"
    )

    async def sidecar(req: httpx.Request, **kwargs: object) -> httpx.Response:
        assert req.url.host == "example.com" and req.url.path == "/api/hls"
        body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nhttps://cdn.example.com/child.m3u8\n"
        return httpx.Response(
            200,
            request=req,
            headers={"content-type": "application/vnd.apple.mpegurl"},
            stream=httpx.ByteStream(body),
        )

    @asynccontextmanager
    async def public(url: str, **kwargs: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        assert kwargs["headers"] == {} and url == "https://cdn.example.com/child.m3u8"
        yield (
            httpx.URL(url),
            httpx.Response(
                200,
                request=httpx.Request("GET", url),
                stream=httpx.ByteStream(b"#EXTM3U\n#EXTINF:5,\nsample.ts\n"),
            ),
        )

    monkeypatch.setattr(app.state.swipe_http, "send", sidecar)
    monkeypatch.setattr(tvbox_stream, "open_remote", public)
    manifest = mdc.get(root).raise_for_status().text
    assert "example.com" not in manifest
    sub = root.rsplit("/", 1)[0] + "/" + manifest.splitlines()[-1]
    text = mdc.get(sub).raise_for_status().text
    assert "#EXTINF" in text and "sample.ts" not in text


def test_only_matching_station_identity_can_join_and_unlink_prevents_rematching(
    tmp_path: Path,
    mdc: TestClient,
) -> None:
    sample_files(tmp_path)
    install(tmp_path, fixture=PLUGIN, other=PLUGIN.replace('id:"fixture"', 'id:"other"'))
    with app.state.runtime.database.session() as db:
        db.add(ExternalIdentity(work_id="work", provider="hpp:fixture", value="x", normalized_value="x"))
    page = mdc.post(BASE + "/queue/page", json={}).raise_for_status()
    assert "no-store" in page.headers["cache-control"]
    assert {card["site"] for card in page.json()["items"]} == {"queue", "hpp:other"}
    merged = next(c for c in page.json()["items"] if c["site"] == "queue")
    item = mdc.post(BASE + "/queue/detail", json={"ticket": merged["ticket"]}).json()["related"][0]
    assert item["site"] == "hpp:fixture"
    req = {"site": item["site"], "ticket": item["ticket"], "workId": "work", "unlink": True}
    assert mdc.post(BASE + "/queue/link", json=req).status_code == 200
    assert len(mdc.post(BASE + "/queue/page", json={}).json()["items"]) == 3


def test_swipe_session_persists_across_hub_restart(tmp_path: Path) -> None:
    from shadow_mdc.config import Settings
    from shadow_mdc.services.swipe.feed import SwipeHub

    settings = Settings(data_dir=tmp_path)
    hub = SwipeHub(settings)
    session = hub.login("owner-token", library=True)
    auth = "Bearer " + session.token
    assert hub.authenticated("owner-token", auth, library=True)
    session_file = tmp_path / "swipe-sessions.json"
    assert session_file.is_file() and session_file.stat().st_mode & 0o077 == 0
    assert session.token not in session_file.read_text(encoding="utf-8")

    restarted = SwipeHub(settings)
    assert restarted.authenticated("owner-token", auth, library=True)
    assert not restarted.authenticated("rotated-token", auth, library=True)
    restarted.logout("owner-token", auth)
    assert not SwipeHub(settings).authenticated("owner-token", auth, library=True)


@pytest.mark.asyncio
async def test_catalog_caches_facets_and_recovers_transient_describe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shadow_mdc.config import Settings
    from shadow_mdc.services.swipe import catalog

    install(tmp_path, **{"sample.cms": EXAMPLE.read_text()})
    settings = Settings(
        data_dir=tmp_path,
        playback_sites_path=tmp_path / "playback-sites.local.json",
    )
    store = catalog.PluginCatalog(settings)
    calls: list[str] = []
    fail_describe = True

    async def fake_invoke(module: host.Module, action: host.Action, params: object = None) -> object:
        calls.append(action)
        if action == "describe":
            if fail_describe:
                raise TimeoutError("transient")
            return {"id": "sample.cms", "name": "Sample", "version": "1.0", "capabilities": ["catalog"]}
        if action == "categories":
            return {"items": [{"id": "1", "label": "一"}]}
        if action == "filters":
            return {"filters": [], "sorts": []}
        raise AssertionError(action)

    monkeypatch.setattr(catalog, "invoke", fake_invoke)
    first = await store.directory()
    assert first.sites == [] and first.unavailable == 1
    assert calls == ["describe"]
    # Cached briefly during cooldown
    assert (await store.directory()).sites == []
    assert calls == ["describe"]
    # Recovers once transient failure TTL expires
    from time import monotonic as now_monotonic

    fail_describe = False
    clock = now_monotonic() + catalog._DESCRIBE_FAILURE_TTL + 1
    monkeypatch.setattr(catalog, "monotonic", lambda: clock)
    recovered = await store.directory()
    assert len(recovered.sites) == 1 and recovered.unavailable == 0
    assert calls == ["describe", "describe"]

    # Categories and filters are cached per module revision
    assert (await store.categories("sample.cms"))[0].id == "1"
    assert (await store.categories("sample.cms"))[0].id == "1"
    await store.filters("sample.cms", "1")
    await store.filters("sample.cms", "1")
    assert calls.count("categories") == 1 and calls.count("filters") == 1


def test_refused_plugin_reports_retry_and_preserves_explicit_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mdc: TestClient
) -> None:
    install(tmp_path, **{"sample.cms": EXAMPLE.read_text().replace("UPSTREAM_CHANGED", "UPSTREAM_ERROR")})
    status = 403

    @asynccontextmanager
    async def upstream(url: str, **options: object) -> AsyncIterator[tuple[httpx.URL, httpx.Response]]:
        yield (
            httpx.URL(url),
            httpx.Response(
                status,
                stream=httpx.ByteStream(b'{"list":[],"pagecount":1}' if status == 200 else b"Forbidden"),
                request=httpx.Request("GET", url),
            ),
        )

    monkeypatch.setattr(host, "open_remote", upstream)
    site = "hpp:sample.cms"
    response = mdc.post(BASE + "/home", json={"site": site})
    assert response.status_code == 503 and response.headers["retry-after"] == "120"
    assert "403" in response.json()["detail"]
    assert any(key[0] == site for key in app.state.runtime.swipe._refusals)
    assert mdc.post(BASE + "/feed", json={"sites": [site], "category": "1"}).status_code == 503
    retry = (
        mdc.post(BASE + "/feed", json={"sites": [site], "retryPages": True})
        .raise_for_status()
        .json()["retries"][0]
    )
    assert "403" in retry["message"]
    status = 200
    assert not mdc.post(BASE + "/feed", json={"sites": [site]}).raise_for_status().json()["retries"]
    assert not app.state.runtime.swipe._refusals


def test_external_playback_uses_only_original_safe_card() -> None:
    async def run() -> None:
        tube = Tube("http://example.com")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                422, headers={"X-Swipe-Playback": "external"}, json={"page": "https://other.example.com"}
            )

        original = "https://example.com/videos/one"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for url in (original, original + "?key=1", "javascript:bad", "https://user@example.com"):
                tube.cards["issued"] = (playback_account.get(), "sample", TubeItem(id="one", pageUrl=url))
                request = PlayRequest(ticket="issued")
                with pytest.raises(LookupError):
                    await tube.resolve(client, "wrong", request, "")
                if url == original:
                    with pytest.raises(ExternalPlayback) as error:
                        await tube.resolve(client, "sample", request, "")
                    assert error.value.url == original
                else:
                    with pytest.raises(httpx.HTTPStatusError):
                        await tube.resolve(client, "sample", request, "")

    asyncio.run(run())


def test_original_player_cannot_change_card_id_and_origin() -> None:
    async def run() -> None:
        tube = Tube("http://example.com")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"officialEmbed": True, "url": "https://other.example.com/embed/evil"}
            )

        original = "https://example.com/videos/one"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for url in (
                original,
                original + "?k=v",
                "https://example.com/videos/other",
                "https://user@example.com/videos/one",
                "http://example.com/videos/one",
            ):
                tube.cards["issued"] = (playback_account.get(), "sample", TubeItem(id="one", pageUrl=url))
                request = PlayRequest(ticket="issued")
                if url == original:
                    result = await tube.resolve(client, "sample", request, "")
                    assert not result.qualities and result.official_page == original
                else:
                    with pytest.raises(tvbox_http.TvBoxError):
                        await tube.resolve(client, "sample", request, "")

    asyncio.run(run())


async def test_tube_posters_coalesce_across_tickets_and_check_account() -> None:
    tube = Tube("http://example.com")
    calls = 0

    async def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return httpx.Response(200, content=b"poster", headers={"content-type": "image/jpeg"})

    item = TubeItem(id="123", cover="https://cdn.example.com/picture")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        tickets = [tube.issue("fixture", item, BASE).ticket for _ in range(5)]
        images = await asyncio.gather(*(tube.poster(client, key) for key in tickets))
        assert all(image.body == b"poster" for image in images)
        await tube.poster(client, tickets[0])
        assert calls == 1
        token = playback_account.set("other")
        try:
            with pytest.raises(LookupError):
                await tube.poster(client, tickets[0])
            await tube.poster(client, tube.issue("fixture", item, BASE).ticket)
            assert calls == 2
        finally:
            playback_account.reset(token)


async def test_posters_evict_by_bytes_and_skip_failed_requests() -> None:
    cache = PosterCache(max_bytes=5)
    calls = 0

    async def fetch() -> tuple[bytes, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise LookupError
        return b"abc", "image/jpeg"

    with pytest.raises(LookupError):
        await cache.get("test", "1", "a", fetch)
    for revision, key in [("1", "a"), ("1", "a"), ("2", "a"), ("2", "b"), ("2", "a")]:
        assert (await cache.get("test", revision, key, fetch))[0] == b"abc"
    assert calls == 5
