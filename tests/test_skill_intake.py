"""Exercise the skill's real intake flow using temporary media and fake remote services."""

import base64
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import HttpUrl

from shadow_mdc.api import app
from shadow_mdc.db.models import Work
from shadow_mdc.db.repository import Repository
from shadow_mdc.domain import Artwork, ProviderRecord
from shadow_mdc.enums import ContentFamily, MediaCategory
from shadow_mdc.media.artwork import ArtworkDownloadResult, ArtworkStore
from shadow_mdc.media.magnets import MagnetLink, info_hash_from_uri
from shadow_mdc.providers.base import ProviderRegistry, SearchBatch
from shadow_mdc.services.discover import DiscoverSeedResult
from shadow_mdc.services.translation import TranslationResult
from tests.test_api import LookupProvider

HASH = "B" * 40
MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=SSIS-123"


def record() -> ProviderRecord:
    return ProviderRecord(
        provider="javdb",
        external_id="fixture",
        title="Fixture title",
        code="SSIS-123",
        family=ContentFamily.JAV,
        category=MediaCategory.JAPAN,
        actors=("Fixture actor",),
    )


def _conflicting_records() -> tuple[ProviderRecord, ProviderRecord, ProviderRecord]:
    noisy = record().model_copy(
        update={
            "provider": "freejavbt",
            "external_id": "weak",
            "release_date": date(2025, 12, 11),
            "actors": ("Actor from fixture", "Unverified credit"),
        }
    )
    javdb = record().model_copy(
        update={
            "release_date": date(2019, 3, 14),
            "actors": ("JavDB actor",),
            "plot": "Supplemental synopsis",
        }
    )
    dump = record().model_copy(
        update={
            "provider": "r18dump",
            "external_id": "local-dump",
            "release_date": date(2019, 3, 13),
            "actors": ("Actor from fixture",),
        }
    )
    return noisy, javdb, dump


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'skill.db'}")
    monkeypatch.setenv("SHADOW_MDC_MCP_TOKEN", "REPLACE_TEST_TOKEN")
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    with TestClient(app) as test_client:
        runtime = app.state.runtime
        monkeypatch.setattr(
            runtime.providers, "search", AsyncMock(return_value=SearchBatch(records=(record(),), failures=()))
        )
        monkeypatch.setattr(runtime.discover, "r18_record", AsyncMock(return_value=None))
        monkeypatch.setattr(
            runtime.discover,
            "list_magnets",
            AsyncMock(
                return_value=(MagnetLink(info_hash=HASH, uri=MAGNET, name="SSIS-123", provider="javdb"),)
            ),
        )

        async def seed(repo: Repository, **kwargs: object) -> DiscoverSeedResult:
            work = repo.upsert_provider_record(record(), overwrite=False)
            return DiscoverSeedResult(
                work_id=work.id, created=True, title=work.title, primary_code=work.primary_code, fallback=None
            )

        async def submit(url: str, **kwargs: object) -> dict[str, object]:
            return {"info_hash": info_hash_from_uri(url), "remote_task_id": "fixture"}

        monkeypatch.setattr(runtime.discover, "seed", seed)
        monkeypatch.setattr(runtime.pan_service, "status", lambda: {"connected": True, "offline_ready": True})
        monkeypatch.setattr(runtime.pan_service, "backend", lambda: "openlist")
        monkeypatch.setattr(runtime.pan_service, "offline_target", lambda: "/REPLACE_OFFLINE")
        monkeypatch.setattr(runtime.pan_service, "submit_offline_url", AsyncMock(side_effect=submit))
        test_client.headers.update(
            {
                "Authorization": "Bearer REPLACE_TEST_TOKEN",
                "X-Catalog-Owner": "test-owner",
            }
        )
        yield test_client


def call(client: TestClient, name: str, arguments: dict[str, object]) -> dict[str, object]:
    response = client.post("/api/skill/v1/call", json={"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"], payload
    result = payload["result"]
    assert isinstance(result, dict)
    return result


def wait_task(client: TestClient, task_id: str) -> dict[str, object]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        task = call(client, "tasks.get", {"task_id": task_id})
        if task["finished_at"]:
            return task
        time.sleep(0.025)
    pytest.fail("local fixture task did not complete")


def test_recover_with_verified_openlist_name_checks_original_task(client: TestClient) -> None:
    first = call(client, "intake.magnet.submit", {"magnet": MAGNET})
    task_id = first["job_id"]
    url = "/api/operator/v1/recover"
    args = {"task_id": task_id, "info_hash": HASH, "result_name": "Verified media"}
    assert client.post(url, json={**args, "result_name": "../escape"}).status_code == 422
    assert client.post(url, json={**args, "info_hash": "C" * 40}).status_code == 409
    result = call(client, "intake.recover", args)
    assert result["outcome"] == "rechecking"
    assert client.post(url, json={**args, "result_name": "Different media"}).status_code == 409
    call(client, "intake.recover", {"task_id": task_id})
    with app.state.runtime.database.session() as session:
        task = Repository(session).get_pan_offline_task(str(task_id))
        assert task and task.recovery_json and task.recovery_json["verified_result_name"] == "Verified media"
    app.state.runtime.pan_service.submit_offline_url.assert_awaited_once()


def test_preview_is_read_only_and_cannot_be_switched_to_submit(client: TestClient) -> None:
    assert call(client, "intake.status", {"code": "SSIS-123"})["in_catalog"] is False
    assert call(client, "intake.code.preview", {"code": "SSIS-123"})["action"] == "planned"
    assert call(client, "intake.magnet.inspect", {"magnet": MAGNET})["code"] == "SSIS-123"
    assert call(client, "intake.magnet.preview", {"magnet": MAGNET})["dry_run"] is True
    no_code = f"magnet:?xt=urn:btih:{'C' * 40}&dn=Personal+clip"
    preview = call(client, "intake.magnet.preview", {"magnet": no_code})
    assert preview["code"] is None and preview["action"] == "planned"
    for name in ("intake.code.preview", "intake.magnet.preview"):
        args: dict[str, object] = {"dry_run": False}
        args.update({"code": "SSIS-123"} if name == "intake.code.preview" else {"magnet": MAGNET})
        assert client.post("/api/skill/v1/call", json={"name": name, "arguments": args}).status_code == 422
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        assert repo.list_works() == [] and repo.list_pan_offline_tasks() == []
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()
    assert app.state.runtime.library_prefs_store.load().want_list == []


def test_preview_and_submit_use_release_month_and_reuse_job_directory(client: TestClient) -> None:
    runtime = app.state.runtime
    with runtime.database.session() as session:
        work = Repository(session).upsert_provider_record(
            record().model_copy(update={"release_date": date(2022, 3, 30)}), overwrite=True
        )
        work_id = work.id
    expected = "/REPLACE_OFFLINE/jav/2022/03/SSIS-123"
    args: dict[str, object] = {"magnet": MAGNET}
    assert call(client, "intake.magnet.preview", args)["directory_id"] == expected
    runtime.pan_service.submit_offline_url.assert_not_awaited()
    assert call(client, "intake.magnet.submit", args)["directory_id"] == expected
    with runtime.database.session() as session:
        saved = Repository(session).get_work(work_id)
        assert saved is not None
        saved.release_date = date(2022, 4, 1)
    assert call(client, "intake.magnet.submit", args)["directory_id"] == expected
    assert call(client, "intake.code.preview", {"code": "SSIS-123"})["directory_id"] == expected
    runtime.pan_service.submit_offline_url.assert_awaited_once()


def test_number_intake_is_deduplicated_and_completion_is_reported_separately(
    client: TestClient,
    tmp_path: Path,
) -> None:
    first = call(client, "intake.code.submit", {"code": "SSIS-123"})
    assert first["action"] == "submitted" and first["dry_run"] is False
    second = call(client, "intake.code.submit", {"code": "ssis123"})
    assert second["action"] == "running" and second["job_id"] == first["job_id"]
    app.state.runtime.pan_service.submit_offline_url.assert_awaited_once()
    state = call(client, "intake.status", {"code": "SSIS-123"})
    assert state["in_catalog"] is True and state["in_library"] is False
    job = call(client, "intake.job", {"job_id": first["job_id"]})
    assert job["status"] == "running" and job["stage"] != "in_library"
    jobs = client.post("/api/skill/v1/call", json={"name": "intake.jobs", "arguments": {}}).json()
    assert jobs["ok"] and jobs["result"][0]["job_id"] == first["job_id"]
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        task = repo.get_pan_offline_task(str(first["job_id"]))
        assert task is not None
        path = tmp_path / "test.strm"
        repo.update_pan_offline_task(task, status="done", strm_path=str(path))
    assert call(client, "intake.job", {"job_id": first["job_id"]})["stage"] == "export_missing"
    path.write_text("https://example.com/clip")
    done = call(client, "intake.job", {"job_id": first["job_id"]})
    assert done["stage"] == "in_library" and done["strm_path"]
    assert call(client, "intake.status", {"code": "SSIS-123"})["in_library"] is True
    assert call(client, "intake.code.submit", {"code": "SSIS-123"})["action"] == "exists"
    app.state.runtime.pan_service.submit_offline_url.assert_awaited_once()


def test_code_less_magnet_uses_hash_identity_without_inventing_a_number(client: TestClient) -> None:
    magnet = f"magnet:?xt=urn:btih:{'C' * 40}&dn=Personal+clip"
    first = call(client, "intake.magnet.submit", {"magnet": magnet})
    assert first["code"] is None and first["action"] == "submitted"
    second = call(client, "intake.magnet.submit", {"magnet": magnet})
    assert first["job_id"] == second["job_id"] and first["work_id"] == second["work_id"]
    app.state.runtime.pan_service.submit_offline_url.assert_awaited_once()
    detail = call(client, "works.detail", {"work_id": first["work_id"]})
    assert detail["primary_code"] is None and detail["title"] == "Personal clip"
    assert isinstance(detail["tags"], list) and "magnet-ingest" in detail["tags"]


def test_forwarded_cover_requires_a_unique_unlocked_non_jav_intake(client: TestClient) -> None:
    raw = BytesIO()
    Image.new("RGB", (130, 200), "blue").save(raw, "PNG")
    encoded = base64.b64encode(raw.getvalue()).decode()
    magnet = f"magnet:?xt=urn:btih:{'C' * 40}&dn=Personal+clip"
    item = call(client, "intake.magnet.submit", {"magnet": magnet})
    assert item["directory_id"] == "/REPLACE_OFFLINE"
    args = {
        "work_id": item["work_id"],
        "task_id": item["job_id"],
        "info_hash": "C" * 40,
        "image_base64": encoded,
    }

    def needs_cover() -> bool:
        response = client.post(
            "/api/skill/v1/call",
            json={
                "name": "intake.receipts",
                "arguments": {"info_hashes": ["C" * 40]},
            },
        )
        return bool(response.json()["result"][0]["needs_cover"])

    assert needs_cover()
    for extra, status in [({"task_id": "wrong"}, 409), ({"image_base64": "AAAA"}, 422)]:
        request = {"name": "works.fill_cover", "arguments": {**args, **extra}}
        assert client.post("/api/skill/v1/call", json=request).json()["status"] == status
    with app.state.runtime.database.session() as session:
        work = Repository(session).get_work(str(item["work_id"]))
        assert work is not None
        work.field_locks = ["artwork"]
    assert not needs_cover()
    assert call(client, "works.fill_cover", args)["outcome"] == "skipped"
    with app.state.runtime.database.session() as session:
        work = Repository(session).get_work(str(item["work_id"]))
        assert work is not None
        work.field_locks = []
    assert call(client, "works.fill_cover", args)["outcome"] == "filled"
    assert not needs_cover()
    assert call(client, "works.fill_cover", args)["outcome"] == "skipped"
    detail = call(client, "works.detail", {"work_id": item["work_id"]})
    assert isinstance(detail["field_sources"], dict) and detail["field_sources"]["artwork"] == "qq-forward"
    response = client.get(f"/api/works/{item['work_id']}/artwork/poster")
    assert response.status_code == 200
    with Image.open(BytesIO(response.content)) as poster:
        assert poster.format == "JPEG" and poster.size == (130, 200)
    jav = call(client, "intake.magnet.submit", {"magnet": MAGNET})
    assert jav["directory_id"] == "/REPLACE_OFFLINE/jav/未知/SSIS-123"
    assert (
        call(
            client,
            "works.fill_cover",
            {
                **args,
                "task_id": jav["job_id"],
                "work_id": jav["work_id"],
                "info_hash": HASH,
            },
        )["outcome"]
        == "skipped"
    )


def test_skill_directory_override_works_without_default_and_reports_conflicts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pan = app.state.runtime.pan_service
    monkeypatch.setattr(pan, "offline_target", lambda: None)
    arguments: dict[str, object] = {"code": "SSIS-123", "directory_id": "/Grid/Archive/"}
    assert call(client, "intake.code.preview", arguments)["directory_id"] == "/Grid/Archive"
    first = call(client, "intake.code.submit", arguments)
    job = call(client, "intake.job", {"job_id": first["job_id"]})
    assert job["directory_id"] == "/Grid/Archive" and job["backend"] == "openlist"
    assert pan.submit_offline_url.await_args.kwargs["directory_id"] == "/Grid/Archive"
    conflict = client.post(
        "/api/skill/v1/call",
        json={
            "name": "intake.magnet.submit",
            "arguments": {"magnet": MAGNET, "directory_id": "/Grid/Other"},
        },
    )
    assert conflict.json()["status"] == 409
    assert "/Grid/Archive" in conflict.text
    pan.submit_offline_url.assert_awaited_once()


def test_custom_directory_without_magnet_does_not_queue_default_watch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = app.state.runtime
    monkeypatch.setattr(runtime.discover, "list_magnets", AsyncMock(return_value=()))
    response = client.post(
        "/api/skill/v1/call",
        json={
            "name": "intake.code.submit",
            "arguments": {"code": "SSIS-123", "directory_id": "/Grid/Archive"},
        },
    ).json()
    assert response["ok"] is False
    result = response["result"]
    assert result["action"] == "error" and result["job_id"] is None
    assert result["work_id"] not in runtime.library_prefs_store.load().want_list
    runtime.pan_service.submit_offline_url.assert_not_called()


def test_receipt_reuses_only_a_unique_export_and_distinguishes_photos(
    client: TestClient,
    tmp_path: Path,
) -> None:
    item = call(client, "intake.magnet.submit", {"magnet": MAGNET})
    digest = "E" * 40
    query = {"name": "intake.receipts", "arguments": {"info_hashes": [HASH, digest]}}
    path = tmp_path / "movie.strm"
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        row = repo.get_pan_offline_task(str(item["job_id"]))
        work = repo.get_work(str(item["work_id"]))
        assert row and work
        repo.save_work_magnets(
            work, [{"uri": f"magnet:?xt=urn:btih:{digest}", "info_hash": digest}], provider="fixture"
        )
        row.status, row.strm_path = "done", str(path)
    assert client.post("/api/skill/v1/call", json=query).json()["result"][1]["stage"] == "not_found"
    path.write_text("https://example.com/demo")
    rows = client.post("/api/skill/v1/call", json=query).json()["result"]
    assert [r["stage"] for r in rows] == ["in_library", "existing_work"]
    assert rows[1]["work_id"] == item["work_id"] and not rows[1]["exported"] and not rows[1]["needs_cover"]
    hinted = {
        "name": "intake.receipts",
        "arguments": {
            "info_hashes": ["F" * 40, digest],
            "code_hints": {"F" * 40: "SSIS-123", digest: "OTHER-123"},
        },
    }
    rows = client.post("/api/skill/v1/call", json=hinted).json()["result"]
    assert [r["stage"] for r in rows] == ["existing_code", "existing_work"]
    assert rows[0]["work_id"] == item["work_id"] and not rows[0]["exported"]
    assert (
        client.post(
            "/api/skill/v1/call",
            json={
                "name": "intake.receipts",
                "arguments": {"info_hashes": ["F" * 40]},
            },
        ).json()["result"][0]["stage"]
        == "not_found"
    )
    with app.state.runtime.database.session() as session:
        row = Repository(session).get_pan_offline_task(str(item["job_id"]))
        assert row
        row.strm_path, row.recovery_json = None, {"archive_result": "archive_images:87"}
    assert call(client, "intake.recover", {"task_id": item["job_id"]})["outcome"] == "skipped"
    assert call(client, "catalog.health", {"work_id": item["work_id"]})["offline_without_export"] == []
    rows = client.post("/api/skill/v1/call", json=query).json()["result"]
    assert rows[0]["stage"] == "archive_images" and rows[0]["archive_count"] == 87 and not rows[0]["exported"]
    assert rows[1]["stage"] == "not_found"


def test_batch_receipts_and_verified_remote_failure(client: TestClient) -> None:
    item = call(client, "intake.magnet.submit", {"magnet": MAGNET})
    args = {"task_id": item["job_id"], "info_hash": HASH, "provider_status": -1, "progress": 99}
    req = {"name": "intake.failed_result", "arguments": args}
    assert client.post("/api/skill/v1/call", json=req).json()["status"] == 409
    with app.state.runtime.database.session() as session:
        task = Repository(session).get_pan_offline_task(str(item["job_id"]))
        assert task is not None
        task.status = "done"
        task.error = "OpenList offline task already exists (accepted); no matching result was found"
    query = {"name": "intake.receipts", "arguments": {"info_hashes": [HASH.lower(), HASH, "D" * 40]}}
    rows = client.post("/api/skill/v1/call", json=query).json()["result"]
    assert [r["stage"] for r in rows] == ["result_missing", "not_found"]
    assert not any(r["exported"] for r in rows)
    assert call(client, "intake.failed_result", args)["outcome"] == "corrected"
    assert call(client, "intake.failed_result", args)["outcome"] == "unchanged"
    job = call(client, "intake.job", {"job_id": item["job_id"]})
    assert job["status"] == "failed" and job["progress"] == 99

    # Also allow correcting a newly timed-out duplicate that is already stored as status=failed.
    with app.state.runtime.database.session() as session:
        task = Repository(session).get_pan_offline_task(str(item["job_id"]))
        assert task is not None
        task.status = "failed"
        task.progress = 0.0
        task.error = "OpenList offline task already exists (accepted); no matching result was found"
    assert call(client, "intake.failed_result", args)["outcome"] == "corrected"
    job = call(client, "intake.job", {"job_id": item["job_id"]})
    assert job["status"] == "failed" and job["progress"] == 99


def test_recover_rechecks_empty_strm_and_reports_verifying_download_state(
    client: TestClient,
    tmp_path: Path,
) -> None:
    item = call(client, "intake.magnet.submit", {"magnet": MAGNET})
    empty_strm = tmp_path / "empty.strm"
    empty_strm.write_text("")
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        task = repo.get_pan_offline_task(str(item["job_id"]))
        assert task is not None
        task.status = "running"
        task.recovery_json = {**(task.recovery_json or {}), "existing_result_pending": True}
    verifying = call(client, "intake.job", {"job_id": item["job_id"]})
    assert verifying["stage"] == "verifying"
    assert verifying["download_state"] == "verifying"

    with app.state.runtime.database.session() as session:
        task = Repository(session).get_pan_offline_task(str(item["job_id"]))
        assert task is not None
        task.status = "done"
        task.recovery_json = {**(task.recovery_json or {}), "existing_result_pending": False}
        task.strm_path = str(empty_strm)
    health = call(client, "catalog.health", {"work_id": item["work_id"]})
    missing_exports = health["offline_without_export"]
    assert isinstance(missing_exports, list)
    assert [row["task_id"] for row in missing_exports] == [item["job_id"]]
    recovered = call(client, "intake.recover", {"task_id": item["job_id"]})
    assert recovered["outcome"] == "rechecking"
    recovered_job = recovered["job"]
    assert isinstance(recovered_job, dict)
    assert recovered_job["strm_path"] is None


def test_merge_requires_exact_duplicate_and_preserves_export(client: TestClient, tmp_path: Path) -> None:
    digest = "C" * 40
    uri = f"magnet:?xt=urn:btih:{digest}"
    item = call(client, "intake.magnet.submit", {"magnet": uri})
    path = tmp_path / "clip.strm"
    path.write_text("https://example.com/test")
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        target = repo.upsert_provider_record(record(), overwrite=False)
        target_id = target.id
        task = repo.get_pan_offline_task(str(item["job_id"]))
        assert task is not None
        task.status = "done"
        task.strm_path = str(path)
    args = {
        "work_id": item["work_id"],
        "task_id": item["job_id"],
        "target_id": target_id,
        "info_hash": digest,
    }
    req = {"name": "works.merge", "arguments": args}
    assert client.post("/api/skill/v1/call", json=req).json()["status"] == 409
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        saved_target = repo.get_work(target_id)
        assert saved_target is not None
        repo.save_work_magnets(saved_target, [{"uri": uri, "info_hash": digest}], provider="fixture")
    assert call(client, "works.merge", args)["outcome"] == "planned"
    assert call(client, "works.merge", {**args, "dry_run": False})["outcome"] == "merged"
    assert call(client, "works.merge", {**args, "dry_run": False})["outcome"] == "already_merged"
    job = call(client, "intake.job", {"job_id": item["job_id"]})
    assert job["work_id"] == target_id and job["strm_path"] == str(path)
    assert path.read_text() == "https://example.com/test"
    app.state.runtime.pan_service.submit_offline_url.assert_awaited_once()


def test_discard_only_unbound_magnet_placeholder(client: TestClient) -> None:
    result = call(client, "intake.magnet.submit", {"magnet": f"magnet:?xt=urn:btih:{'C' * 40}"})
    args = {"work_id": result["work_id"], "task_id": result["job_id"]}
    name = "intake.discard_placeholder"

    def rejected() -> None:
        reply = client.post("/api/skill/v1/call", json={"name": name, "arguments": args}).json()
        assert reply["status"] == 409

    rejected()
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        task = repo.get_pan_offline_task(str(args["task_id"]))
        assert task is not None
        repo.update_pan_offline_task(task, status="done", remote_path="/media/clip")
    rejected()
    with app.state.runtime.database.session() as session:
        task = Repository(session).get_pan_offline_task(str(args["task_id"]))
        assert task is not None
        task.remote_path = None
    assert call(client, name, args)["outcome"] == "planned"
    assert call(client, "works.detail", {"work_id": args["work_id"]})["id"] == args["work_id"]
    assert call(client, name, {**args, "dry_run": False})["outcome"] == "removed"
    assert call(client, name, {**args, "dry_run": False})["outcome"] == "absent"
    app.state.runtime.pan_service.submit_offline_url.assert_awaited_once()


def test_no_resource_means_hunting_not_a_completed_import(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app.state.runtime.discover, "list_magnets", AsyncMock(return_value=()))
    result = call(client, "intake.code.submit", {"code": "SSIS-123"})
    assert result["action"] == "hunting" and result["job_id"] is None
    assert result["work_id"] in app.state.runtime.library_prefs_store.load().want_list
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()


def test_metadata_only_lookup_does_not_submit_a_download(client: TestClient) -> None:
    result = call(client, "works.lookup", {"code": "SSIS-123"})
    assert isinstance(result["work"], dict)
    assert result["work"]["primary_code"] == "SSIS-123"
    work_id = result["work"]["id"]
    assert call(client, "works.refresh", {"work_id": work_id})["accepted_work_id"] == work_id
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()
    for arguments in (
        {},
        {"code": "SSIS-123", "source_url": "https://example.com/detail"},
        {"code": "SSIS-123", "arbitrary": True},
    ):
        response = client.post("/api/skill/v1/call", json={"name": "works.lookup", "arguments": arguments})
        assert response.status_code == 422


@pytest.mark.parametrize("capability", ["works.lookup", "intake.item"])
@pytest.mark.parametrize(
    ("selection", "expected"),
    [(None, "r18dump"), (False, "r18dump"), ("jAvDb", "javdb")],
)
def test_metadata_creation_respects_provider_selection(
    client: TestClient,
    capability: str,
    selection: bool | str | None,
    expected: str,
) -> None:
    registry = ProviderRegistry([LookupProvider(item) for item in _conflicting_records()])
    app.state.runtime = replace(app.state.runtime, providers=registry)
    arguments: dict[str, object] = {"code": "SSIS-123"}
    if selection is not None:
        arguments["providers"] = selection
    result = call(client, capability, arguments)
    detail = (
        result["work"]
        if capability == "works.lookup"
        else call(
            client,
            "works.detail",
            {"work_id": result["work_id"]},
        )
    )
    assert isinstance(detail, dict)
    assert detail["field_sources"]["release_date"] == expected
    assert detail["field_sources"]["actors"] == expected
    assert len(detail["actors"]) == 1
    unknown = client.post(
        "/api/skill/v1/call",
        json={
            "name": capability,
            "arguments": {**arguments, "providers": "unknown-provider"},
        },
    )
    assert unknown.json()["status"] == 422


def test_refresh_overwrites_once_then_respects_explicit_source_and_manual_lock(client: TestClient) -> None:
    weak, javdb, dump = _conflicting_records()
    registry = ProviderRegistry([LookupProvider(item) for item in (weak, javdb, dump)])
    runtime = replace(app.state.runtime, providers=registry)
    app.state.runtime = runtime
    with runtime.database.session() as session:
        repo = Repository(session)
        work_id = repo.upsert_provider_record(weak, overwrite=True).id

    result = call(client, "works.refresh", {"work_id": work_id})
    assert result["accepted_work_id"] == work_id and result["selected_provider"] == "r18dump"
    assert result["candidate_ids"] == [dump.external_id]
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["release_date"] == "2019-03-13" and detail["actors"] == list(dump.actors)

    result = call(client, "works.refresh", {"work_id": work_id, "providers": "javdb"})
    assert result["selected_provider"] == "javdb"
    assert call(client, "works.detail", {"work_id": work_id})["actors"] == list(javdb.actors)

    call(client, "works.update", {"work_id": work_id, "actors": ["Manual credit"]})
    call(client, "works.refresh", {"work_id": work_id, "providers": False})
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["release_date"] == "2019-03-13" and detail["actors"] == ["Manual credit"]
    locks = detail["field_locks"]
    assert isinstance(locks, list) and "actors" in locks


def test_fill_uses_ranked_provenance_per_missing_field(client: TestClient) -> None:
    weak, javdb, dump = _conflicting_records()
    registry = ProviderRegistry([LookupProvider(item) for item in (weak, javdb, dump)])
    runtime = replace(app.state.runtime, providers=registry)
    app.state.runtime = runtime
    with runtime.database.session() as session:
        repo = Repository(session)
        local = record().model_copy(update={"provider": "local-path", "actors": ()})
        work_id = repo.upsert_provider_record(local, overwrite=False).id

    result = call(client, "works.fill", {"work_id": work_id, "fields": ["actors", "plot"]})
    assert result["changed"] == ["actors", "plot"]
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["actors"] == list(dump.actors) and detail["plot"] == javdb.plot
    assert detail["release_date"] is None
    sources = detail["field_sources"]
    assert isinstance(sources, dict)
    assert sources["actors"] == "r18dump"
    assert sources["plot"] == "javdb"

    assert call(client, "works.query", {"missing_metadata": "year"})["total"] == 1
    result = call(client, "works.fill", {"work_id": work_id, "fields": ["release_date"]})
    assert result["changed"] == ["release_date"]
    assert call(client, "works.query", {"missing_metadata": "year"})["total"] == 0
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["release_date"] == "2019-03-13" and detail["plot"] == javdb.plot
    sources = detail["field_sources"]
    locks = detail["field_locks"]
    assert isinstance(sources, dict) and sources["release_date"] == "r18dump"
    assert isinstance(locks, list) and "release_date" not in locks
    assert (
        call(client, "works.fill", {"work_id": work_id, "fields": ["release_date"]})["outcome"] == "skipped"
    )


def test_fill_release_date_honors_locks_and_requires_source_evidence(client: TestClient) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])
    args: dict[str, object] = {"work_id": work_id, "fields": ["release_date"]}
    result = client.post("/api/skill/v1/call", json={"name": "works.fill", "arguments": args}).json()
    assert not result["ok"] and result["result"]["changed"] == []
    assert call(client, "works.detail", {"work_id": work_id})["release_date"] is None
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        work = repo.get_work(work_id)
        assert work is not None
        repo.set_field_locks(work, ["release_date"])
    app.state.runtime.providers.search.reset_mock()
    assert call(client, "works.fill", args)["outcome"] == "skipped"
    app.state.runtime.providers.search.assert_not_awaited()


@pytest.mark.parametrize(("code", "variant"), [("010115-001", "010115-01"), ("ABC-1", "ABC-001")])
@pytest.mark.parametrize("case", ["exact", "other_title", "padded", "duplicate", "only_number"])
def test_legacy_code_fill_requires_unique_code_and_independent_evidence(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, code: str, variant: str, case: str
) -> None:
    title = code.replace("-", "_") if case == "only_number" else "Fixture original"
    with app.state.runtime.database.session() as session:
        session.add(
            Work(
                id="ranked",
                primary_code=code,
                family=ContentFamily.JAV.value,
                category=MediaCategory.JAPAN.value,
                title="Local translation",
                original_title=title,
            )
        )
        if case == "duplicate":
            session.add(Work(id="other", primary_code=code.replace("-", "_"), title="Another edition"))
        else:
            session.add(Work(id="other", primary_code=variant, title="Distinct work"))
    incoming = record().model_copy(
        update={
            "code": variant if case == "padded" else code,
            "title": "Other title" if case == "other_title" else title,
            "runtime_seconds": 4200,
        }
    )
    monkeypatch.setattr(
        app.state.runtime.providers,
        "search",
        AsyncMock(return_value=SearchBatch(records=(incoming,), failures=())),
    )
    result = client.post(
        "/api/skill/v1/call",
        json={"name": "works.fill", "arguments": {"work_id": "ranked", "fields": ["runtime_seconds"]}},
    ).json()
    assert result["ok"] is (case == "exact")
    if case == "duplicate":
        assert result["status"] == 409
        app.state.runtime.providers.search.assert_not_awaited()
    detail = call(client, "works.detail", {"work_id": "ranked"})
    assert detail["runtime_seconds"] == (4200 if case == "exact" else None)
    assert detail["title"] == "Local translation"
    assert call(client, "works.detail", {"work_id": "other"})["runtime_seconds"] is None


@pytest.mark.parametrize("duplicate_during_search", [True, False])
def test_legacy_code_fill_rechecks_code_and_accepts_known_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, duplicate_during_search: bool
) -> None:
    local = record().model_copy(update={"code": "010115-001"})
    with app.state.runtime.database.session() as session:
        work_id = Repository(session).upsert_provider_record(local, overwrite=False).id

    async def search(*args: object, **kwargs: object) -> SearchBatch:
        if duplicate_during_search:
            with app.state.runtime.database.session() as session:
                session.add(Work(title="Different edition", primary_code="010115_001"))
        incoming = local.model_copy(update={"title": "New name", "plot": "Description"})
        return SearchBatch(records=(incoming,), failures=())

    monkeypatch.setattr(app.state.runtime.providers, "search", search)
    args = {"work_id": work_id, "fields": ["plot"]}
    result = client.post("/api/skill/v1/call", json={"name": "works.fill", "arguments": args}).json()
    assert result["status"] == (409 if duplicate_during_search else 200)
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["plot"] == (None if duplicate_during_search else "Description")
    assert detail["title"] == local.title


def test_intake_with_download_keeps_selected_metadata_provider(client: TestClient) -> None:
    registry = ProviderRegistry([LookupProvider(item) for item in _conflicting_records()])
    app.state.runtime = replace(app.state.runtime, providers=registry)
    item = call(
        client,
        "intake.item",
        {
            "code": "SSIS-123",
            "magnet": MAGNET,
            "download": True,
            "providers": "r18dump",
        },
    )
    assert item["action"] == "submitted"
    detail = call(client, "works.detail", {"work_id": item["work_id"]})
    assert detail["release_date"] == "2019-03-13" and detail["actors"] == ["Actor from fixture"]


def test_domain_intake_failure_is_not_reported_as_success(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        app.state.runtime.pan_service, "status", lambda: {"connected": True, "offline_ready": False}
    )
    response = client.post(
        "/api/skill/v1/call",
        json={
            "name": "intake.code.submit",
            "arguments": {"code": "SSIS-123"},
        },
    )
    assert response.status_code == 200
    assert response.json()["ok"] is False and response.json()["result"]["action"] == "error"
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()


def test_local_scan_paging_identify_and_selected_candidate_preserve_original_files(
    client: TestClient,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "library"
    folder.mkdir()
    original: dict[Path, bytes] = {}
    for code in ("SSIS-123", "OTHER-999"):
        path = folder / (code + ".strm")
        original[path] = b"https://example.com/media.mp4\n"
        path.write_bytes(original[path])
    library = client.post("/api/libraries", json={"name": "Fixture", "root_path": str(folder)}).json()["id"]
    listing = client.post("/api/skill/v1/call", json={"name": "libraries.list", "arguments": {}}).json()
    assert listing["ok"] and listing["result"][0]["id"] == library
    queued = call(client, "libraries.scan", {"library_id": library})
    assert wait_task(client, str(queued["id"]))["status"] == "succeeded"
    first = call(client, "libraries.assets", {"library_id": library, "limit": 1})
    second = call(client, "libraries.assets", {"library_id": library, "limit": 1, "offset": 1})
    assert first["total"] == second["total"] == 2
    assert isinstance(first["items"], list) and isinstance(second["items"], list)
    items = first["items"] + second["items"]
    assert items[0]["id"] != items[1]["id"]
    asset = next(item for item in items if Path(item["path"]).stem == "SSIS-123")
    identified = call(client, "assets.identify", {"asset_id": asset["id"]})
    assert identified["accepted_work_id"] is not None
    assert call(client, "assets.get", {"asset_id": asset["id"]})["work_id"] == identified["accepted_work_id"]
    other = next(item for item in items if item["id"] != asset["id"])
    manual = client.post("/api/assets/" + other["id"] + "/manual-candidate", json={"title": "User selection"})
    assert manual.status_code == 201
    candidates = client.post(
        "/api/skill/v1/call",
        json={
            "name": "assets.candidates",
            "arguments": {"asset_id": other["id"]},
        },
    ).json()
    assert candidates["ok"] and candidates["result"][0]["id"] == manual.json()["id"]
    assert call(client, "assets.get", {"asset_id": other["id"]})["work_id"] is None
    accepted = call(client, "candidates.accept", {"candidate_id": manual.json()["id"]})
    assert call(client, "assets.get", {"asset_id": other["id"]})["work_id"] == accepted["id"]
    queued = call(client, "libraries.identify", {"library_id": library, "limit": 2})
    assert wait_task(client, str(queued["id"]))["finished_at"]
    assert all(path.read_bytes() == data for path, data in original.items())


def test_intake_routes_require_auth_and_inputs_stay_bounded(client: TestClient) -> None:
    assert client.get("/api/intake/v1/jobs", headers={"Authorization": "Bearer wrong"}).status_code == 401
    for name, arguments in (
        ("libraries.assets", {"library_id": "../tasks"}),
        ("libraries.assets", {"library_id": "fixture", "limit": 101}),
        ("libraries.identify", {"library_id": "fixture", "limit": 501}),
        ("assets.identify", {"asset_id": "../tasks"}),
        ("intake.job", {"job_id": "../jobs"}),
        ("intake.magnet.submit", {"magnet": MAGNET, "dry_run": True}),
    ):
        response = client.post("/api/skill/v1/call", json={"name": name, "arguments": arguments})
        assert response.status_code == 422
    missing = client.post(
        "/api/skill/v1/call",
        json={
            "name": "libraries.assets",
            "arguments": {"library_id": "missing"},
        },
    ).json()
    assert not missing["ok"] and missing["status"] == 404


def test_operator_tags_title_and_batch_intake_preserve_existing_metadata(client: TestClient) -> None:
    first = call(client, "intake.item", {"code": "SSIS-123", "tags": ["LTX"]})
    assert first["outcome"] == "created"
    work_id = first["work_id"]
    call(client, "works.update", {"work_id": work_id, "title": "Personal display title"})
    repeated = call(client, "intake.item", {"code": "ssis123", "tags": ["forum"]})
    assert repeated["outcome"] == "skipped" and repeated["work_id"] == work_id
    tags = call(client, "works.tags", {"work_id": work_id, "add": ["经典"], "remove": ["forum"]})
    assert isinstance(tags["tags"], list)
    assert "forum" not in tags["tags"] and "LTX" in tags["tags"] and "经典" in tags["tags"]
    detail = call(client, "works.detail", {"work_id": work_id})
    assert isinstance(detail["field_locks"], list)
    assert detail["title"] == "Personal display title" and "title" in detail["field_locks"]
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()


def test_fill_only_missing_fields_respects_locks(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_id = call(client, "intake.item", {"code": "SSIS-123"})["work_id"]
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        work = repo.get_work(str(work_id))
        assert work is not None
        work.actors = []
        work.plot = None
        work.field_locks = ["title"]
    incoming = record().model_copy(update={"title": "Replacement title", "plot": "Verified plot"})
    monkeypatch.setattr(
        app.state.runtime.providers,
        "search",
        AsyncMock(return_value=SearchBatch(records=(incoming,), failures=())),
    )
    result = call(client, "works.fill", {"work_id": work_id, "fields": ["actors", "title", "plot"]})
    assert isinstance(result["changed"], list)
    assert set(result["changed"]) == {"actors", "plot"}
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["title"] == "Fixture title" and detail["plot"] == "Verified plot"
    assert detail["actors"] == ["Fixture actor"]
    call(client, "works.update", {"work_id": work_id, "plot": "Manual plot"})
    again = call(client, "works.fill", {"work_id": work_id, "fields": ["actors", "title", "plot"]})
    assert again["outcome"] == "skipped"
    app.state.runtime.providers.search.assert_awaited_once()
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()


def test_fill_runtime_only_uses_matched_source_and_preserves_other_fields(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_id = call(client, "intake.item", {"code": "SSIS-123"})["work_id"]
    incoming = record().model_copy(update={"runtime_seconds": 5432, "title": "Do not change"})
    monkeypatch.setattr(
        app.state.runtime.providers,
        "search",
        AsyncMock(
            return_value=SearchBatch(records=(incoming,), failures=()),
        ),
    )
    result = call(client, "works.fill", {"work_id": work_id, "fields": ["runtime_seconds"]})
    assert result["changed"] == ["runtime_seconds"]
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["runtime_seconds"] == 5432 and detail["title"] == "Fixture title"
    sources = detail["field_sources"]
    locks = detail["field_locks"]
    assert isinstance(sources, dict) and sources["runtime_seconds"] == "javdb"
    assert isinstance(locks, list) and "runtime_seconds" not in locks
    repeated = call(client, "works.fill", {"work_id": work_id, "fields": ["runtime_seconds"]})
    assert repeated["outcome"] == "skipped"
    app.state.runtime.providers.search.assert_awaited_once()


def test_classification_fill_preserves_explicit_dimensions_and_can_be_repeated(client: TestClient) -> None:
    work_id = call(client, "intake.item", {"code": "SSIS-123"})["work_id"]
    call(
        client,
        "classifications.assign",
        {"work_id": work_id, "languages": ["languages:en"], "forms": ["forms:unknown"]},
    )
    payload = {"work_id": work_id, "languages": ["languages:ja"], "forms": ["forms:vr"]}
    assert call(client, "classifications.fill", payload)["changed"] == ["forms"]
    assert call(client, "classifications.fill", payload)["outcome"] == "skipped"
    actual = call(client, "classifications.work", {"work_id": work_id})
    assert actual["languages"] == ["languages:en"] and actual["forms"] == ["forms:vr"]
    assert "subtitle_languages" not in actual and "genres" not in actual and actual["regions"] == []


def test_recover_rechecks_existing_result_without_resubmitting(client: TestClient, tmp_path: Path) -> None:
    first = call(client, "intake.code.submit", {"code": "SSIS-123"})
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        task = repo.get_pan_offline_task(str(first["job_id"]))
        assert task is not None
        repo.update_pan_offline_task(task, status="done", strm_path=str(tmp_path / "missing.strm"))
    result = call(client, "intake.recover", {"task_id": first["job_id"]})
    assert result["outcome"] == "rechecking"
    assert call(client, "intake.job", {"job_id": first["job_id"]})["status"] == "running"
    app.state.runtime.pan_service.submit_offline_url.assert_awaited_once()


def test_legacy_capabilities_use_skill_and_mcp_route_is_removed(client: TestClient) -> None:
    assert client.get("/api/mcp/v1/health").status_code == 404
    assert call(client, "metadata.lookup", {"code": "SSIS-123"})["code"] == "SSIS-123"
    assert call(client, "subscriptions.add", {"actor": "Fixture actor"})["created"] is True
    assert call(client, "subscriptions.add", {"actor": "Fixture actor"})["created"] is False
    assert call(client, "subscriptions.list", {})["subscriptions"]
    assert call(client, "playback.code", {"code": "SSIS-123"})["code"] == "SSIS-123"
    created = call(client, "playlists.create", {"name": "Fixture list"})
    assert created["name"] == "Fixture list"
    call(client, "subscriptions.remove", {"actor_key": "Fixture actor"})
    assert call(client, "subscriptions.list", {})["subscriptions"] == []
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()


def test_ed2k_boundary_and_operator_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    first = call(client, "intake.item", {"code": "SSIS-123"})
    monkeypatch.setattr(app.state.runtime.pan_service, "backend", lambda: "115_open")
    response = client.post(
        "/api/skill/v1/call",
        json={
            "name": "intake.link.submit",
            "arguments": {"work_id": first["work_id"], "url": "ed2k://|file|fixture.mp4|1234|REPLACE_HASH|/"},
        },
    ).json()
    assert response["ok"] is False and response["status"] == 422
    assert (
        client.post(
            "/api/operator/v1/tags",
            json={"work_id": first["work_id"], "add": ["forum"]},
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 401
    )
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()


@pytest.mark.parametrize("with_sample", [False, True])
def test_fill_caches_missing_cover_and_keeps_existing_title_and_cast(
    client: TestClient,
    with_sample: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])
    sample: dict[str, object] = {"kind": "sample", "local_path": "/REPLACE_CACHE/still.jpg"}
    if with_sample:
        with app.state.runtime.database.session() as session:
            work = Repository(session).get_work(work_id)
            assert work is not None
            work.artwork = [sample]
    incoming = record().model_copy(
        update={
            "title": "Other title",
            "actors": ("Other actor",),
            "artwork": (Artwork(url=HttpUrl("https://example.com/poster.jpg"), kind="poster"),),
        }
    )
    monkeypatch.setattr(
        app.state.runtime.providers,
        "search",
        AsyncMock(return_value=SearchBatch(records=(incoming,), failures=())),
    )
    acquire = AsyncMock(
        return_value=(
            ArtworkDownloadResult(work_id=work_id, downloaded=1, cached=0, failed=0, errors=()),
            {"https://example.com/poster.jpg": "/REPLACE_CACHE/poster.jpg"},
        )
    )
    monkeypatch.setattr(ArtworkStore, "acquire", acquire)
    result = call(client, "works.fill", {"work_id": work_id, "fields": ["artwork", "actors"]})
    assert result["changed"] == ["artwork", "artwork:cache"]
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["title"] == "Fixture title" and detail["actors"] == ["Fixture actor"]
    artwork = detail["artwork"]
    assert isinstance(artwork, list) and isinstance(artwork[0], dict)
    assert artwork[-1]["local_path"] == "/REPLACE_CACHE/poster.jpg"
    assert artwork[:-1] == ([sample] if with_sample else [])
    acquire.assert_awaited_once()
    app.state.runtime.pan_service.submit_offline_url.assert_not_called()


def test_fill_translates_only_untranslated_unlocked_fields(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])
    call(client, "works.update", {"work_id": work_id, "plot": "Keep manual plot"})

    async def translate(
        repo: Repository, work: object, *, fields: tuple[str, ...]
    ) -> list[TranslationResult]:
        assert fields == ("title",)
        target = repo.get_work(work_id)
        assert target is not None
        target.title = "Translated fixture"
        target.field_sources = {**target.field_sources, "title": "translation:fixture"}
        return [
            TranslationResult(
                work_id=work_id, source="Fixture title", status="translated", field_name="title"
            )
        ]

    translator = AsyncMock(side_effect=translate)
    monkeypatch.setattr(app.state.runtime.translator, "translate_fields", translator)
    assert call(client, "works.fill", {"work_id": work_id, "fields": ["translation"]})["changed"] == [
        "translation:title"
    ]
    assert call(client, "works.fill", {"work_id": work_id, "fields": ["translation"]})["outcome"] == "skipped"
    translator.assert_awaited_once()
    detail = call(client, "works.detail", {"work_id": work_id})
    assert detail["title"] == "Translated fixture" and detail["plot"] == "Keep manual plot"


def test_fill_rejects_conflicting_source_identity(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])
    conflicting = record().model_copy(update={"code": "OTHER-999", "plot": "Wrong work plot"})
    monkeypatch.setattr(
        app.state.runtime.providers,
        "search",
        AsyncMock(return_value=SearchBatch(records=(conflicting,), failures=())),
    )
    result = client.post(
        "/api/skill/v1/call",
        json={"name": "works.fill", "arguments": {"work_id": work_id, "fields": ["plot"]}},
    ).json()
    assert result["ok"] is False and result["result"]["changed"] == []
    assert call(client, "works.detail", {"work_id": work_id})["plot"] is None


def test_intake_refuses_mixed_owners_before_any_edits(client: TestClient) -> None:
    first = call(client, "intake.item", {"code": "SSIS-123"})
    with app.state.runtime.database.session() as session:
        second = Repository(session).upsert_provider_record(
            record().model_copy(
                update={
                    "provider": "fixture-second",
                    "external_id": "another",
                    "code": "OTHER-999",
                }
            ),
            overwrite=False,
        )
        assert first["work_id"] != second.id
    result = client.post(
        "/api/skill/v1/call",
        json={
            "name": "intake.item",
            "arguments": {
                "external_ids": {"javdb": "fixture", "fixture-second": "another"},
                "title": "Wrong title",
                "tags": ["wrong-tag"],
            },
        },
    ).json()
    assert not result["ok"] and result["status"] == 409
    for work_id in (first["work_id"], second.id):
        detail = call(client, "works.detail", {"work_id": work_id})
        assert detail["title"] == "Fixture title"
        assert isinstance(detail["tags"], list) and "wrong-tag" not in detail["tags"]


def test_intake_rejects_reused_provider_id_with_different_code(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = call(client, "intake.item", {"code": "SSIS-123"})
    other = record().model_copy(update={"code": "SSIS-456", "plot": "belongs elsewhere"})
    monkeypatch.setattr(
        app.state.runtime.providers,
        "search",
        AsyncMock(return_value=SearchBatch(records=(other,), failures=())),
    )
    result = client.post(
        "/api/skill/v1/call",
        json={
            "name": "intake.item",
            "arguments": {"code": "SSIS-456", "title": "Wrong title"},
        },
    ).json()
    assert not result["ok"] and result["status"] == 409
    detail = call(client, "works.detail", {"work_id": first["work_id"]})
    assert detail["title"] == "Fixture title" and detail["plot"] is None


def test_skill_batch_writes_refresh_cards_without_evicting_unrelated_cache(client: TestClient) -> None:
    cache = app.state.runtime.response_cache
    cache.set_json("javranking:sections:fixture", {"items": ["retained"]})
    assert client.get("/api/works").json() == []
    work_id = call(client, "intake.item", {"code": "SSIS-123"})["work_id"]
    assert client.get("/api/works").json()[0]["id"] == work_id
    call(client, "works.tags", {"work_id": work_id, "add": ["Amateur"]})
    assert client.get("/api/works", params={"tag": "tag:amateur"}).json()[0]["id"] == work_id
    call(client, "classifications.fill", {"work_id": work_id, "languages": ["languages:en"]})
    call(client, "works.fill", {"work_id": work_id, "fields": ["actors"]})
    assert cache.get_json("javranking:sections:fixture") == {"items": ["retained"]}


def test_fill_reports_invalid_legacy_code_as_unresolved(client: TestClient) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])
    with app.state.runtime.database.session() as session:
        work = Repository(session).get_work(work_id)
        assert work is not None
        work.primary_code = "legacy"
    result = client.post(
        "/api/skill/v1/call",
        json={
            "name": "works.fill",
            "arguments": {"work_id": work_id, "fields": ["plot"]},
        },
    ).json()
    assert not result["ok"] and result["result"]["outcome"] == "failed"
    assert result["result"]["errors"] and result["result"]["changed"] == []
    app.state.runtime.providers.search.assert_awaited_once()


def test_explicit_edition_code_never_edits_the_base_work(client: TestClient) -> None:
    first = call(client, "intake.item", {"code": "SSIS-123"})
    result = client.post(
        "/api/skill/v1/call",
        json={
            "name": "intake.item",
            "arguments": {"code": "SSIS-123A", "title": "Only applies to A"},
        },
    ).json()
    assert result["ok"] is False
    assert call(client, "works.detail", {"work_id": first["work_id"]})["title"] == "Fixture title"
    with app.state.runtime.database.session() as session:
        edition = Repository(session).upsert_provider_record(
            record().model_copy(update={"code": "SSIS-123A", "external_id": "edition"}),
            overwrite=False,
        )
    result = call(client, "intake.item", {"code": "ssis\u2013123a", "title": "Only applies to A"})
    assert result["work_id"] == edition.id
    assert call(client, "works.detail", {"work_id": edition.id})["title"] == "Only applies to A"
    assert call(client, "works.detail", {"work_id": first["work_id"]})["title"] == "Fixture title"
    assert call(client, "intake.status", {"code": "ssis123a"})["work_id"] == edition.id


def test_lookup_rejects_code_conflict_with_existing_provider_owner(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = call(client, "intake.item", {"code": "SSIS-123"})
    other = record().model_copy(update={"code": "SSIS-456", "title": "Wrong title"})
    monkeypatch.setattr(
        app.state.runtime.providers,
        "search",
        AsyncMock(return_value=SearchBatch(records=(other,), failures=())),
    )
    result = client.post(
        "/api/skill/v1/call",
        json={
            "name": "works.lookup",
            "arguments": {"code": "SSIS-456"},
        },
    ).json()
    assert not result["ok"]
    assert call(client, "works.detail", {"work_id": first["work_id"]})["title"] == "Fixture title"


def test_frame_cover_scope_lock_and_provenance(client: TestClient, tmp_path: Path) -> None:
    item = call(
        client,
        "intake.magnet.submit",
        {
            "magnet": f"magnet:?xt=urn:btih:{'D' * 40}&dn=Sample+clip",
        },
    )
    assert call(client, "intake.cover_candidates", {})["items"] == []
    with app.state.runtime.database.session() as session:
        repo = Repository(session)
        task = repo.get_pan_offline_task(str(item["job_id"]))
        assert task is not None
        task.status = "done"
        task.backend = "openlist"
        task.remote_name = "Clip.mp4"
        task.remote_path = "/media/Clip.mp4"
        task.strm_path = str(tmp_path / "clip.strm")
        Path(task.strm_path).write_text("https://example.com/d/media/Clip.mp4")
    result = call(client, "intake.cover_candidates", {})
    assert isinstance(result["items"], list) and len(result["items"]) == 1
    raw = BytesIO()
    Image.new("RGB", (640, 360), "green").save(raw, "PNG")
    args = {
        "work_id": item["work_id"],
        "task_id": item["job_id"],
        "source": "openlist-frame",
        "info_hash": "D" * 40,
        "image_base64": base64.b64encode(raw.getvalue()).decode(),
    }
    for family, category, tags, locks in [
        ("jav", "Other", ["non-jav-magnet"], []),
        ("western", "Japan", [], []),
        ("unknown", "Other", [], []),
        ("western", "Europe", [], ["artwork"]),
        ("western", "Europe", [], []),
    ]:
        with app.state.runtime.database.session() as session:
            work = Repository(session).get_work(str(item["work_id"]))
            assert work
            work.family = family
            work.category = category
            work.tags = tags
            work.field_locks = locks
        good = family == "western" and category == "Europe" and not locks
        assert bool(call(client, "intake.cover_candidates", {})["items"]) == good
        assert call(client, "works.fill_cover", args)["outcome"] == ("filled" if good else "skipped")
    assert call(client, "intake.cover_candidates", {})["items"] == []
    assert call(client, "works.fill_cover", args)["outcome"] == "skipped"
    detail = call(client, "works.detail", {"work_id": item["work_id"]})
    assert isinstance(detail["field_sources"], dict)
    assert detail["field_sources"]["artwork"] == "openlist-frame"


def test_update_releases_writer_before_cache_invalidation(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])
    observed: list[int] = []

    def invalidate(_cache: object) -> None:
        # A second writer must not depend on the response finishing on the event loop.
        with closing(sqlite3.connect(tmp_path / "skill.db", timeout=0.05)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            observed.append(
                connection.execute("SELECT runtime_seconds FROM works WHERE id = ?", (work_id,)).fetchone()[0]
            )

    monkeypatch.setattr("shadow_mdc.api._invalidate_library_caches", invalidate)
    call(
        client,
        "works.update",
        {
            "work_id": work_id,
            "runtime_seconds": 123,
            "only_missing": True,
            "lock_edited": False,
        },
    )
    assert observed == [123]


def test_fill_rejects_truncated_code_before_lookup(client: TestClient) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])
    with app.state.runtime.database.session() as session:
        work = Repository(session).get_work(work_id)
        assert work is not None
        work.primary_code = "SSIS-123-1"
    app.state.runtime.providers.search.reset_mock()
    result = client.post(
        "/api/skill/v1/call",
        json={
            "name": "works.fill",
            "arguments": {"work_id": work_id, "fields": ["plot"]},
        },
    ).json()
    assert result["status"] == 200 and not result["ok"]
    assert result["result"]["changed"] == []
    assert "incomplete" in result["result"]["errors"][0]
    app.state.runtime.providers.search.assert_not_awaited()


@pytest.mark.parametrize("change_code", [True, False])
def test_fill_rechecks_identity_and_manual_edits_after_lookup(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    change_code: bool,
) -> None:
    work_id = str(call(client, "intake.item", {"code": "SSIS-123"})["work_id"])

    async def search(*args: object, **kwargs: object) -> SearchBatch:
        with app.state.runtime.database.session() as session:
            repo = Repository(session)
            work = repo.get_work(work_id)
            assert work is not None
            if change_code:
                work.primary_code = "SSIS-124"
            else:
                repo.update_work_fields(work, plot="Manual edit")
        return SearchBatch(records=(record().model_copy(update={"plot": "Remote plot"}),), failures=())

    monkeypatch.setattr(app.state.runtime.providers, "search", search)
    result = client.post(
        "/api/skill/v1/call",
        json={
            "name": "works.fill",
            "arguments": {"work_id": work_id, "fields": ["plot"]},
        },
    ).json()
    assert result["status"] == (409 if change_code else 200)
    assert call(client, "works.detail", {"work_id": work_id})["plot"] == (
        None if change_code else "Manual edit"
    )
