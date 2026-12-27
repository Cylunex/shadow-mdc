"""User actions across the detail, subscription queue and automatic watcher paths."""

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from shadow_mdc.api import app
from shadow_mdc.db.models import Actor, Work, WorkActor
from shadow_mdc.services.library_prefs import LibraryPrefsStore
from shadow_mdc.services.subscription_watch import SubscriptionWatchService, SubscriptionWatchStateStore
from shadow_mdc.services.subscriptions import ActorSubscription


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    with TestClient(app) as test_client:
        with app.state.runtime.database.session() as session:
            for key, name in (("target", "Current"), ("unrelated", "Former")):
                session.add(Actor(id=key, name=name, normalized_name=name.lower()))
                session.add(
                    Work(
                        id=key,
                        title=key,
                        actors=[name],
                        primary_code=f"ABC-{len(name):03d}",
                        release_date=date(2026, 9, 12) if key == "target" else date(2026, 9, 20),
                    )
                )
                session.flush()
                session.add(WorkActor(work_id=key, actor_id=key))
        yield test_client


def test_want_is_idempotent_and_consistent_across_views(client: TestClient) -> None:
    path = "/api/library-prefs/want-list"
    for key in ("target", "unrelated", "target"):
        response = client.put(path, json={"work_id": key, "wanted": True})
        assert response.status_code == 200
    assert response.json()["want_list"] == ["target", "unrelated"]
    assert client.get("/api/works/target").json()["want_list"]
    assert client.get("/api/works/search?q=target").json()["items"][0]["want_list"]
    edited = client.patch("/api/works/target", json={"title": "Renamed"})
    assert edited.status_code == 200 and edited.json()["want_list"]
    assert client.put(path, json={"work_id": "missing", "wanted": True}).status_code == 404
    assert client.put(path, json={"work_id": "target", "wanted": False}).status_code == 200
    assert not client.get("/api/works/target").json()["want_list"]


def test_subscription_scan_prefers_actor_id_and_only_reads_matching_credits(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "/api/library-prefs/subscriptions"
    queries: list[str] = []

    def capture(connection: object, cursor: object, sql: str, *args: object) -> None:
        if "work_actors" in sql:
            queries.append(sql)

    engine = app.state.runtime.database.engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert client.post(path + "/scan").json()["queued"] == 0
        assert not queries
        response = client.put(
            path,
            json={
                "actor_key": "target",
                "actor_name": "Former",
                "start_date": "2026-09-30",
            },
        )
        assert response.status_code == 200
        queries.clear()
        assert client.post(path + "/scan").json()["queued"] == 1
        assert len(queries) == 1 and "WHERE" in queries[0]
        assert all(column not in queries[0] for column in ("works.plot", "works.artwork", "works.reviews"))
        queue = client.get("/api/library-prefs").json()["queue"]
        assert [row["work_id"] for row in queue] == ["target"]
        monkeypatch.setattr(LibraryPrefsStore, "save", lambda *_: pytest.fail("rewrote unchanged prefs"))
        assert client.post(path + "/scan").json()["queued"] == 0
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def test_watcher_cannot_resurrect_removed_subscription_during_cursor_init(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = app.state.runtime
    store = runtime.library_prefs_store
    store.upsert_subscription(
        ActorSubscription(
            actor_key="target",
            actor_name="Current",
            start_date=date(2026, 9, 30),
        )
    )
    pan = Mock()
    pan.config_store.load.return_value.subscription_auto_offline = True
    pan.status.return_value = {"connected": False}
    service = SubscriptionWatchService(
        database=runtime.database,
        pan=pan,
        discover=Mock(),
        library_prefs_store=store,
        state_store=SubscriptionWatchStateStore(tmp_path / "watch.json"),
    )
    touched: list[str] = []

    def remove(connection: object, cursor: object, sql: str, *args: object) -> None:
        if "work_actors" in sql:
            store.remove_subscription("target")

    async def record(work_id: str, *, stats: object, pan_ready: bool) -> bool:
        touched.append(work_id)
        return False

    monkeypatch.setattr(service, "_process_work", record)
    event.listen(runtime.database.engine, "before_cursor_execute", remove)
    try:
        await service.run_once()
    finally:
        event.remove(runtime.database.engine, "before_cursor_execute", remove)
    assert store.load().subscriptions == []
    assert not touched


def test_legacy_subscription_falls_back_to_normalized_name_and_keeps_cast_limit(
    client: TestClient,
) -> None:
    store = app.state.runtime.library_prefs_store
    store.upsert_subscription(
        ActorSubscription(
            actor_key="legacy",
            actor_name="CURRENT",
            start_date=date(2026, 9, 1),
            max_cast=1,
        )
    )
    with app.state.runtime.database.session() as session:
        session.add(Work(id="group", title="Several", actors=["Current", "Second"]))
        session.flush()
        session.add(WorkActor(work_id="group", actor_id="target"))
    assert client.post("/api/library-prefs/subscriptions/scan").json()["queued"] == 1
    assert [item.work_id for item in store.load().queue] == ["target"]


def test_code_and_title_with_same_text_remain_distinct_after_rescan(client: TestClient) -> None:
    store = app.state.runtime.library_prefs_store
    store.upsert_subscription(
        ActorSubscription(
            actor_key="target",
            actor_name="Current",
            start_date=date(2026, 9, 1),
        )
    )
    with app.state.runtime.database.session() as session:
        session.add(Work(id="untagged", title="ABC-007", actors=["Current"]))
        session.flush()
        session.add(WorkActor(work_id="untagged", actor_id="target"))
    path = "/api/library-prefs/subscriptions/scan"
    assert client.post(path).json()["queued"] == 2
    assert {item.work_id for item in store.load().queue} == {"target", "untagged"}
    store.set_queue([])
    assert client.post(path).json()["queued"] == 0
