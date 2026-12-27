from pathlib import Path
from unittest.mock import patch

import pytest

from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import IdentityHints, MediaTechnicalInfo, ProviderRecord
from shadow_mdc.enums import ContentFamily, MediaCategory, QueryMode
from shadow_mdc.media.strm import read_strm_locator, redact_media_locator
from shadow_mdc.services import scanner as scanner_module
from shadow_mdc.services.alias_store import default_alias_rules
from shadow_mdc.services.non_jav_actor_catalog import parse_non_jav_actor_text
from shadow_mdc.services.path_filter import MediaPathFilter
from shadow_mdc.services.scanner import Scanner


@pytest.mark.parametrize(
    ("content", "encoding", "expected"),
    [
        ('"https://media.example/SSIS-123.mp4"\n', "utf-8", "https://media.example/SSIS-123.mp4"),
        ("https://媒体.example/作品.mp4\n", "utf-16", "https://媒体.example/作品.mp4"),
        ("# comment\nhttps://media.example/scene.m3u8\n", "gb18030", "https://media.example/scene.m3u8"),
    ],
)
def test_read_strm_locator_encodings(
    tmp_path: Path,
    content: str,
    encoding: str,
    expected: str,
) -> None:
    path = tmp_path / "item.strm"
    path.write_bytes(content.encode(encoding))

    assert read_strm_locator(path) == expected


def test_read_strm_locator_resolves_relative_target(tmp_path: Path) -> None:
    path = tmp_path / "item.strm"
    path.write_text("../remote/movie.mp4\n", encoding="utf-8")

    assert read_strm_locator(path) == str((tmp_path / "../remote/movie.mp4").resolve())


def test_redact_media_locator_removes_credentials_and_tokens() -> None:
    locator = "https://user:password@media.example:8443/path/movie.mp4?token=secret#part"

    assert redact_media_locator(locator) == "https://media.example:8443/path/movie.mp4"


@pytest.mark.parametrize("content", ["", "# only a comment\n", "javascript:alert(1)\n"])
def test_read_strm_locator_rejects_invalid_content(tmp_path: Path, content: str) -> None:
    path = tmp_path / "invalid.strm"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError):
        read_strm_locator(path)


def test_scanner_indexes_strm_without_opening_remote_media(tmp_path: Path) -> None:
    root = tmp_path / "library"
    folder = root / "小宝探花"
    folder.mkdir(parents=True)
    strm = folder / "001.strm"
    locator = "https://media.example/真实标题.mp4?token=private"
    strm.write_text(locator, encoding="utf-8")
    apple_double = folder / "._001.mp4"
    apple_double.write_bytes(b"\x00\x05\x16\x07")
    wrapper = root / "__MACOSX"
    wrapper.mkdir()
    (wrapper / "ignored.strm").write_text(locator, encoding="utf-8")

    database = Database(f"sqlite:///{tmp_path / 'test.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="STRM",
            root_path=str(root),
            recursive=True,
            organize_template="{series}/{code_or_title}.{ext}",
        )

        historical, _ = repository.upsert_asset(
            library_id=library.id,
            path=str(apple_double),
            size=4,
            duration_seconds=None,
            oshash=None,
            hints=IdentityHints(term="001", mode=QueryMode.TEXT),
        )
        result = Scanner(repository, default_alias_rules()).scan(library)
        assets = repository.list_assets()
        assert historical.state == "ignored"

    assert result.discovered == 1
    assert result.errors == ()
    assert len(assets) == 1
    assert apple_double.is_file()
    hints = IdentityHints.model_validate(assets[0].hints)
    assert hints.mode is QueryMode.TEXT
    assert hints.title == "真实标题"
    assert hints.family is ContentFamily.CHINESE
    assert hints.series == "小宝探花"
    assert hints.media_locator == "https://media.example/真实标题.mp4"
    assert assets[0].duration_seconds is None
    assert assets[0].oshash is None


def test_scanner_uses_parent_for_generic_no_code_filename(tmp_path: Path) -> None:
    root = tmp_path / "library"
    folder = root / "杏吧原创" / "自定义系列"
    folder.mkdir(parents=True)
    (folder / "01.mp4").write_bytes(b"fixture")

    database = Database(f"sqlite:///{tmp_path / 'test.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="No code",
            root_path=str(root),
            recursive=True,
            organize_template="{studio}/{code_or_title}.{ext}",
        )

        result = Scanner(repository, default_alias_rules()).scan(library)
        hints = IdentityHints.model_validate(repository.list_assets()[0].hints)

    assert result.discovered == 1
    assert hints.mode is QueryMode.TEXT
    assert hints.title == "自定义系列"
    assert hints.studio == "杏吧传媒"
    assert hints.family is ContentFamily.CHINESE


def test_scanner_auto_catalogs_numbered_files_in_known_non_jav_actor_directory(
    tmp_path: Path,
) -> None:
    root = tmp_path / "library"
    folder = root / "Europe" / "Abella Danger"
    folder.mkdir(parents=True)
    (folder / "1.mp4").write_bytes(b"fixture")
    catalog = parse_non_jav_actor_text(
        "**欧美热门女优**\nAbella Danger,Abella Danger",
        source="fixture.txt",
    )

    database = Database(f"sqlite:///{tmp_path / 'known-actor.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="Known actor",
            root_path=str(root),
            recursive=True,
            organize_template="{actor}/{code_or_title}.{ext}",
        )
        result = Scanner(
            repository,
            default_alias_rules(),
            non_jav_actor_catalog=catalog,
        ).scan(library)
        assets = repository.list_assets()
        work = repository.get_work(assets[0].work_id or "")

    assert result.queued == 0
    assert result.identified == 1
    assert work is not None
    assert work.title == "Abella Danger_1"
    assert work.actors == ["Abella Danger"]
    assert work.category == MediaCategory.EUROPE.value


def test_bad_strm_is_reported_without_stopping_scan(tmp_path: Path) -> None:
    root = tmp_path / "library"
    root.mkdir()
    (root / "empty.strm").write_text("", encoding="utf-8")
    (root / "SSIS-123.mp4").write_bytes(b"fixture")

    database = Database(f"sqlite:///{tmp_path / 'test.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="Mixed",
            root_path=str(root),
            recursive=True,
            organize_template="{code_or_title}.{ext}",
        )

        result = Scanner(repository).scan(library)

    assert result.discovered == 1
    assert len(result.errors) == 1
    assert "empty.strm" in result.errors[0]


def test_unchanged_video_reuses_probe_and_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    (root / "SSIS-123.mp4").write_bytes(b"fixture")
    probes = 0
    hashes = 0

    def probe(path: Path) -> MediaTechnicalInfo:
        nonlocal probes
        probes += 1
        return MediaTechnicalInfo(duration_seconds=123.0)

    def oshash(path: Path) -> str:
        nonlocal hashes
        hashes += 1
        return "0123456789abcdef"

    monkeypatch.setattr(scanner_module, "probe_media_info", probe)
    monkeypatch.setattr(scanner_module, "compute_oshash", oshash)
    database = Database(f"sqlite:///{tmp_path / 'reuse.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="Reuse",
            root_path=str(root),
            recursive=True,
            organize_template="{code_or_title}.{ext}",
        )
        Scanner(repository).scan(library)
        Scanner(repository).scan(library)

    assert probes == 1
    assert hashes == 1


def test_scanner_reuses_saved_work_and_only_refreshes_file_quality(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    source = root / "SONE-118.mp4"
    source.write_bytes(b"first-quality")
    qualities = iter(
        (
            MediaTechnicalInfo(width=1920, height=1080, quality_label="1080p"),
            MediaTechnicalInfo(width=3840, height=2160, quality_label="4K"),
        )
    )
    monkeypatch.setattr(scanner_module, "probe_media_info", lambda path: next(qualities))
    monkeypatch.setattr(scanner_module, "compute_oshash", lambda path: None)

    database = Database(f"sqlite:///{tmp_path / 'reuse-work.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="Japan",
            root_path=str(root),
            category=MediaCategory.JAPAN,
            recursive=True,
            organize_template="{code_or_title}.{ext}",
        )
        work = repository.upsert_provider_record(
            ProviderRecord(
                provider="fixture",
                external_id="sone-118",
                code="SONE-118",
                title="Saved stable title",
                family=ContentFamily.JAV,
            ),
            overwrite=True,
        )

        first = Scanner(repository).scan(library)
        source.write_bytes(b"second-quality-is-larger")
        second = Scanner(repository).scan(library)
        asset = repository.list_assets()[0]
        media_info = MediaTechnicalInfo.model_validate(asset.media_info)

    assert first.identified == 1
    assert second.identified == 1
    assert asset.work_id == work.id
    assert asset.state == "identified"
    assert media_info.quality_label == "4K"
    assert work.title == "Saved stable title"


def test_scanner_ignores_metadata_and_recycle_directories(tmp_path: Path) -> None:
    root = tmp_path / "library"
    (root / ".actors").mkdir(parents=True)
    (root / "#recycle").mkdir()
    (root / ".actors" / "SSIS-001.mp4").write_bytes(b"ignored")
    (root / "#recycle" / "SSIS-002.mp4").write_bytes(b"ignored")
    (root / "SSIS-003.mp4").write_bytes(b"kept")
    database = Database(f"sqlite:///{tmp_path / 'ignore-dirs.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="Ignored dirs",
            root_path=str(root),
            recursive=True,
            organize_template="{code_or_title}.{ext}",
        )
        result = Scanner(repository).scan(library)

    assert result.discovered == 1


def test_incremental_scan_batches_unchanged_assets(tmp_path: Path) -> None:
    folder = tmp_path / "library"
    folder.mkdir()
    for index in range(52):
        (folder / f"SSIS-{100 + index}.strm").write_text("https://example.com/video")
    database = Database(f"sqlite:///{tmp_path / 'library.db'}")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="test",
            root_path=str(folder),
            recursive=True,
            organize_template="{title}",
        )
        scanner = Scanner(repo)
        assert scanner.scan(library).discovered == 52
        with (
            patch.object(repo, "get_asset_by_path", side_effect=AssertionError("per-file query")),
            patch.object(scanner, "_probe_asset", side_effect=AssertionError("unexpected media probe")),
            patch.object(repo, "scan_assets_by_path", wraps=repo.scan_assets_by_path) as batches,
        ):
            result = scanner.scan(library, only_new=True, release_writes=repo.commit)
            assert not result.errors and result.skipped == 52 and batches.call_count == 3
        (folder / "SSIS-125.strm").write_text("https://example.com/changed-video")
        (folder / "SSIS-199.strm").write_text("https://example.com/new-video")
        result = scanner.scan(library, only_new=True, release_writes=repo.commit)
        assert result.updated == result.discovered == 1 and result.skipped == 51 and not result.errors


def test_scan_batches_media_only_and_checks_each_filter_once(tmp_path: Path) -> None:
    folder = tmp_path / "library"
    folder.mkdir()
    for index in range(30):
        (folder / f"Film-{index}.strm").write_text("https://example.com/video")
        (folder / f"Film-{index}.txt").touch()
        (folder / f"Film-{index}.jpg").touch()
    (folder / "trailer.strm").touch()
    database = Database(f"sqlite:///{tmp_path / 'library.db'}")
    database.initialize()
    progress: list[dict[str, object]] = []
    filters = MediaPathFilter(["trailer"])
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="test",
            root_path=str(folder),
            recursive=True,
            organize_template="{title}",
        )
        scanner = Scanner(repo, path_filter=filters)
        with (
            patch.object(filters, "match", wraps=filters.match) as match,
            patch.object(repo, "scan_assets_by_path", wraps=repo.scan_assets_by_path) as batches,
            patch.object(repo, "get_asset_by_path", side_effect=AssertionError("redundant asset lookup")),
        ):
            result = scanner.scan(
                library,
                only_new=True,
                release_writes=repo.commit,
                progress=progress.append,
                completed=lambda path: path.name == "Film-1.strm",
            )
        assert not result.errors and result.discovered == 29 and result.filtered == 1
        assert result.skipped == 61 and match.call_count == 30
        requested = [item for call in batches.call_args_list for item in call.args[0]]
        assert batches.call_count == 2 and len(requested) == 29
        expected = {f"Film-{index}.strm" for index in range(30)} - {"Film-1.strm"}
        assert {item.name for item in requested} == expected
        assert progress[-1] == {"progress_current": 91, "progress_total": 91, "phase": "scan"}
