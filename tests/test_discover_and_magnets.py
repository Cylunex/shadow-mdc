from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event

from shadow_mdc.api import app
from shadow_mdc.db.models import Work
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.enums import ContentFamily, MediaCategory
from shadow_mdc.media.artwork import ensure_list_thumbnail
from shadow_mdc.media.magnets import (
    MagnetLink,
    magnet_code_match,
    parse_magnet_links_from_html,
    parse_size_label_to_bytes,
    pick_best_magnet_link,
    rank_magnets,
)
from shadow_mdc.media.nfo_import import resolve_sidecar_nfo
from shadow_mdc.services.discover import parse_javdb_list
from shadow_mdc.services.pan import pan_status


def test_parse_javdb_list_cards() -> None:
    html = """
    <div class="movie-list">
      <div class="item">
        <a href="/v/abc123">
          <img src="/covers/a.jpg" />
          <div class="video-title"><strong>SSIS-123</strong> Fixture title</div>
          <div class="meta">2025-02-03</div>
        </a>
      </div>
    </div>
    """
    items = parse_javdb_list(html, "https://javdb.com")
    assert len(items) == 1
    assert items[0].external_id == "abc123"
    assert items[0].code == "SSIS-123"
    assert items[0].thumb_url and items[0].thumb_url.endswith("/covers/a.jpg")


def test_parse_magnet_links_from_html() -> None:
    html = """
    <a href="magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=SSIS-123-C">m1</a>
    <a href="magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=dup">dup</a>
    """
    magnets = parse_magnet_links_from_html(html, provider="javdb")
    assert len(magnets) == 1
    assert magnets[0].info_hash == "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
    assert magnets[0].has_subtitle is True


def test_resolve_sidecar_nfo_prefers_media_specific_nfo(tmp_path: Path) -> None:
    media = tmp_path / "SSIS-123.mp4"
    media.write_bytes(b"x")
    (tmp_path / "movie.nfo").write_text(
        "<movie><title>T</title><num>SSIS-123</num></movie>", encoding="utf-8"
    )
    (tmp_path / "SSIS-123.nfo").write_text("<movie><title>Other</title></movie>", encoding="utf-8")
    assert resolve_sidecar_nfo(media) == tmp_path / "SSIS-123.nfo"


def test_ensure_list_thumbnail(tmp_path: Path) -> None:
    source = tmp_path / "poster.jpg"
    Image.new("RGB", (1200, 800), color=(20, 40, 60)).save(source, format="JPEG")
    thumb = ensure_list_thumbnail(tmp_path, source, max_width=480)
    assert thumb is not None and thumb.is_file()
    with Image.open(thumb) as image:
        assert image.size[0] <= 480


def test_pan_status_helper_without_service() -> None:
    status = pan_status()
    assert status["available"] is False
    assert status["configured"] is False


def test_work_magnets_batch_reads_hashes_once_and_preserves_first_entry(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'batch.db'}")
    db.initialize()
    statements: list[str] = []

    def capture(connection: object, cursor: object, statement: str, *args: object) -> None:
        if "work_magnets" in statement:
            statements.append(statement)

    with db.session() as session:
        repo = Repository(session)
        work, other = Work(title="First"), Work(title="Other")
        session.add_all([work, other])
        session.flush()
        batch: list[dict[str, object]] = [
            {"info_hash": "A" * 40, "uri": "original"},
            {"info_hash": "B" * 40, "uri": None},
            {"info_hash": None, "uri": "invalid"},
            {
                "info_hash": " " + "b" * 40,
                "uri": " first ",
                "provider": "source",
                "size_bytes": 4096,
                "files_count": 2,
                "hd": True,
            },
            {"info_hash": "B" * 40, "uri": "duplicate"},
        ]
        assert repo.save_work_magnets(work, batch[:1], provider="initial") == (1, 0)
        assert repo.save_work_magnets(other, batch[3:4], provider="other") == (1, 0)
        batch.extend({"info_hash": f"{i:040x}", "uri": f"item-{i}"} for i in range(80))
        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            assert repo.save_work_magnets(work, batch, provider="fallback") == (81, 4)
            updated = work.updated_at
            assert repo.save_work_magnets(work, batch, provider="retry") == (0, len(batch))
            assert work.updated_at == updated
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)
        assert sum(sql.startswith("SELECT") for sql in statements) == 2
        assert sum(sql.startswith("INSERT") for sql in statements) == 1
        rows = {entry.info_hash: entry for entry in repo.list_work_magnets(work.id)}
        assert len(rows) == 82 and rows["A" * 40].provider == "initial"
        first = rows["B" * 40]
        assert first.uri == "first" and first.provider == "source"
        assert first.size_bytes == 4096 and first.files_count == 2 and first.hd
        assert rows["0" * 40].provider == "fallback"


def test_work_magnet_persistence_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{data_dir / 'magnets.db'}")
    monkeypatch.setenv("SHADOW_MDC_TRANSLATION_ENABLED", "false")

    with TestClient(app) as client:
        pan = client.get("/api/pan/status")
        assert pan.status_code == 200
        body = pan.json()
        assert body["provider"] == "115"
        assert "configured" in body and "available" in body and "reason" in body

        with app.state.runtime.database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="javdb",
                    external_id="javdb-42",
                    title="SSIS-123 Fixture title",
                    code="SSIS-123",
                    family=ContentFamily.JAV,
                    category=MediaCategory.JAPAN,
                    source_url="https://javdb.com/v/javdb-42",
                ),
                overwrite=True,
            )
            created, skipped = repo.save_work_magnets(
                work,
                [
                    {
                        "uri": "magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=SSIS-123",
                        "info_hash": "ABCDEF0123456789ABCDEF0123456789ABCDEF01",
                        "name": "SSIS-123",
                        "has_subtitle": False,
                        "hd": True,
                    }
                ],
                provider="javdb",
            )
            assert created == 1 and skipped == 0
            created2, skipped2 = repo.save_work_magnets(
                work,
                [
                    {
                        "uri": "magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=SSIS-123",
                        "info_hash": "ABCDEF0123456789ABCDEF0123456789ABCDEF01",
                    }
                ],
                provider="javdb",
            )
            assert created2 == 0 and skipped2 == 1
            work_id = work.id

        listed = client.get(f"/api/works/{work_id}/magnets")
        assert listed.status_code == 200
        assert len(listed.json()) == 1
        saved = client.post(
            f"/api/works/{work_id}/magnets",
            json={
                "provider": "javdb",
                "magnets": [
                    {
                        "provider": "javdb",
                        "info_hash": "1234567890ABCDEF1234567890ABCDEF12345678",
                        "uri": "magnet:?xt=urn:btih:1234567890ABCDEF1234567890ABCDEF12345678&dn=other",
                        "name": "other",
                        "has_subtitle": True,
                        "hd": False,
                    }
                ],
            },
        )
        assert saved.status_code == 200
        assert len(saved.json()) == 2
        detail = client.get(f"/api/works/{work_id}")
        assert detail.status_code == 200
        assert len(detail.json().get("magnets", [])) == 2


def test_parse_magnet_links_pairs_nearby_sizes() -> None:
    html = """
    <a href="magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=SSIS-123">m1</a> 4.2GB
    <a href="magnet:?xt=urn:btih:1234567890ABCDEF1234567890ABCDEF12345678&dn=SSIS-123-C">m2</a> 1.1GB
    """
    magnets = parse_magnet_links_from_html(html, provider="javdb")
    assert len(magnets) == 2
    assert magnets[0].size_bytes == parse_size_label_to_bytes("4.2GB")
    assert magnets[1].size_bytes == parse_size_label_to_bytes("1.1GB")
    assert magnets[1].has_subtitle is True
    best = pick_best_magnet_link(magnets)
    assert best is not None
    assert best.info_hash == magnets[1].info_hash  # subtitle wins over larger size


def test_parse_magnet_links_hardens_when_sizes_fewer_than_magnets() -> None:
    html = """
    <a href="magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=A">m1</a> 1GB
    <a href="magnet:?xt=urn:btih:1234567890ABCDEF1234567890ABCDEF12345678&dn=B">m2</a>
    """
    magnets = parse_magnet_links_from_html(html, provider="javbus")
    assert magnets[0].size_bytes == parse_size_label_to_bytes("1GB")
    assert magnets[1].size_bytes is None  # no throw, no stolen size


def test_magnet_code_match_accepts_normalized_and_rejects_conflict() -> None:
    assert magnet_code_match("SSIS-001-C.mp4", "SSIS-001") is True
    assert magnet_code_match("ssis_001 1080p", "SSIS-001") is True
    assert magnet_code_match("FC2-PPV-1234567", "FC2-1234567") is True
    assert magnet_code_match("ABP-4540-C", "ABP-454") is False
    assert magnet_code_match("IPX-999 FHD", "SSIS-001") is False
    assert magnet_code_match(None, "SSIS-001") is None
    assert magnet_code_match("1080p.mkv", "SSIS-001") is None
    assert magnet_code_match("SSIS-001", None) is None


def test_rank_magnets_demotes_wrong_code_even_if_higher_quality() -> None:
    wrong = MagnetLink(
        provider="sukebei",
        info_hash="A" * 40,
        uri="magnet:?xt=urn:btih:" + "A" * 40,
        name="IPX-999-C 2160p",
        size_bytes=20 << 30,
        has_subtitle=True,
        hd=True,
    )
    right = MagnetLink(
        provider="javdb",
        info_hash="B" * 40,
        uri="magnet:?xt=urn:btih:" + "B" * 40,
        name="SSIS-001",
        size_bytes=3 << 30,
        has_subtitle=False,
        hd=False,
    )
    ranked = rank_magnets([wrong, right], expected_code="SSIS-001")
    assert ranked[0] is right
    assert pick_best_magnet_link([wrong, right], expected_code="SSIS-001") is right
