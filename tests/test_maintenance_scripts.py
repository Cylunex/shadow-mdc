import argparse
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import event, select

from scripts import _catalog_jobs as jobs
from scripts import backfill_javdb_reviews as reviews
from scripts import backfill_translations as translations
from scripts import cleanup_non_jav_mis_tagged_actors as cast_cleanup
from scripts import cleanup_r18dump_orphan_works as cleanup
from scripts import fill_non_jav_actor_images as portraits
from scripts import import_nv_pu_sa_bloggers as bloggers
from scripts import refresh_chinese_media as refresh
from scripts import rematerialize_openlist_strm_tree as strm
from scripts import seed_category_covers as covers
from scripts.actor_avatars import image_filename
from scripts.sync_non_jav_actors_from_works import _collect_candidates
from shadow_mdc.config import Settings
from shadow_mdc.db.models import (
    Actor,
    ExternalIdentity,
    Library,
    MediaAsset,
    SourceSnapshot,
    SwipeWorkLink,
    Work,
    WorkActor,
)
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ReviewHighlight
from shadow_mdc.enums import ContentFamily, IdentityKind
from shadow_mdc.services.category_catalog import (
    CategoryCoverEntry,
    load_manifest,
    slugify_label,
    write_manifest,
)
from shadow_mdc.services.emby_notify import notify_target
from shadow_mdc.services.media_server import MediaServerSettings, MediaServerStore
from shadow_mdc.services.non_jav_actor_catalog import NonJavActorProfile
from shadow_mdc.tags import current_registry


def _database(tmp_path: Path) -> Database:
    db = Database(f"sqlite:///{tmp_path / 'catalog.db'}")
    db.initialize()
    return db


def _identity(work_id: str, value: str, kind: IdentityKind = IdentityKind.PROVIDER_ID) -> ExternalIdentity:
    return ExternalIdentity(
        work_id=work_id, provider="javdb", kind=kind.value, value=value, normalized_value=value.lower()
    )


def test_review_target_scan_filters_before_limit_in_one_query(tmp_path: Path) -> None:
    db = _database(tmp_path)
    with db.session() as session:
        for i in range(8):
            session.add(
                Work(
                    id=str(i),
                    title="Test",
                    created_at=datetime(2026, 1, i + 1, tzinfo=UTC),
                    reviews=[{"provider": "javdb", "text": "existing"}] if i == 7 else [],
                    field_locks=["reviews"] if i == 6 else [],
                )
            )
        session.flush()
        for i in range(8):
            session.add(
                _identity(str(i), f"id{i}", IdentityKind.SOURCE_URL if i == 5 else IdentityKind.PROVIDER_ID)
            )
        session.add(_identity("4", "url", IdentityKind.SOURCE_URL))
    count = Mock()
    event.listen(db.engine, "before_cursor_execute", count)
    with db.session() as session:
        targets, failed = reviews._targets(session, [], 2)
        assert failed == 0
        assert [(item.work_id, item.movie_id) for item in targets] == [("4", "id4"), ("3", "id3")]
        assert count.call_count == 1


async def test_review_backfill_preserves_snapshot_and_deduplicates_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _database(tmp_path)
    with db.session() as session:
        session.add(
            Work(
                id="w", title="Title", primary_code="ABC-100", reviews=[{"provider": "other", "text": "old"}]
            )
        )
        session.flush()
        session.add(_identity("w", "mid"))
        session.add(
            SourceSnapshot(work_id="w", provider="javdb", external_id="mid", payload={"plot": "original"})
        )
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", str(db.engine.url))
    api = Mock()
    api.reviews = AsyncMock(return_value=(ReviewHighlight(provider="javdb", text="new"),))
    monkeypatch.setattr(reviews, "build_javdb_app_api", lambda *_: api)
    args = argparse.Namespace(code=["abc-100", "ABC-100"], limit=0, dry_run=False, reviews_limit=20)
    assert await reviews._run(args) == 0
    api.reviews.assert_awaited_once_with("mid", limit=20)
    with db.session() as session:
        work = session.get(Work, "w")
        assert work is not None
        assert [row["text"] for row in work.reviews] == ["old", "new"]
        assert work.field_sources == {"reviews": "javdb"}
        assert session.scalar(select(SourceSnapshot.payload)) == {"plot": "original"}
        assert not Repository(session).append_work_reviews(
            work, (ReviewHighlight(provider="javdb", text="new"),)
        )


async def test_translation_preview_cannot_remove_checkpoint(tmp_path: Path) -> None:
    db = _database(tmp_path)
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text("keep")
    args = argparse.Namespace(
        data_dir=tmp_path, database_url=str(db.engine.url), checkpoint=checkpoint, reset=True, dry_run=True
    )
    assert await translations._run(args) == 0
    assert checkpoint.read_text() == "keep"


def test_actor_candidates_use_newest_match_and_exclude_jav(tmp_path: Path) -> None:
    db = _database(tmp_path)
    with db.session() as session:
        for i, (family, people) in enumerate(
            [
                (ContentFamily.WESTERN, ["Test Person", "Known Alias"]),
                (ContentFamily.CHINESE, ["  TEST PERSON ", "test person"]),
                (ContentFamily.JAV, ["Other Person"]),
            ]
        ):
            session.add(
                Work(
                    title="Sample",
                    actors=people,
                    family=family.value,
                    studio=str(i),
                    created_at=datetime(2026, 1, i + 1, tzinfo=UTC),
                )
            )
    with db.session() as session:
        assert _collect_candidates(session, {"known alias"}) == {
            "TEST PERSON": (ContentFamily.CHINESE.value, "1")
        }


def test_orphan_preview_apply_and_protected_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _database(tmp_path)
    path = tmp_path / "catalog.db"
    with db.session() as session:
        for key in ("remove", "locked", "linked", "other", "mixed", "asset", "snapshot"):
            session.add(
                Work(
                    id=key,
                    title=key,
                    created_at=datetime(2026, 10, 1, tzinfo=UTC),
                    field_sources={"title": "r18dump", "plot": ""}
                    if key == "mixed"
                    else {"title": "r18dump"},
                    field_locks=["title"] if key == "locked" else [],
                )
            )
        session.flush()
        session.add(SwipeWorkLink(site="sample", item_id="key", work_id="linked"))
        session.add(_identity("other", "external"))
        session.add(
            SourceSnapshot(
                work_id="remove", provider="r18dump", external_id="id", payload={"title": "backup"}
            )
        )
        session.add(SourceSnapshot(work_id="snapshot", provider="other", external_id="id", payload={}))
        session.add(Library(id="lib", name="Temp", root_path=str(tmp_path)))
        session.flush()
        session.add(MediaAsset(library_id="lib", work_id="asset", path="sample.mp4", size=42, hints={}))

    def run(mode: str, backup: Path) -> int:
        monkeypatch.setattr("sys.argv", ["cleanup", "--database", str(path), "--backup", str(backup), mode])
        return cleanup.main()

    preview = tmp_path / "preview.json"
    assert run("--dry-run", preview) == 0
    payload = json.loads(preview.read_text())
    assert [row["id"] for row in payload["removed"]] == ["remove"]
    assert len(payload["related"]["source_snapshots"]) == 1
    assert run("--apply", preview) == 2
    with db.session() as session:
        assert session.get(Work, "remove") is not None
    assert run("--apply", tmp_path / "backup.json") == 0
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM works").fetchone() == (6,)
        assert connection.execute("SELECT work_id FROM source_snapshots").fetchall() == [("snapshot",)]


@pytest.mark.parametrize(("proxy", "expected"), [(None, 5), ("http://proxy.example.com", 8)])
async def test_ranking_clients_open_only_enabled_providers_and_close(
    proxy: str | None, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[httpx.AsyncClient] = []

    def create(settings: Settings, *, max_connections: int) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        clients.append(client)
        return client

    monkeypatch.setattr(jobs, "catalog_client", create)
    async with jobs.ranking_clients(Settings(proxy_url=proxy)) as (client, _, _):
        assert len(clients) == expected
        assert not client.is_closed
    assert all(c.is_closed for c in clients)


def test_image_request_does_not_send_provider_credentials() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=bytes([255, 216, 255]) + bytes(4096))

    with httpx.Client(
        headers={"Authorization": "test-only"}, transport=httpx.MockTransport(respond)
    ) as client:
        assert bloggers.download_image(client, "https://example.com/image.jpg") is not None
        assert client.headers["Authorization"] == "test-only"


def test_strm_queue_scopes_deduplication_to_current_server(tmp_path: Path) -> None:
    queue = tmp_path / "pan" / "emby-notify-queue.json"
    store = MediaServerStore(tmp_path / "media-server.json")
    first = store.save(MediaServerSettings(base_url="https://one.example.com"))
    assert strm.enqueue_emby(queue, ["/film", "/film"]) == 1
    assert strm.enqueue_emby(queue, ["/film"]) == 0
    second = store.save(MediaServerSettings(base_url="https://two.example.com"))
    assert strm.enqueue_emby(queue, ["/film"]) == 1
    pending = json.loads(queue.read_text())["pending"]
    assert {row["target"] for row in pending} == {notify_target(first), notify_target(second)}


def test_strm_partial_import_keeps_legacy_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = tmp_path / "legacy"
    directory = legacy / "ABC-100"
    directory.mkdir(parents=True)
    for name in ("first.strm", "second.strm"):
        (directory / name).write_text("   ")
    assert strm.iter_title_dirs(legacy) == [directory]
    assert strm.videos_from_title_dir(directory) == []
    assert strm.openlist_path_from_strm("http://[invalid") is None
    pan = Mock()
    pan.config_store.load.return_value.strm_output_root = str(tmp_path / "output")
    monkeypatch.setattr(strm, "PanService", lambda **_: pan)
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["strm", "--local-root", str(legacy), "--move-legacy"])
    assert strm.main() == 1
    assert directory.exists()


def test_cover_subset_and_failed_refresh_preserve_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels = current_registry().rules.featured_labels[:2]
    first, second = labels
    refs = tmp_path / "refs.json"
    refs.write_text(
        json.dumps(
            {
                "sources": {
                    "pornhub": [
                        {"title": label, "image": f"https://example.com/{i}.jpg"}
                        for i, label in enumerate(labels)
                    ]
                }
            }
        )
    )
    entries = [
        CategoryCoverEntry(slug=slugify_label(label), label=label, image_file=f"old{i}.jpg")
        for i, label in enumerate(labels)
    ]
    manifest = write_manifest(tmp_path, entries)
    for i in range(2):
        (manifest.parent / f"old{i}.jpg").write_bytes(b"image")
    download = Mock(return_value=None)
    monkeypatch.setattr(covers, "_download", download)
    assert covers.seed(data_dir=tmp_path, refs_path=refs, labels=(first,), force=True) == 0
    assert download.call_count == 1
    assert {row.label: row.image_file for row in load_manifest(tmp_path)} == {
        first: "old0.jpg",
        second: "old1.jpg",
    }


def test_bad_portrait_cannot_replace_existing_image(tmp_path: Path) -> None:
    profile = NonJavActorProfile(name="Sample Actor")
    target = tmp_path / image_filename(profile.name, ".jpg")
    target.write_bytes(b"kept")
    invalid = portraits.Portrait(content=bytes([255, 216, 255]) + bytes(4096), source="fixture")
    assert (
        portraits._store_portrait(profile=profile, portrait=invalid, image_dir=tmp_path, dry_run=False)
        is None
    )
    assert target.read_bytes() == b"kept"


async def test_ranking_client_setup_failure_closes_earlier_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    client = httpx.AsyncClient()
    monkeypatch.setattr(jobs, "catalog_client", Mock(side_effect=[client, RuntimeError("setup")]))
    with pytest.raises(RuntimeError, match="setup"):
        async with jobs.ranking_clients(Settings()):
            pytest.fail("setup must abort")
    assert client.is_closed


def test_cast_cleanup_dry_run_equals_apply_and_retains_shared_actor(tmp_path: Path) -> None:
    db = _database(tmp_path)
    with db.session() as session:
        session.add_all(
            [
                Work(
                    id="w",
                    title="Test",
                    family=ContentFamily.WESTERN.value,
                    actors=["Studio", "Shared", "Person", "PERSON"],
                ),
                Work(id="j", title="Other", family=ContentFamily.JAV.value, actors=["Shared"]),
                Actor(id="s", name="Studio", normalized_name="studio"),
                Actor(id="a", name="Shared", normalized_name="shared"),
            ]
        )
        session.flush()
        session.add_all(
            [
                WorkActor(work_id="w", actor_id="s"),
                WorkActor(work_id="w", actor_id="a"),
                WorkActor(work_id="j", actor_id="a"),
            ]
        )

    def run(dry_run: bool) -> tuple[int, int, int]:
        return cast_cleanup._clean_sqlite(
            tmp_path / "catalog.db",
            removed_keys={"studio", "shared"},
            studio_keys={"studio"},
            merge_map={},
            dry_run=dry_run,
        )

    assert run(True) == (1, 2, 1)
    with db.session() as session:
        assert session.get(Actor, "s") is not None
    assert run(False) == (1, 2, 1)
    assert run(False) == (0, 0, 0)
    with db.session() as session:
        assert session.get(Actor, "s") is None
        assert session.get(WorkActor, ("j", "a")) is not None
        work = session.get(Work, "w")
        assert work is not None and work.actors == ["Person"] and work.studio == "Studio"


def test_refresh_reuses_the_index_for_repeated_work() -> None:
    works: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for label in ("first", "second"):
        refresh.ensure_work_entry(
            works,
            by_id=by_id,
            work_id="w",
            title="Title",
            original_title=None,
            code=None,
            studio="Studio",
            actors=[label],
            tags=["test"],
            year=None,
            plot=None,
        )
    assert works == [by_id["w"]]
    assert works[0]["actors"] == ["second", "first"]
    assert works[0]["tags"] == ["test"]


def test_unknown_emby_queue_is_never_overwritten(tmp_path: Path) -> None:
    queue = tmp_path / "pending.json"
    original = json.dumps({"pending": {"old": {"attempts": 1}}})
    queue.write_text(original)
    with pytest.raises(ValueError, match="existing file preserved"):
        strm.enqueue_emby(queue, ["/new"])
    assert queue.read_text() == original
