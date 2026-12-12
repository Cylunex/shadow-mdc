"""Offline regressions for VOD search and bounded playlist probing."""

import httpx
import pytest

from shadow_mdc.services.playback import (
    VodProviderConfig,
    clear_m3u8_probe_cache,
    probe_m3u8_url,
    search_vod_provider,
)


async def test_vod_search_retries_compact_code_after_unusable_results() -> None:
    queries: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["wd"])
        rows = [{"vod_name": "ABC123", "type_id": 1, "vod_play_url": "HD$https://example.com/main.mp4"}]
        if queries[-1] == "abc-123":
            rows = [
                {"vod_name": "ABC-1234", "type_id": 1, "vod_play_url": "https://example.com/other.mp4"},
                {"vod_name": "ABC-123", "type_id": 2, "vod_play_url": "https://example.com/skip.mp4"},
                {"vod_name": "ABC-123", "type_id": 1, "vod_play_url": ""},
            ]
        return httpx.Response(200, json={"list": rows})

    provider = VodProviderConfig(name="fixture", base_url="https://example.com", whitelist_type_ids=[1])
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        sources = await search_vod_provider(provider, client, code="abc-123")
    assert queries == ["abc-123", "abc123"]
    assert [source.url for source in sources] == ["https://example.com/main.mp4"]


async def test_bad_vod_track_does_not_discard_other_parts() -> None:
    provider = VodProviderConfig(name="fixture", base_url="https://example.com")
    tracks = "CD1$https://[broken/video.mp4#CD2$https://example.com/part2.mp4"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"list": [{"vod_name": "ABC-123", "vod_play_url": tracks}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        sources = await search_vod_provider(provider, client, code="ABC-123")
    assert [source.url for source in sources] == ["https://example.com/part2.mp4"]


@pytest.mark.parametrize("bounds", [(1024, 4096), (4096, 1024)])
async def test_playlist_probe_cache_respects_size_limit(bounds: tuple[int, int]) -> None:
    clear_m3u8_probe_cache()
    requests = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, text="#EXTM3U\n" + "#EXTINF:2,\npart.ts\n" * 100)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        for limit in (*bounds, *bounds):
            result = await probe_m3u8_url(client, "https://example.com/size.m3u8", max_bytes=limit)
            assert result.reason == ("truncated" if limit == 1024 else "ok")
    assert requests == 2


@pytest.mark.parametrize("failure", ["timeout", "http_206"])
async def test_incomplete_playlist_is_not_reused_as_a_definitive_result(failure: str) -> None:
    clear_m3u8_probe_cache()
    requests = 0
    playlist = "#EXTM3U\n#EXTINF:2,\npart.ts\n"

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("read stalled", request=request)
            return httpx.Response(206, text=playlist, headers={"Content-Range": "bytes 0-25/90"})
        return httpx.Response(200, text=playlist + "#EXT-X-ENDLIST\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        url = "https://example.com/retry.m3u8"
        first = await probe_m3u8_url(client, url)
        assert not first.ok and first.reason == failure
        assert (await probe_m3u8_url(client, url)).ok
        assert (await probe_m3u8_url(client, url)).ok
    assert requests == 2
