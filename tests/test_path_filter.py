from pathlib import Path

import pytest

from shadow_mdc.db.models import Library
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import FileOperation
from shadow_mdc.enums import OperationKind
from shadow_mdc.media.organizer import plan_move_cleanup
from shadow_mdc.services.path_filter import (
    FilterWords,
    FilterWordsStore,
    MediaPathFilter,
    default_filter_words,
)
from shadow_mdc.services.scanner import Scanner


def test_media_path_filter_matches_compact_chinese_and_ascii_tokens(tmp_path: Path) -> None:
    root = tmp_path / "library"
    path_filter = MediaPathFilter(("社 區 最 新 情 報", "sample"))

    chinese = path_filter.match(root / "广告" / "社區最新情報-01.mp4", root)
    numbered_sample = path_filter.match(root / "sample01.mkv", root)

    assert chinese is not None
    assert chinese.word == "社 區 最 新 情 報"
    assert numbered_sample is not None
    assert path_filter.match(root / "Example-001.mp4", root) is None


def test_filter_words_store_uses_defaults_and_saves_clean_lines(tmp_path: Path) -> None:
    path = tmp_path / "data" / "filter-words.txt"
    store = FilterWordsStore(path)

    assert store.load().words == default_filter_words()

    saved = store.save(FilterWords(words=(" sample ", "sample", "广告文案")))

    assert saved.words == ("sample", "广告文案")
    assert path.read_text(encoding="utf-8") == "sample\n广告文案\n"
    assert store.load() == saved


def test_scanner_counts_filtered_media_separately_from_skipped_files(tmp_path: Path) -> None:
    root = tmp_path / "library"
    junk_folder = root / "社區最新情報"
    junk_folder.mkdir(parents=True)
    (junk_folder / "001.mp4").write_bytes(b"junk")
    (root / "trailer.mp4").write_bytes(b"junk")
    (root / "Example-001.mp4").write_bytes(b"movie")
    (root / "SSIS-123.mkv").write_bytes(b"movie")
    (root / "poster.jpg").write_bytes(b"image")

    database = Database(f"sqlite:///{tmp_path / 'test.db'}")
    database.initialize()
    with database.session() as session:
        repository = Repository(session)
        library = repository.create_library(
            name="Filtered",
            root_path=str(root),
            recursive=True,
            organize_template="{code_or_title}.{ext}",
        )

        result = Scanner(
            repository,
            path_filter=MediaPathFilter(default_filter_words()),
        ).scan(library)
        assets = repository.list_assets()

    assert result.discovered == 2
    assert result.filtered == 2
    assert result.skipped == 1
    assert {Path(asset.path).name for asset in assets} == {"Example-001.mp4", "SSIS-123.mkv"}


def test_indexed_rules_preserve_priority_across_paths_and_numbered_suffixes(tmp_path: Path) -> None:
    path = tmp_path / "预 告" / "demo" / "ＳＡＭＰＬＥ123.mp4"  # noqa: RUF001 - NFKC input
    for words in [
        ("sample1", "sample123", "demo", "预告"),
        ("预告", "sample", "demo"),
        ("demo", "sample12", "预告"),
        ("sample123", "sample1", "sample"),
    ]:
        matched = MediaPathFilter(words).match(path, tmp_path)
        assert matched and matched.word == words[0]
    assert MediaPathFilter(("sample", "sample1")).match(tmp_path / "sample12a.mp4", tmp_path) is None


@pytest.mark.parametrize("marker", [".nomedia", ".ignore", ".tmmignore"])
@pytest.mark.parametrize("at_root", [False, True])
def test_move_cleanup_respects_exclusion_markers(tmp_path: Path, marker: str, at_root: bool) -> None:
    root = tmp_path / "library"
    folder = root / "group"
    private = folder / "private"
    extras = folder / "Extras"
    for path in (private, extras):
        path.mkdir(parents=True)
        (path / "sample01.mp4").touch()
    (root if at_root else private).joinpath(marker).touch()
    source = folder / "main.mp4"
    source.touch()
    junk = folder / "sample.mp4"
    junk.touch()
    move = FileOperation(kind=OperationKind.MOVE, source=str(source), destination=str(tmp_path / source.name))
    plan = plan_move_cleanup(Library(root_path=str(root)), [move], MediaPathFilter(["sample"]))
    # Protected content prevents the group itself from being considered empty.
    assert not plan
    assert junk.exists()


def test_incremental_rescan_preserves_manual_ignore_across_a_filter_change(tmp_path: Path) -> None:
    source = tmp_path / "demo.strm"
    source.write_text("https://example.com/video.mp4")
    database = Database(f"sqlite:///{tmp_path / 'test.db'}")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="Fixture",
            root_path=str(tmp_path),
            recursive=True,
            organize_template="{title}",
        )
        Scanner(repo).scan(library)
        asset = repo.list_assets()[0]
        repo.ignore_asset(asset.id, "user-junk")
        Scanner(repo, path_filter=MediaPathFilter(["demo"])).scan(library, only_new=True)
        Scanner(repo).scan(library, only_new=True)
        assert asset.error == "user-junk"
        assert not repo.list_assets()
