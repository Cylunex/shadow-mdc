"""Sequential CLI batches with private, atomic per-item receipts and explicit resumption."""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .media.magnets import info_hash_from_uri
from .normalize_code import catalog_code_key, normalize_code


class BatchCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="intake.item", min_length=1, max_length=100)
    arguments: dict[str, JsonValue]


class BatchManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    calls: list[BatchCall] = Field(min_length=1, max_length=50000)


class BatchItem(BaseModel):
    state: Literal["pending", "unknown", "done", "failed"] = "pending"
    outcome: str = "pending"
    result: JsonValue = None


class BatchReceipt(BaseModel):
    digest: str
    items: list[BatchItem]


class ReceiptHeader(BaseModel):
    digest: str
    total: int


class ReceiptEvent(BaseModel):
    index: int = Field(ge=0)
    item: BatchItem


def _append(path: Path, record: ReceiptHeader | ReceiptEvent) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(record.model_dump_json() + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _load_receipt(path: Path, digest: str, total: int, *, repair: bool = True) -> BatchReceipt:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("batch receipt must be a regular file")
    flags = os.O_RDWR if repair else os.O_RDONLY
    with os.fdopen(os.open(path, flags | os.O_NOFOLLOW), "r+b" if repair else "rb") as stream:
        if os.fstat(stream.fileno()).st_mode & 0o077:
            raise ValueError("batch receipt must have permissions 0600")
        first = stream.readline()
        if not first.endswith(b"\n"):
            raise ValueError("batch receipt header is incomplete")
        header = ReceiptHeader.model_validate_json(first)
        if header.digest != digest or header.total != total:
            raise ValueError("manifest changed; use a separate receipt for a new batch")
        receipt = BatchReceipt(digest=digest, items=[BatchItem() for _ in range(total)])
        boundary = len(first)
        for line in stream:
            if not line.endswith(b"\n"):
                # Only the writer can repair an interrupted append. The previous
                # durable event (unknown before dispatch) remains authoritative.
                if repair:
                    stream.truncate(boundary)
                break
            event = ReceiptEvent.model_validate_json(line)
            if event.index >= total:
                raise ValueError("invalid batch receipt item")
            # Completed results can be large. Keep the evidence on disk and
            # retain only unresolved responses for batch-check.
            if event.item.state != "unknown":
                event.item.result = None
            receipt.items[event.index] = event.item
            boundary += len(line)
    return receipt


def _uncertain(result: JsonValue, name: str) -> bool:
    """A write is retryable as a failure only after a definitive response."""
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        return True
    if result.get("capability", name) != name:
        return True
    error = result.get("error")
    status = result.get("status")
    if isinstance(error, dict):
        # SSH wraps the HTTP status inside its CLI error envelope.
        if error.get("code") in ("connection_error", "invalid_input_or_config"):
            return True
        if status is None:
            status = error.get("status")
    if status is not None and (
        not isinstance(status, int)
        or status < 200
        or status == 408
        or status >= 500
        or (status >= 300 and result["ok"])
    ):
        return True
    return result["ok"] is True and "result" not in result


def check_batch(
    manifest_path: Path,
    receipt_path: Path,
    call: Callable[[str, dict[str, JsonValue]], JsonValue],
) -> dict[str, JsonValue]:
    """Read original evidence for unknown items without replaying operations."""
    manifest = BatchManifest.model_validate_json(manifest_path.read_text())
    digest = hashlib.sha256(manifest.model_dump_json().encode()).hexdigest()
    if receipt_path.is_symlink():
        raise ValueError("batch receipt must be a regular file")
    receipt = _load_receipt(receipt_path, digest, len(manifest.calls), repair=False)
    rows: list[JsonValue] = []
    for index, (operation, item) in enumerate(zip(manifest.calls, receipt.items, strict=True)):
        if item.state != "unknown":
            continue
        body = item.result.get("result") if isinstance(item.result, dict) else None
        job = body.get("job") if isinstance(body, dict) else None
        if not isinstance(job, dict) and isinstance(body, dict):
            job = body.get("offline_task")
        job_id = (job.get("job_id") or job.get("id")) if isinstance(job, dict) else None
        task_id = body.get("task_id") if isinstance(body, dict) else None
        code = operation.arguments.get("code")
        work_id = operation.arguments.get("work_id")
        raw_hash = operation.arguments.get("info_hash")
        raw_magnet = operation.arguments.get("magnet")
        info_hash = (
            raw_hash.strip().upper()
            if isinstance(raw_hash, str) and len(raw_hash.strip()) == 40
            else info_hash_from_uri(raw_magnet)
            if isinstance(raw_magnet, str) and raw_magnet
            else None
        )
        target: dict[str, JsonValue]
        if isinstance(job_id, str) and job_id:
            lookup, target = "intake.job", {"job_id": job_id}
        elif isinstance(task_id, str) and task_id:
            lookup, target = "tasks.get", {"task_id": task_id}
        elif (
            isinstance(work_id, str)
            and work_id
            and operation.name
            in {
                "works.want",
                "works.tags",
                "works.update",
                "works.fill",
                "classifications.fill",
                "classifications.assign",
            }
        ):
            lookup = (
                "classifications.work" if operation.name.startswith("classifications.") else "works.detail"
            )
            target = {"work_id": work_id}
        elif isinstance(code, str) and code:
            lookup, target = "intake.status", {"code": code}
        elif info_hash:
            lookup, target = "intake.receipts", {"info_hashes": [info_hash]}
        else:
            lookup, target = "", {}
        row: dict[str, JsonValue] = {
            "index": index,
            "request_ref": f"{digest}:{index}",
            "capability": operation.name,
            "state": "unknown",
        }
        if lookup:
            result = call(lookup, target)
            value = result.get("result") if isinstance(result, dict) and result.get("ok") is True else None
            if lookup == "intake.receipts" and isinstance(value, list) and len(value) == 1:
                value = value[0]
            if isinstance(value, dict):
                public_fields: tuple[str, ...] = (
                    "id",
                    "job_id",
                    "code",
                    "status",
                    "state",
                    "stage",
                    "work_id",
                    "in_catalog",
                    "in_library",
                    "subtitle",
                    "info_hash",
                    "exported",
                )
                if lookup == "classifications.work":
                    public_fields += ("contents", "types", "forms", "languages", "regions", "release_year")
                elif lookup == "works.detail":
                    public_fields += ("want_list", "tags", "primary_code", "field_locks")
                evidence = {key: value[key] for key in public_fields if key in value}
                jobs = value.get("jobs")
                if isinstance(jobs, list):
                    evidence["jobs"] = [
                        {key: candidate[key] for key in public_fields if key in candidate}
                        for candidate in jobs[:8]
                        if isinstance(candidate, dict)
                    ]
                row["evidence"] = evidence
            row["lookup"] = lookup
            row["target"] = target
        rows.append(row)
    return {
        "ok": not rows,
        "unknown": rows,
        "total": len(receipt.items),
        "states": dict(Counter(item.state for item in receipt.items)),
    }


def run_batch(
    manifest_path: Path,
    receipt_path: Path,
    call: Callable[[str, dict[str, JsonValue]], JsonValue],
    *,
    retry_failed: bool = False,
    retry_unknown: bool = False,
    pace_seconds: float = 0.25,
) -> dict[str, JsonValue]:
    """Run each call once; leave interrupted writes unknown until the caller reconciles them."""
    manifest = BatchManifest.model_validate_json(manifest_path.read_text())
    digest = hashlib.sha256(manifest.model_dump_json().encode()).hexdigest()
    receipt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = receipt_path.with_name(receipt_path.name + ".lock")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "w") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if receipt_path.exists() or receipt_path.is_symlink():
            receipt = _load_receipt(receipt_path, digest, len(manifest.calls))
        else:
            receipt = BatchReceipt(digest=digest, items=[BatchItem() for _ in manifest.calls])
            _append(receipt_path, ReceiptHeader(digest=digest, total=len(manifest.calls)))
        for index, (operation, item) in enumerate(zip(manifest.calls, receipt.items, strict=True)):
            if item.state == "done" or (item.state == "failed" and not retry_failed):
                continue
            if item.state == "unknown" and not retry_unknown:
                break
            item.state, item.outcome, item.result = "unknown", "unknown", None
            _append(receipt_path, ReceiptEvent(index=index, item=item))
            # Exceptions deliberately leave the checkpoint unknown; never blindly replay writes.
            result = call(operation.name, operation.arguments)
            item.result = result
            body = result.get("result") if isinstance(result, dict) else None
            if _uncertain(result, operation.name):
                _append(receipt_path, ReceiptEvent(index=index, item=item))
                break
            if (isinstance(result, dict) and result.get("ok") is False) or (
                isinstance(body, dict) and body.get("outcome") in ("failed", "error")
            ):
                item.state, item.outcome = "failed", "failed"
            else:
                item.state = "done"
                item.outcome = (
                    str(body.get("outcome") or body.get("action") or "completed")
                    if isinstance(body, dict)
                    else "completed"
                )
            _append(receipt_path, ReceiptEvent(index=index, item=item))
            item.result = None
            if pace_seconds and index + 1 < len(manifest.calls):
                time.sleep(pace_seconds)
        counts = Counter(item.outcome for item in receipt.items)
        return {
            "ok": all(item.state == "done" for item in receipt.items),
            "total": len(receipt.items),
            "counts": dict(counts),
            "receipt": str(receipt_path.resolve()),
        }


def prepare_batch(
    query: dict[str, JsonValue],
    arguments: dict[str, JsonValue],
    name: str,
    output: Path,
    call: Callable[[str, dict[str, JsonValue]], JsonValue],
    *,
    source_pages: int = 0,
) -> dict[str, JsonValue]:
    """Freeze catalog IDs or discover pages into a reviewable manifest before any business write."""
    if output.exists():
        raise ValueError("manifest already exists; use another output path")
    allowed = {"works.fill", "works.tags", "works.want", "classifications.fill", "classifications.assign"}
    if (source_pages and name != "intake.item") or (not source_pages and name not in allowed):
        raise ValueError("unsupported prepared operation")
    calls: list[BatchCall] = []
    seen: set[str] = set()
    cursors: set[str] = set()
    page = int(str(query.get("page", 1)))
    values = dict(query)
    while True:
        result = call("discover.browse" if source_pages else "works.query", values)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ValueError("batch selection failed")
        body = result.get("result")
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            raise ValueError("invalid batch selection result")
        items = body["items"]
        assert isinstance(items, list)
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("invalid selection item")
            if source_pages:
                code = item.get("code")
                external_id = item.get("external_id")
                provider = item.get("provider") or query.get("provider", "javdb")
                if isinstance(code, str) and code.strip():
                    canonical = catalog_code_key(code)
                    identity = "code:" + (canonical or normalize_code(code))
                    args: dict[str, JsonValue] = {**arguments, "code": canonical or code.strip()}
                elif (
                    isinstance(external_id, str)
                    and external_id.strip()
                    and isinstance(provider, str)
                    and provider.strip()
                ):
                    identity = "provider:" + provider + ":" + external_id
                    args = {**arguments, "external_ids": {provider: external_id}}
                else:
                    raise ValueError("discover item has no supported identity")
            else:
                work_id = item.get("id")
                if not isinstance(work_id, str) or not work_id.strip():
                    raise ValueError("catalog item has no work ID")
                identity = work_id
                args = {**arguments, "work_id": work_id}
            if identity not in seen:
                seen.add(identity)
                calls.append(BatchCall(name=name, arguments=args))
                if len(calls) > 50000:
                    raise ValueError("split batches larger than 50000 works")
        if source_pages:
            source_pages -= 1
            if not source_pages or not body["items"]:
                break
            page += 1
            values = {**query, "page": page}
        else:
            cursor = body.get("next_cursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or cursor in cursors:
                raise ValueError("invalid or repeated catalog cursor")
            cursors.add(cursor)
            values = {**query, "cursor": cursor}
    if not calls:
        return {"ok": True, "total": 0, "manifest": None}
    manifest = BatchManifest(calls=calls)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Exclusive create so preparation cannot silently replace another batch.
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(manifest.model_dump_json(indent=2))
    return {"ok": True, "total": len(calls), "manifest": str(output.resolve())}
