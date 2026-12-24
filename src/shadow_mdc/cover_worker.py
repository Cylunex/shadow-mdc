"""Opt-in, single-host Linux OpenList poster worker. No network on import."""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from PIL import Image, ImageStat
from pydantic import BaseModel, JsonValue, TypeAdapter

from .media.keyframe import HEAD, MIN_INTERVAL, PREFIX, Selected, Skip, Stop, Transfer, capture
from .services.openlist import path_within
from .services.pan import PanSettings
from .skill_cli import _http_call, _read_config
from .skill_operations import CoverCandidate, Receipt

DAY = 86400
DAILY_LIMIT = 12


class Page(BaseModel):
    items: list[CoverCandidate]
    next: str | None


class Entry(BaseModel):
    work_id: str
    started: float
    status: str = "reserved"
    requests: int = 0
    received: int = 0
    source_size: int = 0
    key_time: float | None = None
    selected_time: float | None = None
    frame: int | None = None
    luma: float | None = None
    elapsed: float = 0
    version: int = 1
    header_bytes: int = 0
    index_mode: str = ""
    extra_index: int = 0
    gaps: list[float] = []
    width: int | None = None
    height: int | None = None


class Journal(BaseModel):
    entries: dict[str, Entry] = {}
    history: list[Entry] = []
    resume_at: float = 0

    def save(self, path: Path) -> None:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as out:
            out.write(self.model_dump_json().encode())
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(out.name, path)

    def retryable(self, item: CoverCandidate) -> bool:
        previous = self.entries.get(digest(item))
        return bool(
            previous
            and previous.work_id == item.work_id
            and (
                (previous.version == 1 and previous.status in {"over_budget", "index_not_in_head"})
                or previous.status == "screened_out"
            )
        )

    def reserve(self, item: CoverCandidate, path: Path, *, retry: bool = False) -> Entry:
        now = time.time()
        recent = sum(e.started > now - DAY for e in (*self.entries.values(), *self.history))
        if now < self.resume_at or recent >= DAILY_LIMIT:
            raise Stop("cooldown_or_quota")
        key = digest(item)
        if retry:
            if not self.retryable(item):
                raise Skip("not_retryable")
            self.history.append(self.entries[key])
        elif key in self.entries:
            raise Skip("already_attempted")
        self.entries[key] = e = Entry(work_id=item.work_id, started=now, version=2)
        # A crash cannot release the cooldown or make this attempt eligible again.
        self.resume_at = now + DAY
        self.save(path)
        return e


def digest(item: CoverCandidate) -> str:
    return hashlib.sha256(item.info_hash.upper().encode()).hexdigest()


class Client:
    def __init__(self, config: Path) -> None:
        self.config = _read_config(config)
        self.path = config
        if self.config.transport != "http" or urlsplit(self.config.base_url).hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise Stop("require_local_mdc")

    def call(self, name: str, **args: object) -> JsonValue:
        msg = json.dumps({"name": name, "arguments": args}).encode()
        reply = _http_call(self.config, self.path, msg)
        if not isinstance(reply, dict) or reply.get("ok") is not True or reply.get("capability") != name:
            raise Stop("mdc_operation")
        return reply["result"]

    def idle(self) -> None:
        if self.call("intake.jobs", status="running", limit=1) != []:
            raise Stop("offline_queue_active")

    def candidates(self) -> Iterator[CoverCandidate]:
        after = ""
        while True:
            page = Page.model_validate(self.call("intake.cover_candidates", after=after))
            yield from page.items
            if not page.next or page.next <= after:
                return
            after = page.next

    def ready(self, item: CoverCandidate) -> bool:
        current = Page.model_validate(self.call("intake.cover_candidates", task_id=item.task_id))
        receipts = TypeAdapter(list[Receipt]).validate_python(
            self.call("intake.receipts", info_hashes=[item.info_hash])
        )
        return (
            current.items == [item]
            and len(receipts) == 1
            and receipts[0].job_id == item.task_id
            and (receipts[0].work_id == item.work_id and receipts[0].exported and receipts[0].needs_cover)
        )

    def fill(self, item: CoverCandidate, jpeg: bytes) -> str:
        result = self.call(
            "works.fill_cover",
            source="openlist-frame",
            work_id=item.work_id,
            task_id=item.task_id,
            info_hash=item.info_hash,
            image_base64=base64.b64encode(jpeg).decode(),
        )
        if isinstance(result, dict) and result.get("outcome") == "skipped":
            return "skipped"
        if not isinstance(result, dict) or result.get("outcome") != "filled":
            raise Stop("write_unknown")
        detail = self.call("works.detail", work_id=item.work_id)
        if not isinstance(detail, dict) or not detail.get("artwork"):
            raise Stop("readback_failed")
        return "filled"


def locator(item: CoverCandidate, cfg: PanSettings, data: Path) -> str | None:
    path = Path(item.strm_path)
    strm_base = cfg.openlist_strm_base_url or cfg.openlist_base_url
    if (
        not cfg.strm_enabled
        or cfg.pan_backend != "openlist"
        or not cfg.strm_output_root
        or not cfg.openlist_base_url
        or not strm_base
        or not cfg.openlist_offline_path
        or not path.is_file()
        or path.is_symlink()
        or path.suffix.lower() != ".strm"
        or not path.resolve().is_relative_to(Path(cfg.strm_output_root).resolve())
        or path.stat().st_size > 8192
    ):
        return None
    folder = data / "artwork" / item.work_id
    if folder.is_symlink() or (
        folder.exists() and any(p.stem.lower() in {"poster", "thumb", "fanart"} for p in folder.iterdir())
    ):
        return None
    siblings = list(path.parent.iterdir())
    if sum(p.suffix.lower() == ".strm" for p in siblings) != 1 or any(
        p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".avif"} for p in siblings
    ):
        return None
    text = path.read_text().strip()
    if not text or not text.isascii() or len(text.splitlines()) != 1:
        return None
    base = urlsplit(strm_base)
    parsed = urlsplit(text)
    prefix = base.path.rstrip("/") + "/d"
    if (
        parsed.netloc != base.netloc
        or parsed.scheme != base.scheme
        or parsed.fragment
        or not parsed.path.startswith(prefix + "/")
        or set(parse_qs(parsed.query)) - {"sign"}
    ):
        return None
    suffix = parsed.path[len(prefix) :]
    remote = unquote(suffix)
    if (
        not remote.lower().endswith(".mp4")
        or ".." in remote.split("/")
        or "\\" in remote
        or not path_within(remote, item.remote_path)
        or not path_within(remote, cfg.openlist_offline_path)
    ):
        return None
    fetch_base = cfg.openlist_base_url.rstrip("/")
    return f"{fetch_base}/d{suffix}" + (f"?{parsed.query}" if parsed.query else "")


def encode(frame: Selected) -> bytes:
    with Image.open(BytesIO(frame.image), formats=["PNG"]) as decoded:
        image = decoded.convert("RGB")
    if ImageStat.Stat(image.convert("L")).stddev[0] < 20:
        raise Skip("flat")
    image.thumbnail((1280, 1280))
    with BytesIO() as out:
        image.save(out, "JPEG", quality=92)
        return out.getvalue()


def batch(
    client: Client, data: Path, limit: int, apply: bool, retry_ids: frozenset[str] = frozenset()
) -> None:
    path = data / "pan" / "frame-covers.json"
    cfg = PanSettings.model_validate_json((data / "pan" / "config.json").read_bytes())
    journal = Journal.model_validate_json(path.read_bytes()) if path.exists() else Journal()
    if apply and (not shutil.which("ffprobe") or not shutil.which("ffmpeg")):
        raise Stop("missing_decoder")
    attempts = 0
    seen = {e.work_id for e in journal.entries.values()} - retry_ids
    for item in client.candidates():
        if retry_ids:
            if item.work_id not in retry_ids or not journal.retryable(item):
                continue
        elif digest(item) in journal.entries:
            continue
        if item.work_id in seen or not locator(item, cfg, data):
            continue
        if not client.ready(item):
            continue
        seen.add(item.work_id)
        if not apply:
            print(json.dumps({"planned": item.work_id}), flush=True)
        else:
            delay = journal.resume_at - time.time()
            if delay > MIN_INTERVAL + 5:
                raise Stop("cooldown")
            if delay > 0:
                time.sleep(delay + 0.1)
            client.idle()
            url = locator(item, cfg, data)
            if not url or not client.ready(item):
                continue
            prior = journal.entries.get(digest(item))
            # Missing moov in the previous prefix: use only the box headers to locate mdat's end.
            header = PREFIX if prior and prior.status == "index_not_in_head" else HEAD
            transfer = Transfer(url, size=prior.source_size if prior else 0, header_bytes=header)
            entry = journal.reserve(item, path, retry=bool(retry_ids))
            print(json.dumps({"reserved": item.work_id}), flush=True)
            try:

                def before_segment(item: CoverCandidate = item, url: str = transfer.url) -> None:
                    client.idle()
                    if locator(item, cfg, data) != url or not client.ready(item):
                        raise Skip("changed")

                frame = capture(transfer, before_segment)
                entry.width, entry.height = frame.width, frame.height
                entry.key_time = frame.key_time
                entry.selected_time = frame.selected_time
                entry.frame = frame.frame
                entry.luma = frame.luma
                jpeg = encode(frame)
                if locator(item, cfg, data) != url or not client.ready(item):
                    raise Skip("changed")
                entry.status = client.fill(item, jpeg)
            except Skip as exc:
                entry.status = str(exc)
            except Exception as exc:
                entry.status = str(exc) if isinstance(exc, Stop) else type(exc).__name__
                journal.resume_at = time.time() + DAY
                raise
            finally:
                entry.received = transfer.received
                entry.requests = transfer.requests
                entry.header_bytes = min(transfer.received, transfer.header_bytes)
                entry.index_mode = transfer.index_mode
                entry.extra_index = transfer.extra_index
                entry.gaps = transfer.gaps
                entry.source_size = transfer.size
                entry.elapsed = round(time.time() - entry.started, 3)
                journal.save(path)
                print(entry.model_dump_json(), flush=True)
            journal.resume_at = time.time() + MIN_INTERVAL
            journal.save(path)
        attempts += 1
        if attempts >= limit:
            break
    print(json.dumps({"attempts": attempts, "applied_mode": apply}))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--limit", type=int, choices=range(1, 4), default=1)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--retry-work-id", action="append", default=[], help="Retry a named legacy index/budget skip once"
    )
    args = parser.parse_args()
    if len(args.retry_work_id) > args.limit or any(not s.strip() for s in args.retry_work_id):
        parser.error("provide at most --limit nonempty work IDs")
    os.umask(0o077)
    try:
        with (args.data_dir / "pan" / "frame-covers.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            batch(
                Client(args.config),
                args.data_dir,
                args.limit,
                args.apply,
                frozenset(args.retry_work_id),
            )
        return 0
    except Exception as exc:
        print(
            json.dumps({"stopped": str(exc) if isinstance(exc, Stop) else type(exc).__name__}),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
