import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from shadow_mdc.api import app
from shadow_mdc.db.models import SourceSnapshot, Work
from shadow_mdc.db.repository import Database, ProviderIdentityConflict, Repository
from shadow_mdc.domain import IdentityHints, ProviderRecord
from shadow_mdc.enums import MatchDecision, QueryMode
from shadow_mdc.matching import rank_candidates, score_candidate
from shadow_mdc.providers.base import ProviderRegistry, SearchBatch
from shadow_mdc.services.identify import IdentifyService
from shadow_mdc.services.scanner import Scanner


def _record(code: str, provider: str = "first") -> ProviderRecord:
    return ProviderRecord(
        provider=provider,
        external_id=code,
        title="Blue Moon",
        code=code,
        studio="North",
        runtime_seconds=3600,
    )


def _hints(code: str) -> IdentityHints:
    return IdentityHints(term=code, code=code, mode=QueryMode.CODE)


@pytest.mark.parametrize("letter", ["A", "B"])
async def test_isolated_edition_requires_a_choice(tmp_path: Path, letter: str) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    code = f"ABC-123{letter}"
    path = tmp_path / f"{code}.strm"
    path.write_text("https://example.com/1.mp4")
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Review", root_path=str(tmp_path), recursive=False, organize_template="{code}"
        )
        for existing in ("ABC-123", code):
            repo.upsert_provider_record(_record(existing), overwrite=False)
        result = Scanner(repo).scan(library)
        asset = repo.get_asset_by_path(str(path))
        assert asset is not None and not asset.work_id and result.queued == 1
        assert asset.hints["code"] == code
        candidates = repo.list_candidates(asset.id)
        assert {row.record["code"] for row in candidates} == {"ABC-123", code}
        assert all(row.decision == "review" for row in candidates)
        service = IdentifyService(repo, ProviderRegistry([]))
        assert (await service.identify(asset.id)).accepted_work_id is None
        assert asset.state == "review"
        batch = SearchBatch(records=(_record(code), _record("ABC-123")), failures=())
        assert service.apply_batch(asset.id, batch).accepted_work_id is None
        selected = next(row for row in candidates if row.record["code"] == "ABC-123")
        work = repo.accept_candidate(selected.id)
        assert work.primary_code == "ABC-123"
        Scanner(repo).scan(library)
        assert asset.work_id == work.id and asset.hints["code"] == "ABC-123"
        edition = repo.find_work_by_code(code)
        assert edition is not None and edition.id != work.id


@pytest.mark.parametrize("folder", ["generic", "ABC-123"])
def test_manual_edition_survives_later_volume_stack(tmp_path: Path, folder: str) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    root = tmp_path / folder
    root.mkdir()
    first = root / "ABC-123A.strm"
    first.write_text("https://example.com/1.mp4")
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Review", root_path=str(root), recursive=False, organize_template="{code}"
        )
        Scanner(repo).scan(library)
        asset = repo.get_asset_by_path(str(first))
        assert asset is not None
        selected = next(row for row in repo.list_candidates(asset.id) if row.record["code"] == "ABC-123A")
        work = repo.accept_candidate(selected.id)
        assert work.primary_code == "ABC-123A"
        second = root / "ABC-123B.strm"
        second.write_text("https://example.com/2.mp4")
        assert not Scanner(repo).scan(library).errors
        assert asset.work_id == work.id and asset.hints["code"] == "ABC-123A"
        assert work.primary_code == "ABC-123A"
        other = repo.get_asset_by_path(str(second))
        assert other and other.work_id != work.id


@pytest.mark.parametrize("code", ["ABC-123", "ABC-123A"])
@pytest.mark.parametrize("incremental", [False, True])
def test_nfo_supplies_explicit_identity(tmp_path: Path, code: str, incremental: bool) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    path = tmp_path / "ABC-123A.strm"
    path.write_text("https://example.com/1.mp4")
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Review", root_path=str(tmp_path), recursive=False, organize_template="{code}"
        )
        for existing in ("ABC-123", "ABC-123A"):
            repo.upsert_provider_record(_record(existing), overwrite=False)
        if incremental:
            Scanner(repo).scan(library)
        path.with_suffix(".nfo").write_text(f"<movie><title>Example</title><num>{code}</num></movie>")
        report = Scanner(repo).scan(library, only_new=incremental)
        asset = repo.get_asset_by_path(str(path))
        expected = repo.find_work_by_code(code)
        assert expected and asset and not report.errors
        assert asset.work_id == expected.id and asset.hints["code"] == code


@pytest.mark.parametrize(
    ("code", "provider"),
    [("060326-001", "second"), ("ABC-123", "first")],
)
def test_conflicting_metadata_stays_in_review(tmp_path: Path, code: str, provider: str) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Review", root_path=str(tmp_path), recursive=False, organize_template="{code}"
        )
        asset, _ = repo.upsert_asset(
            library_id=library.id,
            path=str(tmp_path / "sample.mp4"),
            size=1,
            hints=_hints(code),
            duration_seconds=None,
            oshash=None,
        )
        other = _record(code, provider).model_copy(
            update={
                "external_id": "other",
                "title": "Green Sun",
                "studio": "South",
                "runtime_seconds": 7200,
            }
        )
        batch = SearchBatch(records=(_record(code), other), failures=())
        result = IdentifyService(repo, ProviderRegistry([])).apply_batch(asset.id, batch)
        assert result.accepted_work_id is None and asset.state == "review"
        assert len(result.candidate_ids) == 2
        assert all(row.decision == "review" for row in repo.list_candidates(asset.id))
        assert session.scalar(select(Work)) is None and session.scalar(select(SourceSnapshot)) is None
        explicit = _hints(code).model_copy(update={"external_ids": {provider: "other"}})
        ranked = rank_candidates(explicit, batch.records)
        assert [item.record for item in ranked if item.decision == MatchDecision.ACCEPT] == [other]


@pytest.mark.parametrize(
    ("code", "similar"),
    [("ABC-123", "ABC-00123"), ("FC2-1234567", "FC2-PPV-1234567")],
)
def test_equivalent_code_alone_is_a_lead(code: str, similar: str) -> None:
    assert score_candidate(_hints(code), _record(similar)).decision == MatchDecision.REVIEW
    corroborated = _hints(code).model_copy(update={"title": "Blue Moon", "studio": "North"})
    assert score_candidate(corroborated, _record(similar)).decision == MatchDecision.ACCEPT
    assert score_candidate(_hints("ABC-123A"), _record("ABC-123B")).decision == MatchDecision.REJECT


def test_unique_local_rename_keeps_identity_and_does_not_claim_copies(tmp_path: Path) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    source = tmp_path / "ABC-123.strm"
    source.write_text("https://example.com/1.mp4")
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Rename", root_path=str(tmp_path), recursive=True, organize_template="{code}"
        )
        work = repo.upsert_provider_record(_record("ABC-123"), overwrite=False)
        scanner = Scanner(repo)
        scanner.scan(library)
        original = repo.get_asset_by_path(str(source))
        assert original is not None and original.work_id == work.id
        original_id, created = original.id, original.created_at
        target = source.rename(tmp_path / "renamed.strm")
        report = scanner.scan(library, only_new=True)
        assert not report.errors and report.updated == 1 and report.discovered == 0
        moved = repo.get_asset_by_path(str(target))
        assert moved is not None
        assert (moved.id, moved.created_at, moved.work_id) == (original_id, created, work.id)
        copy = tmp_path / "copy.strm"
        copy.write_bytes(target.read_bytes())
        os.utime(copy, ns=(target.stat().st_atime_ns, target.stat().st_mtime_ns))
        assert scanner.scan(library).discovered == 1
        duplicate = repo.get_asset_by_path(str(copy))
        assert duplicate is not None and duplicate.work_id is None


def test_two_old_paths_cannot_claim_one_new_file(tmp_path: Path) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    source = tmp_path / "one.strm"
    source.write_text("https://example.com/1.mp4")
    linked = tmp_path / "two.strm"
    linked.hardlink_to(source)
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Rename", root_path=str(tmp_path), recursive=True, organize_template="{code}"
        )
        repo.upsert_provider_record(_record("ABC-123"), overwrite=False)
        scanner = Scanner(repo)
        assert scanner.scan(library).discovered == 2
        ids = {a.id for a in repo.list_assets()}
        linked.unlink()
        renamed = source.rename(tmp_path / "ABC-123.strm")
        report = scanner.scan(library)
        asset = repo.get_asset_by_path(str(renamed))
        assert report.queued == 1 and asset and asset.id not in ids and not asset.work_id
        assert asset.state == "review"
        assert scanner.scan(library).queued == 1


def test_empty_or_partial_enumeration_keeps_last_asset(tmp_path: Path) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    folder = tmp_path / "nested"
    folder.mkdir()
    source = folder / "ABC-123.strm"
    source.write_text("https://example.com/1.mp4")
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Offline", root_path=str(tmp_path), recursive=True, organize_template="{code}"
        )
        scanner = Scanner(repo)
        assert scanner.scan(library).discovered == 1
        with patch("shadow_mdc.services.scanner.os.scandir", side_effect=PermissionError("offline")):
            assert scanner.scan(library).errors
        source.unlink()
        assert scanner.scan(library).errors
        assert len(repo.list_assets()) == 1 and not scanner.last_obsolete_codes


def test_manual_independent_decision_survives_rescan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "media"
    root.mkdir()
    (root / "ABC-123A.strm").write_text("https://example.com/1.mp4")
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'review.db'}")
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    with TestClient(app) as client:
        library = client.post("/api/libraries", json={"name": "Review", "root_path": str(root)}).json()
        scan = f"/api/libraries/{library['id']}/scan"
        client.post(scan)
        asset = client.get("/api/inbox").json()[0]
        result = client.post("/api/inbox/batch/accept", json={"asset_ids": [asset["id"]]}).json()
        assert result["succeeded"] == 0 and result["skipped"] == 1
        manual = client.post(
            f"/api/assets/{asset['id']}/manual-candidate", json={"title": "Independent", "independent": True}
        ).json()
        assert manual["record"]["code"] is None
        work = client.post(f"/api/candidates/{manual['id']}/accept").json()
        client.post(scan)
        selected = client.get(f"/api/assets/{asset['id']}").json()
        assert selected["work_id"] == work["id"] and selected["hints"]["code"] is None
        with app.state.runtime.database.session() as session:
            repo = Repository(session)
            assert not repo.find_work_by_code("ABC-123A") and not repo.find_work_by_code("ABC-123")


def test_delayed_lookup_does_not_replace_revised_identity(tmp_path: Path) -> None:
    database = Database("sqlite:///:memory:")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Revision", root_path=str(tmp_path), recursive=True, organize_template="{code}"
        )
        asset, _ = repo.upsert_asset(
            library_id=library.id,
            path=str(tmp_path / "film.mp4"),
            size=1,
            hints=_hints("ABC-123"),
            duration_seconds=None,
            oshash=None,
        )
        revision = asset.updated_at.replace(tzinfo=None).isoformat()
        repo.update_asset_hints(asset, _hints("ABC-123A"))
        service = IdentifyService(repo, ProviderRegistry([]))
        batch = SearchBatch(records=(_record("ABC-123"),), failures=())
        with pytest.raises(ProviderIdentityConflict):
            service.apply_batch(asset.id, batch, expected_revision=revision)
        assert not asset.work_id and asset.hints["code"] == "ABC-123A"
        assert not repo.list_candidates(asset.id)
