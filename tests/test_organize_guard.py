"""Offline regression coverage for planned writes and guarded organize undo."""

import errno
import os
import shutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.enums import NfoPolicy, OutputMode
from shadow_mdc.media import atomicfile
from shadow_mdc.media.atomicfile import move_new, publish_new
from shadow_mdc.media.organize_journal import JournalEntry, OrganizeJournal, undo_entries
from shadow_mdc.media.organizer import Organizer
from shadow_mdc.services.scanner import Scanner


@pytest.fixture
def organize_template() -> str:
    return "{code_or_title}.{ext}"


@pytest.fixture
def organize(
    tmp_path: Path,
    organize_template: str,
) -> Iterator[Callable[[OrganizeJournal, OutputMode], None]]:
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (source / "ABC-123.strm").write_text("https://example.com/video.mp4", encoding="utf-8")
    database = Database(f"sqlite:///{tmp_path / 'organize.db'}")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="test",
            root_path=str(source),
            recursive=True,
            organize_template=organize_template,
        )
        assert Scanner(repo).scan(library).queued == 1
        asset = repo.list_assets()[0]
        work = repo.accept_candidate(repo.list_candidates(asset.id)[0].id)
        organizer = Organizer(repo)

        def execute(journal: OrganizeJournal, mode: OutputMode) -> None:
            plan = organizer.plan(
                asset=asset,
                work=work,
                library=library,
                mode=mode,
                target_root=str(target),
            )
            organizer.execute(
                asset=asset,
                work=work,
                library=library,
                identities=[],
                mode=mode,
                target_root=str(target),
                token=plan.token,
                nfo_policy=NfoPolicy.REPLACE,
                journal=journal,
            )

        yield execute


def _saved_entries(journal: OrganizeJournal) -> list[JournalEntry]:
    return [JournalEntry.model_validate(row) for row in journal.dump()]


@pytest.mark.parametrize("organize_template", ["movie.nfo", "Movie.NFO"])
def test_media_named_like_nfo_is_rejected_before_move(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    journal = OrganizeJournal()
    with pytest.raises(FileExistsError):
        organize(journal, OutputMode.MOVE)
    assert not journal.entries
    assert (tmp_path / "source" / "ABC-123.strm").is_file()
    assert not list((tmp_path / "target").iterdir())


def test_nfo_symlink_cannot_redirect_a_write_into_the_media(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    source = tmp_path / "source" / "ABC-123.strm"
    before = source.read_bytes()
    source.with_name("movie.nfo").symlink_to(source.name)
    with pytest.raises(ValueError, match="NFO"):
        organize(OrganizeJournal(), OutputMode.SIDECAR)
    assert source.read_bytes() == before


@pytest.mark.parametrize("existing", [True, False])
def test_undo_keeps_same_size_manual_nfo_edits(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
    existing: bool,
) -> None:
    nfo = tmp_path / "source" / "movie.nfo"
    if existing:
        nfo.write_bytes(b"previous")
    journal = OrganizeJournal()
    organize(journal, OutputMode.SIDECAR)
    stamp = nfo.stat().st_mtime_ns
    edited = nfo.read_bytes().replace(b"ABC-123", b"XYZ-567")
    assert edited != nfo.read_bytes()
    nfo.write_bytes(edited)
    os.utime(nfo, ns=(stamp, stamp))
    for dry_run in [True, False]:
        report = undo_entries(_saved_entries(journal), dry_run=dry_run)
        assert report.skipped == 1 and report.done == report.errors == 0
        assert nfo.read_bytes() == edited


def test_undo_preserves_nfo_link_and_exact_original_bytes(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    real = tmp_path / "source" / "notes.xml"
    backup = b"\xef\xbb\xbf<movie>\r\n</movie>\r\n"
    real.write_bytes(backup)
    link = real.with_name("movie.nfo")
    link.symlink_to(real.name)
    journal = OrganizeJournal()
    organize(journal, OutputMode.SIDECAR)
    assert real.read_bytes() != backup
    assert undo_entries(_saved_entries(journal), dry_run=False).done == 1
    assert link.is_symlink() and real.read_bytes() == backup


@pytest.mark.parametrize("invalid", [b"\xff", b"x" * (512 * 1024 + 1)], ids=["encoding", "size"])
def test_unrecoverable_nfo_blocks_before_media_move(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
    invalid: bytes,
) -> None:
    nfo = tmp_path / "target" / "movie.nfo"
    nfo.write_bytes(invalid)
    journal = OrganizeJournal()
    with pytest.raises(ValueError, match="backup"):
        organize(journal, OutputMode.MOVE)
    assert not journal.entries
    assert nfo.read_bytes() == invalid
    assert (tmp_path / "source" / "ABC-123.strm").exists()


def test_failed_nfo_write_leaves_only_completed_moves_for_undo(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    nfo = tmp_path / "target" / "movie.nfo"
    nfo.write_bytes(b"before")
    journal = OrganizeJournal()
    with (
        patch("shadow_mdc.media.organizer.write_nfo", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        organize(journal, OutputMode.MOVE)
    assert nfo.read_bytes() == b"before"
    nfo.write_bytes(b"changed later")
    report = undo_entries(_saved_entries(journal), dry_run=False)
    assert report.done == 1 and len(report.steps) == 1
    assert nfo.read_bytes() == b"changed later"
    assert (tmp_path / "source" / "ABC-123.strm").is_file()


def test_undo_refuses_changed_files_and_retargeted_link(tmp_path: Path) -> None:
    journal = OrganizeJournal(trash_dir=tmp_path / "trash")
    created, moved, junk, link = [tmp_path / name for name in ("art.jpg", "x.strm", "junk", "link")]
    for path in (created, moved, junk):
        path.write_bytes(b"first")
    link.symlink_to(created)
    journal.created(created, detail="artwork:poster")
    journal.moved(tmp_path / "old.strm", moved, asset_id="a", detail="media")
    assert journal.trash(junk)
    journal.created(link, detail="media")
    link.unlink()
    link.symlink_to(moved)
    for path in (created, moved, next((tmp_path / "trash").iterdir())):
        path.write_bytes(b"other")
    report = undo_entries(_saved_entries(journal), dry_run=False)
    assert report.skipped == 4 and report.done == report.errors == 0
    assert not report.restored_assets
    assert link.is_symlink() and moved.read_bytes() == created.read_bytes() == b"other"


def test_shared_nfo_has_one_undo_step_and_skips_identical_writes(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    nfo = tmp_path / "source" / "movie.nfo"
    nfo.write_bytes(b"original")
    journal = OrganizeJournal()
    with patch("shadow_mdc.media.organizer.build_nfo", side_effect=["first", "second", "second"]):
        organize(journal, OutputMode.SIDECAR)
        organize(journal, OutputMode.SIDECAR)
        with patch("shadow_mdc.media.organizer.write_nfo") as write:
            organize(journal, OutputMode.SIDECAR)
            write.assert_not_called()
    assert len(journal.entries) == 1
    assert undo_entries(_saved_entries(journal), dry_run=True).done == 1
    assert nfo.read_bytes() == b"second"
    assert undo_entries(_saved_entries(journal), dry_run=False).done == 1
    assert nfo.read_bytes() == b"original"


def test_nfo_edited_during_media_copy_is_never_overwritten(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    nfo = tmp_path / "target" / "movie.nfo"
    nfo.write_bytes(b"before")
    journal = OrganizeJournal()
    copy = shutil.copy2

    def edit_during_copy(source: Path, target: Path) -> None:
        copy(source, target)
        nfo.write_bytes(b"manual")

    with (
        patch("shadow_mdc.media.atomicfile.shutil.copy2", side_effect=edit_during_copy),
        pytest.raises(ValueError, match="NFO changed"),
    ):
        organize(journal, OutputMode.COPY)
    assert undo_entries(_saved_entries(journal), dry_run=False).done == 1
    assert nfo.read_bytes() == b"manual"
    assert not (nfo.parent / "ABC-123.strm").exists()


def test_large_media_undo_detects_replacement_without_reading_contents(tmp_path: Path) -> None:
    media = tmp_path / "video.mp4"
    replacement = tmp_path / "replacement.mp4"
    with media.open("wb") as stream:
        stream.truncate(4 * 1024 * 1024)
    shutil.copy2(media, replacement)
    journal = OrganizeJournal()
    with patch.object(Path, "open", side_effect=AssertionError("media payload read")):
        journal.created(media, detail="media")
        assert undo_entries(_saved_entries(journal), dry_run=True).done == 1
        replacement.replace(media)
        assert undo_entries(_saved_entries(journal), dry_run=False).skipped == 1
    assert media.exists()


def test_copy_never_replaces_file_created_during_transfer(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    destination = tmp_path / "target" / "ABC-123.strm"
    journal = OrganizeJournal()
    copy = shutil.copy2

    def concurrent_copy(source: Path, temporary: Path) -> None:
        copy(source, temporary)
        destination.write_bytes(b"other transfer")

    with (
        patch("shadow_mdc.media.atomicfile.shutil.copy2", side_effect=concurrent_copy),
        pytest.raises(FileExistsError),
    ):
        organize(journal, OutputMode.COPY)
    assert destination.read_bytes() == b"other transfer"
    assert list(destination.parent.iterdir()) == [destination]
    assert not journal.entries


def test_partial_copy_leaves_no_target_or_undo_entry(
    tmp_path: Path,
    organize: Callable[[OrganizeJournal, OutputMode], None],
) -> None:
    journal = OrganizeJournal()

    def fail_copy(source: Path, temporary: Path) -> None:
        temporary.write_bytes(source.read_bytes()[:5])
        raise OSError("disk full")

    with (
        patch("shadow_mdc.media.atomicfile.shutil.copy2", side_effect=fail_copy),
        pytest.raises(OSError, match="disk full"),
    ):
        organize(journal, OutputMode.COPY)
    assert not list((tmp_path / "target").iterdir())
    assert not journal.entries


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX exclusive rename fallback")
def test_publish_new_without_hardlink_support(tmp_path: Path) -> None:
    temporary = tmp_path / "copy.part"
    destination = tmp_path / "video.mp4"
    temporary.write_bytes(b"complete")
    with patch("shadow_mdc.media.atomicfile.os.link", side_effect=OSError(errno.EOPNOTSUPP, "no links")):
        publish_new(temporary, destination)
        assert not temporary.exists()
        temporary.write_bytes(b"late")
        with pytest.raises(FileExistsError):
            publish_new(temporary, destination)
    assert temporary.read_bytes() == b"late"
    assert destination.read_bytes() == b"complete"


@pytest.mark.parametrize("cross_volume", [False, True])
def test_move_refuses_a_late_file_and_preserves_both_paths(tmp_path: Path, cross_volume: bool) -> None:
    source, target = tmp_path / "original.mp4", tmp_path / "destination.mp4"
    source.write_bytes(b"original")
    target.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        if cross_volume:
            rename = atomicfile._rename_new

            def different_volume(path: Path, destination: Path) -> None:
                if path == source:
                    raise OSError(errno.EXDEV, "volume")
                rename(path, destination)

            with patch("shadow_mdc.media.atomicfile._rename_new", side_effect=different_volume):
                move_new(source, target)
        else:
            move_new(source, target)
    assert source.read_bytes() == b"original" and target.read_bytes() == b"other"
    assert set(tmp_path.iterdir()) == {source, target}


def test_cross_volume_move_rejects_a_changed_source_before_publication(tmp_path: Path) -> None:
    source, target = tmp_path / "original.mp4", tmp_path / "destination.mp4"
    source.write_bytes(b"original")
    copy = shutil.copy2

    def replace_during_copy(path: Path, temporary: Path) -> None:
        copy(path, temporary)
        path.write_bytes(b"new recording")

    with (
        patch("shadow_mdc.media.atomicfile._rename_new", side_effect=OSError(errno.EXDEV, "volume")),
        patch("shadow_mdc.media.atomicfile.shutil.copy2", side_effect=replace_during_copy),
        pytest.raises(OSError, match="changed during copy"),
    ):
        move_new(source, target)
    assert source.read_bytes() == b"new recording"
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("changed", [False, True])
def test_cross_volume_move_rechecks_source_after_publication(tmp_path: Path, changed: bool) -> None:
    source, target = tmp_path / "original.mp4", tmp_path / "destination.mp4"
    source.write_bytes(b"original")
    rename = atomicfile._rename_new

    def different_volume(path: Path, destination: Path) -> None:
        if path == source:
            raise OSError(errno.EXDEV, "volume")
        rename(path, destination)

    def publish(temporary: Path, destination: Path) -> None:
        publish_new(temporary, destination)
        if changed:
            source.write_bytes(b"new recording")

    with (
        patch("shadow_mdc.media.atomicfile._rename_new", side_effect=different_volume),
        patch("shadow_mdc.media.atomicfile.publish_new", side_effect=publish),
    ):
        if changed:
            with pytest.raises(OSError, match="source changed after copy"):
                move_new(source, target)
            assert source.read_bytes() == b"new recording"
        else:
            move_new(source, target)
            assert not source.exists()
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".mdc-*.part"))


def test_undo_never_replaces_a_file_created_after_the_occupancy_check(tmp_path: Path) -> None:
    source, target = tmp_path / "original.mp4", tmp_path / "destination.mp4"
    target.write_bytes(b"organized")
    journal = OrganizeJournal()
    journal.moved(source, target, asset_id="asset", detail="media")

    def race(path: Path, original: Path) -> None:
        original.write_bytes(b"new")
        move_new(path, original)

    with patch("shadow_mdc.media.organize_journal.move_new", side_effect=race):
        result = undo_entries(journal.entries, dry_run=False)
    assert result.skipped == 1 and not result.restored_assets
    assert source.read_bytes() == b"new" and target.read_bytes() == b"organized"
