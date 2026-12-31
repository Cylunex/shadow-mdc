"""Exact number lists, lookup index lifecycle and upgrade from the old trigram schema."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text

from shadow_mdc.api import app
from shadow_mdc.catalog_management import resolve_catalog_codes
from shadow_mdc.db.models import Work
from shadow_mdc.db.repository import Database
from shadow_mdc.normalize_code import catalog_code_key


def test_catalog_number_boundaries() -> None:
    assert catalog_code_key("abc_001A") == catalog_code_key("ABC001a") == "ABC-001A"
    assert catalog_code_key("abc001") != catalog_code_key("abc001A")
    assert catalog_code_key("abc001") != catalog_code_key("abc01")
    assert catalog_code_key("3dsvr 0123") == "3DSVR-0123"
    assert catalog_code_key("FC2 PPV 1234") == catalog_code_key("fc21234") == "FC2-1234"
    assert catalog_code_key("FC-21234") != catalog_code_key("fc21234")
    for invalid in ("", "Unnumbered", "123", "abc-1-23", "ABC-123 trailer", "https://example.com/ABC-001"):
        assert not catalog_code_key(invalid)


def test_pasted_codes_resolve_in_order_without_changing_playlists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'lists.db'}")
    with TestClient(app) as client:
        client.headers["X-Catalog-Owner"] = "tests"
        with app.state.runtime.database.session() as session:
            session.add_all(
                [
                    Work(id="a", title="First", primary_code="ABC-012"),
                    Work(id="b", title="Second", primary_code="abc012A"),
                    Work(id="c", title="Third", primary_code="XYZ-012"),
                    Work(id="d", title="Fourth", primary_code="XYZ 012"),
                    Work(id="e", title="ABC-567 appears only in the title"),
                ]
            )
        playlist = client.post("/api/catalog/playlists", json={"name": "Manual", "work_ids": ["b"]}).json()
        api = "/api/catalog/works/resolve-codes"
        codes = ["ABC_012A", "abc012", "xyz012", "ABC-567", "012", "abc 012"]
        rows = client.post(api, json={"codes": codes}).json()
        assert [row["code"] for row in rows] == codes
        assert [row["status"] for row in rows] == [
            "matched",
            "matched",
            "ambiguous",
            "missing",
            "invalid",
            "matched",
        ]
        assert [(row["work"] or {}).get("id") for row in rows] == ["b", "a", None, None, None, "a"]
        assert client.post(api, json={"codes": ["abc012"] * 501}).status_code == 422
        assert client.get("/api/catalog/playlists?compact=true").json() == [playlist]
        assert playlist["work_count"] == 1
        assert client.post("/api/catalog/works/query", json={"q": "xyz012"}).json()["total"] == 2
        path = "/api/catalog/playlists/" + playlist["id"]
        assert client.delete(path, params={"revision": playlist["revision"]}).status_code == 204
        assert not client.get("/api/catalog/playlists").json()


def test_numeric_catalog_codes_require_complete_unambiguous_matches(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'numeric.db'}")
    database.initialize()
    with database.session() as session:
        session.add_all(
            Work(id=str(i), primary_code=code, title="Example")
            for i, code in enumerate(["010115-001", "010115_01", "010115-002", "010115_002", "ABC-003"])
        )
    with database.session() as session:
        codes = ["010115_001", "010115-01", "010115-002", "010115-03", "010115-001 cut", "abc003"]
        rows = resolve_catalog_codes(session, codes)
        assert [r.status for r in rows] == [
            "matched",
            "matched",
            "ambiguous",
            "missing",
            "invalid",
            "matched",
        ]
        assert [r.work.id for r in rows if r.work] == ["0", "1", "4"]


def test_code_index_handles_external_changes_and_batches(tmp_path: Path) -> None:
    path = tmp_path / "codes.db"
    database = Database(f"sqlite:///{path}")
    database.initialize()
    with database.session() as session:
        session.add_all(Work(id=str(i), primary_code=f"ABC-{i:03d}", title="Example") for i in range(500))
    with database.session() as session:
        codes = [f"abc{i:03d}" for i in range(500)]
        assert all(row.work for row in resolve_catalog_codes(session, codes))
    statements: list[str] = []
    event.listen(database.engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    with database.session() as session:
        assert len(resolve_catalog_codes(session, codes)) == 500
    assert len(statements) == 2 and all(sql.lstrip().startswith("SELECT") for sql in statements)
    with sqlite3.connect(path) as raw:
        raw.execute("UPDATE works SET primary_code='ABC-999' WHERE id='1'")
        raw.execute("UPDATE works SET primary_code=NULL WHERE id='2'")
        raw.execute("DELETE FROM works WHERE id='3'")
    with database.session() as session:
        rows = resolve_catalog_codes(session, ["ABC-001", "ABC-002", "ABC-003", "abc999"])
        assert [row.status for row in rows] == ["missing", "missing", "missing", "matched"]
        assert rows[-1].work and rows[-1].work.id == "1"


def test_old_title_index_upgrades_and_tracks_changes(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'upgrade.db'}")
    database.initialize()
    with database.session() as session:
        session.add(Work(id="before", primary_code="ABC-012", title="Display", original_title="Before"))
    with database.engine.begin() as connection:
        if not connection.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='mdc_works_fts'").first():
            pytest.skip("SQLite without trigram support")
        for suffix in ("insert", "delete", "update"):
            connection.exec_driver_sql(f"DROP TRIGGER mdc_work_code_{suffix}")
            connection.exec_driver_sql(f"DROP TRIGGER mdc_works_fts_{suffix}")
        connection.exec_driver_sql("DROP TABLE mdc_work_codes")
        connection.exec_driver_sql("DROP TABLE mdc_works_fts")
        connection.exec_driver_sql("CREATE VIRTUAL TABLE mdc_works_fts USING fts5(title,tokenize='trigram')")
    database.initialize()
    database.initialize()
    hits = text("SELECT count(*) FROM mdc_works_fts WHERE mdc_works_fts MATCH :phrase")
    with database.session() as session:
        assert resolve_catalog_codes(session, ["abc012"])[0].status == "matched"
        assert session.scalar(hits, {"phrase": "Before"}) == 1
        work = session.scalars(select(Work)).one()
        work.original_title = "After"
        session.flush()
        assert not session.scalar(hits, {"phrase": "Before"})
        assert session.scalar(hits, {"phrase": "After"}) == 1
        session.delete(work)
        session.flush()
        assert not session.scalar(hits, {"phrase": "After"})
