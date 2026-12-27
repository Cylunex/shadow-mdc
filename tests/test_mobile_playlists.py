"""Mobile and Web clients share versioned playlists, not entire membership arrays."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shadow_mdc.api import app
from shadow_mdc.db.models import Work, WorkTaxonomy
from shadow_mdc.services.media_server import MediaServerSettings

ROOT = "/api/media/v1/catalog"
OTHER = {"X-Catalog-Owner": "another-client"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'lists.db'}")
    with TestClient(app) as session:
        runtime = app.state.runtime
        runtime.media_server_store.save(MediaServerSettings(media_client_token="REPLACE_MOBILE_TOKEN"))
        with runtime.database.session() as db:
            db.add_all(
                [
                    Work(id="a", title="Sea Wind"),
                    Work(id="b", title="Sea Bird"),
                    Work(id="c", title="Sun", rating_value=4, rating_max=5),
                ]
            )
            db.flush()
            db.add(WorkTaxonomy(work_id="c", release_year=2026))
        assert session.get(f"{ROOT}/playlist-summaries").status_code == 401
        session.headers["Authorization"] = "Bearer REPLACE_MOBILE_TOKEN"
        assert session.get(f"{ROOT}/playlist-summaries").status_code == 400
        session.headers["X-Catalog-Owner"] = "fixture-client"
        yield session


def test_mobile_pages_keep_manual_order_and_use_card_metadata(client: TestClient) -> None:
    assert "playlist_pages_v1" in client.get("/api/media/v1/capabilities").json()["features"]
    playlist = client.post(
        "/api/catalog/playlists",
        json={
            "name": "Trips",
            "work_ids": ["c", "a", "b"],
        },
    ).json()
    path = f"{ROOT}/playlists/{playlist['id']}/page"
    first = client.get(path, params={"limit": 1}).json()
    assert first["total"] == 3 and first["next_offset"] == 1
    [card] = first["items"]
    assert card["id"] == "c" and card["year"] == 2026 and card["rating_max"] == 5
    assert card["poster"] == "/api/media/v1/works/c/poster"
    second = client.get(path, params={"offset": 1, "revision": first["revision"]}).json()
    assert [row["id"] for row in second["items"]] == ["a", "b"]
    assert second["next_offset"] is None
    assert client.get(path, params={"q": "Bird"}).json()["total"] == 1
    assert client.get(path, headers=OTHER).status_code == 404
    assert client.get(path, params={"limit": 101}).status_code == 422
    assert client.get(path, params={"revision": 7}).status_code == 409
    [summary] = client.get(f"{ROOT}/playlist-summaries?work_id=a").json()["items"]
    assert summary["contains_work"] and summary["work_count"] == 3
    assert "work_ids" not in summary and "filters" not in summary


def test_repeatable_membership_does_not_overwrite_concurrent_changes(client: TestClient) -> None:
    path = f"{ROOT}/playlists?request_id=7118c202-9f8e-4a45-93e0-89dbe941d635"
    payload = {"name": "Classics", "work_ids": ["b", "a"]}
    initial = client.post(path, json=payload).json()
    assert client.post(path, json=payload).json() == initial
    assert client.post(path, json={"name": "Other"}).status_code == 409
    endpoint = f"{ROOT}/playlists/{initial['id']}/membership"
    add = {"work_id": "c", "present": True, "revision": 1}
    assert client.post(endpoint, headers=OTHER, json=add).status_code == 404
    assert client.post(endpoint, json=dict(add, work_id="unknown")).status_code == 404
    assert client.post(endpoint, json=add).json()["revision"] == 2
    assert client.post(endpoint, json=add).json()["revision"] == 2
    remove = dict(add, work_id="b", present=False)
    assert client.post(endpoint, json=remove).status_code == 409
    assert client.post(endpoint, json=dict(remove, revision=2)).json()["revision"] == 3
    [result] = client.get("/api/catalog/playlists").json()
    assert result["work_ids"] == ["a", "c"]
    assert client.get(f"{ROOT}/playlist-summaries", headers=OTHER).json()["items"] == []


def test_dynamic_playlist_search_intersects_saved_query_and_tracks_changes(client: TestClient) -> None:
    payload = {"name": "Sea", "filters": {"q": "Sea", "sort": "title"}}
    path = f"{ROOT}/playlists?compact=true&request_id=04c9ffc8-1838-423d-bb31-fb9b3ef765d7"
    initial = client.post(path, json=payload).json()
    assert client.post(path, json=payload).json() == initial
    assert initial["work_ids"] == [] and initial["work_count"] == 2
    with app.state.runtime.database.session() as session:
        session.add(Work(id="new", title="Sea Sun"))
    base = f"{ROOT}/playlists/{initial['id']}"
    items = client.get(f"{base}/page").json()["items"]
    assert [w["id"] for w in items] == ["b", "new", "a"]
    selected = client.get(f"{base}/page?q=Sun").json()
    assert [w["id"] for w in selected["items"]] == ["new"]
    [summary] = client.get(f"{ROOT}/playlist-summaries").json()["items"]
    assert summary["work_count"] == 3 and summary["dynamic"]
    assert client.get(f"{ROOT}/playlist-summaries?work_id=b").json()["items"] == []
    assert (
        client.post(
            f"{base}/membership",
            json={
                "work_id": "b",
                "revision": 1,
                "present": False,
            },
        ).status_code
        == 409
    )
