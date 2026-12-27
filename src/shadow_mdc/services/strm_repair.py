"""Conservative repair of offline export receipts. Never contact a downloader."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from ..db.models import PanOfflineTask
from ..db.repository import Repository
from ..media.atomicfile import write_text
from .openlist import code_pattern
from .pan import PanSettings
from .path_filter import MediaPathFilter
from .strm_export import (
    SIDECAR_NAME,
    _digest_file,
    _digests,
    _legacy_stream_digest,
    _publish_sidecar,
    _sidecar,
    excluded_video,
    read_sidecar,
)


@dataclass(frozen=True)
class ReceiptPlan:
    task_id: str
    work_id: str
    code: str
    original: Path
    primary: Path
    manifest_digest: str
    quarantine: tuple[str, ...]
    order: tuple[str, ...]


def plan_receipt(
    task: PanOfflineTask,
    code: str | None,
    cfg: PanSettings,
    scope: str,
    rules: MediaPathFilter,
) -> ReceiptPlan | None:
    """Require agreement between the receipt, manifest, source, and a surviving coded video."""
    if not task.strm_path or not cfg.strm_output_root or task.status not in ("done", "completed"):
        return None
    if not code or not task.work_id or task.backend != "openlist" or cfg.pan_backend != "openlist":
        return None
    root = Path(cfg.strm_output_root)
    original = Path(task.strm_path)
    directory = original.parent
    if not directory.is_relative_to(root):
        return None
    if directory.resolve() != root.resolve() / directory.relative_to(root):
        return None
    if ".." in directory.parts or directory == root:
        return None
    sidecar = directory / SIDECAR_NAME
    digest = _digest_file(sidecar)
    data = _sidecar(directory)
    version = data.get("version")
    if not digest or version not in (1, 2) or data.get("pending") or data.get("work_id") != task.work_id:
        return None
    if version == 2 and data.get("source_scope") != scope:
        return None
    if data.get("source_scope") and data["source_scope"] != scope:
        return None
    entries = read_sidecar(directory, work_id=task.work_id)
    raw = data.get("entries")
    if not isinstance(raw, list) or len(entries) != len(raw) or len(entries) < 2:
        return None
    names = {entry.name for entry in entries}
    if len(names) != len(entries) or original.name not in names:
        return None
    pattern = code_pattern(code)
    if not pattern or not pattern.fullmatch(str(data.get("code") or "")):
        return None
    ads: list[str] = []
    matching: list[str] = []
    other: list[str] = []
    for entry in entries:
        if not entry.is_openlist or not entry.name.endswith(".strm") or entry.remote_path != entry.file_id:
            return None
        if (
            ".." in Path(entry.file_id).parts
            or not task.remote_path
            or not Path(entry.file_id).is_relative_to(task.remote_path)
        ):
            return None
        video = Path(entry.file_id).name
        if excluded_video(entry.file_id, rules):
            ads.append(entry.name)
        elif pattern.search(video):
            matching.append(entry.name)
        else:
            other.append(entry.name)
    if not matching:
        return None
    order = tuple(matching + other)
    if not ads and matching[0] == original.name and tuple(e.name for e in entries) == order:
        return None
    managed = _digests(data, "managed")
    for entry in entries:
        actual = _digest_file(directory / entry.name)
        if not actual or actual != _legacy_stream_digest(cfg, entry):
            return None
        if version == 2 and managed.get(entry.name) != actual:
            return None
    return ReceiptPlan(
        task.id,
        task.work_id,
        code,
        original,
        directory / matching[0],
        digest,
        tuple(ads),
        order,
    )


def apply_receipt(
    plan: ReceiptPlan,
    repo: Repository,
    cfg: PanSettings,
    scope: str,
    rules: MediaPathFilter,
    backup: Path,
) -> bool:
    """Offline maintenance only. Revalidate after planning and preserve all affected files."""
    task = repo.get_pan_offline_task(plan.task_id)
    work = repo.get_work(plan.work_id)
    if not task or not work or plan_receipt(task, work.primary_code, cfg, scope, rules) != plan:
        return False
    directory = plan.original.parent
    if not cfg.strm_output_root or backup.resolve().is_relative_to(Path(cfg.strm_output_root).resolve()):
        raise ValueError("A separate backup root is required")
    if Path(plan.task_id).name != plan.task_id or plan.task_id in ("", ".", ".."):
        raise ValueError("Invalid receipt identifier")
    saved = backup / plan.task_id
    saved.mkdir(parents=True, mode=0o700, exist_ok=False)
    data = _sidecar(directory)
    raw = data["entries"]
    assert isinstance(raw, list)
    by_name = {entry["name"]: entry for entry in raw}
    for name in (SIDECAR_NAME, *plan.quarantine):
        path = directory / name
        with (saved / name).open("xb") as dest:
            dest.write(path.read_bytes())
            dest.flush()
            os.fsync(dest.fileno())
        if not _digest_file(path) or _digest_file(path) != _digest_file(saved / name):
            raise OSError("Export backup verification failed")
    write_text(
        saved / "receipt.json",
        json.dumps(
            {
                "original": str(plan.original),
                "primary": str(plan.primary),
                "work_id": plan.work_id,
                "files": plan.quarantine,
                "manifest": plan.manifest_digest,
            },
            ensure_ascii=False,
        ),
    )
    if plan_receipt(task, work.primary_code, cfg, scope, rules) != plan:
        return False
    data["entries"] = [by_name[name] for name in plan.order]
    managed = data.get("managed")
    if isinstance(managed, dict):
        for name in plan.quarantine:
            managed.pop(name, None)
    try:
        _publish_sidecar(directory, data)
        for name in plan.quarantine:
            path = directory / name
            if path.is_symlink() or _digest_file(path) != _digest_file(saved / name):
                raise OSError("Export changed during repair")
            path.unlink()
        repo.update_pan_offline_task(task, strm_path=str(plan.primary))
    except Exception:
        for name in plan.quarantine:
            if not os.path.lexists(directory / name):
                write_text(directory / name, (saved / name).read_text(encoding="utf-8"))
        write_text(directory / SIDECAR_NAME, (saved / SIDECAR_NAME).read_text(encoding="utf-8"))
        raise
    return True
