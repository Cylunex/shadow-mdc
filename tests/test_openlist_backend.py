"""OpenList backend: auth, offline submit/dedup, polling → STRM, relay, reconcile, settings API.

All OpenList traffic is served by an in-process fake (httpx.MockTransport).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from shadow_mdc.api import app
from shadow_mdc.db.models import PanOfflineTask, WorkMagnet
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.enums import ContentFamily, MediaCategory
from shadow_mdc.services import pan_poller as poller_module
from shadow_mdc.services.media_server import MediaServerStore
from shadow_mdc.services.offline_recovery import (
    SWITCH_REASON_FAILED,
    begin_cancel,
    begin_switch,
    project_offline,
    seed_recovery,
)
from shadow_mdc.services.openlist import (
    OpenListEntry,
    build_openlist_d_url,
    code_pattern,
    looks_like_exists_error,
    map_openlist_state,
    normalize_openlist_path,
    parse_task,
)
from shadow_mdc.services.pan import PanAuthRejectedError, PanOfflineConflictError, PanService, ScanPacer
from shadow_mdc.services.pan_offline_enqueue import (
    OfflineEnqueueError,
    default_work_directory,
    enqueue_work_offline,
)
from shadow_mdc.services.pan_poller import PanOfflinePoller
from shadow_mdc.services.strm_export import read_sidecar

BASE = "http://openlist.lan:5244"
TARGET = "/115/云下载"
JAV_TARGET = TARGET + "/jav/2026/09/ABC-123"
HASH = "A" * 40
MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=ABC-123"
TOKEN = "secret-api-token-xyz"
PASSWORD = "hunter2-very-secret"


def _ok(data: Any) -> httpx.Response:
    return httpx.Response(200, json={"code": 200, "message": "success", "data": data})


def _err(code: int, message: str) -> httpx.Response:
    return httpx.Response(200, json={"code": code, "message": message, "data": None})


class FakeOpenList:
    """Minimal OpenList API: auth, fs/list, fs/get, add_offline_download, task lists."""

    def __init__(self) -> None:
        self.valid_tokens = {TOKEN}
        self.users = {"admin": PASSWORD}
        self.calls: list[tuple[str, str, dict[str, Any] | None, str | None]] = []
        self.undone: list[dict[str, Any]] = []
        self.done: list[dict[str, Any]] = []
        self.transfers: list[dict[str, Any]] = []
        self.add_error: str | None = None
        self.next_tid = 1
        self.sign_enabled = False
        # path -> list of entries
        self.tree: dict[str, list[dict[str, Any]]] = {TARGET: []}
        self.storage_missing = False
        self.read_only = False
        self.invalid_listing = False
        self.public_tools = ["SimpleHttp", "115 Cloud", "115 Open"]

    def task_name(self, url: str, dst: str = TARGET) -> str:
        return f"download {url} to ({dst})"

    def add_result(self, folder: str, files: list[tuple[str, int]], *, target: str = TARGET) -> None:
        self.tree.setdefault(target, []).append(
            {"name": folder, "is_dir": True, "size": 0, "modified": "2026-10-01T10:00:00.123456789+08:00"}
        )
        self.tree[f"{target}/{folder}"] = [
            {"name": name, "is_dir": False, "size": size, "modified": "2026-10-01T10:05:00Z"}
            for name, size in files
        ]

    def _obj(self, item: dict[str, Any], path: str) -> dict[str, Any]:
        out = dict(item)
        out["sign"] = f"sig:{path}" if self.sign_enabled and not item.get("is_dir") else ""
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] | None = None
        if request.content:
            body = json.loads(request.content)
        auth = request.headers.get("Authorization")
        self.calls.append((request.method, request.url.path, body, auth))
        path = request.url.path
        if path == "/api/auth/login":
            assert body is not None
            if self.users.get(str(body.get("username"))) == body.get("password"):
                token = f"jwt-{len(self.valid_tokens)}"
                self.valid_tokens.add(token)
                return _ok({"token": token})
            return _err(400, "password is incorrect")
        if path == "/api/public/offline_download_tools":
            return _ok(list(self.public_tools))
        if auth not in self.valid_tokens:
            return _err(401, "token is invalidated")
        if path == "/api/me":
            return _ok({"username": "admin", "base_path": "/", "permission": 0xFFFF})
        if path == "/api/fs/list":
            assert body is not None
            entries = self.tree.get(body["path"])
            if entries is None:
                return _err(500, "failed get objs: object not found")
            if self.invalid_listing:
                return _ok({})
            per_page = int(body.get("per_page") or 200)
            page = int(body.get("page") or 1)
            chunk = entries[(page - 1) * per_page : page * per_page]
            base = body["path"].rstrip("/")
            return _ok(
                {
                    "content": [self._obj(item, f"{base}/{item['name']}") for item in chunk] or None,
                    "total": len(entries),
                    "write": not self.read_only,
                    "provider": "115 Cloud",
                }
            )
        if path == "/api/fs/get":
            assert body is not None
            target = body["path"]
            if self.storage_missing:
                return _err(500, "failed get storage: storage not found; please add a storage first")
            parent, _, name = target.rpartition("/")
            for item in self.tree.get(parent or "/", []):
                if item["name"] == name:
                    return _ok({**self._obj(item, target), "raw_url": f"https://cdn.example/{name}"})
            return _err(500, "failed get obj: object not found")
        if path == "/api/fs/mkdir":
            assert body is not None
            if self.storage_missing:
                return _err(500, "storage not found")
            self.tree.setdefault(body["path"], [])
            return _ok({})
        if path == "/api/fs/add_offline_download":
            assert body is not None
            if self.add_error:
                return _err(500, self.add_error)
            tid = f"tid-{self.next_tid}"
            self.next_tid += 1
            task = {
                "id": tid,
                "name": self.task_name(body["urls"][0], body["path"]),
                "state": 0,
                "status": "",
                "progress": 0,
                "error": "",
            }
            self.undone.append(task)
            return _ok({"tasks": [task]})
        if path == "/api/task/offline_download/undone":
            return _ok(self.undone)
        if path == "/api/task/offline_download/done":
            return _ok(self.done)
        if path == "/api/task/offline_download_transfer/undone":
            return _ok(self.transfers)
        return httpx.Response(404, text="not found")

    def finish(self, tid: str, *, state: int = 2, error: str = "") -> None:
        for task in list(self.undone):
            if task["id"] == tid:
                self.undone.remove(task)
                self.done.append({**task, "state": state, "progress": 100, "error": error})


def _pan(tmp_path: Path, fake: FakeOpenList, **settings: Any) -> PanService:
    pan = PanService(data_dir=tmp_path / "data", openlist_transport=httpx.MockTransport(fake))
    pan.save_settings(
        {
            "pan_backend": "openlist",
            "openlist_base_url": BASE + "/",
            "openlist_offline_path": "115/云下载/",
            **settings,
        }
    )
    pan.set_openlist_credentials(token=TOKEN)
    return pan


def _no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_seconds: float) -> None:
        return None

    original_init = ScanPacer.__init__

    def init(self: ScanPacer, *args: Any, **kwargs: Any) -> None:
        kwargs["sleep"] = no_sleep
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(ScanPacer, "__init__", init)
    monkeypatch.setattr("shadow_mdc.services.openlist.OPENLIST_MIN_INTERVAL", 0.0)


def _database(tmp_path: Path) -> tuple[Database, str]:
    database = Database(f"sqlite:///{tmp_path / 'db.sqlite'}")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        work = repo.upsert_provider_record(
            ProviderRecord(
                provider="javdb",
                external_id="abc123",
                title="ABC-123 title",
                code="ABC-123",
                family=ContentFamily.JAV,
                category=MediaCategory.JAPAN,
                source_url="https://javdb.com/v/abc123",
                release_date=date(2026, 9, 1),
            ),
            overwrite=True,
        )
        repo.save_work_magnets(
            work,
            [{"uri": MAGNET, "info_hash": HASH, "name": "ABC-123", "hd": True}],
            provider="javdb",
        )
        return database, work.id


# --------------------------------------------------------------------- helpers


def test_helpers_paths_states_and_code_pattern() -> None:
    assert normalize_openlist_path("115/云下载/") == "/115/云下载"
    assert normalize_openlist_path("  ") is None
    with pytest.raises(ValueError):
        normalize_openlist_path("/115/../etc")
    assert (
        build_openlist_d_url(BASE, "/115/云下载/[X] a b.mp4", "s=1")
        == f"{BASE}/d/115/%E4%BA%91%E4%B8%8B%E8%BD%BD/%5BX%5D%20a%20b.mp4?sign=s%3D1"
    )
    assert [map_openlist_state(value) for value in (0, 1, 2, 4, 5, 7, 8, None)] == [
        "running",
        "running",
        "done",
        "failed",
        "running",
        "failed",
        "running",
        "running",
    ]
    pattern = code_pattern("SONE-118")
    assert pattern is not None
    assert pattern.search("[HD] sone118-C.mp4")
    assert pattern.search("SONE_00118")
    assert not pattern.search("SONE-1180")
    assert not pattern.search("XSONE-118")
    task = parse_task({"id": "t", "name": f"download {MAGNET} to ({TARGET})", "state": 1, "progress": 42.5})
    assert task.info_hash == HASH and task.dst == TARGET and task.local_status == "running"


# ------------------------------------------------------------------------ auth


def test_password_login_caches_session_and_relogs_on_401(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeOpenList()
    pan = PanService(data_dir=tmp_path / "data", openlist_transport=httpx.MockTransport(fake))
    pan.save_settings({"pan_backend": "openlist", "openlist_base_url": BASE})
    pan.set_openlist_credentials(username="admin", password=PASSWORD)
    caplog.set_level(logging.DEBUG)

    async def scenario() -> None:
        client = pan.openlist.client()
        me = await client.me()
        assert me["username"] == "admin"
        logins = [call for call in fake.calls if call[1] == "/api/auth/login"]
        assert len(logins) == 1
        # Session reused.
        await client.me()
        assert len([call for call in fake.calls if call[1] == "/api/auth/login"]) == 1
        # Server-side invalidation → one re-login, then success.
        fake.valid_tokens = {TOKEN}
        await client.me()
        assert len([call for call in fake.calls if call[1] == "/api/auth/login"]) == 2
        # Raw token header (no "Bearer").
        assert fake.calls[-1][3] and not fake.calls[-1][3].startswith("Bearer")
        # Wrong password is a permanent rejection: "needs re-login", no retry loop.
        fake.users = {"admin": "other"}
        fake.valid_tokens = {TOKEN}
        with pytest.raises(PanAuthRejectedError):
            await client.me()
        assert pan.status()["needs_relogin"] is True
        before = len(fake.calls)
        with pytest.raises(PanAuthRejectedError):
            await client.me()
        assert len(fake.calls) == before
        await pan.aclose()

    asyncio.run(scenario())
    status = pan.settings_status()
    assert status["openlist_password_set"] is True
    assert status["openlist_token_set"] is False
    dumped = json.dumps(status) + json.dumps(pan.status()) + json.dumps(pan.account())
    assert PASSWORD not in dumped and "jwt-" not in dumped
    assert PASSWORD not in caplog.text and "jwt-" not in caplog.text
    secret_file = tmp_path / "data" / "pan" / "openlist-credentials.json"
    assert secret_file.stat().st_mode & 0o077 == 0


def test_expired_static_token_relogs_with_password_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expired JWT in ``token`` + stored password → clear token, login, retry once."""

    fake = FakeOpenList()
    pan = PanService(data_dir=tmp_path / "data", openlist_transport=httpx.MockTransport(fake))
    pan.save_settings({"pan_backend": "openlist", "openlist_base_url": BASE})
    # Ops historically stored only the JWT; password enables auto recovery.
    pan.set_openlist_credentials(token=TOKEN, username="admin", password=PASSWORD)

    async def scenario() -> None:
        client = pan.openlist.client()
        await client.me()
        assert len([c for c in fake.calls if c[1] == "/api/auth/login"]) == 0
        # Server invalidates the static JWT (same shape as OpenList "token is expired").
        fake.valid_tokens = set()
        me = await client.me()
        assert me["username"] == "admin"
        logins = [c for c in fake.calls if c[1] == "/api/auth/login"]
        assert len(logins) == 1
        # Static token was cleared; session JWT is what subsequent calls use.
        creds = pan.openlist_credentials.load()
        assert creds.token is None
        assert creds.session_token
        await client.me()
        assert len([c for c in fake.calls if c[1] == "/api/auth/login"]) == 1
        await pan.aclose()

    asyncio.run(scenario())
    assert pan.status()["needs_relogin"] is False


def test_env_password_recovers_from_persisted_token_expiry_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NAS env password fills credentials file gaps and clears sticky token-expiry rejection."""

    fake = FakeOpenList()
    pan = PanService(data_dir=tmp_path / "data", openlist_transport=httpx.MockTransport(fake))
    pan.save_settings({"pan_backend": "openlist", "openlist_base_url": BASE})
    pan.set_openlist_credentials(token=TOKEN)
    # Simulate the prior failure mode: static token rejected, no password on disk.
    pan.auth_rejections.mark("openlist", "OpenList rejected the API token: token is expired")
    pan.openlist_credentials.save(pan.openlist_credentials.load().model_copy(update={"token": None}))
    monkeypatch.setenv("SHADOW_MDC_OPENLIST_USERNAME", "admin")
    monkeypatch.setenv("SHADOW_MDC_OPENLIST_PASSWORD", PASSWORD)

    async def scenario() -> None:
        client = pan.openlist.client()
        me = await client.me()
        assert me["username"] == "admin"
        assert pan.status()["needs_relogin"] is False
        await pan.aclose()

    asyncio.run(scenario())


def test_connection_treats_driver_tools_omitted_from_public_list_as_unknown(
    tmp_path: Path,
) -> None:
    """OpenList v4 often exposes only SimpleHttp publicly; 115 tools still submit."""

    fake = FakeOpenList()
    fake.public_tools = ["SimpleHttp"]
    pan = PanService(data_dir=tmp_path / "data", openlist_transport=httpx.MockTransport(fake))
    pan.save_settings(
        {
            "pan_backend": "openlist",
            "openlist_base_url": BASE,
            "openlist_offline_path": TARGET,
            "openlist_offline_tool": "115 Open",
        }
    )
    pan.set_openlist_credentials(token=TOKEN)

    async def scenario() -> None:
        result = await pan.openlist.test_connection()
        assert result["ok"] is True
        assert result["tools"] == ["SimpleHttp"]
        assert result["tool_available"] is None
        assert result["detail"] == "Connected"
        await pan.aclose()

    asyncio.run(scenario())


# ---------------------------------------------------------------- offline flow


def test_custom_target_survives_completion_and_allows_only_exported_relay_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    target = "/115/Archive"
    export = tmp_path / "strm"
    with _boot(tmp_path, monkeypatch) as client:
        runtime = app.state.runtime
        monkeypatch.setattr(runtime.pan_poller, "_subtitles", None)
        pan = runtime.pan_service
        pan.openlist.set_transport(httpx.MockTransport(fake))
        pan.save_settings(
            {
                "pan_backend": "openlist",
                "openlist_base_url": BASE,
                "openlist_offline_path": TARGET,
                "strm_enabled": True,
                "strm_mode": "relay",
                "strm_token": "test-token",
                "strm_public_base_url": "https://mdc.example.com",
                "strm_output_root": str(export),
            }
        )
        pan.set_openlist_credentials(token=TOKEN)
        with runtime.database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(provider="fixture", external_id="abc123", title="Fixture", code="ABC-123"),
                overwrite=True,
            )
            repo.save_work_magnets(
                work, [{"uri": MAGNET, "info_hash": HASH, "name": "ABC-123"}], provider="fixture"
            )
            work_id = work.id

        route = f"/api/works/{work_id}/offline"
        assert client.post(route, json={"directory_id": "/115/../Archive"}).status_code == 422
        response = client.post(route, json={"directory_id": f"{target}/"})
        assert response.status_code == 202, response.text
        task = response.json()
        assert task["directory_id"] == target
        assert client.post(route, json={"directory_id": target}).json()["id"] == task["id"]
        conflict = client.post(
            "/api/pan/offline/intake",
            json={
                "code": "ABC-123",
                "url": MAGNET,
                "directory_id": TARGET,
            },
        )
        assert conflict.status_code == 409 and target in conflict.json()["detail"]
        next_magnet = client.post(f"/api/pan/offline/tasks/{task['id']}/next")
        assert next_magnet.status_code == 409
        assert client.get(route).json()[0]["status"] == "running"
        submits = [body for _, path, body, _ in fake.calls if path == "/api/fs/add_offline_download"]
        assert len(submits) == 1
        submission = submits[0]
        assert submission is not None and submission["path"] == target
        assert pan.offline_target() == TARGET

        fake.add_result("ABC-123", [("ABC-123.mp4", 300_000_000), ("other.txt", 100)], target=target)
        fake.finish(task["remote_task_id"])
        assert client.portal is not None
        client.portal.call(runtime.pan_poller.poll_openlist_once)
        completed = client.get(route).json()[0]
        assert completed["status"] == "done" and completed["directory_id"] == target
        locator = Path(completed["strm_path"]).read_text().strip()
        assert (
            locator
            == "https://mdc.example.com/api/strm/openlist/115/Archive/ABC-123/ABC-123.mp4?token=test-token"
        )
        relay = client.get(locator, follow_redirects=False)
        assert relay.status_code == 302
        assert relay.headers["location"] == f"{BASE}/d{target}/ABC-123/ABC-123.mp4"
        unknown = client.get(locator.replace("ABC-123.mp4", "other.txt"), follow_redirects=False)
        assert unknown.status_code == 404
        assert client.post(route, json={"directory_id": target}).json()["status"] == "done"
        assert client.post(route, json={"directory_id": TARGET}).status_code == 409


def test_default_target_uses_release_month_only_for_identified_jav() -> None:
    def target(family: str, code: str | None, base: str = TARGET) -> str:
        return default_work_directory(base, backend="openlist", family=family, code=code, release_date=None)

    assert target("jav", "ABC-123") == TARGET + "/jav/未知/ABC-123"
    assert target("jav", "ABC-123", TARGET + "/jav/") == TARGET + "/jav/未知/ABC-123"
    assert target("unknown", None) == target("chinese", "ABC-123") == TARGET
    assert (
        default_work_directory(
            "123", backend="115_open", family="jav", code="ABC-123", release_date=date(2025, 8, 1)
        )
        == "123"
    )
    with pytest.raises(OfflineEnqueueError):
        target("jav", "../invalid")


@pytest.mark.parametrize("failure", ["storage_missing", "read_only", "invalid_listing"])
def test_unusable_directory_never_falls_back_to_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    setattr(fake, failure, True)
    if failure != "storage_missing":
        fake.tree[JAV_TARGET] = []
    pan = _pan(tmp_path, fake)
    database, work_id = _database(tmp_path)

    async def scenario() -> None:
        with database.session() as session, pytest.raises(OfflineEnqueueError):
            await enqueue_work_offline(Repository(session), pan, work_id, url=MAGNET)
        assert not any(call[1] == "/api/fs/add_offline_download" for call in fake.calls)
        assert any(call[1] == "/api/fs/mkdir" for call in fake.calls) == (failure == "storage_missing")
        await pan.aclose()

    asyncio.run(scenario())


def test_enqueue_submits_with_tool_and_dedups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    pan = _pan(tmp_path, fake, openlist_offline_tool="115 Open")
    database, work_id = _database(tmp_path)

    async def scenario() -> None:
        with database.session() as session:
            repo = Repository(session)
            magnet_id = repo.list_work_magnets(work_id)[0].id
            result = await enqueue_work_offline(repo, pan, work_id, magnet_id=magnet_id)
            assert result.created is True
            assert result.task.backend == "openlist"
            assert result.task.remote_task_id == "tid-1"
            assert result.task.directory_id == JAV_TARGET
            assert [c[2] for c in fake.calls if c[1] == "/api/fs/mkdir"] == [{"path": JAV_TARGET}]
            assert result.task.info_hash == HASH
            # Second call while running reuses the local row (no new OpenList call).
            again = await enqueue_work_offline(repo, pan, work_id, magnet_id=magnet_id)
            assert again.reused_running is True
        submits = [call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]
        assert len(submits) == 1
        assert submits[0][2] == {
            "urls": [MAGNET],
            "path": JAV_TARGET,
            "tool": "115 Open",
            "delete_policy": "delete_on_upload_succeed",
        }
        assert submits[0][3] == TOKEN
        # A matching undone task on OpenList is adopted instead of re-submitted.
        adopted = await pan.submit_offline_url(MAGNET, directory_id=JAV_TARGET, work_code="ABC-123")
        assert adopted["adopted"] is True and adopted["remote_task_id"] == "tid-1"
        assert len([call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]) == 1
        await pan.aclose()

    asyncio.run(scenario())


def test_exists_error_accepts_before_result_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    fake.add_error = "failed to add offline download task: 任务已存在"
    pan = _pan(tmp_path, fake)
    database, work_id = _database(tmp_path)

    async def scenario() -> None:
        with database.session() as session:
            result = await enqueue_work_offline(Repository(session), pan, work_id, url=MAGNET)
            assert result.task.status == "running"
            assert result.task.progress == 0.0
            assert result.task.recovery_json is not None
            assert result.task.recovery_json["existing_result_pending"] is True
            projected = project_offline(result.task)
            assert projected.download_state == "verifying"
            assert projected.can_cancel is False and projected.can_switch is False
        async with httpx.AsyncClient() as http:
            poller = _poller(database, pan, tmp_path / "data", http)
            assert await poller.poll_once() is True
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "running" and row.strm_path is None
        fake.add_result("ABC-123", [("ABC-123.mp4", 5_000)], target=JAV_TARGET)
        # Pending result discovery survives a poller restart without another submit.
        async with httpx.AsyncClient() as http:
            poller = _poller(database, pan, tmp_path / "data", http)
            assert await poller.poll_once() is True
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "done" and row.remote_path == f"{JAV_TARGET}/ABC-123"
                assert row.recovery_json is not None
                assert row.recovery_json["existing_result_pending"] is False
        assert len([call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]) == 1
        await pan.aclose()

    asyncio.run(scenario())


def test_adopted_task_uses_explicit_result_instead_of_guessing_by_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    fake.add_error = "failed to add offline download task: 任务已存在"
    pan = _pan(tmp_path, fake)
    database, work_id = _database(tmp_path)

    async def scenario() -> None:
        with database.session() as session:
            repo = Repository(session)
            result = await enqueue_work_offline(repo, pan, work_id, url=MAGNET.split("&")[0])
            state = {**(result.task.recovery_json or {}), "verified_result_name": "verified-folder"}
            repo.update_pan_offline_task(result.task, status="running", recovery_json=state)
        fake.add_result("unrelated-folder", [("different.mp4", 7_000)], target=JAV_TARGET)
        fake.add_result("verified-folder", [("verified.mp4", 5_000)], target=JAV_TARGET)
        async with httpx.AsyncClient() as http:
            poller = _poller(database, pan, tmp_path / "data", http)
            assert await poller.poll_once() is True
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "done" and row.remote_path == f"{JAV_TARGET}/verified-folder"
                Repository(session).update_pan_offline_task(row, status="running")
            fake.tree[JAV_TARGET] = [
                entry for entry in fake.tree[JAV_TARGET] if entry["name"] != "verified-folder"
            ]
            fake.tree.pop(f"{JAV_TARGET}/verified-folder")
            monkeypatch.setattr("shadow_mdc.services.pan_poller.OPENLIST_MISSING_LIMIT", 2)
            monkeypatch.setattr("shadow_mdc.services.pan_poller.OPENLIST_RESULT_LIMIT", 2)
            assert await poller.poll_once() is True
            with database.session() as session:
                assert Repository(session).list_pan_offline_tasks()[0].status == "running"
            assert await poller.poll_once() is True
            with database.session() as session:
                assert Repository(session).list_pan_offline_tasks()[0].status == "failed"
        assert len([call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]) == 1
        await pan.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("state", [5, 6, 7, 8, 9])
@pytest.mark.parametrize("field", ["error", "status"])
def test_duplicate_task_states_are_successful(state: int, field: str) -> None:
    task = parse_task(
        {
            "id": "existing",
            "state": state,
            field: (
                "failed to add offline download task: code: 10008, "
                "message: 任务已存在，请勿输入重复的链接地址"  # noqa: RUF001
            ),
        }
    )
    assert task.already_exists is True and task.local_status == "done"


def test_duplicate_detection_preserves_real_failures_and_cancellation() -> None:
    assert looks_like_exists_error("task already exists") is True
    assert looks_like_exists_error("code: 10008") is True
    for error in ("file not exists", "code: 110008", "code: 10004, message: 错误的链接"):
        assert looks_like_exists_error(error) is False
    assert parse_task({"state": 4, "error": "任务已存在"}).local_status == "failed"


@pytest.mark.parametrize("duplicate", [True, False])
def test_finished_task_result_lookup_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duplicate: bool
) -> None:
    _no_pacing(monkeypatch)
    monkeypatch.setattr(poller_module, "OPENLIST_RESULT_LIMIT", 2)
    fake = FakeOpenList()
    pan = _pan(tmp_path, fake, auto_switch=True)
    database, work_id = _database(tmp_path)

    async def scenario() -> None:
        with database.session() as session:
            await enqueue_work_offline(Repository(session), pan, work_id, url=MAGNET)
        fake.finish("tid-1", state=7 if duplicate else 2, error="code: 10008" if duplicate else "")
        async with httpx.AsyncClient() as http:
            poller = _poller(database, pan, tmp_path / "data", http)
            assert await poller.poll_once() is True
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "running"
            assert await poller.poll_once() is True
            assert await poller.poll_once() is False
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "failed"
                assert "no matching result" in (row.error or "")
                assert row.recovery_json is not None
                assert not row.recovery_json.get("existing_result_pending")
                assert not row.recovery_json.get("action")
                assert bool(row.recovery_json.get("exhausted")) == duplicate
        assert len([call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]) == 1
        await pan.aclose()

    asyncio.run(scenario())


def test_duplicate_task_exports_existing_result_without_failover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    export_root = tmp_path / "emby"
    pan = _pan(tmp_path, fake, auto_switch=True, strm_enabled=True, strm_output_root=str(export_root))
    database, work_id = _database(tmp_path)

    async def scenario() -> None:
        with database.session() as session:
            repo = Repository(session)
            work = repo.get_work(work_id)
            assert work is not None
            repo.save_work_magnets(
                work, [{"uri": "magnet:?xt=urn:btih:" + "B" * 40, "info_hash": "B" * 40}], provider="other"
            )
            await enqueue_work_offline(repo, pan, work_id, url=MAGNET)
        fake.finish("tid-1", state=8, error="failed to add offline download task: code: 10008")
        async with httpx.AsyncClient() as http:
            poller = _poller(database, pan, tmp_path / "data", http)
            await poller.poll_once()
            fake.add_result("ABC-123", [("ABC-123.mp4", 5_000)], target=JAV_TARGET)
            await poller.poll_once()
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "done" and row.error is None
                assert row.strm_path and Path(row.strm_path).is_file()
                assert row.recovery_json is not None
                attempts = row.recovery_json["attempts"]
                assert isinstance(attempts, list) and len(attempts) == 1
        assert len([call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]) == 1
        assert not any("/cancel" in call[1] or "/delete" in call[1] for call in fake.calls)
        # Do not re-submit a duplicate already present in OpenList history.
        result = await pan.submit_offline_url(MAGNET, directory_id=JAV_TARGET)
        assert result["adopted"] is True and result["already_exists"] is True
        assert len([call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]) == 1
        await pan.aclose()

    asyncio.run(scenario())


def test_snapshot_does_not_hide_success_with_failed_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    fake.done = [
        {"id": "success", "name": fake.task_name(MAGNET, TARGET), "state": 2},
        {"id": "old-failure", "name": fake.task_name(MAGNET, TARGET), "state": 7, "error": "invalid torrent"},
    ]
    pan = _pan(tmp_path, fake)

    async def scenario() -> None:
        result = await pan.submit_offline_url(MAGNET, directory_id=TARGET)
        assert result["adopted"] is True and result["remote_task_id"] == "success"
        assert not any(call[1] == "/api/fs/add_offline_download" for call in fake.calls)
        fake.undone = [{"id": "elsewhere", "name": fake.task_name(MAGNET, "/other"), "state": 1}]
        with pytest.raises(PanOfflineConflictError):
            await pan.submit_offline_url(MAGNET, directory_id=TARGET)
        await pan.aclose()

    asyncio.run(scenario())


def test_failover_stops_after_replacement_already_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    pan = _pan(tmp_path, fake, auto_switch=True)
    database, work_id = _database(tmp_path)

    async def scenario() -> None:
        with database.session() as session:
            repo = Repository(session)
            work = repo.get_work(work_id)
            assert work is not None
            repo.save_work_magnets(
                work, [{"uri": "magnet:?xt=urn:btih:" + "B" * 40, "info_hash": "B" * 40}], provider="other"
            )
            await enqueue_work_offline(repo, pan, work_id, url=MAGNET)
        fake.finish("tid-1", state=7, error="code: 10004, message: 错误的链接")
        fake.add_error = "code: 10008, message: 任务已存在"
        async with httpx.AsyncClient() as http:
            poller = _poller(database, pan, tmp_path / "data", http)
            await poller.poll_once()
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "running" and row.info_hash == "B" * 40
                assert row.recovery_json is not None
                assert row.recovery_json["existing_result_pending"] is True
                assert row.recovery_json["action"] == ""
            await poller.poll_once()
        assert len([call for call in fake.calls if call[1] == "/api/fs/add_offline_download"]) == 2
        await pan.aclose()

    asyncio.run(scenario())


def _poller(database: Database, pan: PanService, data_dir: Path, http: httpx.AsyncClient) -> PanOfflinePoller:
    return PanOfflinePoller(
        database=database,
        pan=pan,
        media_server_store=MediaServerStore(data_dir / "media-server.json"),
        http=http,
        data_dir=data_dir,
    )


@pytest.mark.parametrize("resumable", ["new", "manual", "started", "submit"])
async def test_idle_poll_skips_unstarted_legacy_auto_switch_without_blocking_recovery(
    tmp_path: Path,
    resumable: str,
) -> None:
    database, work_id = _database(tmp_path)
    candidate = WorkMagnet(id="next", info_hash=HASH, uri=MAGNET)
    with database.session() as session:
        repo = Repository(session)
        for key in ("B", "C"):
            state = begin_switch(
                seed_recovery(info_hash=key * 40, magnet_id=None, url=None),
                reason=SWITCH_REASON_FAILED,
                next_magnet=candidate,
            )
            checkpoint = state.to_dict()
            if key == "C" or resumable != "new":
                checkpoint.pop("switch_queued_at")
            if key == "B":
                checkpoint["manual"] = resumable == "manual"
                checkpoint["removal_started"] = resumable == "started"
                if resumable == "submit":
                    checkpoint["action"] = "submit"
            row = repo.create_pan_offline_task(
                work_id=work_id,
                info_hash=key * 40,
                directory_id=TARGET,
                backend="openlist",
                remote_task_id=key,
                status="failed",
                recovery_json=checkpoint,
            )
        legacy_id = row.id
    pan = Mock(spec=PanService)
    pan.config_store = Mock()
    pan.config_store.load.return_value.pan_backend = "openlist"
    pan.backend.return_value = "openlist"
    pan.status.return_value = {"connected": True}
    pan.openlist = Mock()
    cancel = pan.openlist.cancel_offline_task = AsyncMock()
    submit = pan.submit_offline_url = AsyncMock(return_value={"info_hash": HASH, "remote_task_id": "new"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as http:
        poller = _poller(database, pan, tmp_path, http)
        assert await poller.poll_once()
        assert not await poller.recovery.advance_pending("openlist")
    assert [call.args[0] for call in cancel.await_args_list] == ([] if resumable == "submit" else ["B"])
    submit.assert_awaited_once()
    with database.session() as session:
        legacy = Repository(session).get_pan_offline_task(legacy_id)
        assert legacy is not None and legacy.recovery_json == checkpoint
        projection = project_offline(legacy)
        assert projection.download_state == "failed" and projection.can_switch


@pytest.mark.parametrize("backend", ["openlist", "115_open"])
async def test_idle_poll_resumes_one_pending_action_only_on_connected_backend(
    tmp_path: Path,
    backend: str,
) -> None:
    database, work_id = _database(tmp_path)
    other = "openlist" if backend == "115_open" else "115_open"
    with database.session() as session:
        repo = Repository(session)
        for key, source in (("A", backend), ("B", backend), ("C", other)):
            checkpoint = seed_recovery(info_hash=key * 40, magnet_id=None, url=None)
            repo.create_pan_offline_task(
                work_id=work_id,
                info_hash=key * 40,
                directory_id=TARGET,
                backend=None if source == "115_open" and key == "A" else source,
                remote_task_id=key,
                status="failed",
                recovery_json=begin_cancel(checkpoint).to_dict(),
            )
        # These newer, completed rows must not hide a persisted action after a restart.
        session.add_all(
            PanOfflineTask(
                work_id=work_id,
                info_hash=f"{index:040x}",
                directory_id=TARGET,
                status="done",
                backend=backend,
            )
            for index in range(201)
        )
    pan = Mock(spec=PanService)
    pan.config_store = Mock()
    pan.config_store.load.return_value.pan_backend = backend
    pan.backend.return_value = backend
    pan.openlist = Mock()
    cancel = pan.openlist.cancel_offline_task = AsyncMock()
    remove = pan.get_client.return_value.remove_offline_history = AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as http:
        poller = _poller(database, pan, tmp_path, http)
        pan.status.return_value = {"connected": False}
        assert not await poller.poll_once()
        cancel.assert_not_awaited()
        remove.assert_not_awaited()
        pan.status.return_value = {"connected": True}
        assert await poller.poll_once()
        assert cancel.await_count + remove.await_count == 1
        assert await poller.poll_once()
        assert not await poller.poll_once()
    if backend == "openlist":
        assert {call.args[0] for call in cancel.await_args_list} == {"A", "B"}
        remove.assert_not_awaited()
    else:
        assert {call.args[0] for call in remove.await_args_list} == {"A" * 40, "B" * 40}
        cancel.assert_not_awaited()
    with database.session() as session:
        failed = Repository(session).list_pan_offline_tasks(status="failed")
        assert [row.backend for row in failed] == [other]


@pytest.mark.parametrize("locked", [True, False])
def test_archive_keeps_original_and_replaces_only_an_unlocked_placeholder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locked: bool,
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    fake.add_error = "failed to add offline download task: 任务已存在"
    export = tmp_path / "output"
    pan = _pan(
        tmp_path,
        fake,
        strm_enabled=True,
        strm_output_root=str(export),
        strm_emby_root="/media/strm",
        openlist_strm_base_url="https://example.com",
    )
    database, _ = _database(tmp_path)
    digest = "F" * 40
    placeholder = "magnet-" + digest[:12].lower()

    async def inspect(url: str, name: str, size: int | None) -> str:
        assert name == "Holiday.zip" and size == 1234 and "/d/" in url
        return "archive_images:87"

    monkeypatch.setattr("shadow_mdc.services.openlist.inspect_archive", inspect)

    async def scenario() -> None:
        with database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="magnet-ingest",
                    external_id=digest,
                    title=placeholder,
                    family=ContentFamily.UNKNOWN,
                    category=MediaCategory.OTHER,
                ),
                overwrite=False,
            )
            if locked:
                work.field_locks = ["title"]
            work_id = work.id
            result = await enqueue_work_offline(repo, pan, work_id, url=f"magnet:?xt=urn:btih:{digest}")
            state = {**(result.task.recovery_json or {}), "verified_result_name": "Holiday"}
            repo.update_pan_offline_task(result.task, status="running", recovery_json=state)
        fake.add_result("Holiday", [("Holiday.zip", 1234)])
        async with httpx.AsyncClient() as http:
            assert await _poller(database, pan, tmp_path / "data", http).poll_once()
        with database.session() as session:
            row = Repository(session).list_pan_offline_tasks()[0]
            assert row.status == "done" and not row.error and not row.strm_path
            assert (row.recovery_json or {})["archive_result"] == "archive_images:87"
            updated = Repository(session).get_work(work_id)
            assert updated and updated.title == (placeholder if locked else "Holiday")
        assert not list(export.rglob("*.strm"))
        await pan.aclose()

    asyncio.run(scenario())


def test_poll_progress_completion_export_rewrite_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    export_root = tmp_path / "emby"
    pan = _pan(
        tmp_path,
        fake,
        strm_enabled=True,
        strm_output_root=str(export_root),
        strm_emby_root="/media/strm",
        openlist_strm_base_url="http://192.168.0.5:5244",
    )
    database, work_id = _database(tmp_path)
    data_dir = tmp_path / "data"

    async def scenario() -> None:
        with database.session() as session:
            repo = Repository(session)
            magnet_id = repo.list_work_magnets(work_id)[0].id
            await enqueue_work_offline(repo, pan, work_id, magnet_id=magnet_id)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204))) as http:
            poller = _poller(database, pan, data_dir, http)
            fake.undone[0].update({"state": 1, "progress": 37.5})
            assert await poller.poll_once() is True
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "running" and row.progress == 37.5

            # Download finished; the 115 result folder appears under the target.
            fake.finish("tid-1")
            fake.add_result(
                "[HD] ABC-123",
                [("ABC-123-CD2.mp4", 900), ("ABC-123-CD1.mp4", 1000), ("sample.mp4", 10)],
                target=JAV_TARGET,
            )
            fake.tree[JAV_TARGET].append({"name": "OTHER-999", "is_dir": True, "size": 0})
            assert await poller.poll_once() is True
            folder = export_root / "Unknown Studio" / "ABC-123"
            cd1 = (folder / "ABC-123-cd1.strm").read_text().strip()
            cd2 = (folder / "ABC-123-cd2.strm").read_text().strip()
            assert cd1 == (
                "http://192.168.0.5:5244/d/115/%E4%BA%91%E4%B8%8B%E8%BD%BD/jav/2026/09/ABC-123/%5BHD%5D%20ABC-123/ABC-123-CD1.mp4"
            )
            assert cd2.endswith("/ABC-123-CD2.mp4")
            assert not (folder / "ABC-123-cd3.strm").exists()
            assert (folder / "movie.nfo").is_file()
            entries = read_sidecar(folder)
            assert {entry.file_id for entry in entries} == {
                f"{JAV_TARGET}/[HD] ABC-123/ABC-123-CD1.mp4",
                f"{JAV_TARGET}/[HD] ABC-123/ABC-123-CD2.mp4",
            }
            assert poller.notifier.pending == {"/media/strm/Unknown Studio/ABC-123": "Created"}
            with database.session() as session:
                row = Repository(session).list_pan_offline_tasks()[0]
                assert row.status == "done"
                assert row.remote_path == f"{JAV_TARGET}/[HD] ABC-123"
                assert row.strm_path and row.strm_path.endswith("ABC-123-cd1.strm")

            # Relay mode: rewrite points at our /api/strm/openlist relay (keyed by path).
            pan.save_settings(
                {"strm_mode": "relay", "strm_public_base_url": "http://nas:8700", "strm_token": "tok"}
            )
            rewritten = await poller.rewrite()
            assert len(rewritten.rewritten) == 2
            assert (folder / "ABC-123-cd1.strm").read_text().strip() == (
                "http://nas:8700/api/strm/openlist/115/%E4%BA%91%E4%B8%8B%E8%BD%BD/jav/2026/09/ABC-123/"
                "%5BHD%5D%20ABC-123/ABC-123-CD1.mp4?token=tok"
            )

            # Storage unmounted → unknown, nothing deleted.
            fake.storage_missing = True
            result = await poller.reconcile()
            assert result.unknown == 1 and folder.exists()
            # Source deleted on 115 (OpenList says object not found) → folder removed.
            fake.storage_missing = False
            fake.tree[f"{JAV_TARGET}/[HD] ABC-123"] = []
            fake.tree[JAV_TARGET] = [item for item in fake.tree[JAV_TARGET] if item["name"] != "[HD] ABC-123"]
            result = await poller.reconcile()
            assert [path.name for path in result.removed] == ["ABC-123"]
            assert not folder.exists()
            assert poller.notifier.pending["/media/strm/Unknown Studio/ABC-123"] == "Deleted"
        await pan.aclose()

    asyncio.run(scenario())


def test_signed_export_and_failed_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    fake.sign_enabled = True
    export_root = tmp_path / "emby"
    pan = _pan(tmp_path, fake, strm_enabled=True, strm_output_root=str(export_root), openlist_strm_sign=True)
    database, work_id = _database(tmp_path)
    data_dir = tmp_path / "data"

    async def scenario() -> None:
        with database.session() as session:
            repo = Repository(session)
            await enqueue_work_offline(
                repo, pan, work_id, url="magnet:?xt=urn:btih:" + "B" * 40, directory_id=TARGET
            )
            await enqueue_work_offline(
                repo, pan, work_id, magnet_id=repo.list_work_magnets(work_id)[0].id, directory_id=TARGET
            )
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204))) as http:
            poller = _poller(database, pan, data_dir, http)
            fake.finish("tid-1", state=7, error="115: torrent invalid")
            fake.finish("tid-2")
            fake.add_result("ABC-123", [("ABC-123.mkv", 1000)])
            await poller.poll_once()
            body = (export_root / "Unknown Studio" / "ABC-123" / "ABC-123.strm").read_text().strip()
            assert body == (
                f"{BASE}/d/115/%E4%BA%91%E4%B8%8B%E8%BD%BD/ABC-123/ABC-123.mkv"
                "?sign=sig%3A%2F115%2F%E4%BA%91%E4%B8%8B%E8%BD%BD%2FABC-123%2FABC-123.mkv"
            )
            with database.session() as session:
                rows = {row.info_hash: row for row in Repository(session).list_pan_offline_tasks()}
                assert rows["B" * 40].status == "failed"
                assert "torrent invalid" in (rows["B" * 40].error or "")
                assert rows[HASH].status == "done"
        await pan.aclose()

    asyncio.run(scenario())


def test_115_open_rows_untouched_in_openlist_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_pacing(monkeypatch)
    fake = FakeOpenList()
    pan = _pan(tmp_path, fake)
    database, work_id = _database(tmp_path)
    with database.session() as session:
        Repository(session).create_pan_offline_task(work_id=work_id, info_hash="C" * 40, directory_id="cid")

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204))) as http:
            poller = _poller(database, pan, tmp_path / "data", http)
            assert await poller.poll_once() is False
        assert not [call for call in fake.calls if call[1].startswith("/api/task")]
        await pan.aclose()

    asyncio.run(scenario())
    assert poller_module.OPENLIST_MISSING_LIMIT > 0


# ------------------------------------------------------------------------- API


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{data_dir / 'app.db'}")
    monkeypatch.setenv("SHADOW_MDC_TRANSLATION_ENABLED", "false")
    monkeypatch.setenv("SHADOW_MDC_AUTO_SEED_NON_JAV_WORKS", "false")
    return TestClient(app)


def test_settings_credentials_test_and_relay_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeOpenList()
    fake.add_result("ABC-123", [("ABC-123.mp4", 100)])
    with _boot(tmp_path, monkeypatch) as client:
        app.state.runtime.pan_service.openlist.set_transport(httpx.MockTransport(fake))
        initial = client.get("/api/pan/settings").json()
        assert initial["pan_backend"] == "115_open"
        assert initial["openlist_offline_tool"] == "115 Cloud"

        bad = client.put("/api/pan/settings", json={"openlist_base_url": "openlist:5244"})
        assert bad.status_code == 400
        saved = client.put(
            "/api/pan/settings",
            json={
                "pan_backend": "openlist",
                "openlist_base_url": BASE,
                "openlist_offline_path": TARGET,
                "strm_token": "tok",
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["pan_backend"] == "openlist"
        status = client.get("/api/pan/status").json()
        assert status["provider"] == "openlist" and status["connected"] is False

        creds = client.post("/api/pan/openlist/credentials", json={"token": TOKEN})
        assert creds.json() == {
            "openlist_username": None,
            "openlist_token_set": True,
            "openlist_password_set": False,
        }
        settings_text = client.get("/api/pan/settings").text
        assert TOKEN not in settings_text
        assert client.get("/api/pan/status").json()["offline_ready"] is True

        test = client.post("/api/pan/openlist/test").json()
        assert test["ok"] is True
        assert test["user"] == "admin"
        assert test["target_ok"] is True and test["target_entries"] == 1
        assert test["tool_available"] is True
        assert TOKEN not in json.dumps(test)

        files = client.get("/api/pan/openlist/files", params={"path": TARGET}).json()
        assert files["items"][0] == {
            "name": "ABC-123",
            "path": f"{TARGET}/ABC-123",
            "is_directory": True,
            "size": 0,
        }

        relay = client.get(
            "/api/strm/openlist/115/云下载/ABC-123/ABC-123.mp4",
            params={"token": "tok"},
            follow_redirects=False,
        )
        assert relay.status_code == 302
        assert relay.headers["location"] == (f"{BASE}/d/115/%E4%BA%91%E4%B8%8B%E8%BD%BD/ABC-123/ABC-123.mp4")
        assert (
            client.get(
                "/api/strm/openlist/115/云下载/ABC-123/ABC-123.mp4", follow_redirects=False
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/strm/openlist/other/x.mp4", params={"token": "tok"}, follow_redirects=False
            ).status_code
            == 404
        )

        # Wrong token → test reports failure without leaking secrets.
        client.post("/api/pan/openlist/credentials", json={"token": "nope"})
        failed = client.post("/api/pan/openlist/test").json()
        assert failed["ok"] is False and "nope" not in json.dumps(failed)

        assert client.delete("/api/pan/openlist/credentials").status_code == 204
        assert client.get("/api/pan/settings").json()["openlist_token_set"] is False

        # Switching back keeps the 115 Open path intact.
        back = client.put("/api/pan/settings", json={"pan_backend": "115_open"})
        assert back.json()["pan_backend"] == "115_open"
        assert client.get("/api/pan/status").json()["provider"] == "115"


async def test_fc2_result_alias_requires_an_unambiguous_serial(tmp_path: Path) -> None:
    pan = _pan(tmp_path, FakeOpenList())
    service = pan.openlist
    names = ["FC2-PPV-1234567", "FC2-PPV-12345678", "XFC2-1234567", "FC2-1234567A"]
    items = [OpenListEntry(name, TARGET + "/" + name, True) for name in names]

    async def lookup(code: str, name: str | None = None) -> OpenListEntry | None:
        return await service.find_result(TARGET, work_code=code, display_name=name, since=None, entries=items)

    try:
        assert await lookup("FC2-1234567") == items[0]
        assert await lookup("FC2-PPV-1234567") == items[0]
        assert await lookup("FC2-123456") is None
        items.append(OpenListEntry("fc2_1234567", TARGET + "/fc2_1234567", True))
        assert await lookup("FC2-1234567") is None
        assert await lookup("FC2-1234567", names[0]) == items[0]
    finally:
        await pan.aclose()
