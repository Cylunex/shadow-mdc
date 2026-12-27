"""Regression coverage for the shared Web and mobile catalog queries."""

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event

from shadow_mdc.api import app
from shadow_mdc.db.models import (
    Actor,
    CatalogOrganization,
    CatalogPersonCredit,
    CatalogSeries,
    CatalogWorkOrganization,
    CatalogWorkSeries,
    Collection,
    Work,
    WorkActor,
    WorkCollection,
    WorkTaxonomy,
)
from shadow_mdc.db.people_index_schema import init_people_index
from shadow_mdc.services.actor_catalog import ActorProfile, ActorWorkReference
from shadow_mdc.services.catalog_people import MergeRequest, PersonDocument, import_people, merge_people
from shadow_mdc.services.library_prefs import ActorTagState
from shadow_mdc.services.media_server import MediaServerSettings
from shadow_mdc.services.non_jav_actor_catalog import NonJavActorCatalog, NonJavActorProfile


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    with TestClient(app) as client:
        app.state.runtime.media_server_store.save(MediaServerSettings(media_client_token="REPLACE_TEST"))
        client.headers["Authorization"] = "Bearer REPLACE_TEST"
        client.headers["X-Catalog-Owner"] = "test-owner"
        yield client


@pytest.fixture
def statements(client: TestClient) -> Iterator[list[str]]:
    engine = app.state.runtime.database.engine
    queries: list[str] = []

    def record(*args: object) -> None:
        queries.append(str(args[2]))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_actor_keys_use_current_credits_in_queries_facets_and_labels(
    client: TestClient,
) -> None:
    with app.state.runtime.database.session() as session:
        session.add_all([Work(id="a", title="One"), Work(id="b", title="Two"), Work(id="c", title="Three")])
        session.flush()
        import_people(
            session,
            [
                PersonDocument(id="first", ref="jav:legacy", name="First", work_ids=["a", "b"]),
                PersonDocument(id="second", ref="nj:Second", name="Second", work_ids=["b", "c"]),
                PersonDocument(id="other", ref="person:other", name="Other", work_ids=["a", "c"]),
            ],
        )
        merge_people(
            session,
            MergeRequest(
                target_id="first",
                source_id="second",
                target_revision=1,
                source_revision=1,
            ),
        )
    # The merged source id differs from its old non-JAV name and must still redirect.
    client.get("/api/catalog/people-cards").raise_for_status()
    keys = ["first", "second", "jav:legacy", "legacy", "nj:Second", "Second"]
    links = client.get("/api/catalog/people-cards", params={"id": [*keys, "missing"]})
    assert links.json()["labels"] == dict.fromkeys(keys, "First")
    selection = {"actors": [*keys, "other"], "actors_all": True}
    for prefix in ("/api/catalog", "/api/media/v1/catalog"):
        items = client.post(prefix + "/works/query", json=selection).json()["items"]
        assert {w["id"] for w in items} == {"a", "c"}
    facets = client.post("/api/catalog/facets", json=selection).json()
    assert facets["years"] == [{"id": "unknown", "name": "unknown", "count": 2, "role": ""}]
    query = "/api/catalog/works/query"
    unknown = {"actors": ["missing", "Second"]}
    assert client.post(query, json=unknown).json()["total"] == 3
    assert client.post(query, json={**unknown, "actors_all": True}).json()["total"] == 0
    result = client.put(
        "/api/catalog/people/first/works",
        json={
            "work_id": "a",
            "included": False,
            "revision": 2,
        },
    )
    assert result.status_code == 200, result.text
    assert [w["id"] for w in client.post(query, json=selection).json()["items"]] == ["c"]


def test_profile_credit_survives_late_arrival_and_reimport(client: TestClient) -> None:
    runtime = app.state.runtime
    runtime.actor_store.save(
        (
            ActorProfile(
                id="actor",
                name="Alice",
                aliases=(),
                categories=(),
                work_count=1,
                works=(ActorWorkReference(id="late", title="Film", code=None, category="Japan"),),
            ),
        )
    )
    endpoint = "/api/catalog/people-cards"
    selection = {"actors": ["actor"]}
    assert client.get(endpoint).json()["items"][0]["work_count"] == 0
    for cast in (["Alice"], []):
        with runtime.database.session() as session:
            session.add(Work(id="late", title="Film", actors=cast))
        page = client.post("/api/catalog/works/query", json=selection).json()
        assert [item["id"] for item in page["items"]] == ["late"]
        assert client.post("/api/catalog/facets", json=selection).json()["years"][0]["count"] == 1
        assert client.get(endpoint).json()["items"][0]["work_count"] == 1
        with runtime.database.session() as session:
            session.execute(delete(Work).where(Work.id == "late"))
        assert client.get(endpoint).json()["items"][0]["work_count"] == 0
        assert client.post("/api/catalog/works/query", json=selection).json()["total"] == 0


def test_upgrade_rebuilds_pending_credits_for_an_existing_index(client: TestClient) -> None:
    database = app.state.runtime.database
    with database.session() as session:
        import_people(session, [PersonDocument(id="a", ref="jav:a", name="Alice", work_ids=["future"])])
    cards = "/api/catalog/people-cards"
    assert client.get(cards).json()["items"][0]["work_count"] == 0
    # Simulate a previous release with a populated card index and no pending links table.
    with database.engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER mdc_people_card_new_work")
        connection.exec_driver_sql("DROP TABLE mdc_people_pending_works")
        init_people_index(connection)
        init_people_index(connection)
    with database.session() as session:
        session.add(Work(id="future", title="Arrived"))
    assert client.get(cards).json()["items"][0]["work_count"] == 1


def test_actor_lookup_cost_does_not_grow_with_number_of_keys(
    client: TestClient,
    statements: list[str],
) -> None:
    keys = [f"p{i}" for i in range(50)]
    with app.state.runtime.database.session() as session:
        session.add_all(Actor(id=k, name=k, normalized_name=k) for k in keys)
        session.add(Work(id="movie", title="Fixture", actors=keys))
        session.flush()
        session.add_all(WorkActor(work_id="movie", actor_id=k) for k in keys)
    endpoint = "/api/catalog/people-cards"
    client.get(endpoint).raise_for_status()
    statements.clear()
    assert client.get(endpoint, params={"id": keys[0]}).json()["labels"] == {"p0": "p0"}
    one_key = len(statements)
    statements.clear()
    assert client.get(endpoint, params={"id": keys}).json()["labels"] == {k: k for k in keys}
    assert len(statements) == one_key
    statements.clear()
    matches = client.post("/api/catalog/works/query", json={"actors": keys, "actors_all": True})
    assert matches.json()["total"] == 1
    assert not any("catalog_people.document" in sql for sql in statements)
    assert any("mdc_people_card_works" in sql for sql in statements)


def test_ranked_cursor_matches_card_badges_without_large_case_expressions(
    tmp_path: Path,
    client: TestClient,
    statements: list[str],
) -> None:
    with app.state.runtime.database.session() as session:
        session.add_all(
            [
                Work(id="a", title="Unranked"),
                Work(id="b", title="Second", primary_code="AAA-001"),
                Work(id="c", title="Tied", primary_code="aaa_002"),
                Work(id="d", title="First", primary_code="AAA 003"),
            ]
        )
    honors = tmp_path / "javranking" / "honors-by-code.json"
    honors.parent.mkdir(exist_ok=True)
    honors.write_text(
        json.dumps(
            {
                "by_key": {
                    f"AAA{i:03d}": {
                        "video_id": i,
                        "rank": 1 if i == 3 else 2,
                        "detail_url": "https://example.com",
                    }
                    for i in range(1, 501)
                }
            }
        )
    )
    cursor = None
    results: list[tuple[str, int | None]] = []
    statements.clear()
    for _ in range(4):
        page = client.post(
            "/api/catalog/works/query",
            json={
                "sort": "ranked",
                "limit": 1,
                "cursor": cursor,
            },
        ).json()
        [card] = page["items"]
        results.append((card["id"], card["javranking_rank"]))
        cursor = page["next_cursor"]
    assert cursor is None
    assert results == [("d", 1), ("b", 2), ("c", 2), ("a", None)]
    assert all(sql.count("?") < 100 for sql in statements)
    assert not any("works.reviews" in sql or "works.nfo_details" in sql for sql in statements)
    playlist = client.post("/api/catalog/playlists", json={"name": "Ranked", "filters": {"sort": "ranked"}})
    assert playlist.json()["work_ids"] == ["d", "b", "c", "a"]


def test_dynamic_playlist_title_and_actor_search_keep_independent_terms(client: TestClient) -> None:
    with app.state.runtime.database.session() as session:
        session.add_all(
            [
                Work(id="both", title="Northern Coast", actors=["Alice"]),
                Work(id="title", title="Northern Coast"),
                Work(id="actor", title="Unrelated", actors=["Alice"]),
            ]
        )
    playlist = client.post(
        "/api/catalog/playlists",
        json={
            "name": "Coast",
            "filters": {"q": "Coast"},
        },
    ).json()
    page = client.get(f"/api/media/v1/catalog/playlists/{playlist['id']}/page", params={"q": "Alice"}).json()
    assert page["total"] == 1
    assert [w["id"] for w in page["items"]] == ["both"]


def test_dynamic_playlist_intersects_organization_and_series_search(client: TestClient) -> None:
    with app.state.runtime.database.session() as session:
        session.add_all(Work(id=key, title="Fixture") for key in ("both", "org", "series"))
        session.add(Collection(id="studio", kind="studio", name="North", normalized_name="north"))
        session.add(CatalogSeries(id="series", name="Coast", normalized_name="coast"))
        session.flush()
        for key in ("both", "org"):
            session.add(WorkCollection(work_id=key, collection_id="studio"))
        for key in ("both", "series"):
            session.add(CatalogWorkSeries(work_id=key, series_id="series"))

    for rule, search in (("North", "Coast"), ("Coast", "North")):
        playlist = client.post("/api/catalog/playlists", json={"name": rule, "filters": {"q": rule}})
        playlist.raise_for_status()
        url = f"/api/media/v1/catalog/playlists/{playlist.json()['id']}/page"
        page = client.get(url, params={"q": search, "limit": 1})
        page.raise_for_status()
        assert page.json()["total"] == 1
        assert [work["id"] for work in page.json()["items"]] == ["both"]
        assert client.get(url, params={"q": "absent"}).json()["total"] == 0


def test_curated_credit_index_batches_names_and_preserves_aliases(
    client: TestClient,
    statements: list[str],
) -> None:
    runtime = app.state.runtime
    runtime.non_jav_actor_store.save(
        NonJavActorCatalog(
            actors=tuple(
                NonJavActorProfile(name=f"Actor {n}", aliases=(f"Alias {n}",), match_names=("Shared",))
                for n in range(20)
            )
        )
    )
    with runtime.database.session() as session:
        session.add_all(
            [
                Work(id="a", title="One", actors=["Actor 1", "Alias 1"]),
                Work(id="b", title="Two", actors=["Shared"]),
            ]
        )
    statements.clear()
    cards = client.get("/api/catalog/people-cards").json()
    assert cards["total"] == 20
    assert [(p["name"], p["work_count"]) for p in cards["items"][:2]] == [("Actor 1", 2), ("Actor 0", 1)]
    assert len([sql for sql in statements if "INSERT INTO catalog_people " in sql]) == 1
    assert len([sql for sql in statements if "FROM mdc_people_work_names WHERE name" in sql]) == 1

    with runtime.database.session() as session:
        work = session.get(Work, "b")
        assert work is not None
        work.actors = ["alias 2"]
    current = client.get("/api/catalog/people-cards").json()["items"]
    assert {p["name"] for p in current if p["work_count"]} == {"Actor 1", "Actor 2"}


def test_followed_cards_match_legacy_preferences_after_merges(
    client: TestClient,
    statements: list[str],
) -> None:
    runtime = app.state.runtime
    with runtime.database.session() as session:
        import_people(
            session,
            [
                PersonDocument(id="one", ref="jav:1", name="First"),
                PersonDocument(id="two", ref="nj:Legacy", name="Second", aliases=["\uff33\uff2b\uff39"]),
                PersonDocument(id="three", ref="person:three", name="Third"),
                PersonDocument(id="four", ref="person:four", name="First"),
            ],
        )
        merge_people(
            session,
            MergeRequest(
                target_id="one",
                source_id="two",
                target_revision=1,
                source_revision=1,
            ),
        )
    endpoint = "/api/catalog/people-cards"
    assert client.get(endpoint, params={"followed": True}).json()["total"] == 0
    for key in ("Legacy", "three"):
        runtime.library_prefs_store.set_actor_tags(key, ActorTagState(favorite=True))
    statements.clear()
    page = client.get(endpoint, params={"followed": True, "limit": 1}).json()
    assert (page["total"], page["next_offset"]) == (2, 1)
    assert page["items"][0]["id"] == "one" and page["items"][0]["same_name"]
    found = client.get(endpoint, params={"followed": True, "q": "sky"}).json()
    assert [p["id"] for p in found["items"]] == ["one"]
    assert not any("catalog_people.document" in sql for sql in statements)
    client.put("/api/catalog/people/one/preference", json={"favorite": False}).raise_for_status()
    assert client.get(endpoint, params={"followed": True}).json()["total"] == 1


def test_catalog_page_uses_indexed_credits_and_preserves_legacy_order(
    client: TestClient, statements: list[str]
) -> None:
    runtime = app.state.runtime
    with runtime.database.session() as session:
        session.add_all(
            [
                Work(id="a", title="One", actors=["Legacy", "Alias", "Removed"]),
                Work(id="b", title="Two", actors=["ALIAS", "Other"]),
            ]
        )
        session.flush()
        import_people(
            session,
            [
                PersonDocument(
                    id="one", ref="person:one", name="First", aliases=["Alias"], work_ids=["a", "b"]
                ),
                PersonDocument(id="removed", ref="person:removed", name="Removed", excluded_work_ids=["a"]),
            ],
        )
        session.add(CatalogPersonCredit(person_id="one", work_id="a", role="actor"))
        session.add(CatalogPersonCredit(person_id="one", work_id="b", role="actor"))
    client.get("/api/catalog/people-cards").raise_for_status()
    endpoint = "/api/catalog/works/query"
    statements.clear()
    result = client.post(endpoint, json={"q": "One"}).json()
    assert result["items"][0]["actors"] == ["Legacy", "First"]
    assert not any(
        "catalog_people.document" in sql or "SELECT search FROM mdc_people_cards" in sql for sql in statements
    )
    assert client.post(endpoint, json={"q": "Two"}).json()["items"][0]["actors"] == ["First", "Other"]
    # A new, unrelated claimant invalidates case-insensitive fallback immediately.
    with runtime.database.session() as session:
        import_people(session, [PersonDocument(id="another", ref="person:another", name="Alias")])
    assert client.post(endpoint, json={"q": "Two"}).json()["items"][0]["actors"] == [
        "ALIAS",
        "Other",
        "First",
    ]


def test_catalog_sqlite_upgrade_restores_page_indexes(client: TestClient) -> None:
    database = app.state.runtime.database
    indexes = {
        "ix_works_category_added",
        "ix_works_search_text",
        "ix_works_release_id",
        "ix_works_related",
        "ix_org_parent",
        "ix_work_series_lookup",
        "ix_pan_offline_status_work",
        "ix_pan_offline_created",
        "ix_works_code_id",
        "ix_works_title_id",
        "ix_pan_offline_export",
        "ix_people_edited",
        "ix_person_credit_work",
    }
    with database.engine.begin() as connection:
        for name in indexes:
            connection.exec_driver_sql(f"DROP INDEX {name}")
    database.initialize()
    database.initialize()
    with database.engine.connect() as connection:
        assert indexes <= set(
            connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='index'").scalars()
        )
        category = connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT id, title FROM works WHERE category = 'Japan' "
            "ORDER BY created_at DESC, id DESC LIMIT 61"
        ).all()
        assert any("ix_works_category_added" in row[3] for row in category)
        assert not any("TEMP B-TREE" in row[3] for row in category)
        exports = connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT work_id FROM pan_offline_tasks "
            "WHERE work_id IN ('a', 'b') AND status IN ('done', 'completed') "
            "AND strm_path IS NOT NULL AND strm_path != ''"
        ).all()
        assert any("ix_pan_offline_export" in row[3] for row in exports)

        by_status = connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT work_id FROM pan_offline_tasks "
            "WHERE status IN ('done', 'completed') AND strm_path IS NOT NULL AND strm_path != ''"
        ).all()
        assert any("ix_pan_offline_export" in row[3] for row in by_status)


@pytest.mark.parametrize("sort", ["code", "title"])
def test_indexed_catalog_order_preserves_null_keys_and_cursor_ties(
    client: TestClient, statements: list[str], sort: str
) -> None:
    with app.state.runtime.database.session() as session:
        session.add_all(
            [
                Work(id="c", title="B", primary_code="Z"),
                Work(id="a", title="A", primary_code=None),
                Work(id="b", title="A", primary_code=""),
            ]
        )
    endpoint = "/api/catalog/works/query"
    keys: list[str] = []
    cursor = None
    for _ in range(3):
        page = client.post(endpoint, json={"sort": sort, "limit": 1, "cursor": cursor}).json()
        assert page["total"] == 3
        keys.extend(row["id"] for row in page["items"])
        cursor = page["next_cursor"]
    assert keys == ["a", "b", "c"]
    assert cursor is None
    if sort == "code":
        assert any("coalesce(works.primary_code, '')" in sql for sql in statements)


def test_search_expands_only_matching_organization_and_series_relations(
    client: TestClient, statements: list[str]
) -> None:
    with app.state.runtime.database.session() as session:
        session.add_all(Work(id=k, title="Fixture " + k) for k in ["a", "b", "c", "d", "e"])
        for k in ["parent", "child", "leaf", "unrelated", "old-series"]:
            session.add(
                Collection(
                    id=k,
                    name=k,
                    normalized_name=k,
                    kind="series" if k == "old-series" else "studio",
                    aliases=["Parent%Alias"] if k == "parent" else [],
                )
            )
        session.add(
            CatalogSeries(
                id="old-series", name="Canonical", normalized_name="canonical", aliases=["New Alias"]
            )
        )
        session.flush()
        session.add_all(
            [
                CatalogOrganization(id="child", parent_id="parent"),
                CatalogOrganization(id="leaf", parent_id="child"),
                WorkCollection(work_id="a", collection_id="leaf"),
                CatalogWorkOrganization(work_id="b", organization_id="child", role="studio"),
                CatalogWorkOrganization(work_id="e", organization_id="unrelated", role="studio"),
                WorkCollection(work_id="c", collection_id="old-series"),
                CatalogWorkSeries(series_id="old-series", work_id="d"),
            ]
        )
    url = "/api/catalog/works/query"
    for query, expected in [("parent%alias", {"a", "b"}), ("new alias", {"c", "d"}), ("parent_alias", set())]:
        response = client.post(url, json={"q": query})
        response.raise_for_status()
        assert {row["id"] for row in response.json()["items"]} == expected
    statements.clear()
    facets = client.post("/api/catalog/facets", json={"q": "parent%alias"})
    facets.raise_for_status()
    assert {row["name"]: row["count"] for row in facets.json()["organizations"]} == {
        "parent": 2,
        "child": 2,
        "leaf": 1,
    }
    assert sum("mdc_people_work_names n WHERE instr" in sql for sql in statements) == 1


def test_artwork_revalidation_avoids_large_work_columns_and_preserves_replacements(
    client: TestClient, statements: list[str], tmp_path: Path
) -> None:
    with app.state.runtime.database.session() as session:
        session.add(Work(id="test-cover", title="Sample"))
    directory = tmp_path / "artwork" / "test-cover"
    directory.mkdir(parents=True)
    path = directory / "thumb.jpg"
    path.write_bytes(b"first")
    url = "/api/works/test-cover/artwork/thumb"
    statements.clear()
    first = client.get(url)
    assert first.content == b"first"
    tag = first.headers["etag"]
    cached = client.get(url, headers={"If-None-Match": f'"older", W/{tag}'})
    assert cached.status_code == 304 and cached.content == b""
    assert cached.headers["etag"] == tag and cached.headers["cache-control"] == "private, no-cache"
    assert not any("works.artwork" in query or "works.plot" in query for query in statements)
    updated = directory / "updated.jpg"
    updated.write_bytes(b"other")
    updated.replace(path)
    second = client.get(url, headers={"If-None-Match": tag})
    assert second.status_code == 200 and second.content == b"other" and second.headers["etag"] != tag
    path.unlink()
    assert client.get(url, headers={"If-None-Match": "*"}).status_code == 404


def test_added_order_filtered_cursor_uses_stable_ties(client: TestClient) -> None:
    when = datetime(2025, 1, 1, tzinfo=UTC)
    with app.state.runtime.database.session() as session:
        session.add_all(
            Work(
                id=str(i),
                title=f"Common title {i}",
                tags=["common"] if i else [],
                created_at=when,
                release_date=date(2018 + i, 2, 1),
            )
            for i in range(6)
        )
    cases: list[tuple[dict[str, object], list[str]]] = [
        ({"tags": ["common"]}, list("54321")),
        ({"q": "Common"}, list("543210")),
        ({"q": "Common", "tags": ["common"], "year_from": 2020}, list("5432")),
    ]
    for prefix in ("/api/catalog", "/api/media/v1/catalog"):
        for filters, expected in cases:
            cursor = None
            found: list[str] = []
            for _ in range(3):
                response = client.post(
                    prefix + "/works/query", json={**filters, "cursor": cursor, "limit": 2}
                )
                response.raise_for_status()
                page = response.json()
                assert page["total"] == len(expected)
                found.extend(item["id"] for item in page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
            assert cursor is None
            assert found == expected


@pytest.mark.parametrize(("sort", "order"), [("newest", "cbad"), ("oldest", "abcd")])
def test_release_order_pages_respect_explicit_year_ties_and_unknowns(
    client: TestClient, sort: str, order: str
) -> None:
    with app.state.runtime.database.session() as session:
        session.add_all(Work(id=k, title=k, release_date=date(2001, 1, 2)) for k in "ab")
        session.add_all([Work(id="c", title="C", release_date=date(1999, 1, 1)), Work(id="d", title="D")])
        session.flush()
        session.add(WorkTaxonomy(work_id="c", release_year=2020))
    cursor = None
    for expected in order:
        page = (
            client.post("/api/catalog/works/query", json={"sort": sort, "limit": 1, "cursor": cursor})
            .raise_for_status()
            .json()
        )
        assert [item["id"] for item in page["items"]] == [expected]
        cursor = page["next_cursor"]
    assert cursor is None
