"""End-to-end pan pipeline snapshot: offline → STRM → NFO → Emby.

Borrowed from TgtoDrive's "整理历史看板" idea (status visibility across stages),
implemented against OpenList + shadow-mdc — no product switch.
"""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from sqlalchemy import func, select

from ..db.models import PanOfflineTask
from ..db.repository import Repository
from .media_server import MediaServerSettings
from .pan import PanService
from .pan_poller import PanOfflinePoller
from .strm_export import SIDECAR_NAME, export_revision, strm_config_problems
from .subscription_watch import SubscriptionWatchStatus

# Cap filesystem walks so the status endpoint stays cheap on large libraries.
_EXPORT_SAMPLE_CAP = 500
_EXPORT_SCAN_SECONDS = 2.0


def _count_offline_by_status(repo: Repository) -> dict[str, int]:
    rows = repo._session.execute(
        select(PanOfflineTask.status, func.count()).group_by(PanOfflineTask.status)
    ).all()
    return {str(status): int(count) for status, count in rows}


def _scan_export_tree(root: Path | None) -> dict[str, Any]:
    """Summarise managed export folders (sidecar-backed) and orphan .strm files."""

    empty: dict[str, Any] = {
        "export_dirs": 0,
        "with_strm": 0,
        "with_nfo": 0,
        "missing_nfo": 0,
        "orphan_strm_files": 0,
        "sampled": False,
        "truncated": False,
    }
    if not root:
        return empty
    deadline = time.monotonic() + _EXPORT_SCAN_SECONDS
    export_dirs = 0
    with_strm = 0
    with_nfo = 0
    missing_nfo = 0
    orphan_strm = 0
    scanned_strm = 0
    truncated = False

    def mark_partial(_error: OSError) -> None:
        nonlocal truncated
        truncated = True

    # One listing per directory. Even a stat per STRM can stall a busy NAS.
    # Keep the directory and its NFO in the same sample, including at the cap.
    for _, _, files in root.walk(on_error=mark_partial):
        managed = SIDECAR_NAME in files
        count = sum(name.endswith(".strm") for name in files)
        if (managed and export_dirs >= _EXPORT_SAMPLE_CAP) or (scanned_strm + count > _EXPORT_SAMPLE_CAP * 4):
            truncated = True
            break
        scanned_strm += count
        if managed:
            export_dirs += 1
            with_strm += int(count > 0)
            if any(name.endswith(".nfo") for name in files):
                with_nfo += 1
            elif count:
                missing_nfo += 1
        else:
            orphan_strm += count
        if time.monotonic() >= deadline:
            truncated = True
            break
    return {
        "export_dirs": export_dirs,
        "with_strm": with_strm,
        "with_nfo": with_nfo,
        "missing_nfo": missing_nfo,
        "orphan_strm_files": orphan_strm,
        "sampled": True,
        "truncated": truncated,
    }


@dataclass(slots=True)
class _ExportScan:
    root: Path
    revision: int
    started: float
    future: Future[dict[str, Any]]


_scan_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mdc-strm-sample")
_scan_lock = Lock()
_scan: _ExportScan | None = None


def _cached_export_tree(root: Path | None, revision: int) -> dict[str, Any]:
    # A single NAS directory listing can exceed the entire scan budget.
    # Never queue more work behind a blocked mount, or label a previous
    # root/revision's counts as current.
    global _scan
    if root is None:
        return _scan_export_tree(None)
    pending = {**_scan_export_tree(None), "pending": True, "truncated": True}
    with _scan_lock:
        scan = _scan
        now = time.monotonic()
        if scan and not scan.future.done() and (scan.root != root or scan.revision != revision):
            return pending
        if scan is None or (
            scan.future.done()
            and (
                scan.root != root
                or scan.revision != revision
                or now - scan.started >= 30
                or scan.future.exception() is not None
            )
        ):
            scan = _ExportScan(root, revision, now, _scan_pool.submit(_scan_export_tree, root))
            _scan = scan
    try:
        return scan.future.result(timeout=0.08)
    except TimeoutError:
        return pending


def build_pipeline_status(
    *,
    pan: PanService,
    poller: PanOfflinePoller,
    repo: Repository,
    media_settings: MediaServerSettings,
    subscription_status: SubscriptionWatchStatus | None = None,
) -> dict[str, Any]:
    """Aggregate offline → strm → nfo → emby into one UI/API-friendly snapshot."""

    cfg = pan.config_store.load()
    pan_status = pan.status()
    offline_counts = _count_offline_by_status(repo)
    # Failover can leave many attempts for one work, including works later exported.
    exported = select(PanOfflineTask.work_id).where(
        PanOfflineTask.status.in_(("done", "completed")),
        PanOfflineTask.strm_path != "",
    )
    failed_without_export = repo._session.scalar(
        select(
            func.count(
                func.distinct(PanOfflineTask.work_id),
            )
        ).where(PanOfflineTask.status == "failed", ~PanOfflineTask.work_id.in_(exported))
    )
    recent = [
        {
            "id": row.id,
            "work_id": row.work_id,
            "status": row.status,
            "progress": row.progress,
            "remote_name": row.remote_name,
            "strm_path": row.strm_path,
            "error": row.error,
            "backend": row.backend,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in repo.list_pan_offline_tasks(limit=12)
    ]
    export = _cached_export_tree(
        Path(cfg.strm_output_root) if cfg.strm_enabled and cfg.strm_output_root else None,
        export_revision(),
    )
    config_errors = strm_config_problems(cfg, emby_notify=bool(media_settings.enabled))
    maintenance = poller.maintenance
    notifier = poller.notifier
    last = notifier.last_result
    emby_ready = bool(media_settings.enabled and media_settings.base_url and media_settings.api_key)
    emby_needs = []
    if not media_settings.enabled:
        emby_needs.append("media_server.enabled is false (notify queue stays idle)")
    if media_settings.enabled and not media_settings.base_url:
        emby_needs.append("media_server.base_url missing")
    if media_settings.enabled and not media_settings.api_key:
        emby_needs.append("media_server.api_key missing (Emby credentials)")
    if media_settings.enabled and not (cfg.strm_emby_root or "").strip():
        emby_needs.append("strm_emby_root missing (path Emby sees)")

    playback_notes: list[str] = []
    if cfg.strm_mode == "openlist" and cfg.pan_backend == "openlist":
        playback_notes.append(
            "STRM bodies point at OpenList /d{path}[?sign=]; Emby clients follow 302 to 115 CDN."
        )
        playback_notes.append(
            "Prefer Emby → OpenList public URL (or shadow-mdc /api/strm/openlist relay) so video "
            "bytes never traverse the NAS uplink."
        )
    elif cfg.strm_mode == "relay":
        playback_notes.append(
            "STRM bodies hit /api/strm/play/{file_id} (or /api/strm/openlist/…) which 302s to a "
            "fresh CDN URL; keep strm_public_base_url reachable from Emby clients."
        )
    if cfg.openlist_strm_sign:
        playback_notes.append("OpenList sign= is enabled; relay refreshes signs on each play.")

    stages = {
        "offline": {
            "backend": pan_status.get("backend") or cfg.pan_backend,
            "connected": bool(pan_status.get("connected")),
            "offline_ready": bool(pan_status.get("offline_ready")),
            "target": pan_status.get("offline_target"),
            "counts": {
                "running": offline_counts.get("running", 0),
                "done": offline_counts.get("done", 0),
                "failed": offline_counts.get("failed", 0),
                "failed_without_export": failed_without_export,
                "other": sum(
                    count
                    for status, count in offline_counts.items()
                    if status not in {"running", "done", "failed"}
                ),
            },
            "auto_export_on_complete": True,
            "recent": recent,
        },
        "strm": {
            "enabled": cfg.strm_enabled,
            "mode": cfg.strm_mode,
            "output_root": cfg.strm_output_root,
            "layout_template": cfg.strm_layout_template,
            "config_errors": config_errors,
            "export_dirs": export["export_dirs"],
            "with_strm": export["with_strm"],
            "orphan_strm_files": export["orphan_strm_files"],
            "truncated": export["truncated"],
            "directory_limit": _EXPORT_SAMPLE_CAP,
            "scan_pending": export.get("pending", False),
            "maintenance_running": maintenance.running,
            "last_reconcile_at": maintenance.last_reconcile_at,
            "last_reconcile": maintenance.last_reconcile,
            "last_rewrite_at": maintenance.last_rewrite_at,
            "last_rematerialize_at": maintenance.last_rematerialize_at,
        },
        "nfo": {
            "with_nfo": export["with_nfo"],
            "missing_nfo": export["missing_nfo"],
            "note": "movie.nfo is written beside .strm on offline completion when Work metadata exists",
        },
        "emby": {
            "notify_enabled": bool(media_settings.enabled),
            "ready": emby_ready,
            "kind": media_settings.kind,
            "base_url_set": bool(media_settings.base_url),
            "api_key_set": bool(media_settings.api_key),
            "strm_emby_root": cfg.strm_emby_root,
            "pending": len(notifier.pending),
            "needs": emby_needs,
            "last": None
            if last is None
            else {
                "attempted": last.attempted,
                "ok": last.ok,
                "sent": last.sent,
                "detail": last.detail,
            },
        },
    }

    return {
        "backend": pan_status.get("backend") or cfg.pan_backend,
        "connected": bool(pan_status.get("connected")),
        "reason": pan_status.get("reason"),
        "stages": stages,
        "playback": {
            "mode": cfg.strm_mode,
            "notes": playback_notes,
        },
        "subscription_watch": None if subscription_status is None else subscription_status.model_dump(),
        "flow": [
            "intake/magnet → OpenList|115 offline",
            "poller detects done → walk videos",
            "export {studio}/{CODE}/ (.strm + movie.nfo + artwork)",
            "Emby Library/Media/Updated queue (when media_server.enabled)",
        ],
    }
