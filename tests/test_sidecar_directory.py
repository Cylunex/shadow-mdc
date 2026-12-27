from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.media.nfo_import import (
    NfoImporter,
    NfoImportPolicy,
    resolve_sidecar_nfo,
    sibling_artwork_paths,
)
from shadow_mdc.media.parts import SidecarDirectory
from shadow_mdc.services.scanner import Scanner


def test_specific_sidecars_use_the_names_returned_by_the_directory(tmp_path: Path) -> None:
    media = tmp_path / "Café.strm"
    nfo = tmp_path / "CAFE\u0301.NFO"
    poster = tmp_path / "café-Poster.JPG"
    for path in (media, nfo, poster, tmp_path / "movie.nfo", tmp_path / "poster.jpg"):
        path.touch()
    layout = SidecarDirectory.inspect(tmp_path)
    assert resolve_sidecar_nfo(media, layout) == nfo
    assert sibling_artwork_paths(media, layout) == {"poster": poster}


def test_ambiguous_folded_sidecars_do_not_fall_back_to_generic_metadata(tmp_path: Path) -> None:
    media = tmp_path / "Film.strm"
    (tmp_path / "movie.nfo").touch()
    (tmp_path / "poster.jpg").touch()
    # Supply a case-sensitive listing even on a case-insensitive test volume.
    layout = SidecarDirectory.from_names(
        tmp_path,
        [media.name],
        ["FILM.nfo", "film.NFO", "movie.nfo", "Film-Poster.JPG", "film-poster.jpg", "poster.jpg"],
    )
    assert resolve_sidecar_nfo(media, layout) is None
    assert sibling_artwork_paths(media, layout) == {}


def test_flat_scan_only_reads_owned_nfo_and_artwork(tmp_path: Path) -> None:
    folder = tmp_path / "media"
    folder.mkdir()
    for name in ("Film One", "Film Two"):
        (folder / f"{name}.strm").write_text("https://example.com/media", encoding="utf-8")
    generic = folder / "movie.nfo"
    generic.write_text("<movie><title>Incorrect</title><lockdata>true</lockdata></movie>", encoding="utf-8")
    specific = folder / "Film One.nfo"
    specific.write_text("<movie><title>Film One</title></movie>", encoding="utf-8")
    (folder / "poster.jpg").write_bytes(b"generic")
    (folder / "Film One-poster.jpg").write_bytes(b"specific")
    (folder / "fanart.jpg").write_bytes(b"generic fanart")
    database = Database(f"sqlite:///{tmp_path / 'db'}")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        library = repo.create_library(
            name="test", root_path=str(folder), recursive=True, organize_template="{title}"
        )
        scanner = Scanner(repo, artwork_dir=tmp_path / "art")
        with patch.object(SidecarDirectory, "inspect", side_effect=AssertionError("redundant listdir")):
            assert not scanner.scan(library).errors
        (work,) = repo.list_works()
        assert work.title == "Film One" and not work.field_locks
        cached = work.artwork[0]["local_path"]
        assert isinstance(cached, str) and Path(cached).read_bytes() == b"specific"
        assert [image["kind"] for image in work.artwork] == ["poster"]
        assets = {Path(asset.path).stem: asset for asset in repo.list_assets()}
        assert assets["Film One"].work_id == work.id
        assert assets["Film Two"].work_id is None
        specific.unlink()
        for mode in ("trust", "candidate"):
            result = NfoImporter(repo, NfoImportPolicy(mode=mode)).import_library_assets(
                list(assets.values())
            )
            assert result.scanned == 0
        assert not scanner.scan(library).errors
        assert work.title == "Film One" and not work.field_locks
        (folder / "Film Two.strm").unlink()
        stale = assets["Film Two"]
        assert NfoImporter(repo, NfoImportPolicy(mode="trust")).import_library_assets([stale]).scanned == 0
        assert stale.work_id is None


@pytest.mark.parametrize(
    ("names", "shared"),
    [
        (["Film.mp4"], True),
        (["Film-CD1.mkv", "Film-cd2.strm", "Film-cd3.mp4"], True),
        (["日本映画-Part01.mkv", "日本映画-Part02.mp4"], True),
        (["Film-CD1.mp4", "Film-CD3.mkv"], False),
        (["First-CD1.mp4", "Other-CD2.mkv"], False),
        (["Film-CD1.mkv", "Film-CD1.strm"], False),
        (["First.mkv", "First 2.mp4"], False),
    ],
)
def test_directory_sidecars_require_one_work(tmp_path: Path, names: list[str], shared: bool) -> None:
    for name in names:
        (tmp_path / name).touch()
    shared_nfo = tmp_path / "movie.nfo"
    shared_nfo.touch()
    art = tmp_path / "fanart.png"
    art.touch()
    for name in names:
        assert resolve_sidecar_nfo(tmp_path / name) == (shared_nfo if shared else None)
        assert sibling_artwork_paths(tmp_path / name) == ({"fanart": art} if shared else {})


def test_mixed_directory_reserves_generic_name_and_colliding_stems(tmp_path: Path) -> None:
    for name in (
        "Movie.mp4",
        "Film.mkv",
        "Film.strm",
        "Feature.mkv",
        "movie.nfo",
        "Movie.nfo",
        "Film.nfo",
        "Film-poster.jpg",
        "Feature.nfo",
        "Feature-poster.jpg",
    ):
        (tmp_path / name).touch()
    for name in ("Movie.mp4", "Film.mkv", "Film.strm"):
        assert resolve_sidecar_nfo(tmp_path / name) is None
        assert not sibling_artwork_paths(tmp_path / name)
    assert resolve_sidecar_nfo(tmp_path / "Feature.mkv") == tmp_path / "Feature.nfo"
    assert sibling_artwork_paths(tmp_path / "Feature.mkv") == {"poster": tmp_path / "Feature-poster.jpg"}


def test_disconnected_media_link_reserves_its_directory(tmp_path: Path) -> None:
    media = tmp_path / "local.strm"
    media.touch()
    (tmp_path / "movie.nfo").touch()
    link = tmp_path / "other.mkv"
    link.symlink_to(tmp_path / "disconnected")
    assert resolve_sidecar_nfo(media) is None
    link.unlink()
    assert resolve_sidecar_nfo(media) == tmp_path / "movie.nfo"


def test_unreadable_directory_disables_sidecar_claims(tmp_path: Path) -> None:
    media = tmp_path / "Film.mp4"
    media.touch()
    (tmp_path / "Film.nfo").touch()
    (tmp_path / "poster.jpg").touch()
    with patch("os.scandir", side_effect=PermissionError):
        assert resolve_sidecar_nfo(media) is None
        assert not sibling_artwork_paths(media)


def test_media_symlink_cannot_complete_a_letter_volume_group(tmp_path: Path) -> None:
    directory = tmp_path / "TEST-123"
    directory.mkdir()
    media = directory / "A.strm"
    media.touch()
    (directory / "B.mkv").symlink_to(directory / "missing-volume")
    (directory / "movie.nfo").touch()
    layout = SidecarDirectory.inspect(directory)
    assert not layout.shared and layout.volume_code is None
    assert resolve_sidecar_nfo(media, layout) is None


def test_incremental_scan_detects_owned_sidecars_after_database_upgrade(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    for name in ("SSIS-123.strm", "SSIS-999.strm"):
        (media / name).write_text("https://example.com/video", encoding="utf-8")
    database = Database(f"sqlite:///{tmp_path / 'legacy.db'}")
    database.initialize()
    cache = tmp_path / "art"
    with database.session() as session:
        repo = Repository(session)
        initial_library = repo.create_library(
            name="test",
            root_path=str(media),
            recursive=True,
            organize_template="{title}",
        )
        assert Scanner(repo, artwork_dir=cache).scan(initial_library).queued == 2
        library_id = initial_library.id
    with database.engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE media_assets DROP COLUMN sidecar_state")
    database.initialize()
    with database.session() as session:
        repo = Repository(session)
        library = repo.get_library(library_id)
        assert library is not None
        scanner = Scanner(repo, artwork_dir=cache)
        (media / "movie.nfo").write_text("<movie><title>Other</title></movie>", encoding="utf-8")
        Image.new("RGB", (40, 60), "green").save(media / "poster.jpg")
        nfo = media / "SSIS-123.nfo"
        poster = media / "SSIS-123-poster.png"
        with patch.object(scanner, "_probe_asset", side_effect=AssertionError("media re-probed")):
            assert scanner.scan(library, only_new=True, release_writes=repo.commit).updated == 0
            nfo.write_text("<movie><num>SSIS-999</num><title>Conflict</title></movie>", encoding="utf-8")
            Image.new("RGB", (40, 60), "red").save(poster)
            result = scanner.scan(library, only_new=True, release_writes=repo.commit)
            assert len(result.errors) == 1 and "NFO code conflict" in result.errors[0]
            assert result.updated == 0 and not repo.list_works() and not cache.exists()

            nfo.write_text("<movie><num>SSIS-123</num><title>First</title></movie>", encoding="utf-8")
            result = scanner.scan(library, only_new=True, release_writes=repo.commit)
            assert (result.discovered, result.updated, result.identified, result.queued, result.errors) == (
                0,
                1,
                1,
                0,
                (),
            )
            (work,) = repo.list_works()
            assert work.title == "First"
            cached = cache / work.id / "poster.png"
            thumb = cache / work.id / "thumb.jpg"
            assert cached.read_bytes() == poster.read_bytes()
            first_thumb = thumb.read_bytes()
            unchanged = scanner.scan(library, only_new=True, release_writes=repo.commit)
            assert unchanged.updated == 0 and not unchanged.errors

            poster.write_bytes(b"partial image")
            failed = scanner.scan(library, only_new=True, release_writes=repo.commit)
            assert failed.updated == 0 and "invalid replacement image" in failed.errors[0]
            assert thumb.read_bytes() == first_thumb and cached.read_bytes() != poster.read_bytes()
            assert not list(cached.parent.glob(".sidecar-*"))

            # Old scanner records had only these three fields.
            work.artwork = [{key: work.artwork[0][key] for key in ("url", "kind", "local_path")}]
            repo.update_work_fields(work, title="My edit")
            nfo.write_text(
                "<movie><title>External</title><studio>New studio</studio><lockdata>true</lockdata></movie>",
                encoding="utf-8",
            )
            Image.new("RGB", (40, 60), "blue").save(poster)
            assert scanner.scan(library, only_new=True, release_writes=repo.commit).updated == 1
            assert work.title == "My edit" and work.studio == "New studio"
            assert cached.read_bytes() == poster.read_bytes() and thumb.read_bytes() != first_thumb
            assert len(work.artwork) == 1
            assert scanner.scan(library, only_new=True, release_writes=repo.commit).updated == 0

            poster.unlink()
            poster = poster.with_suffix(".jpg")
            Image.new("RGB", (40, 60), "purple").save(poster)
            result = scanner.scan(library, only_new=True, release_writes=repo.commit)
            assert result.updated == 1 and not result.errors and not cached.exists()
            cached = cached.with_suffix(".jpg")
            assert work.artwork[0]["local_path"] == str(cached) and cached.read_bytes() == poster.read_bytes()

            repo.prefer_work_poster(work, artwork_index=0, artwork_root=cache)
            preferred = cached.read_bytes()
            Image.new("RGB", (40, 60), "yellow").save(poster)
            assert not scanner.scan(library, only_new=True, release_writes=repo.commit).errors
            assert work.artwork[0]["preferred"] is True and cached.read_bytes() == preferred
            other = repo.get_asset_by_path(str(media / "SSIS-999.strm"))
            assert other is not None and other.work_id is None
