"""Browser-facing preference writes and pagination against the actual HTTP app."""

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from shadow_mdc.api import app
from shadow_mdc.db.models import Work
from shadow_mdc.services.subscriptions import SubscriptionQueueItem


def _isolated_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'contracts.db'}")
    return TestClient(app)


def test_preferences_roundtrip_and_stale_queue_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _isolated_client(tmp_path, monkeypatch) as client:
        key = "role/演员"
        response = client.put(
            "/api/library-prefs/subscriptions",
            json={"actor_key": key, "actor_name": "Fixture", "start_date": "2026-01-01"},
        )
        assert response.status_code == 200
        assert response.json()["actor_tags"][key]["subscribe"] is True
        assert "seen_codes" not in response.json()["subscriptions"][0]
        store = app.state.runtime.library_prefs_store
        store.set_queue(
            [SubscriptionQueueItem(id="entry", actor_key=key, actor_name="Fixture", title="Title")]
        )
        url = "/api/library-prefs/queue/"
        result = client.patch(url + "entry", json={"status": "accepted"})
        assert result.status_code == 200
        assert result.json()["queue"][0]["status"] == "accepted"
        with monkeypatch.context() as patch:

            def unexpected_write(*args: object) -> None:
                pytest.fail("unchanged requests must not rewrite preferences")

            patch.setattr(store, "save", unexpected_write)
            assert client.patch(url + "entry", json={"status": "accepted"}).json() == result.json()
            assert client.patch(url + "expired", json={"status": "accepted"}).status_code == 404
        assert client.patch(url + "entry", json={"status": "other"}).status_code == 422
        removed = client.delete("/api/library-prefs/subscriptions/role%2F演员")
        assert removed.status_code == 200
        assert removed.json()["subscriptions"] == []
        assert removed.json()["queue"] == result.json()["queue"]
        assert client.get("/api/library-prefs").json() == removed.json()


def test_complete_first_page_needs_no_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _isolated_client(tmp_path, monkeypatch) as client:
        db = app.state.runtime.database
        with db.session() as session:
            session.add_all([Work(id="a", title="One"), Work(id="b", title="Two")])
        counts: list[str] = []

        def record_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if statement.lower().startswith("select count(") and "from works" in statement.lower():
                counts.append(statement)

        event.listen(db.engine, "before_cursor_execute", record_sql)
        try:
            url = "/api/catalog/works/query"
            page = client.post(url, json={"limit": 2}).json()
            assert page["total"] == len(page["items"]) == 2
            assert page["next_cursor"] is None
            assert client.post(url, json={"year_from": 2020}).json()["total"] == 0
            assert not counts
            first = client.post(url, json={"limit": 1}).json()
            assert first["next_cursor"]
            last = client.post(url, json={"limit": 1, "cursor": first["next_cursor"]}).json()
            assert last["total"] == first["total"] == 2
            assert last["next_cursor"] is None
            assert len(counts) == 2
        finally:
            event.remove(db.engine, "before_cursor_execute", record_sql)


def test_health_and_readiness_distinguish_catalog_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _isolated_client(tmp_path, monkeypatch) as client:
        live = client.get("/api/health").json()
        assert client.get("/healthz").json() == live
        assert client.get("/readyz").json() == live

        def unavailable() -> None:
            raise SQLAlchemyError("internal database information")

        with monkeypatch.context() as patch:
            patch.setattr(app.state.runtime.database.engine, "connect", unavailable)
            response = client.get("/readyz")
            assert response.status_code == 503
            assert response.json() == {"detail": "Catalog unavailable"}
            assert client.get("/healthz").json() == live
