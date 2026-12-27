"""Background poller for offline tasks (115 Open or OpenList) → STRM export + Emby notify.

Completed offline tasks are exported as ``{root}/{studio}/{CODE}/`` with poster/fanart →
NFO → ``.strm`` last. Network calls happen outside DB sessions so the SQLite
writer lock is never held across slow 115 requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from ..db.models import ExternalIdentity, Work
from ..db.repository import Database, Repository
from ..media.artwork import ArtworkStore
from .archive_result import content_title
from .emby_notify import EmbyNotifier, notify_target
from .media_server import MediaServerStore
from .obsolete_exports import ObsoleteExportDrainResult, ObsoleteExportQueue
from .offline_control import OfflineRecoveryController
from .offline_recovery import load_recovery
from .openlist import (
    OpenListApiError,
    OpenListAuthError,
    OpenListEntry,
    OpenListTask,
    looks_like_not_found,
    magnet_display_name,
    path_within,
)
from .pan import (
    PanService,
    PanSettings,
    RemoteVideo,
    ScanPacer,
    SourceChangedError,
    SourceFingerprint,
    is_file_gone_error,
    write_offline_strm_changed,
)
from .pan_common import VideoListing
from .path_filter import FilterWordsStore, MediaPathFilter, default_filter_words
from .strm_export import (
    ExportResult,
    MigrateResult,
    ReconcileResult,
    RematerializeResult,
    RewriteResult,
    StrmConfigError,
    excluded_video,
    export_source_scope,
    export_work,
    map_to_emby_path,
    migrate_strm_tree,
    reconcile_deleted,
    rematerialize_layout,
    require_strm_config,
    rewrite_strm_tree,
    strm_config_problems,
)
from .subtitlecat import SubtitleCatFetcher
from .task_events import TaskEventHub

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

POLL_IDLE_SECONDS = 8.0
POLL_ACTIVE_SECONDS = 3.0
# OpenList: polls a row may go without seeing its task / result before giving up
# (~3 s per active poll → about 15 min).
OPENLIST_MISSING_LIMIT = 300
OPENLIST_RESULT_LIMIT = 300
MAINTENANCE_CHECK_SECONDS = 60.0
# Export-time artwork (CDN images): short timeout + bounded retries, and never
# routed through the 115 / OpenList API gates (they only meter API quota).
ARTWORK_FETCH_TIMEOUT = 15.0
ARTWORK_FETCH_RETRIES = 2
_ROOT_NAMES = frozenset({"根目录", "根目錄", "/"})


@dataclass(slots=True)
class _Completion:
    task_id: str
    work_id: str
    file_id: str | None
    name: str | None
    progress: float


@dataclass(slots=True)
class StrmMaintenanceStatus:
    last_reconcile_at: str | None = None
    last_reconcile: dict[str, object] = field(default_factory=dict)
    last_rewrite_at: str | None = None
    last_rewrite: dict[str, object] = field(default_factory=dict)
    last_migrate_at: str | None = None
    last_migrate: dict[str, object] = field(default_factory=dict)
    last_rematerialize_at: str | None = None
    last_rematerialize: dict[str, object] = field(default_factory=dict)
    # Obsolete-export drain bookkeeping (queued codes whose Emby dirs were removed).
    last_obsolete_export_at: str | None = None
    last_obsolete_export: dict[str, object] = field(default_factory=dict)
    running: str | None = None
    # Last refusal because STRM settings were incomplete (shown in the UI).
    last_config_error: str | None = None


class PanOfflinePoller:
    def __init__(
        self,
        *,
        database: Database,
        pan: PanService,
        media_server_store: MediaServerStore,
        http: httpx.AsyncClient,
        task_events: TaskEventHub | None = None,
        notifier: EmbyNotifier | None = None,
        notify_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        data_dir: Path | None = None,
        artwork_max_bytes: int = 25 * 1024 * 1024,
        subtitles: SubtitleCatFetcher | None = None,
        filter_words_store: FilterWordsStore | None = None,
    ):
        self._database = database
        self._pan = pan
        self._media_server_store = media_server_store
        self._http = http
        self._task_events = task_events
        self._notifier = notifier or EmbyNotifier(
            load_settings=media_server_store.load,
            client=notify_client_factory or http,
            state_path=(data_dir / "pan" / "emby-notify-queue.json") if data_dir else None,
        )
        self._owns_notifier = notifier is None
        self._data_dir = data_dir
        self._subtitles = subtitles
        self._filter_words_store = filter_words_store
        self._artwork_max_bytes = artwork_max_bytes
        self._task: asyncio.Task[None] | None = None
        # Delete reconcile walks every export folder; it runs on its own task so a
        # long walk never stalls offline polling / export (and vice versa).
        self._maintenance_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._maintenance_lock = asyncio.Lock()
        self.maintenance = StrmMaintenanceStatus()
        self._state_path = (data_dir / "pan" / "strm-maintenance.json") if data_dir else None
        self._openlist_misses: dict[str, int] = {}
        self._miss_source: SourceFingerprint | None = None
        self._walk_sources: dict[str, str] = {}
        self.recovery = OfflineRecoveryController(database=database, pan=pan)
        self.obsolete_exports = ObsoleteExportQueue(
            (data_dir / "pan" / "obsolete-export-codes.json") if data_dir else None
        )
        self._load_state()

    @property
    def notifier(self) -> EmbyNotifier:
        return self._notifier

    def _path_filter(self) -> MediaPathFilter:
        store = self._filter_words_store
        return MediaPathFilter(store.load().words if store else default_filter_words())

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(payload, dict):
            bindings = payload.get("walk_sources")
            if isinstance(bindings, dict):
                self._walk_sources = {key: value for key, value in bindings.items() if isinstance(value, str)}
            self.maintenance.last_reconcile_at = payload.get("last_reconcile_at")
            self.maintenance.last_reconcile = payload.get("last_reconcile") or {}
            self.maintenance.last_rewrite_at = payload.get("last_rewrite_at")
            self.maintenance.last_rewrite = payload.get("last_rewrite") or {}
            self.maintenance.last_migrate_at = payload.get("last_migrate_at")
            self.maintenance.last_migrate = payload.get("last_migrate") or {}
            self.maintenance.last_rematerialize_at = payload.get("last_rematerialize_at")
            self.maintenance.last_rematerialize = payload.get("last_rematerialize") or {}
            self.maintenance.last_obsolete_export_at = payload.get("last_obsolete_export_at")
            self.maintenance.last_obsolete_export = payload.get("last_obsolete_export") or {}

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "walk_sources": self._walk_sources,
            "last_reconcile_at": self.maintenance.last_reconcile_at,
            "last_reconcile": self.maintenance.last_reconcile,
            "last_rewrite_at": self.maintenance.last_rewrite_at,
            "last_rewrite": self.maintenance.last_rewrite,
            "last_migrate_at": self.maintenance.last_migrate_at,
            "last_migrate": self.maintenance.last_migrate,
            "last_rematerialize_at": self.maintenance.last_rematerialize_at,
            "last_rematerialize": self.maintenance.last_rematerialize,
            "last_obsolete_export_at": self.maintenance.last_obsolete_export_at,
            "last_obsolete_export": self.maintenance.last_obsolete_export,
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self._state_path)

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        if self._owns_notifier:
            self._notifier.start()
        self._task = asyncio.create_task(self._loop(), name="shadow-mdc-pan-offline-poller")
        self._maintenance_task = asyncio.create_task(
            self._maintenance_loop(), name="shadow-mdc-strm-maintenance"
        )

    async def stop(self) -> None:
        self._stop.set()
        for task in (self._task, self._maintenance_task):
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._task = None
        self._maintenance_task = None
        if self._owns_notifier:
            await self._notifier.stop()
        close_fn = getattr(self._subtitles, "close", None)
        if callable(close_fn):
            close_fn()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                had_running = await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("115 offline poller iteration failed")
                had_running = False
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    timeout=POLL_ACTIVE_SECONDS if had_running else POLL_IDLE_SECONDS,
                )
                break
            except TimeoutError:
                continue

    async def _maintenance_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.maybe_reconcile()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("STRM delete reconcile failed")
            try:
                await self.drain_obsolete_exports()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("obsolete export cleanup failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=MAINTENANCE_CHECK_SECONDS)
                break
            except TimeoutError:
                continue

    # ------------------------------------------------------------- config gate

    def emby_notify_enabled(self) -> bool:
        try:
            return bool(self._media_server_store.load().enabled)
        except Exception:
            return False

    async def _fetch_subtitle(self, code: str, export_result: ExportResult) -> None:
        """Best-effort SubtitleCat zh subtitle beside the first .strm; never raises."""

        if self._subtitles is None or not export_result.strm_paths:
            return
        first = export_result.strm_paths[0]
        try:
            result = await asyncio.to_thread(self._subtitles.fetch, code, first.parent, first.stem)
            logger.info("subtitlecat %s: %s", code, result.status)
        except Exception as exc:  # pragma: no cover - fetch already swallows errors
            logger.warning("subtitlecat %s crashed: %s", code, type(exc).__name__)

    def config_problems(self, cfg: PanSettings | None = None) -> list[str]:
        settings = cfg or self._pan.config_store.load()
        return strm_config_problems(settings, emby_notify=self.emby_notify_enabled())

    def require_config(self, cfg: PanSettings) -> None:
        """Raise :class:`StrmConfigError` (and remember it for the UI) when incomplete."""

        try:
            require_strm_config(cfg, emby_notify=self.emby_notify_enabled())
        except StrmConfigError as exc:
            self.maintenance.last_config_error = str(exc)
            raise
        self.maintenance.last_config_error = None

    def _notify_export(self, result: ExportResult, cfg: PanSettings) -> None:
        """Queue one Emby path update only when the export changed bytes on disk."""

        if not result.changed:
            return
        kind = "Created" if result.created else "Modified"
        self._notifier.enqueue([map_to_emby_path(result.directory, cfg)], kind)

    # ------------------------------------------------------------------ polling

    async def _finish_poll(self, backend: str, *, had_running: bool) -> bool:
        # A failed task may still have a queued action, even after the last running row is gone.
        advanced = await self.recovery.advance_pending(backend)
        if not had_running and not advanced:
            return False
        if self._task_events is not None:
            self._task_events.notify()
        return True

    def _pin_walk(self, task_id: str, source: SourceFingerprint) -> bool:
        """Persist ownership only. Neither backend supplies a stable directory snapshot version."""
        identity = json.dumps(
            [source.backend, source.account_scope or source.account_id, source.directory_id]
        )
        key = hashlib.sha256(identity.encode()).hexdigest()
        if task_id in self._walk_sources:
            return self._walk_sources[task_id] == key
        self._walk_sources[task_id] = key
        try:
            self._save_state()
        except OSError:
            self._walk_sources.pop(task_id, None)
            raise
        return True

    def _finish_walk(self, task_id: str) -> None:
        if self._walk_sources.pop(task_id, None) is not None:
            self._save_state()

    def _active_walks(self, ids: list[str], source: SourceFingerprint) -> set[str]:
        allowed = {key for key in ids if self._pin_walk(key, source)}
        paused = set(ids) - allowed
        if paused:
            with self._database.session() as session:
                repo = Repository(session)
                message = "网盘来源已变更。请切回原账号和挂载目录后重试"
                for key in paused:
                    row = repo.get_pan_offline_task(key)
                    if (
                        row
                        and row.status == "running"
                        and row.error != message
                        and not load_recovery(row).action
                    ):
                        repo.update_pan_offline_task(row, error=message)
        return allowed

    def _defer_directory(
        self,
        task_id: str,
        work_id: str,
        source: SourceFingerprint,
        reason: str,
    ) -> None:
        """Preserve existing paths and recovery decisions until a full walk succeeds."""
        if self._pan.source_fingerprint() != source:
            return
        with self._database.session() as session:
            repo = Repository(session)
            row = repo.get_pan_offline_task(task_id)
            if row is None or row.work_id != work_id:
                return
            state = load_recovery(row)
            if state.action or not (
                row.status == "running" or (row.status == "done" and state.existing_result_pending)
            ):
                return
            repo.update_pan_offline_task(
                row,
                status="running",
                progress=min(row.progress, 99.0),
                error=f"目录尚未核实。将在下次轮询重新读取 ({reason})",
            )

    async def poll_once(self) -> bool:
        if self._pan.config_store.load().pan_backend == "openlist":
            return await self.poll_openlist_once()
        with self._database.session() as session:
            repo = Repository(session)
            running = [row.id for row in repo.list_running_pan_offline_tasks(backend="115_open")]
        if not running:
            return await self._finish_poll("115_open", had_running=False)

        status = self._pan.status()
        if not status.get("connected"):
            return True

        source = self._pan.source_fingerprint()
        allowed = self._active_walks(running, source)
        if not allowed:
            return True
        client = self._pan.get_client()
        by_hash: dict[str, dict[str, object]] = {}
        try:
            for page in range(1, 4):
                listing = await client.get_task_list(page=page)
                if self._pan.source_fingerprint() != source:
                    return True
                for task in listing.get("tasks") or []:
                    if isinstance(task, dict) and task.get("info_hash"):
                        by_hash[str(task["info_hash"]).upper()] = task
                page_count = int(listing.get("page_count") or 1)
                if page >= page_count:
                    break
        except Exception as exc:
            logger.warning("115 get_task_list failed: %s", type(exc).__name__)
            return True

        completions: list[_Completion] = []
        with self._database.session() as session:
            repo = Repository(session)
            for row in repo.list_running_pan_offline_tasks(backend="115_open"):
                if row.id not in allowed:
                    continue
                remote = by_hash.get(row.info_hash.upper())
                if remote is None:
                    continue
                local_status = str(remote.get("local_status") or "running")
                raw_progress = remote.get("progress")
                progress = float(raw_progress) if isinstance(raw_progress, (str, int, float)) else 0.0
                file_id = remote.get("file_id")
                name = remote.get("name")
                remote_name = str(name) if isinstance(name, str) and name else row.remote_name
                if local_status == "running":
                    repo.update_pan_offline_task(
                        row,
                        progress=progress,
                        file_id=str(file_id) if file_id else None,
                        remote_name=remote_name,
                    )
                    self.recovery.note_observation(
                        repo, row, progress=progress, remote_failed=False, remote_running=True
                    )
                    continue
                if local_status == "failed":
                    repo.update_pan_offline_task(
                        row,
                        status="failed",
                        progress=progress,
                        error="115 offline task failed",
                        remote_name=remote_name,
                    )
                    self.recovery.note_observation(
                        repo, row, progress=progress, remote_failed=True, remote_running=False
                    )
                    continue
                completions.append(
                    _Completion(
                        task_id=row.id,
                        work_id=row.work_id,
                        file_id=str(file_id) if file_id else None,
                        name=remote_name,
                        progress=progress,
                    )
                )

        cfg = self._pan.config_store.load()
        for completion in completions:
            if self._pan.source_fingerprint() != source:
                return True
            await self._complete(completion, cfg)

        if self._pan.source_fingerprint() != source:
            return True
        return await self._finish_poll("115_open", had_running=True)

    async def _complete(self, completion: _Completion, cfg: PanSettings) -> None:
        source = self._pan.source_fingerprint()
        if not self._pin_walk(completion.task_id, source):
            return
        client = self._pan.get_client()
        remote_name = completion.name
        remote_path = remote_name
        ancestors: list[str] = []
        if completion.file_id:
            try:
                info = await client.get_folder_info(completion.file_id)
                paths = info.get("path") or info.get("paths")
                file_name = info.get("file_name") or info.get("fn") or info.get("name")
                if isinstance(file_name, str) and file_name:
                    remote_name = file_name
                if isinstance(paths, list):
                    for part in paths:
                        if not isinstance(part, dict):
                            continue
                        label = part.get("name") or part.get("file_name")
                        if isinstance(label, str) and label and label not in _ROOT_NAMES:
                            ancestors.append(label)
                if ancestors and ancestors[-1] == remote_name:
                    ancestors.pop()
                parts = [*ancestors, remote_name] if remote_name else ancestors
                if parts:
                    remote_path = "/".join(parts)
            except Exception:
                logger.debug("115 folder info failed for %s", completion.file_id, exc_info=True)
                if cfg.strm_enabled:
                    self._defer_directory(completion.task_id, completion.work_id, source, "115 目录信息异常")
                    return

        if self._pan.source_fingerprint() != source:
            return

        with self._database.session() as session:
            repo = Repository(session)
            work = repo.get_work(completion.work_id)
            work_code = work.primary_code if work is not None else None
            needs_art = work is not None and any(
                isinstance(item, dict) and item.get("url") and not item.get("local_path")
                for item in (work.artwork or [])
            )

        strm_path: str | None = None
        export_dir: Path | None = None
        export_result: ExportResult | None = None
        error: str | None = None
        config_ok = True
        if cfg.strm_enabled:
            try:
                self.require_config(cfg)
            except StrmConfigError as exc:
                config_ok = False
                error = str(exc)[:500]
                logger.warning("STRM export refused: %s", exc)
        if cfg.strm_enabled and config_ok and cfg.strm_output_root:
            videos: list[RemoteVideo] = []
            if completion.file_id:
                try:
                    videos = await client.walk_videos(completion.file_id, pacer=ScanPacer())
                except Exception as exc:
                    logger.warning("115 walk failed for %s: %s", completion.file_id, type(exc).__name__)
                    self._defer_directory(completion.task_id, completion.work_id, source, "115 目录读取失败")
                    return
            elif cfg.strm_mode == "relay":
                self._defer_directory(completion.task_id, completion.work_id, source, "115 文件 ID 缺失")
                return
            if self._pan.source_fingerprint() != source:
                return
            if isinstance(videos, VideoListing) and (not videos.complete or not videos):
                self._defer_directory(completion.task_id, completion.work_id, source, "115 目录不完整")
                return
            if videos:
                prefix = "/".join(ancestors)
                videos = [
                    RemoteVideo(
                        file_id=item.file_id,
                        name=item.name,
                        pick_code=item.pick_code,
                        relative_path=f"{prefix}/{item.relative_path}" if prefix else item.relative_path,
                        size=item.size,
                    )
                    for item in videos
                ]
                if needs_art and self._data_dir is not None:
                    await self._acquire_artwork(completion.work_id)
                try:
                    with self._database.session() as session:
                        repo = Repository(session)
                        work = repo.get_work(completion.work_id)
                        identities = repo.identities_for_work(work.id) if work is not None else []
                        code = work_code or Path(remote_name or "offline").stem
                        if self._pan.source_fingerprint() != source:
                            raise SourceChangedError("网盘来源在导出前已变更")
                        export_result = export_work(
                            settings=cfg,
                            code=code,
                            videos=videos,
                            path_filter=self._path_filter(),
                            work=work,
                            identities=identities,
                            series_names=repo.series_names_for_work(work.id) if work is not None else None,
                            source_scope=export_source_scope(source),
                            complete=True,
                        )
                    export_dir = export_result.directory
                    strm_path = str(export_result.strm_paths[0]) if export_result.strm_paths else None
                    await self._fetch_subtitle(code, export_result)
                except SourceChangedError:
                    return
                except Exception as exc:
                    logger.warning("STRM export failed: %s: %s", type(exc).__name__, exc)
                    error = f"STRM export failed: {exc}"[:500]
            elif remote_name and excluded_video(remote_path or remote_name, self._path_filter()):
                error = "候选视频已被过滤 · 未导出 STRM"
            elif cfg.strm_mode != "relay":
                # Legacy OpenList single-locator path when the walk found nothing.
                try:
                    strm_path, legacy_changed = write_offline_strm_changed(
                        settings=cfg,
                        work_code=work_code,
                        file_name=remote_name,
                        remote_relative=remote_path,
                    )
                    if strm_path and legacy_changed:
                        export_dir = Path(strm_path).parent
                except Exception as exc:
                    logger.warning("STRM write failed: %s", type(exc).__name__)

        if self._pan.source_fingerprint() != source:
            return
        with self._database.session() as session:
            repo = Repository(session)
            row = repo.get_pan_offline_task(completion.task_id)
            if (
                row is not None
                and row.work_id == completion.work_id
                and row.status == "running"
                and not load_recovery(row).action
            ):
                repo.update_pan_offline_task(
                    row,
                    status="done",
                    progress=100.0,
                    file_id=completion.file_id,
                    remote_name=remote_name,
                    remote_path=remote_path,
                    strm_path=strm_path,
                    error=error,
                )
        self._finish_walk(completion.task_id)
        if export_result is not None:
            self._notify_export(export_result, cfg)
        elif export_dir is not None:
            self._notifier.enqueue([map_to_emby_path(export_dir, cfg)], "Created")

    # --------------------------------------------------------- OpenList backend

    def _miss(self, key: str) -> int:
        count = self._openlist_misses.get(key, 0) + 1
        self._openlist_misses[key] = count
        return count

    async def poll_openlist_once(self) -> bool:
        """Map OpenList offline tasks onto local rows; export finished ones.

        Rows carry the OpenList task id (``remote_task_id``); rows without one
        (adopted "already exists" results) or whose task vanished (OpenList
        restart / cleared list) complete by matching the result under the target.
        """

        with self._database.session() as session:
            repo = Repository(session)
            rows = [
                (
                    row.id,
                    row.work_id,
                    row.info_hash,
                    row.remote_task_id,
                    row.directory_id,
                    row.url,
                    row.created_at,
                )
                for row in repo.list_running_pan_offline_tasks(
                    backend="openlist", include_existing_results=True
                )
            ]
        if not rows:
            return await self._finish_poll("openlist", had_running=False)
        service = self._pan.openlist
        if not service.configured():
            return True
        source = self._pan.source_fingerprint()
        if source != self._miss_source:
            self._openlist_misses.clear()
            self._miss_source = source
        allowed = self._active_walks([item[0] for item in rows], source)
        if not allowed:
            return True
        try:
            snapshot = await service.task_snapshot()
        except Exception as exc:
            logger.warning("OpenList task listing failed: %s", type(exc).__name__)
            return True

        if self._pan.source_fingerprint() != source:
            return True
        finished: list[tuple[str, str, str | None, datetime | None]] = []
        with self._database.session() as session:
            repo = Repository(session)
            for task_id, _work_id, info_hash, remote_id, target, url, created_at in rows:
                if task_id not in allowed:
                    continue
                row = repo.get_pan_offline_task(task_id)
                if row is None or row.status not in {"running", "done"}:
                    continue
                state = load_recovery(row)
                if state.verified_result_name and not state.action:
                    finished.append((task_id, target, url, None))
                    continue
                task: OpenListTask | None = snapshot.by_id.get(remote_id) if remote_id else None
                if task is None:
                    task = snapshot.by_hash.get(info_hash.upper())
                if task is None or (task.dst is not None and task.dst.rstrip("/") != target.rstrip("/")):
                    # Unknown to OpenList right now: try the result folder below.
                    finished.append((task_id, target, url, None))
                    continue
                if task.already_exists or state.existing_result_pending:
                    if state.action == "cancel" and state.manual:
                        continue
                    state.existing_result_pending = True
                    state.action = ""
                    state.exhausted = False
                    state.stalled = False
                    state.reason = None
                    repo.update_pan_offline_task(
                        row,
                        status="running",
                        progress=0.0,
                        remote_task_id=task.id or None,
                        error=None,
                        recovery_json=state.to_dict(),
                    )
                    finished.append((task_id, target, url, None))
                    continue
                status = task.local_status
                if status == "running":
                    self._openlist_misses.pop(task_id, None)
                    repo.update_pan_offline_task(
                        row, progress=task.progress, remote_task_id=task.id or None, error=None
                    )
                    self.recovery.note_observation(
                        repo,
                        row,
                        progress=task.progress,
                        remote_failed=False,
                        remote_running=True,
                    )
                    continue
                if status == "failed":
                    self._openlist_misses.pop(task_id, None)
                    repo.update_pan_offline_task(
                        row,
                        status="failed",
                        progress=task.progress,
                        remote_task_id=task.id or None,
                        error=f"OpenList offline task failed: {task.error or task.status or 'unknown'}"[:500],
                    )
                    self.recovery.note_observation(
                        repo,
                        row,
                        progress=task.progress,
                        remote_failed=True,
                        remote_running=False,
                    )
                    continue
                if any(path_within(dst, target) for dst in snapshot.pending_transfer_dsts):
                    self._openlist_misses.pop(task_id, None)
                    repo.update_pan_offline_task(
                        row, progress=99.0, remote_task_id=task.id or None, error="transferring"
                    )
                    continue
                repo.update_pan_offline_task(row, progress=99.0, remote_task_id=task.id or None)
                finished.append((task_id, target, url, created_at))

        cfg = self._pan.config_store.load()
        listings: dict[str, list[OpenListEntry] | None] = {}
        for done_id, done_target, done_url, started_at in finished:
            if self._pan.source_fingerprint() != source:
                return True
            try:
                await self._complete_openlist(done_id, done_target, done_url, started_at, cfg, listings)
            except Exception as exc:
                logger.warning("OpenList completion failed: %s", type(exc).__name__)
        if self._pan.source_fingerprint() != source:
            return True
        return await self._finish_poll("openlist", had_running=True)

    async def _complete_openlist(
        self,
        task_id: str,
        target: str,
        url: str | None,
        created_at: datetime | None,
        cfg: PanSettings,
        listings: dict[str, list[OpenListEntry] | None],
    ) -> None:
        source = self._pan.source_fingerprint()
        if not self._pin_walk(task_id, source):
            return
        with self._database.session() as session:
            repo = Repository(session)
            row = repo.get_pan_offline_task(task_id)
            if row is None:
                return
            work = repo.get_work(row.work_id)
            work_id = row.work_id
            work_code = work.primary_code if work is not None else None
            had_task = bool(row.remote_task_id)
            state = load_recovery(row)
            if state.action or row.status not in {"running", "done"}:
                return
            verified_name = state.verified_result_name
            needs_art = work is not None and any(
                isinstance(item, dict) and item.get("url") and not item.get("local_path")
                for item in (work.artwork or [])
            )
        service = self._pan.openlist
        since: datetime | None = created_at
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        entry: OpenListEntry | None
        if verified_name:
            path = str(PurePosixPath(target) / verified_name)
            try:
                info = await service.client().get(path)
                if info.get("name") != verified_name or info.get("is_dir") not in (True, False):
                    self._defer_directory(task_id, work_id, source, "OpenList 目录信息不完整")
                    return
            except OpenListApiError as exc:
                if isinstance(exc, OpenListAuthError) or not looks_like_not_found(str(exc)):
                    raise
                info = {}
            sign = info.get("sign")
            entry = (
                OpenListEntry(
                    name=verified_name,
                    path=path,
                    is_dir=bool(info.get("is_dir")),
                    size=info.get("size") if isinstance(info.get("size"), int) else None,
                    sign=sign if isinstance(sign, str) else None,
                )
                if info.get("name") == verified_name
                else None
            )
        else:
            if target not in listings:
                listings[target] = None  # A failed listing is also shared within this poll.
                try:
                    listings[target] = await service.list_all(target, refresh=True)
                except Exception as exc:
                    logger.warning("OpenList directory read failed: %s", type(exc).__name__)
            entries = listings[target]
            if entries is None:
                self._defer_directory(task_id, work_id, source, "OpenList 目录读取失败")
                return
            entry = await service.find_result(
                target,
                work_code=work_code,
                display_name=magnet_display_name(url),
                since=since,
                entries=entries,
            )
        if source != self._pan.source_fingerprint():
            return
        if entry is None:
            misses = self._miss(task_id)
            limit = OPENLIST_RESULT_LIMIT if had_task else OPENLIST_MISSING_LIMIT
            if misses >= limit:
                self._openlist_misses.pop(task_id, None)
                with self._database.session() as session:
                    repo = Repository(session)
                    row = repo.get_pan_offline_task(task_id)
                    if row is not None and row.status in {"running", "done"} and row.url == url:
                        state = load_recovery(row)
                        if state.action or state.verified_result_name != verified_name:
                            return
                        accepted_existing = state.existing_result_pending
                        state.existing_result_pending = False
                        if accepted_existing:
                            # Never automatically resubmit this digest or switch the source.
                            state.exhausted = True
                            missing_error = (
                                "OpenList offline task already exists (accepted); "
                                f"no matching result was found under {target}"
                            )
                        elif had_task:
                            missing_error = (
                                f"OpenList task finished but no matching result was found under {target}"
                            )
                        else:
                            missing_error = f"OpenList task not found and no matching result under {target}"
                        repo.update_pan_offline_task(
                            row,
                            status="failed",
                            progress=0.0 if accepted_existing else row.progress,
                            recovery_json=state.to_dict(),
                            error=missing_error,
                        )
            return
        self._openlist_misses.pop(task_id, None)

        archive: str | None = None
        strm_path: str | None = None
        export_result: ExportResult | None = None
        error: str | None = None
        config_ok = True
        if cfg.strm_enabled:
            try:
                self.require_config(cfg)
            except StrmConfigError as exc:
                config_ok = False
                error = str(exc)[:500]
                logger.warning("STRM export refused: %s", exc)
        if cfg.strm_enabled and config_ok and cfg.strm_output_root:
            videos: list[RemoteVideo] = []
            try:
                videos = await service.walk_videos(entry, pacer=ScanPacer())
            except Exception as exc:
                logger.warning("OpenList walk failed: %s", type(exc).__name__)
                self._defer_directory(task_id, work_id, source, "OpenList 目录遍历失败")
                return
            if source != self._pan.source_fingerprint():
                return
            if isinstance(videos, VideoListing) and (
                not videos.complete or (entry.is_dir and not videos and not videos.archive_result)
            ):
                self._defer_directory(task_id, work_id, source, "OpenList 目录不完整")
                return
            if videos:
                if needs_art and self._data_dir is not None:
                    await self._acquire_artwork(work_id)
                try:
                    with self._database.session() as session:
                        repo = Repository(session)
                        work = repo.get_work(work_id)
                        identities = repo.identities_for_work(work.id) if work is not None else []
                        code = work_code or Path(entry.name).stem
                        if self._pan.source_fingerprint() != source:
                            raise SourceChangedError("网盘来源在导出前已变更")
                        export_result = export_work(
                            settings=cfg,
                            code=code,
                            videos=videos,
                            path_filter=self._path_filter(),
                            work=work,
                            identities=identities,
                            series_names=repo.series_names_for_work(work.id) if work is not None else None,
                            source_scope=export_source_scope(source),
                            complete=True,
                        )
                    strm_path = str(export_result.strm_paths[0]) if export_result.strm_paths else None
                    await self._fetch_subtitle(code, export_result)
                except SourceChangedError:
                    return
                except Exception as exc:
                    logger.warning("STRM export failed: %s: %s", type(exc).__name__, exc)
                    error = f"STRM export failed: {exc}"[:500]
            elif error is None:
                archive = videos.archive_result if isinstance(videos, VideoListing) else None
                if not archive:
                    error = f"no video files found under {entry.path}"

        if source != self._pan.source_fingerprint():
            return
        with self._database.session() as session:
            repo = Repository(session)
            row = repo.get_pan_offline_task(task_id)
            if row is not None and row.status in {"running", "done"} and row.url == url:
                state = load_recovery(row)
                if state.action or state.verified_result_name != verified_name:
                    return
                state.existing_result_pending = False
                state.exhausted = False
                state.archive_result = archive
                current = repo.get_work(row.work_id) if row.work_id and row.work_id == work_id else None
                if (
                    current
                    and row.info_hash
                    and not current.primary_code
                    and current.title == f"magnet-{row.info_hash[:12].lower()}"
                    and "title" not in (current.field_locks or [])
                    and (current.field_sources or {}).get("title") == "magnet-ingest"
                    and (name := content_title(entry.name, row.info_hash))
                ):
                    current.title = name
                    current.field_sources = {**current.field_sources, "title": "openlist"}
                repo.update_pan_offline_task(
                    row,
                    status="done",
                    progress=100.0,
                    remote_name=entry.name,
                    remote_path=entry.path,
                    strm_path=strm_path,
                    error=error,
                    recovery_json=state.to_dict(),
                )
        self._finish_walk(task_id)
        if export_result is not None:
            self._notify_export(export_result, cfg)

    async def _acquire_artwork(self, work_id: str) -> None:
        assert self._data_dir is not None
        try:
            # Download outside any DB session: a slow image fetch must not pin a
            # SQLite snapshot that later has to upgrade to a write (single writer).
            with self._database.session() as session:
                work = Repository(session).get_work(work_id)
            if work is None:
                return
            _result, local_paths = await ArtworkStore(
                self._data_dir / "artwork",
                self._http,
                max_bytes=self._artwork_max_bytes,
                timeout=ARTWORK_FETCH_TIMEOUT,
                retries=ARTWORK_FETCH_RETRIES,
            ).acquire(work)
            if local_paths:
                with self._database.session() as session:
                    repo = Repository(session)
                    fresh = repo.get_work(work_id)
                    if fresh is not None:
                        repo.update_artwork_local_paths(fresh, local_paths)
        except Exception:
            logger.warning("artwork acquire before STRM export failed", exc_info=True)

    # ------------------------------------------------------------- maintenance

    async def rewrite(self, previous_settings: PanSettings | None = None) -> RewriteResult:
        """Rewrite .strm bodies in place for the current mode / public URL / token."""

        cfg = self._pan.config_store.load()
        # Refuse (StrmConfigError) instead of silently skipping every entry.
        self.require_config(cfg)
        assert cfg.strm_output_root
        async with self._maintenance_lock:
            self.maintenance.running = "rewrite"
            try:
                result = await asyncio.to_thread(
                    rewrite_strm_tree,
                    Path(cfg.strm_output_root),
                    cfg,
                    previous_settings=previous_settings,
                )
            finally:
                self.maintenance.running = None
        if result.rewritten:
            dirs = sorted({str(path.parent) for path in result.rewritten})
            self._notifier.enqueue([map_to_emby_path(Path(item), cfg) for item in dirs], "Modified")
        self.maintenance.last_rewrite_at = datetime.now(UTC).isoformat()
        self.maintenance.last_rewrite = {
            "scanned": result.scanned,
            "rewritten": len(result.rewritten),
            "skipped": result.skipped,
            "skipped_paths": [str(path) for path in result.skipped_paths[:50]],
        }
        self._save_state()
        return result

    async def migrate_root(
        self, old_root: str | None, old_settings: PanSettings | None = None
    ) -> MigrateResult:
        """Export directory changed: move managed folders to the new root, then rewrite.

        Emby gets ``Deleted`` for the old paths (mapped with the *old* settings) and
        ``Created`` for the new ones, as path updates only (no library refresh).
        """

        cfg = self._pan.config_store.load()
        self.require_config(cfg)
        assert cfg.strm_output_root
        new_root = Path(cfg.strm_output_root)
        async with self._maintenance_lock:
            self.maintenance.running = "migrate"
            try:
                if old_root:
                    result = await asyncio.to_thread(
                        migrate_strm_tree,
                        Path(old_root),
                        new_root,
                        cfg,
                        previous_settings=old_settings,
                    )
                else:
                    rewrite = await asyncio.to_thread(
                        rewrite_strm_tree,
                        new_root,
                        cfg,
                        previous_settings=old_settings,
                    )
                    result = MigrateResult(new_root=new_root, rewrite=rewrite)
            finally:
                self.maintenance.running = None
        if result.moved:
            moves = {str(source): str(target) for source, target in result.moved}
            with self._database.session() as session:
                Repository(session).rebase_pan_offline_strm_paths(moves)
            old_cfg = old_settings or cfg.model_copy(update={"strm_output_root": old_root})
            self._notifier.enqueue(
                [map_to_emby_path(source, old_cfg) for source, _ in result.moved], "Deleted"
            )
            self._notifier.enqueue([map_to_emby_path(target, cfg) for _, target in result.moved], "Created")
        moved_targets = {target for _, target in result.moved}
        rewritten_dirs = sorted({path.parent for path in result.rewrite.rewritten} - moved_targets)
        if rewritten_dirs:
            self._notifier.enqueue([map_to_emby_path(item, cfg) for item in rewritten_dirs], "Modified")
        now = datetime.now(UTC).isoformat()
        self.maintenance.last_migrate_at = now
        self.maintenance.last_migrate = {
            "old_root": old_root,
            "new_root": str(new_root),
            "moved": len(result.moved),
            "conflicts": [str(path) for path in result.conflicts][:50],
            "failed": [str(path) for path in result.failed][:50],
            "rewritten": len(result.rewrite.rewritten),
        }
        self.maintenance.last_rewrite_at = now
        self.maintenance.last_rewrite = {
            "scanned": result.rewrite.scanned,
            "rewritten": len(result.rewrite.rewritten),
            "skipped": result.rewrite.skipped,
            "skipped_paths": [str(path) for path in result.rewrite.skipped_paths[:50]],
        }
        self._save_state()
        return result

    async def rematerialize(self, previous_settings: PanSettings | None = None) -> RematerializeResult:
        """Apply current ``strm_layout_template`` to managed export folders."""

        cfg = self._pan.config_store.load()
        self.require_config(cfg)
        assert cfg.strm_output_root
        root = Path(cfg.strm_output_root)

        def resolve_work(code: str, work_id: str | None) -> Work | None:
            with self._database.session() as session:
                repo = Repository(session)
                if work_id:
                    work = repo.get_work(work_id)
                    if work is not None:
                        return work
                return repo.find_work_by_code(code)

        def identities_for(work: Work) -> list[ExternalIdentity]:
            with self._database.session() as session:
                return Repository(session).identities_for_work(work.id)

        def series_for(work: Work) -> tuple[str, ...]:
            with self._database.session() as session:
                return Repository(session).series_names_for_work(work.id)

        async with self._maintenance_lock:
            self.maintenance.running = "rematerialize"
            try:
                result = await asyncio.to_thread(
                    rematerialize_layout,
                    root,
                    cfg,
                    resolve_work=resolve_work,
                    identities_for=identities_for,
                    series_for=series_for,
                    previous_settings=previous_settings,
                )
            finally:
                self.maintenance.running = None
        if result.moved:
            moves = {str(source): str(target) for source, target in result.moved}
            with self._database.session() as session:
                Repository(session).rebase_pan_offline_strm_paths(moves)
            self._notifier.enqueue([map_to_emby_path(source, cfg) for source, _ in result.moved], "Deleted")
            self._notifier.enqueue([map_to_emby_path(target, cfg) for _, target in result.moved], "Created")
        if result.modified:
            self._notifier.enqueue([map_to_emby_path(path, cfg) for path in result.modified], "Modified")
        now = datetime.now(UTC).isoformat()
        self.maintenance.last_rematerialize_at = now
        self.maintenance.last_rematerialize = {
            "scanned": result.scanned,
            "moved": len(result.moved),
            "skipped": result.skipped,
            "conflicts": [str(path) for path in result.conflicts][:50],
            "failed": [str(path) for path in result.failed][:50],
            "nfo_written": result.nfo_written,
            "artwork_written": result.artwork_written,
        }
        self._save_state()
        return result

    def queue_obsolete_codes(self, codes: list[str] | tuple[str, ...]) -> int:
        """Remember codes whose Emby export dirs should be removed if absent from DB."""

        return self.obsolete_exports.mark(codes)

    async def drain_obsolete_exports(self) -> ObsoleteExportDrainResult:
        """Delete queued obsolete export dirs (retry-safe) and notify Emby."""

        cfg = self._pan.config_store.load()
        if not cfg.strm_enabled or not cfg.strm_output_root or not self.obsolete_exports.codes:
            return ObsoleteExportDrainResult(remaining=list(self.obsolete_exports.codes))

        def code_exists(code: str) -> bool:
            with self._database.session() as session:
                return Repository(session).find_work_by_code(code) is not None

        loop = asyncio.get_running_loop()

        target = notify_target(self._media_server_store.load())

        async def enqueue(paths: Sequence[str], kind: str, bound: str) -> None:
            self._notifier.enqueue(list(paths), kind, target=bound)

        def notify(paths: Sequence[str], kind: str, bound: str) -> None:
            # The worker must wait for the notifier's atomic write on the event loop.
            request = asyncio.run_coroutine_threadsafe(enqueue(paths, kind, bound), loop)
            request.result(timeout=30)

        async with self._maintenance_lock:
            previous = self.maintenance.running
            self.maintenance.running = "obsolete-exports"
            try:
                result = await asyncio.to_thread(
                    self.obsolete_exports.drain,
                    settings=cfg,
                    code_exists=code_exists,
                    notify_bound=notify,
                    target=target,
                )
            finally:
                self.maintenance.running = previous
        if result.removed or result.errors:
            self.maintenance.last_obsolete_export_at = datetime.now(UTC).isoformat()
            self.maintenance.last_obsolete_export = {
                "attempted": result.attempted[:50],
                "removed": [str(path) for path in result.removed][:50],
                "skipped_still_present": result.skipped_still_present[:50],
                "remaining": result.remaining[:50],
                "errors": result.errors[:20],
            }
            self._save_state()
        return result

    async def reconcile(self) -> ReconcileResult:
        """Remove export folders whose 115 / OpenList sources are gone; notify Emby."""

        cfg = self._pan.config_store.load()
        if cfg.pan_backend == "openlist":
            open115_ready = self._pan.open115_connected()
            openlist_ready = self._pan.openlist_configured()
        else:
            open115_ready = bool(self._pan.status().get("connected"))
            openlist_ready = bool(cfg.openlist_base_url) and self._pan.openlist_configured()
        if not cfg.strm_output_root or not (open115_ready or openlist_ready):
            return ReconcileResult()
        pacer = ScanPacer()
        source = self._pan.source_fingerprint()

        async def exists(file_id: str) -> bool | None:
            # Sidecar ids: 115 file id, or an absolute OpenList path (keyed by path).
            if file_id.startswith("/"):
                if not openlist_ready:
                    return None
                await pacer.wait()
                return await self._pan.openlist.exists(file_id)
            if not open115_ready:
                return None
            await pacer.wait()
            try:
                info = await self._pan.get_client().get_folder_info(file_id)
            except Exception as exc:
                if is_file_gone_error(exc):
                    return False
                return None
            if not info:
                return None
            return True

        async with self._maintenance_lock:
            self.maintenance.running = "reconcile"
            try:

                async def check_source(file_id: str) -> bool | None:
                    status = await exists(file_id)
                    return status if self._pan.source_fingerprint() == source else None

                result = await reconcile_deleted(
                    Path(cfg.strm_output_root),
                    check_source,
                    source_scope=export_source_scope(source),
                    source_is_current=lambda: self._pan.source_fingerprint() == source,
                )
            finally:
                self.maintenance.running = None
        if result.removed:
            self._notifier.enqueue([map_to_emby_path(path, cfg) for path in result.removed], "Deleted")
        if result.orphan_strm_removed:
            # Parent folders changed (stale part titles gone); Emby should re-scan them.
            parents = {path.parent for path in result.orphan_strm_removed}
            self._notifier.enqueue([map_to_emby_path(path, cfg) for path in parents], "Modified")
        self.maintenance.last_reconcile_at = datetime.now(UTC).isoformat()
        self.maintenance.last_reconcile = {
            "checked": result.checked,
            "removed": [str(path) for path in result.removed][:50],
            "kept": result.kept,
            "unknown": result.unknown,
            "deferred": result.deferred,
            "orphan_strm_removed": [str(path) for path in result.orphan_strm_removed][:50],
            "orphan_strm_removed_count": len(result.orphan_strm_removed),
        }
        if result.deferred:
            logger.warning(
                "STRM reconcile deferred cleanup of %d possibly missing export folders",
                result.deferred,
            )
        self._save_state()
        return result

    async def maybe_reconcile(self) -> None:
        cfg = self._pan.config_store.load()
        hours = cfg.strm_reconcile_interval_hours
        if hours <= 0 or not cfg.strm_enabled or not cfg.strm_output_root:
            return
        last = self.maintenance.last_reconcile_at
        if last:
            try:
                elapsed = time.time() - datetime.fromisoformat(last).timestamp()
            except ValueError:
                elapsed = hours * 3600
            if elapsed < hours * 3600:
                return
        else:
            # First run after enabling: start the clock instead of walking at boot.
            self.maintenance.last_reconcile_at = datetime.now(UTC).isoformat()
            self._save_state()
            return
        # OpenList-only installs report connected via OpenList credentials; 115 Open
        # still needs a live token. Either backend is enough to check source existence.
        if not self._pan.status().get("connected"):
            return
        await self.reconcile()
