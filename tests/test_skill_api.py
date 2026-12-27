"""Authenticated skill capability discovery and allowlisted domain execution."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from shadow_mdc.api import app
from shadow_mdc.db.models import Work


def test_skill_auth_catalog_reads_and_idempotent_domain_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'skill.db'}")
    monkeypatch.setenv("SHADOW_MDC_MCP_TOKEN", "REPLACE_TEST_TOKEN")
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    with TestClient(app) as client:
        with app.state.runtime.database.session() as session:
            session.add(
                Work(
                    id="work",
                    title="Fixture",
                    primary_code="ABC-123",
                    family="jav",
                    tags=["Amateur"],
                )
            )
        path = "/api/skill/v1"
        assert client.get(path + "/catalog").status_code == 401
        assert client.get(path + "/catalog", headers={"Authorization": "Bearer wrong"}).status_code == 401
        client.headers.update({"Authorization": "Bearer REPLACE_TEST_TOKEN", "X-Catalog-Owner": "test-owner"})
        catalog = client.get(path + "/catalog").json()
        capabilities = {item["name"]: item for item in catalog["capabilities"]}
        assert len(capabilities) >= 60
        assert {key for key, item in capabilities.items() if item["effect"] == "write"} >= {
            "works.want",
            "classifications.assign",
            "intake.code.submit",
            "intake.magnet.submit",
            "works.lookup",
            "works.refresh",
            "libraries.scan",
            "libraries.identify",
            "assets.identify",
            "candidates.accept",
        }
        assert "work_id" in capabilities["works.detail"]["input_schema"]["required"]

        def call(name: str, arguments: dict[str, object]) -> dict[str, object]:
            response = client.post(path + "/call", json={"name": name, "arguments": arguments})
            assert response.status_code == 200, response.text
            return response.json()  # type: ignore[no-any-return]

        page = call("works.query", {"tags": ["tag:amateur"], "limit": 1})
        assert page["ok"] and page["status"] == 200
        assert isinstance(page["result"], dict) and page["result"]["total"] == 1
        assert capabilities["works.resolve_codes"]["effect"] == "read"
        matched = call("works.resolve_codes", {"codes": ["abc123", "ABC-124"]})
        assert matched["ok"] and matched["result"] == [
            {"code": "abc123", "status": "matched", "work": {"id": "work", "title": "Fixture"}},
            {"code": "ABC-124", "status": "missing", "work": None},
        ]
        assert call("tags.list", {"only_with_works": True})["ok"]
        assert call("classifications.list", {})["ok"]
        assert call("actors.query", {"limit": 1})["ok"]
        assert call("playlists.list", {})["result"] == []
        created = call("playlists.create", {"name": "Test", "filters": {"q": "abc123"}})["result"]
        assert isinstance(created, dict) and created["work_ids"] == ["work"]
        compact = call("playlists.list", {"compact": True})["result"]
        assert isinstance(compact, list) and compact[0]["work_ids"] == [] and compact[0]["work_count"] == 1
        assert call("tasks.list", {"limit": 2})["ok"]
        assert call("works.facets", {})["ok"]
        assert capabilities["works.metadata_gaps"]["effect"] == "read"
        gaps = call("works.metadata_gaps", {})["result"]
        assert isinstance(gaps, list) and next(item["count"] for item in gaps if item["id"] == "tags") == 0
        incomplete = call("works.query", {"missing_metadata": "plot"})["result"]
        assert isinstance(incomplete, dict) and incomplete["total"] == 1
        assert call("system.health", {})["ok"]
        report = call("catalog.health", {"work_id": "work"})["result"]
        assert isinstance(report, dict) and report["missing"]["plot"] == 1
        assert call("classifications.assign", {"work_id": "work", "languages": ["languages:ja"]})["ok"]
        assert call("classifications.assign", {"work_id": "work", "languages": ["languages:ja"]})["ok"]
        taxonomy = call("classifications.work", {"work_id": "work"})
        assert isinstance(taxonomy["result"], dict) and taxonomy["result"]["languages"] == ["languages:ja"]
        assert call("works.want", {"work_id": "work", "wanted": True})["ok"]
        assert call("works.want", {"work_id": "work", "wanted": True})["ok"]
        detail = call("works.detail", {"work_id": "work"})
        assert isinstance(detail["result"], dict) and detail["result"]["want_list"] is True
        assert call("works.want", {"work_id": "work", "wanted": False})["ok"]
        detail = call("works.detail", {"work_id": "work"})
        assert isinstance(detail["result"], dict) and detail["result"]["want_list"] is False
        rejected = call("works.want", {"work_id": "missing", "wanted": True})
        assert rejected["ok"] is False and rejected["status"] == 404
        assert "missing" not in app.state.runtime.library_prefs_store.load().want_list
        missing = call("works.detail", {"work_id": "missing"})
        assert missing["ok"] is False and missing["status"] == 404
        assert (
            client.post(path + "/call", json={"name": "arbitrary.http", "arguments": {}}).status_code == 404
        )
        invalid = client.post(
            path + "/call", json={"name": "works.detail", "arguments": {"work_id": "../tasks"}}
        )
        assert invalid.status_code == 422
        assert "../tasks" not in invalid.text
        assert (
            client.post(
                path + "/call", json={"name": "works.query", "arguments": {"url": "https://example.com"}}
            ).status_code
            == 422
        )


def test_skill_api_is_disabled_without_existing_service_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'disabled.db'}")
    monkeypatch.delenv("SHADOW_MDC_MCP_TOKEN", raising=False)
    monkeypatch.setenv("SHADOW_MDC_MCP_TOKEN", "")
    with TestClient(app) as client:
        assert client.get("/api/skill/v1/catalog").status_code == 503


def test_catalog_health_counts_scope_once_and_pages_lightweight_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'health.db'}")
    monkeypatch.setenv("SHADOW_MDC_MCP_TOKEN", "REPLACE_TEST_TOKEN")
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    with TestClient(app) as client:
        client.headers.update({"Authorization": "Bearer REPLACE_TEST_TOKEN", "X-Catalog-Owner": "test-owner"})
        database = app.state.runtime.database
        with database.session() as session:
            session.add_all(
                [
                    Work(id="a", title="First", family="jav", plot="Summary", tags=[]),
                    Work(id="b", title="Second", family="jav", tags=["Tag"]),
                ]
            )

        def report(**options: object) -> dict[str, object]:
            response = client.post(
                "/api/skill/v1/call", json={"name": "catalog.health", "arguments": {"limit": 1, **options}}
            )
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            assert isinstance(result, dict)
            return result

        statements: list[str] = []

        def capture(connection: object, cursor: object, sql: str, *args: object) -> None:
            statements.append(sql.lower())

        event.listen(database.engine, "before_cursor_execute", capture)
        try:
            first = report()
        finally:
            event.remove(database.engine, "before_cursor_execute", capture)
        assert sum("count(" in sql and "from works" in sql for sql in statements) == 1
        assert all("works.reviews" not in sql for sql in statements)
        second = report(after=first["next"])
        assert first["next"] == "a" and second["next"] is None
        assert (
            first["missing"]
            == second["missing"]
            == {
                "any": 2,
                "plot": 1,
                "cover": 2,
                "tags": 1,
                "year": 2,
                "duration": 2,
            }
        )
        assert first["items"] == [{"work_id": "a", "missing": ["any", "cover", "tags", "year", "duration"]}]
        assert second["items"] == [{"work_id": "b", "missing": ["any", "plot", "cover", "year", "duration"]}]
        assert report(work_id="b")["missing"] == {
            "any": 1,
            "plot": 1,
            "cover": 1,
            "tags": 0,
            "year": 1,
            "duration": 1,
        }
