"""STRM maintenance and incremental Emby updates using local fixtures."""

import asyncio
import json
import threading
from pathlib import Path

import httpx
import pytest

from shadow_mdc import api
from shadow_mdc.config import Settings
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.services.media_server import MediaServerSettings, MediaServerStore
from shadow_mdc.services.obsolete_exports import ObsoleteExportQueue
from shadow_mdc.services.pan import PanService, PanSettings, RemoteVideo
from shadow_mdc.services.pan_poller import PanOfflinePoller
from shadow_mdc.services.strm_export import export_work


async def test_emby_retry_uses_fresh_pool_while_shared_pool_is_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    clients: list[httpx.AsyncClient] = []
    attempts: list[list[str]] = []

    def make_client(settings: Settings, *, max_connections: int) -> httpx.AsyncClient:
        def post(request: httpx.Request) -> httpx.Response:
            if client is api.app.state.runtime.http:
                raise httpx.PoolTimeout("shared pool exhausted")
            assert request.url.path == "/Library/Media/Updated"
            paths = [item["Path"] for item in json.loads(request.content)["Updates"]]
            attempts.append(paths)
            if len(attempts) == 2:
                raise httpx.ConnectError("disconnected")
            return httpx.Response(204)

        client = httpx.AsyncClient(transport=httpx.MockTransport(post))
        clients.append(client)
        return client

    monkeypatch.setattr(api, "_http_client", make_client)
    async with api.lifespan(api.app):
        runtime: api.Runtime = api.app.state.runtime
        runtime.media_server_store.save(MediaServerSettings(
            enabled=True, base_url="https://emby.example.com", api_key="fixture",
        ))
        notifier = runtime.pan_poller.notifier
        baseline = len(clients)
        paths = [f"/media/{i}" for i in range(201)]
        notifier.enqueue(paths, "Created")
        first = await notifier.flush()
        assert not first.ok and first.sent == 200
        assert notifier.pending == {paths[-1]: "Created"}
        assert len(clients) == baseline + 1 and clients[-1].is_closed
        assert notifier.retry_now() == 1
        assert (await notifier.flush()).ok
        assert not notifier.pending
        assert attempts == [paths[:200], paths[200:], paths[200:]]
        assert len(clients) == baseline + 2 and clients[-1].is_closed
        assert not runtime.http.is_closed


def _poller(tmp_path: Path, http: httpx.AsyncClient) -> PanOfflinePoller:
    database = Database(f"sqlite:///{tmp_path / 'catalog.db'}")
    database.initialize()
    pan = PanService(data_dir=tmp_path)
    pan.save_settings({
        "strm_enabled": True, "strm_mode": "relay", "strm_output_root": str(tmp_path / "export"),
        "strm_public_base_url": "https://example.com", "strm_emby_root": "/media",
        "strm_layout_template": "{studio}/{code}",
    })
    with database.session() as session:
        repo = Repository(session)
        for code, studio in (("AAA-001", "Studio"), ("BBB-002", None)):
            repo.upsert_provider_record(ProviderRecord(
                provider="fixture", external_id=code, title=code, code=code, studio=studio,
            ), overwrite=True)
    for code in ("AAA-001", "BBB-002", "CCC-003"):
        export_work(
            settings=pan.config_store.load(), code=code,
            videos=[RemoteVideo(code, f"{code}.mp4", size=20, relative_path=f"{code}.mp4")],
        )
    return PanOfflinePoller(
        database=database, pan=pan, media_server_store=MediaServerStore(tmp_path / "media.json"),
        http=http, data_dir=tmp_path,
    )


async def test_rematerialize_notifies_moves_and_in_place_metadata(tmp_path: Path) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as http:
        poller = _poller(tmp_path, http)
        result = await poller.rematerialize()
        assert len(result.moved) == 1 and result.nfo_written == 2
        assert poller.notifier.pending == {
            "/media/Unknown Studio/AAA-001": "Deleted",
            "/media/Studio/AAA-001": "Created",
            "/media/Unknown Studio/BBB-002": "Modified",
        }
        await poller.notifier.flush()
        await poller.rematerialize()
        assert not poller.notifier.pending


async def test_cleanup_enqueues_notifications_on_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as http:
        poller = _poller(tmp_path, http)
        callers: list[int] = []
        enqueue = poller.notifier.enqueue

        def record(paths: list[str], kind: str) -> None:
            callers.append(threading.get_ident())
            enqueue(paths, kind)

        monkeypatch.setattr(poller.notifier, "enqueue", record)
        poller.queue_obsolete_codes(["CCC-003"])
        result = await poller.drain_obsolete_exports()
        assert result.removed and not result.errors
        assert callers == [threading.get_ident()]
        assert poller.notifier.pending["/media/Unknown Studio/CCC-003"] == "Deleted"


async def test_cleanup_keeps_concurrent_enqueues_across_restart(tmp_path: Path) -> None:
    state = tmp_path / "obsolete.json"
    queue = ObsoleteExportQueue(state)
    queue.mark(["AAA-001"])
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def check(code: str) -> bool:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return True

    task = asyncio.create_task(asyncio.to_thread(queue.drain, settings=PanSettings(), code_exists=check))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert queue.mark(["BBB-002", "bbb-002"]) == 1
    finally:
        release.set()
    result = await task
    assert result.attempted == ["AAA-001"]
    assert result.remaining == ["BBB-002"]
    assert ObsoleteExportQueue(state).codes == ("BBB-002",)
