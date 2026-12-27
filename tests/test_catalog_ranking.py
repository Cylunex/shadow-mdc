"""Ranking snapshots shared by catalog sorting, cursors and badges."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shadow_mdc.api import app
from shadow_mdc.db.models import Work
from shadow_mdc.services.javranking_client import (
    JavRankingIndexCache,
    SearchVideo,
    WorkJavRankingInfo,
    build_honors_map,
)


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    with TestClient(app) as client:
        with app.state.runtime.database.session() as session:
            session.add_all(
                [
                    Work(id="a", title="First", primary_code="AAA-001"),
                    Work(id="b", title="Second", primary_code="BBB-002"),
                    Work(id="c", title="Third", primary_code="FC2\u2014PPV\u2014123456"),
                ]
            )
        yield client


def _honor(rank: int, score: float = 9.0) -> WorkJavRankingInfo:
    return WorkJavRankingInfo(video_id=rank, rank=rank, score=score, detail_url="https://example.com")


def test_ranked_cursor_rejects_reordered_honors(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    honors = {"AAA001": _honor(2), "BBB002": _honor(3)}
    monkeypatch.setattr(JavRankingIndexCache, "read_honors_map", lambda self: honors)
    endpoint = "/api/catalog/works/query"
    first = client.post(endpoint, json={"sort": "ranked", "limit": 1}).json()
    assert first["items"][0]["id"] == "a"
    assert first["next_cursor"]
    continuation = {"sort": "ranked", "cursor": first["next_cursor"]}

    # A score change and a different file key order leave pagination intact.
    honors = {"BBB002": _honor(3, score=8.5), "AAA001": _honor(2)}
    page = client.post(endpoint, json=continuation).json()
    assert [card["id"] for card in page["items"]] == ["b", "c"]
    assert page["items"][0]["javranking_score"] == 8.5

    # Reusing the old rank boundary here would duplicate A and skip B.
    honors = {"AAA001": _honor(20), "BBB002": _honor(1)}
    assert client.post(endpoint, json=continuation).status_code == 400
    fresh = client.post(endpoint, json={"sort": "ranked"}).json()
    assert [card["id"] for card in fresh["items"]] == ["b", "a", "c"]


def test_fc2_dash_variants_share_rank_and_badge_snapshot(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    honors = build_honors_map(
        [
            SearchVideo(videoId=1, title="Third", code="FC2\u2014PPV\u2014123456", rank=1),
            SearchVideo(videoId=2, title="First", code="AAA-001", rank=2),
        ]
    )
    assert set(honors) == {"FC2123456", "AAA001"}
    snapshots = iter([honors, {}])
    monkeypatch.setattr(JavRankingIndexCache, "read_honors_map", lambda self: next(snapshots))
    page = client.post("/api/catalog/works/query", json={"sort": "ranked"}).json()
    assert [(card["id"], card["javranking_rank"]) for card in page["items"]] == [
        ("c", 1),
        ("a", 2),
        ("b", None),
    ]
