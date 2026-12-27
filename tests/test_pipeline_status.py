"""Pipeline status snapshot (offline → strm → nfo → emby)."""

from __future__ import annotations

from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from shadow_mdc.services import pipeline_status
from shadow_mdc.services.media_server import MediaServerSettings
from shadow_mdc.services.pan import PanSettings, RemoteVideo
from shadow_mdc.services.pipeline_status import _scan_export_tree, build_pipeline_status
from shadow_mdc.services.strm_export import export_work


def _video(fid: str, name: str) -> RemoteVideo:
    return RemoteVideo(file_id=fid, name=name, pick_code=f"pc{fid}", relative_path=name, size=1000)


def test_build_pipeline_status_counts_export_and_emby_needs(tmp_path: Path) -> None:
    root = tmp_path / "strm"
    settings = PanSettings(
        strm_enabled=True,
        strm_output_root=str(root),
        strm_mode="relay",
        strm_public_base_url="http://nas.lan:8700",
        pan_backend="openlist",
        openlist_base_url="http://ol:5244",
        openlist_offline_path="/115/dl",
    )
    export_work(settings=settings, code="PIPE-1", videos=[_video("1", "a.mp4")])

    pan = MagicMock()
    pan.config_store.load.return_value = settings
    pan.status.return_value = {
        "backend": "openlist",
        "connected": True,
        "offline_ready": True,
        "offline_target": "/115/dl",
        "reason": "ok",
    }

    poller = MagicMock()
    poller.maintenance = SimpleNamespace(
        running=None,
        last_reconcile_at=None,
        last_reconcile={},
        last_rewrite_at=None,
        last_rematerialize_at=None,
    )
    poller.notifier = SimpleNamespace(pending={}, last_result=None)

    repo = MagicMock()
    repo._session = MagicMock()
    repo._session.execute.return_value.all.return_value = [("running", 2), ("done", 5), ("failed", 1)]
    repo.list_pan_offline_tasks.return_value = []

    media = MediaServerSettings(enabled=True, kind="emby", base_url=None, api_key=None)
    snap = build_pipeline_status(
        pan=pan, poller=poller, repo=repo, media_settings=media, subscription_status=None
    )
    assert snap["stages"]["offline"]["counts"]["running"] == 2
    assert snap["stages"]["offline"]["counts"]["done"] == 5
    assert snap["stages"]["strm"]["export_dirs"] == 1
    assert snap["stages"]["strm"]["with_strm"] == 1
    assert snap["stages"]["emby"]["notify_enabled"] is True
    assert snap["stages"]["emby"]["ready"] is False
    assert any("api_key" in item for item in snap["stages"]["emby"]["needs"])
    assert snap["stages"]["offline"]["auto_export_on_complete"] is True


def test_exact_export_cap_is_not_truncated(tmp_path: Path) -> None:
    def add(name: str) -> None:
        path = tmp_path / name
        path.mkdir()
        (path / ".shadow-strm.json").write_text("{}")
        (path / "movie.strm").write_text("test")

    with patch("shadow_mdc.services.pipeline_status._EXPORT_SAMPLE_CAP", 1):
        add("first")
        assert not _scan_export_tree(tmp_path)["truncated"]
        add("second")
        assert _scan_export_tree(tmp_path)["truncated"]


def test_slow_scan_stops_at_directory_boundary(tmp_path: Path) -> None:
    (tmp_path / ".shadow-strm.json").write_text("{}")
    (tmp_path / "one.strm").touch()
    (tmp_path / "two.strm").touch()
    (tmp_path / "meta.nfo").touch()
    child = tmp_path / "more"
    child.mkdir()
    (child / "other.strm").touch()
    with patch("shadow_mdc.services.pipeline_status.time.monotonic", side_effect=[0.0, 10.0]):
        partial = _scan_export_tree(tmp_path)
    assert partial["truncated"]
    assert partial["with_nfo"] == partial["with_strm"] == partial["export_dirs"] == 1
    assert partial["orphan_strm_files"] == partial["missing_nfo"] == 0
    complete = _scan_export_tree(tmp_path)
    assert complete["orphan_strm_files"] == 1
    assert not complete["truncated"]


def test_unreadable_root_cannot_report_complete_empty_library(tmp_path: Path) -> None:
    assert _scan_export_tree(tmp_path / "unmounted")["truncated"]
    assert not _scan_export_tree(None)["truncated"]


def test_directory_scan_returns_pending_and_coalesces_slow_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = Event()
    finished = Event()
    calls = []

    def slow(root: Path | None) -> dict[str, Any]:
        if root is None:
            return _scan_export_tree(None)
        calls.append(root)
        assert release.wait(5)
        finished.set()
        return {"root": root}

    monkeypatch.setattr(pipeline_status, "_scan", None)
    monkeypatch.setattr(pipeline_status, "_scan_export_tree", slow)
    read = pipeline_status._cached_export_tree
    try:
        assert read(tmp_path, 1)["pending"]
        assert read(tmp_path, 1)["pending"]
        assert read(tmp_path / "changed", 2)["pending"]
    finally:
        release.set()
    assert finished.wait(5)
    assert read(tmp_path, 1) == {"root": tmp_path}
    assert calls == [tmp_path]
    assert read(tmp_path / "changed", 2) == {"root": tmp_path / "changed"}
