"""Regression cases for startup, paginated search and cached library views."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, insert, update
from sqlalchemy.orm import Session

from shadow_mdc.api import Runtime, _migrate_cached_artwork, _repair_legacy_local_catalog, app
from shadow_mdc.db.catalog_index import library_version
from shadow_mdc.db.models import Library, MediaAsset, Work
from shadow_mdc.db.repository import Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.identity import IdentityAliasRules
from shadow_mdc.services.javranking_client import CuratedList, CuratedVideoEntry, JavRankingIndexCache
from shadow_mdc.services.library_search import LibrarySearchIndex, RankedHit
from shadow_mdc.services.response_cache import works_list_key
from shadow_mdc.tag_models import TagRegistry, TagRules
from shadow_mdc.tags import use_registry


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'library.db'}")
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    with TestClient(app) as client:
        runtime: Runtime = app.state.runtime
        with runtime.database.session() as session:
            session.add(Library(id="library", name="Local", root_path=str(tmp_path)))
            session.flush()
            session.execute(
                insert(Work),
                [
                    {
                        "id": f"w{i}",
                        "title": f"Fixture {i}",
                        "primary_code": f"CODE-{i:03d}",
                        "family": "jav",
                        "actors": ["Alice", "Bob"],
                        "tags": ["Amateur"],
                    }
                    for i in range(30)
                ],
            )
        yield client


@pytest.fixture
def statements(client: TestClient) -> Iterator[list[str]]:
    queries: list[str] = []
    runtime: Runtime = app.state.runtime

    def capture(connection: object, cursor: object, sql: str, *args: object) -> None:
        queries.append(sql)

    event.listen(runtime.database.engine, "before_cursor_execute", capture)
    try:
        yield queries
    finally:
        event.remove(runtime.database.engine, "before_cursor_execute", capture)


def test_library_startup_does_not_fetch_one_work_per_asset(
    client: TestClient,
    statements: list[str],
    tmp_path: Path,
) -> None:
    runtime: Runtime = app.state.runtime
    with runtime.database.session() as session:
        session.execute(
            insert(MediaAsset),
            [
                {
                    "id": f"a{i}",
                    "work_id": f"w{i}",
                    "library_id": "library",
                    "path": str(tmp_path / f"CODE-{i:03d}.mp4"),
                    "size": 100,
                    "hints": {"mode": "code", "term": "Fixture", "code": f"CODE-{i:03d}", "family": "jav"},
                }
                for i in range(30)
            ],
        )
        old = tmp_path / "legacy.jpg"
        old.write_bytes(b"fixture")
        session.execute(
            update(Work)
            .where(Work.id == "w0")
            .values(
                artwork=[
                    {"url": "https://example.com/a.jpg", "kind": "poster", "local_path": str(old)},
                ]
            )
        )
    statements.clear()
    _repair_legacy_local_catalog(runtime.database, IdentityAliasRules())
    _migrate_cached_artwork(runtime.database, runtime.settings)
    assert sum(sql.startswith("SELECT") for sql in statements) <= 2
    assert not any("works.reviews" in sql or "works.plot" in sql for sql in statements)
    assert (tmp_path / "artwork" / "w0" / "poster.jpg").read_bytes() == b"fixture"


def test_cache_keys_separate_tags_from_delimiters() -> None:
    def key(*tags: str, collection: str = "") -> str:
        return works_list_key(collection_id=None, collection_kind=None, collection=collection, tags=tags)

    assert key("a,b") != key("a", "b")
    assert key("a", "b") == key("b", "a")
    assert key("a:tags=b") != key("b", collection=":tags=a")


def test_series_changes_refresh_collection_and_work_views(client: TestClient) -> None:
    assert client.get("/api/collections").json() == []
    created = client.post("/api/catalog/series", json={"name": "First"})
    created.raise_for_status()
    identity = created.json()["id"]
    assert [item["name"] for item in client.get("/api/collections").json()] == ["First"]
    detail = f"/api/collections/{identity}"
    assert client.get(detail).json()["work_count"] == 0
    works = f"/api/works?collection_id={identity}"
    assert client.get(works).json() == []
    client.put(f"/api/catalog/series/{identity}/works", json={"work_id": "w0"}).raise_for_status()
    assert client.get(detail).json()["work_count"] == 1
    assert client.get(works).json()[0]["collections"][0]["name"] == "First"
    client.put(f"/api/catalog/series/{identity}", json={"name": "Second", "revision": 1}).raise_for_status()
    assert client.get(detail).json()["name"] == "Second"
    assert client.get(works).json()[0]["collections"][0]["name"] == "Second"


def test_search_includes_cast_beyond_card_preview_and_refreshes_on_commit(client: TestClient) -> None:
    endpoint = "/api/works/search"
    assert client.get(endpoint, params={"q": "Seventh"}).json()["total"] == 0
    runtime: Runtime = app.state.runtime
    with runtime.database.session() as session:
        session.execute(
            update(Work)
            .where(Work.id == "w2")
            .values(
                actors=["A", "B", "C", "D", "E", "F", "Seventh"],
            )
        )
    result = client.get(endpoint, params={"q": "Seventh"}).json()
    assert result["total"] == 1 and result["items"][0]["id"] == "w2"
    assert len(result["items"][0]["actors"]) == 6
    with runtime.database.session() as session:
        session.execute(update(Work).where(Work.id == "w2").values(actors=["Alice"]))
    assert client.get(endpoint, params={"q": "Seventh"}).json()["total"] == 0


def test_search_and_related_only_load_card_data_for_the_current_page(
    client: TestClient,
    statements: list[str],
) -> None:
    query: dict[str, str | int] = {"q": "Fixture", "limit": 3, "offset": 4}
    page = client.get("/api/works/search", params=query).json()
    assert page["total"] == 30 and len(page["items"]) == 3
    assert not any("works.artwork" in sql and "works.id IN" not in sql for sql in statements)
    statements.clear()
    assert client.get("/api/works/search", params=query).json() == page
    assert not any("FROM works ORDER BY" in sql for sql in statements)
    statements.clear()
    related = client.get("/api/works/w2/related?limit=3").json()
    assert len(related["by_actor"]) == len(related["by_tag"]) == 3
    assert not any("works.artwork" in sql and "works.id IN" not in sql for sql in statements)
    assert sum("FROM work_collections" in sql for sql in statements) == 1


def test_search_and_hydration_share_a_read_snapshot(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime: Runtime = app.state.runtime
    original = runtime.library_search.search_ranked

    def concurrent_edit(
        session: Session,
        query: str,
        *,
        category: str | None,
        tags: tuple[str, ...],
        offset: int,
        limit: int,
    ) -> tuple[list[RankedHit], int]:
        ids, total = original(session, query, category=category, tags=tags, offset=offset, limit=limit)
        with runtime.database.session() as writer:
            writer.execute(update(Work).where(Work.id == "w0").values(title="Changed"))
        return ids, total

    with monkeypatch.context() as patch:
        patch.setattr(runtime.library_search, "search_ranked", concurrent_edit)
        result = client.get("/api/works/search", params={"q": "Fixture 0"}).json()
        assert result["total"] == 1
        assert result["items"][0]["title"] == "Fixture 0"
    assert client.get("/api/works/search", params={"q": "Changed"}).json()["total"] == 1


def test_rolled_back_index_cannot_mask_next_commit(client: TestClient) -> None:
    runtime: Runtime = app.state.runtime
    with runtime.database.session() as session:
        session.execute(update(Work).where(Work.id == "w0").values(title="Transient"))
        ids, _ = runtime.library_search.search(
            session,
            "Transient",
            category=None,
            tags=(),
            limit=1,
            offset=0,
        )
        assert ids == ["w0"]
        session.rollback()
    with runtime.database.session() as session:
        session.execute(update(Work).where(Work.id == "w0").values(title="Published"))
    with runtime.database.session() as session:
        ids, _ = runtime.library_search.search(
            session,
            "Published",
            category=None,
            tags=(),
            limit=1,
            offset=0,
        )
        assert ids == ["w0"]


def test_search_preserves_unicode_actor_names(client: TestClient) -> None:
    with app.state.runtime.database.session() as session:
        session.execute(update(Work).where(Work.id == "w0").values(actors=["Weiß"]))
    for query in ("Weiß", "WEISS"):
        result = client.get("/api/works/search", params={"q": query}).json()
        assert [row["id"] for row in result["items"]] == ["w0"]


def test_search_returns_page_reasons_without_exposing_plot_or_stale_hits(
    client: TestClient,
    statements: list[str],
) -> None:
    raw_title = "\uff21\uff22\uff23\u3000 Train"
    with app.state.runtime.database.session() as session:
        session.execute(
            update(Work)
            .where(Work.id == "w0")
            .values(
                title=raw_title,
                original_title="山\u200b海",
                directors=["陈木"],
                plot="雨夜站台",
                original_plot="CODE-\uff10\uff10\uff11",
            )
        )
    statements.clear()
    client.get("/api/works/w0/related").raise_for_status()
    assert not any("works.plot" in sql or "works.original_plot" in sql for sql in statements)
    statements.clear()
    for query, reason in (
        ("abc train", "title_exact"),
        ("山海", "title_exact"),
        ("陈木", "director"),
        ("雨夜站台", "plot"),
    ):
        result = client.get("/api/works/search", params={"q": query}).json()
        assert result["total"] == 1 and result["match_reasons"] == {"w0": reason}
        assert result["items"][0]["title"] == raw_title
        assert result["items"][0]["plot"] is None
    for offset, expected in enumerate(({"w1": "code_exact"}, {"w0": "plot"})):
        params: dict[str, str | int] = {"q": "code-001", "offset": offset, "limit": 1}
        result = client.get("/api/works/search", params=params).json()
        assert result["total"] == 2 and result["match_reasons"] == expected
    assert sum("works.plot" in sql for sql in statements) == 1
    assert not any("FROM works ORDER BY" in sql for sql in statements)
    with app.state.runtime.database.session() as session:
        session.execute(update(Work).where(Work.id == "w0").values(plot="更新后的简介"))
    assert client.get("/api/works/search", params={"q": "雨夜站台"}).json()["total"] == 0


def test_package_portraits_need_no_lazy_loads(
    client: TestClient,
    statements: list[str],
    tmp_path: Path,
) -> None:
    for i in range(6):
        folder = tmp_path / "artwork" / f"w{i}"
        folder.mkdir(parents=True)
        (folder / "package-portrait.jpg").write_bytes(b"fixture")
    client.get("/api/works").raise_for_status()
    assert not any(sql.startswith("SELECT works.field_locks") for sql in statements)


def test_cached_ranking_uses_current_availability(client: TestClient, tmp_path: Path) -> None:
    ranking = CuratedList(
        slug="most-awarded-videos",
        title="Fixture",
        kind="videos",
        locale="zh-hans",
        base_url="https://example.com",
        revision="1",
        fetched_at=1.0,
        source_format="fixture",
        videos=(CuratedVideoEntry(position=1, code="CODE-001", title="Film"),),
    )
    JavRankingIndexCache(tmp_path / "javranking").write_curated_list(ranking)
    path = "/api/javranking/lists/most-awarded-videos"
    assert client.get(path).json()["items"][0]["state"] == "catalog_only"
    with app.state.runtime.database.session() as session:
        session.add(
            MediaAsset(
                id="new",
                library_id="library",
                path=str(tmp_path / "movie.mp4"),
                size=1,
                work_id="w1",
                hints={"mode": "text", "term": "Fixture"},
            )
        )
    assert client.get(path).json()["items"][0]["state"] == "in_library"


def test_startup_only_repairs_active_legacy_assets(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime: Runtime = app.state.runtime
    with runtime.database.session() as session:
        session.execute(update(Work).where(Work.id == "w1").values(primary_code=None))
        for key, work_id, family, state in (
            ("hint", None, "jav", "new"),
            ("linked", "w1", "unknown", "identified"),
            ("skipped", "w2", "unknown", "identified"),
            ("ignored", None, "jav", "ignored"),
        ):
            session.add(
                MediaAsset(
                    id=key,
                    library_id="library",
                    path=str(tmp_path / (key + ".mp4")),
                    work_id=work_id,
                    size=1,
                    hints={"mode": "text", "term": key, "family": family},
                    state=state,
                )
            )
    repairs = set[str]()

    def capture(self: Repository, asset: MediaAsset, record: ProviderRecord) -> bool:
        repairs.add(asset.id)
        return False

    monkeypatch.setattr(Repository, "queue_local_candidate", capture)
    _repair_legacy_local_catalog(runtime.database, IdentityAliasRules())
    assert repairs == {"hint", "linked"}


def test_category_backfill_preserves_search_revision_on_restart(client: TestClient) -> None:
    runtime: Runtime = app.state.runtime
    database = runtime.database
    with database.session() as session:
        session.add(Work(id="unclassified", title="Unknown", category="Other"))
        session.add(Work(id="curated", title="Custom", family="jav", category="China"))
        before = library_version(session, "search")

    database.initialize()
    with database.session() as session:
        migrated = library_version(session, "search")
        assert migrated != before
        assert session.get_one(Work, "w0").category == "Japan"
        assert session.get_one(Work, "curated").category == "China"
        assert session.get_one(Work, "unclassified").category == "Other"

    database.initialize()
    with database.session() as session:
        assert library_version(session, "search") == migrated


def test_restart_reuses_related_index_and_checks_versions(
    client: TestClient, statements: list[str], tmp_path: Path
) -> None:
    runtime: Runtime = app.state.runtime
    path = tmp_path / "cache" / "related-v1.idx"

    def read() -> tuple[list[str], list[str]]:
        fresh = LibrarySearchIndex(related_path=path)
        with runtime.database.session() as session:
            fresh.prepare_related(session)
            result = fresh.related(session, "w1", 3)
            assert result is not None
            return result

    def scanned() -> bool:
        return any("FROM works ORDER BY" in s for s in statements)

    with use_registry(TagRegistry(())):
        expected = read()
        assert expected[0] and expected[1] and path.is_file()
        assert path.stat().st_mode & 0o077 == 0
        statements.clear()
        assert read() == expected
        assert not scanned()
        path.write_bytes(path.read_bytes()[:-10])
        assert read() == expected and scanned()
        statements.clear()
        with runtime.database.session() as session:
            session.execute(update(Work).where(Work.id == "w1").values(actors=[]))
        assert read() == ([], expected[1]) and scanned()
    statements.clear()
    with use_registry(TagRegistry((), rules=TagRules(noise_exact=["amateur"]))):
        assert read() == ([], []) and scanned()
    statements.clear()
    with use_registry(TagRegistry((), rules=TagRules(noise_exact=["amateur"]))):
        assert read() == ([], []) and not scanned()


def test_related_cache_failure_is_not_an_api_failure(client: TestClient, tmp_path: Path) -> None:
    blocked = tmp_path / "block"
    blocked.write_bytes(b"data")
    runtime: Runtime = app.state.runtime
    index = LibrarySearchIndex(related_path=blocked / "index")
    with runtime.database.session() as session:
        assert index.related(session, "w0", 3)
    assert blocked.read_bytes() == b"data"
