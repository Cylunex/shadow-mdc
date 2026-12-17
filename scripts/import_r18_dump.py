#!/usr/bin/env python3
"""Download (optional) and import the weekly r18.dev PostgreSQL dump into SQLite.

Keeps dump + SQLite under the data directory (NAS-only). Never commit these files.

Examples::

    PYTHONPATH=src .venv/bin/python scripts/import_r18_dump.py --dump /path/to.sql.gz
    SHADOW_MDC_DATA_DIR=/data/project/shadow-mdc/shared/data \
      .venv/bin/python scripts/import_r18_dump.py --refresh --proxy http://192.168.0.110:7893
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from shadow_mdc.config import Settings  # noqa: E402
from shadow_mdc.http_clients import ExternalClient  # noqa: E402
from shadow_mdc.services.r18_dump import (  # noqa: E402
    PROVIDER_ID,
    R18DumpStore,
    import_dump_to_sqlite,
)
from shadow_mdc.services.r18_dump_download import (  # noqa: E402
    LATEST_DUMP_URL,
    NetworkStallWatch,
    R18DumpDownloadError,
    download_latest_dump,
)
from shadow_mdc.services.r18_dump_refresh import dump_dir, resolve_proxy  # noqa: E402


def _download_latest(target_dir: Path, *, proxy: str | None, stall: NetworkStallWatch | None = None) -> Path:
    """Resumable download (Range + If-Range); a killed run continues from ``.part``."""

    last_report = [0]

    def report(done: int, total: int | None) -> None:
        if stall is not None:
            stall.beat()
        if done - last_report[0] >= 20 * 1024 * 1024 or (total is not None and done >= total):
            last_report[0] = done
            suffix = f" / {total / (1024 * 1024):.1f}" if total else ""
            print(f"  … {done / (1024 * 1024):.1f}{suffix} MiB", flush=True)

    print(f"Downloading {LATEST_DUMP_URL} …", flush=True)
    timeout = httpx.Timeout(60.0, read=600.0)
    with ExternalClient(proxy=proxy, timeout=timeout) as client:
        try:
            result = download_latest_dump(
                target_dir,
                client=client,
                progress=report,
                on_eof_probe_start=(stall.pause if stall is not None else None),
                on_eof_probe_done=(stall.resume if stall is not None else None),
                on_network_byte=(stall.beat if stall is not None else None),
            )
        except R18DumpDownloadError as exc:
            raise SystemExit(f"r18 dump download failed: {exc}") from exc
    if result.unchanged:
        print(f"Already have {result.path} ({result.source_date or 'unknown date'}); not re-downloaded")
    else:
        mode = "resumed" if result.resumed else "downloaded"
        print(
            f"Saved {result.path} ({result.path.stat().st_size} bytes, {mode} "
            f"{result.bytes_downloaded} bytes) from {result.final_url}"
        )
    return result.path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--dump", type=Path, default=None, help="Existing .sql.gz dump path")
    parser.add_argument("--sqlite", type=Path, default=None, help="Output SQLite path")
    parser.add_argument("--refresh", action="store_true", help="Download latest dump before import")
    parser.add_argument(
        "--proxy",
        default=os.environ.get("https_proxy")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("SHADOW_MDC_PROXY_URL"),
    )
    parser.add_argument("--progress-every", type=int, default=50_000)
    arguments = parser.parse_args()

    updates: dict[str, object] = {}
    if arguments.data_dir is not None:
        updates["data_dir"] = arguments.data_dir
    settings = Settings()
    if updates:
        settings = settings.model_copy(update=updates)
    settings.ensure_directories()

    dump_path = arguments.dump
    stall: NetworkStallWatch | None = None
    if arguments.refresh or dump_path is None:
        if dump_path is None and not arguments.refresh:
            existing = sorted(dump_dir(settings).glob("*.sql.gz"))
            if existing:
                dump_path = existing[-1]
                print(f"Using existing dump {dump_path}")
            else:
                arguments.refresh = True
        if arguments.refresh:
            stall = NetworkStallWatch(limit_seconds=300.0)
            dump_path = _download_latest(
                dump_dir(settings),
                proxy=resolve_proxy(settings, arguments.proxy),
                stall=stall,
            )
    assert dump_path is not None
    if not dump_path.is_file():
        print(f"dump not found: {dump_path}", file=sys.stderr)
        return 2

    sqlite_path = arguments.sqlite or settings.resolved_r18_dump_db()
    print(f"Importing {dump_path} → {sqlite_path} (provider={PROVIDER_ID})")
    # Pause network-stall budget for local SQLite parse/import (CPU/IO only) when refreshing.
    stats = import_dump_to_sqlite(
        dump_path,
        sqlite_path,
        progress_every=arguments.progress_every,
        on_import_start=(stall.pause if stall is not None else None),
        on_import_done=(stall.resume if stall is not None else None),
    )
    print(f"Done: videos={stats.videos} actresses={stats.actresses} tables={stats.tables}")
    with R18DumpStore(sqlite_path) as store:
        print(f"Meta: {store.meta()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
