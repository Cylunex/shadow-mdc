"""Pending Emby-export cleanup after scan rebinds files away from a 番号.

When files move to a different catalogue identity and the old code no longer
exists in the library, keep a durable cross-chunk pending list, remove the
matching STRM/NFO export directories, and notify Emby (retry-safe). Miyabi-
inspired behaviour; original GPL scan code is not copied.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from ..media.atomicfile import write_text
from .pan import PanSettings
from .strm_export import map_to_emby_path, remove_export_dirs_for_code

logger = logging.getLogger(__name__)


class _CleanupIntent(BaseModel, frozen=True):
    root: str
    target: str
    paths: dict[str, str]
    sidecars: dict[str, str] = Field(default_factory=dict)
    revision: str = Field(default_factory=lambda: uuid4().hex)
    operation: Literal["Deleted"] = "Deleted"
    removed: bool = False

    def missing(self) -> dict[str, str]:
        missing = {}
        for path, mapped in self.paths.items():
            try:
                Path(path).lstat()
            except FileNotFoundError:
                missing[path] = mapped
        return missing


@dataclass(slots=True)
class ObsoleteExportDrainResult:
    attempted: list[str] = field(default_factory=list)
    removed: list[Path] = field(default_factory=list)
    skipped_still_present: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class ObsoleteExportQueue:
    """Durable pending-delete list of catalogue codes whose exports should go."""

    def __init__(self, state_path: Path | None) -> None:
        self._state_path = state_path
        self._codes: list[str] = []
        self._intents: dict[str, _CleanupIntent] = {}
        self._lock = Lock()
        self._load()

    @property
    def codes(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._codes)

    def mark(self, codes: Iterable[str]) -> int:
        """Append unique non-empty codes; returns how many were newly queued."""

        with self._lock:
            added = 0
            known = {item.casefold() for item in self._codes}
            for raw in codes:
                code = str(raw or "").strip()
                key = code.casefold()
                if not code or key in known:
                    continue
                self._codes.append(code)
                known.add(key)
                added += 1
            if added:
                self._save()
            return added

    def clear(self) -> None:
        with self._lock:
            self._codes = []
            self._intents = {}
            self._save()

    def drain(
        self,
        *,
        settings: PanSettings,
        code_exists: Callable[[str], bool],
        notify: Callable[[Sequence[str], str], None] | None = None,
        notify_bound: Callable[[Sequence[str], str, str], None] | None = None,
        target: str = "",
    ) -> ObsoleteExportDrainResult:
        """Delete export dirs for queued codes that no longer exist in the library.

        Skip codes still in the library. Keep failed checks, removals or notifications
        for the next drain attempt.
        """

        result = ObsoleteExportDrainResult()
        root = (settings.strm_output_root or "").strip()
        pending = self.codes
        kept: list[str] = []
        for code in pending:
            result.attempted.append(code)
            try:
                if code_exists(code):
                    result.skipped_still_present.append(code)
                    continue
            except Exception as exc:
                result.errors.append(f"{code}: exists-check failed: {exc}")
                kept.append(code)
                continue
            if not root:
                kept.append(code)
                continue
            try:
                self._drain_code(code, Path(root), settings, target, notify, result, notify_bound)
            except Exception as exc:
                result.errors.append(f"{code}: cleanup or notification failed: {exc}")
                kept.append(code)
            # Success (including "nothing on disk"): drop from queue.
        # A scan may enqueue more codes while the worker checks the database and filesystem.
        completed = set(pending).difference(kept)
        with self._lock:
            self._codes = [code for code in self._codes if code not in completed]
            for code in completed:
                self._intents.pop(code, None)
            result.remaining = list(self._codes)
            self._save()
        return result

    def _record(self, code: str, intent: _CleanupIntent) -> None:
        with self._lock:
            self._intents[code] = intent
            self._save()

    def _drain_code(
        self,
        code: str,
        root: Path,
        settings: PanSettings,
        target: str,
        notify: Callable[[Sequence[str], str], None] | None,
        result: ObsoleteExportDrainResult,
        notify_bound: Callable[[Sequence[str], str, str], None] | None,
    ) -> None:
        with self._lock:
            intent = self._intents.get(code)
        recovering = intent is not None
        if intent is not None:
            # Completed deletions can be handed to a queue that retains their
            # original server binding. A different server never authorizes a delete.
            if intent.root != str(root) or (
                intent.target != target and not (intent.removed and notify_bound)
            ):
                raise ValueError("pending cleanup belongs to a different server or export root")
            if not intent.removed and not root.is_dir():
                raise OSError("export root unavailable")
        else:
            intent = _CleanupIntent(root=str(root), target=target, paths={})

        if not intent.removed:
            paths = dict(intent.paths)
            sidecars = dict(intent.sidecars)
            prepared = intent

            def checkpoint(sidecar: Path, planned: list[Path]) -> bool:
                # Under the export lock, freeze the identity of each atomically
                # written sidecar. A restart may find a new export at the exact
                # same path, even with byte-for-byte identical metadata.
                stat = sidecar.lstat()
                revision = f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_ctime_ns}:{stat.st_mtime_ns}"
                if recovering and sidecars.get(str(sidecar)) != revision:
                    logger.warning("obsolete exports: skipped new or unverified export for %s", code)
                    return False
                sidecars[str(sidecar)] = revision
                for path in planned:
                    paths.setdefault(str(path), map_to_emby_path(path, settings))
                self._record(
                    code,
                    prepared.model_copy(
                        update={
                            "paths": dict(paths),
                            "sidecars": dict(sidecars),
                        }
                    ),
                )
                return True

            removed = remove_export_dirs_for_code(root, code, before_delete=checkpoint)
            result.removed.extend(removed)
            if not paths and not removed:
                return
            for path in removed:
                paths.setdefault(str(path), map_to_emby_path(path, settings))
            intent = prepared.model_copy(update={"paths": paths, "sidecars": sidecars, "removed": True})
            self._record(code, intent)

        # Never repeat deletion to retry a notification. Recreated files and
        # user-owned files still in place must not receive stale Deleted events.
        if missing := intent.missing():
            if notify_bound is not None:
                notify_bound(list(missing.values()), intent.operation, intent.target)
            elif notify is not None:
                notify(list(missing.values()), intent.operation)

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            logger.warning("obsolete export queue unreadable; starting empty")
            return
        if not isinstance(payload, dict):
            return
        codes: list[str] = []
        seen: set[str] = set()
        for item in payload.get("codes") or []:
            if not isinstance(item, str):
                continue
            code = item.strip()
            key = code.casefold()
            if not code or key in seen:
                continue
            codes.append(code)
            seen.add(key)
        self._codes = codes
        intents = payload.get("intents")
        if isinstance(intents, dict):
            self._intents = {
                code: _CleanupIntent.model_validate(item) for code, item in intents.items() if code in codes
            }
        if codes:
            logger.info("obsolete exports: resumed %d pending code(s)", len(codes))

    def _save(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "version": 2,
            "codes": list(self._codes),
            "intents": {code: intent.model_dump() for code, intent in self._intents.items()},
        }
        write_text(self._state_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
