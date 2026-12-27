"""STRM maintenance and incremental Emby updates using local fixtures."""

import asyncio
import json
import threading
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from shadow_mdc import api
from shadow_mdc.config import Settings
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.services.emby_notify import EmbyNotifier
from shadow_mdc.services.media_server import MediaServerSettings, MediaServerStore
from shadow_mdc.services.obsolete_exports import ObsoleteExportQueue, _CleanupIntent
from shadow_mdc.services.pan import PanService, PanSettings, RemoteVideo
from shadow_mdc.services.pan_poller import PanOfflinePoller
from shadow_mdc.services.strm_export import export_work


def test_cleanup_retries_original_paths_after_restart(tmp_path: Path) -> None:
    state = tmp_path / "cleanup.json"
    root = tmp_path / "export"
    settings = PanSettings(
        strm_enabled=True,
        strm_output_root=str(root),
        strm_emby_root="/old",
        strm_mode="relay",
        strm_public_base_url="https://example.com",
    )
    export_work(
        settings=settings,
        code="ABC-123",
        videos=[
            RemoteVideo("1", "ABC-123.mp4", size=20, relative_path="ABC-123.mp4"),
        ],
    )
    queue = ObsoleteExportQueue(state)
    queue.mark(["ABC-123"])
    calls: list[tuple[list[str], str]] = []

    def notify(paths: Sequence[str], kind: str) -> None:
        calls.append((list(paths), kind))
        if len(calls) == 1:
            raise OSError("queue offline")

    result = queue.drain(settings=settings, code_exists=lambda _: False, notify=notify)
    assert result.errors and result.remaining == ["ABC-123"]
    restarted = ObsoleteExportQueue(state)
    result = restarted.drain(
        settings=settings.model_copy(update={"strm_emby_root": "/new"}),
        code_exists=lambda _: False,
        notify=notify,
    )
    assert not result.errors and not result.remaining and not result.removed
    assert len(calls) == 2 and calls[0] == calls[1] and calls[0][1] == "Deleted"
    assert all(path.startswith("/old/") for path in calls[1][0])


@pytest.mark.parametrize(("before_unlink", "recreated"), [(True, False), (False, False), (False, True)])
def test_cleanup_interrupted_before_completion_checkpoint(
    tmp_path: Path,
    before_unlink: bool,
    recreated: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "cleanup.json"
    settings = PanSettings(
        strm_enabled=True,
        strm_output_root=str(tmp_path / "export"),
        strm_emby_root="/media",
        strm_mode="relay",
        strm_public_base_url="https://example.com",
    )
    videos = [RemoteVideo("1", "ABC-123.mp4", size=20, relative_path="ABC-123.mp4")]
    directory = export_work(settings=settings, code="ABC-123", videos=videos).directory
    queue = ObsoleteExportQueue(state)
    queue.mark(["ABC-123"])
    record = queue._record

    def crash(code: str, intent: _CleanupIntent) -> None:
        if intent.removed:
            raise KeyboardInterrupt
        record(code, intent)
        if before_unlink:
            raise KeyboardInterrupt

    monkeypatch.setattr(queue, "_record", crash)
    with pytest.raises(KeyboardInterrupt):
        queue.drain(settings=settings, code_exists=lambda _: False)
    assert directory.exists() == before_unlink
    if recreated:
        export_work(settings=settings, code="ABC-123", videos=videos)
    notified: list[str] = []
    result = ObsoleteExportQueue(state).drain(
        settings=settings,
        code_exists=lambda _: False,
        notify=lambda paths, kind: notified.extend(paths),
    )
    if recreated:
        assert directory.is_dir() and list(directory.glob("*.strm"))
        assert not notified
    else:
        assert not result.remaining and any(path.endswith(".strm") for path in notified)


async def test_cleanup_waits_for_event_loop_ack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as http:
        poller = _poller(tmp_path, http)
        enqueue = poller.notifier.enqueue

        def failed(paths: list[str], kind: str, *, target: str | None = None) -> None:
            raise OSError("not saved")

        monkeypatch.setattr(poller.notifier, "enqueue", failed)
        poller.queue_obsolete_codes(["CCC-003"])
        result = await poller.drain_obsolete_exports()
        assert result.errors and result.remaining == ["CCC-003"]
        monkeypatch.setattr(poller.notifier, "enqueue", enqueue)
        assert not (await poller.drain_obsolete_exports()).remaining
        assert poller.notifier.pending["/media/Unknown Studio/CCC-003"] == "Deleted"


async def test_notifications_isolated_by_server_across_restart(tmp_path: Path) -> None:
    state = tmp_path / "notifications.json"
    settings = MediaServerSettings(enabled=True, base_url="https://a.example.com", api_key="old")
    calls: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, json.loads(request.content)["Updates"][0]["UpdateType"]))
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        queue = EmbyNotifier(load_settings=lambda: settings, client=client, state_path=state)
        queue.enqueue(["/same"], "Deleted")
        settings = settings.model_copy(update={"base_url": "https://b.example.com"})
        queue = EmbyNotifier(load_settings=lambda: settings, client=client, state_path=state)
        queue.retry_now()
        assert (await queue.flush()).sent == 0 and not calls and queue.due_in() is None
        queue.enqueue(["/same"], "Created")
        assert (await queue.flush()).sent == 1
        settings = settings.model_copy(update={"base_url": "https://a.example.com/", "api_key": "new"})
        assert (await queue.flush()).sent == 1
        assert calls == [("b.example.com", "Created"), ("a.example.com", "Deleted")]


async def test_legacy_notifications_wait_for_server_confirmation(tmp_path: Path) -> None:
    state = tmp_path / "notifications.json"
    state.write_text(
        json.dumps(
            {
                "version": 1,
                "pending": [
                    {"path": "/legacy", "revision": 17, "attempts": 3, "update_type": "Deleted"},
                ],
            }
        )
    )
    settings = MediaServerSettings(enabled=True, base_url="https://b.example.com", api_key="new")
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.extend(item["Path"] for item in json.loads(request.content)["Updates"])
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        queue = EmbyNotifier(load_settings=lambda: settings, client=client, state_path=state)
        assert queue.retry_now() == 0 and (await queue.flush()).sent == 0
        queue.enqueue(["/current"], "Created")
        queue = EmbyNotifier(load_settings=lambda: settings, client=client, state_path=state)
        assert (await queue.flush()).sent == 1 and paths == ["/current"]
        assert queue.unassigned_count == 1 and "手动扫描" in queue.unassigned_notice
        pending = json.loads(state.read_text())["pending"]
        assert len(pending) == 1 and pending[0]["attempts"] == 3 and pending[0]["revision"] == 17


async def test_emby_retry_uses_fresh_pool_while_shared_pool_is_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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
        runtime.media_server_store.save(
            MediaServerSettings(
                enabled=True,
                base_url="https://emby.example.com",
                api_key="fixture",
            )
        )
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
    pan.save_settings(
        {
            "strm_enabled": True,
            "strm_mode": "relay",
            "strm_output_root": str(tmp_path / "export"),
            "strm_public_base_url": "https://example.com",
            "strm_emby_root": "/media",
            "strm_layout_template": "{studio}/{code}",
        }
    )
    with database.session() as session:
        repo = Repository(session)
        for code, studio in (("AAA-001", "Studio"), ("BBB-002", None)):
            repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id=code,
                    title=code,
                    code=code,
                    studio=studio,
                ),
                overwrite=True,
            )
    for code in ("AAA-001", "BBB-002", "CCC-003"):
        export_work(
            settings=pan.config_store.load(),
            code=code,
            videos=[RemoteVideo(code, f"{code}.mp4", size=20, relative_path=f"{code}.mp4")],
        )
    return PanOfflinePoller(
        database=database,
        pan=pan,
        media_server_store=MediaServerStore(tmp_path / "media.json"),
        http=http,
        data_dir=tmp_path,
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as http:
        poller = _poller(tmp_path, http)
        callers: list[int] = []
        enqueue = poller.notifier.enqueue

        def record(paths: list[str], kind: str, *, target: str | None = None) -> None:
            callers.append(threading.get_ident())
            enqueue(paths, kind, target=target)

        monkeypatch.setattr(poller.notifier, "enqueue", record)
        poller.queue_obsolete_codes(["CCC-003"])
        result = await poller.drain_obsolete_exports()
        assert result.removed and not result.errors
        assert callers == [threading.get_ident()]
        assert poller.notifier.pending["/media/Unknown Studio/CCC-003"] == "Deleted"


async def test_cleanup_server_changed_during_enqueue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as http:
        poller = _poller(tmp_path, http)
        store = MediaServerStore(tmp_path / "media.json")
        original = store.save(
            MediaServerSettings(
                enabled=True,
                base_url="https://a.example.com",
                api_key="a",
            )
        )
        enqueue = poller.notifier.enqueue

        def switch(paths: list[str], kind: str, *, target: str | None = None) -> None:
            store.save(original.model_copy(update={"base_url": "https://b.example.com"}))
            if target is None:
                enqueue(paths, kind)
            else:
                enqueue(paths, kind, target=target)

        monkeypatch.setattr(poller.notifier, "enqueue", switch)
        poller.queue_obsolete_codes(["CCC-003"])
        result = await poller.drain_obsolete_exports()
        assert not result.errors and not poller.notifier.pending
        assert (await poller.notifier.flush()).sent == 0
        store.save(original)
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
