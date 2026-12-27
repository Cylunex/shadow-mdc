"""Reverse-operation journal for organize runs, plus a guarded undo.

Every file mutation done by :meth:`Organizer.execute` can append a
:class:`JournalEntry` describing how to put things back. Undo replays the
entries in reverse order and refuses any step whose current filesystem state no
longer matches what the run left behind, so a user edit made after the run is
never clobbered.
"""

from __future__ import annotations

import hashlib
import os
import stat
import uuid
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

from .atomicfile import move_new, resolve_write_target, write_text

# NFOs are small; anything bigger is not backed up inline.
_MAX_INLINE_BACKUP_BYTES = 512 * 1024


class ReverseAction(StrEnum):
    MOVE_BACK = "move_back"  # move destination back to source
    DELETE_CREATED = "delete_created"  # remove a file/link the run created
    RESTORE_TEXT = "restore_text"  # restore previous file contents (NFO)
    RESTORE_TRASHED = "restore_trashed"  # move a trashed filtered file back
    RECREATE_DIRECTORY = "recreate_directory"  # mkdir a directory the run removed


class JournalEntry(BaseModel):
    action: ReverseAction
    path: str
    original: str | None = None
    previous_text: str | None = None
    size: int | None = None
    is_symlink: bool = False
    fingerprint: str | None = None
    asset_id: str | None = None
    detail: str | None = None


class UndoStep(BaseModel):
    action: ReverseAction
    path: str
    original: str | None = None
    status: str  # done | would-do | skipped | error
    reason: str | None = None


class UndoReport(BaseModel):
    dry_run: bool
    steps: list[UndoStep] = Field(default_factory=list)
    done: int = 0
    skipped: int = 0
    errors: int = 0
    restored_assets: dict[str, str] = Field(default_factory=dict)


def _file_fingerprint(path: Path, info: os.stat_result, *, full: bool = False) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "link:" + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"not a regular file: {path}")
    # Small sidecars can be edited in place without changing size or timestamp.
    # Avoid streaming entire movies through the NAS for an undo guard.
    if full or info.st_size <= _MAX_INLINE_BACKUP_BYTES:
        with path.open("rb") as stream:
            return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    return f"stat:{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def prepare_nfo_write(path: Path, *, detail: str | None = "nfo") -> JournalEntry:
    """Capture the actual atomic write target before any media move."""

    target = resolve_write_target(path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return JournalEntry(action=ReverseAction.DELETE_CREATED, path=str(target), detail=detail)
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_INLINE_BACKUP_BYTES:
        raise ValueError(f"cannot backup NFO: {target}")
    try:
        with target.open("rb") as stream:
            data = stream.read(_MAX_INLINE_BACKUP_BYTES + 1)
        if len(data) > _MAX_INLINE_BACKUP_BYTES:
            raise ValueError(f"cannot backup NFO: {target}")
        text = data.decode("utf-8")  # Preserve BOM and CRLF for a byte-exact restore.
    except UnicodeError as exc:
        raise ValueError(f"cannot backup non-UTF-8 NFO: {target}") from exc
    return JournalEntry(
        action=ReverseAction.RESTORE_TEXT,
        path=str(target),
        previous_text=text,
        detail=detail,
    )


class OrganizeJournal:
    """Collects reverse operations while an organize run mutates the filesystem."""

    def __init__(self, trash_dir: Path | None = None) -> None:
        self.entries: list[JournalEntry] = []
        self.trash_dir = trash_dir
        self._nfo_writes: dict[str, JournalEntry] = {}

    def _record_file(self, entry: JournalEntry) -> None:
        path = Path(entry.path)
        try:
            info = path.lstat()
            entry.is_symlink = stat.S_ISLNK(info.st_mode)
            entry.size = None if entry.is_symlink else info.st_size
            entry.fingerprint = _file_fingerprint(path, info)
        except OSError:
            # The mutation already happened. Retain the audit trail but fail closed on undo.
            entry.fingerprint = "unavailable"
        self.entries.append(entry)

    def moved(self, source: Path, destination: Path, *, asset_id: str | None, detail: str | None) -> None:
        self._record_file(
            JournalEntry(
                action=ReverseAction.MOVE_BACK,
                path=str(destination),
                original=str(source),
                asset_id=asset_id,
                detail=detail,
            )
        )

    def created(self, path: Path, *, detail: str | None) -> None:
        self._record_file(JournalEntry(action=ReverseAction.DELETE_CREATED, path=str(path), detail=detail))

    def before_overwrite(self, path: Path, *, detail: str | None) -> bool:
        """Record prior text of ``path``; returns False when it cannot be backed up."""

        try:
            entry = prepare_nfo_write(path, detail=detail)
        except (OSError, ValueError):
            return False
        if entry.action is ReverseAction.RESTORE_TEXT:
            self.entries.append(entry)
        return True

    def nfo_written(self, entry: JournalEntry, content: str) -> None:
        """Publish a pending backup only after the atomic write succeeded."""

        # Several parts may share a movie.nfo. Keep the pre-run backup and guard
        # it against the last successful write, including during a dry run.
        previous = self._nfo_writes.get(entry.path)
        if (
            previous
            and entry.previous_text is not None
            and previous.fingerprint
            == ("sha256:" + hashlib.sha256(entry.previous_text.encode("utf-8")).hexdigest())
        ):
            entry = previous
        else:
            self.entries.append(entry)
            self._nfo_writes[entry.path] = entry
        data = content.encode("utf-8")
        entry.size = len(data)
        entry.fingerprint = "sha256:" + hashlib.sha256(data).hexdigest()

    def trash(self, path: Path) -> bool:
        """Move a filtered file into the trash instead of deleting it."""

        if self.trash_dir is None:
            return False
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        target = self.trash_dir / uuid.uuid4().hex
        move_new(path, target)
        self._record_file(
            JournalEntry(action=ReverseAction.RESTORE_TRASHED, path=str(target), original=str(path))
        )
        return True

    def removed_directory(self, path: Path) -> None:
        self.entries.append(JournalEntry(action=ReverseAction.RECREATE_DIRECTORY, path=str(path)))

    def dump(self) -> list[dict[str, object]]:
        return [entry.model_dump(mode="json") for entry in self.entries]


def undo_entries(entries: list[JournalEntry], *, dry_run: bool) -> UndoReport:
    """Replay in reverse, checking new fingerprints and any guards available in older journals."""

    report = UndoReport(dry_run=dry_run)
    for entry in reversed(entries):
        step = _undo_one(entry, dry_run=dry_run)
        report.steps.append(step)
        if step.status in {"done", "would-do"}:
            report.done += 1
            if entry.action is ReverseAction.MOVE_BACK and entry.detail == "media" and entry.asset_id:
                report.restored_assets[entry.asset_id] = entry.original or ""
        elif step.status == "error":
            report.errors += 1
        else:
            report.skipped += 1
    return report


def _undo_one(entry: JournalEntry, *, dry_run: bool) -> UndoStep:
    path = Path(entry.path)

    def step(status: str, reason: str | None = None) -> UndoStep:
        return UndoStep(
            action=entry.action, path=entry.path, original=entry.original, status=status, reason=reason
        )

    ok = "would-do" if dry_run else "done"
    try:
        if entry.action is ReverseAction.RECREATE_DIRECTORY:
            if path.is_dir():
                return step("skipped", "directory already exists")
            if not dry_run:
                path.mkdir(parents=True, exist_ok=True)
            return step(ok)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return step("skipped", "file no longer at organized location")
        if entry.is_symlink != stat.S_ISLNK(info.st_mode) or not (
            stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
        ):
            return step("skipped", "file type changed since organize")
        if entry.size is not None and entry.size != info.st_size:
            return step("skipped", "file changed since organize")
        if entry.fingerprint is not None and entry.fingerprint != _file_fingerprint(
            path,
            info,
            full=entry.fingerprint.startswith("sha256:"),
        ):
            return step("skipped", "file changed since organize")
        if entry.action in {ReverseAction.MOVE_BACK, ReverseAction.RESTORE_TRASHED}:
            original = Path(entry.original or "")
            if not entry.original:
                return step("error", "journal entry has no original path")
            if original.exists() or original.is_symlink():
                return step("skipped", "original location is occupied")
            if not dry_run:
                original.parent.mkdir(parents=True, exist_ok=True)
                try:
                    move_new(path, original)
                except FileExistsError:
                    return step("skipped", "original location is occupied")
            return step(ok)
        if entry.action is ReverseAction.DELETE_CREATED:
            if not dry_run:
                os.unlink(path)
            return step(ok)
        if entry.action is ReverseAction.RESTORE_TEXT:
            if entry.previous_text is None:
                return step("error", "no backup text")
            if not dry_run:
                write_text(path, entry.previous_text)
            return step(ok)
    except (OSError, ValueError) as exc:
        return step("error", str(exc))
    return step("error", "unknown action")
