"""Tube swipe FastAPI reverse-proxy (/api/swipe/*)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shadow_mdc.config import Settings
from shadow_mdc.swipe_proxy import create_swipe_proxy_router


def test_swipe_health_unset_upstream() -> None:
    # Settings may coerce empty; force blank via model if needed
    router = create_swipe_proxy_router(
        Settings.model_construct(swipe_upstream_url="", swipe_proxy_timeout_seconds=30.0)
    )

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        resp = client.get("/api/swipe/health")
        assert resp.status_code == 503
        assert resp.json().get("ok") is False


def test_swipe_proxy_maps_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    requests: list[httpx.Request] = []
    clients: list[object] = []

    class FakeStreamResp:
        status_code = 200
        headers = httpx.Headers({"content-type": "application/json", "x-test": "1"})

        async def aiter_raw(self) -> AsyncIterator[bytes]:
            yield b'{"ok":true}'

        async def aclose(self) -> None:
            return None

    class FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            clients.append(self)

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            await self.aclose()

        async def send(self, req: httpx.Request, stream: bool = False) -> FakeStreamResp:
            requests.append(req)
            seen.append(str(req.url))
            return FakeStreamResp()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    app = FastAPI()
    app.include_router(
        create_swipe_proxy_router(
            Settings.model_construct(
                swipe_upstream_url="http://127.0.0.1:8791",
                swipe_proxy_timeout_seconds=30.0,
            )
        )
    )
    with TestClient(app) as client:
        resp = client.get("/api/swipe/feed?limit=2")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert seen and seen[0].startswith("http://127.0.0.1:8791/api/feed")

        seen.clear()
        resp = client.get(
            "/api/swipe/api/hls?u=http://example.invalid/a.m3u8",
            headers={"Authorization": "Bearer secret", "Cookie": "user=secret"},
        )
        assert resp.status_code == 200
        assert "/api/hls" in seen[0]
        assert client.get("/api/swipe/health").json()["ok"] is True
        assert seen[-1].endswith("/api/sites")
        assert len(clients) == 1
        assert "authorization" not in requests[-1].headers and "cookie" not in requests[-1].headers

        seen.clear()
        for escaped in ("/api/swipe/api/%2e%2e/admin", "/api/swipe/%2E%2E/%2e%2e/index.html"):
            assert client.get(escaped).status_code == 400
        assert seen == []


def test_stream_lookup_keeps_active_session_ahead_of_new_probes() -> None:
    from shadow_mdc.services.tvbox_stream import BrowserStreams

    streams = BrowserStreams()
    first = streams.issue("a", "https://example.com/a.mp4", "", {}, allow_http=False, prefix="/p")
    active = first.split("/")[-2]
    for index in range(31):
        streams.issue("probe", f"https://example.com/{index}.mp4", "", {}, allow_http=False, prefix="/p")
        streams.lookup(active, "/p")
    streams.issue("probe", "https://example.com/late.mp4", "", {}, allow_http=False, prefix="/p")
    assert streams.lookup(active, "/p").site_id == "a"


async def test_feed_batch_isolates_an_unexpected_source_failure() -> None:
    from shadow_mdc.services.swipe.content import Card, Page
    from shadow_mdc.services.swipe.feed import FeedRequest, Lane, Source, SwipeHub

    hub = SwipeHub.__new__(SwipeHub)
    good = Source(id="hpp:good", name="good", version="1", capabilities=["feed"], kind="hpp")
    bad = Source(id="hpp:bad", name="bad", version="1", capabilities=["feed"], kind="hpp")

    async def read(lane: Lane, *args: object) -> Page:
        if lane.source is bad:
            raise RuntimeError("plugin bug")
        card = Card(id="1", title="ok", site="hpp:good", ticket="t", cover=None)
        return Page(items=[card], nextCursor=None)

    hub._read = read  # type: ignore[method-assign,assignment]
    query = FeedRequest()
    pages = await hub._batch([Lane(bad), Lane(good)], query, None, None, "")  # type: ignore[arg-type]
    assert pages[0] == (None, False)
    first, _ = pages[1]
    assert first is not None and [card.id for card in first.items] == ["1"]


def test_swipe_entry_mentions_tube(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shadow_mdc.api import app

    data_dir = tmp_path / "data"
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{data_dir / 'swipe.db'}")
    with TestClient(app) as client:
        body = client.get("/swipe/").text
        assert "刷流" in body
