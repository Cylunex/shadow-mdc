#!/usr/bin/env python3
"""Seed this week's top VR works (+ actors/posters) into the local catalog.

Not limited to JAV. Prefer running on the **box** (FANZA GraphQL + public VR
pages), then ``scripts/sync_catalog_to_nas.sh`` / ``--sync-nas``.

Does not replace curated yearly ``jav-vr-yearly-top``. Magnets save-only; no 115.

Example::

    PYTHONPATH=src .venv/bin/python scripts/seed_weekly_vr.py --limit 10 --dry-run
    PYTHONPATH=src .venv/bin/python scripts/seed_weekly_vr.py --limit 10 --sync-nas
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from shadow_mdc.config import Settings
from shadow_mdc.http_clients import ExternalAsyncClient  # noqa: E402
from shadow_mdc.services.seed_auto_offline import auto_offline_new_works
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.providers.base import ProviderRegistry
from shadow_mdc.providers.fanza import FanzaProvider
from shadow_mdc.providers.javdb import JavDBProvider
from shadow_mdc.providers.javdb_api import build_javdb_app_api  # noqa: E402
from shadow_mdc.services.discover import DiscoverService
from shadow_mdc.services.weekly_vr_seed import seed_weekly_vr
from shadow_mdc.services.post_ingest import run_script_with_post_ingest  # noqa: E402

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


def _http_client(settings: Settings, *, max_connections: int) -> httpx.AsyncClient:
    return ExternalAsyncClient(
        timeout=settings.request_timeout_seconds,
        follow_redirects=True,
        headers={
            "User-Agent": _BROWSER_UA,
            "Accept-Language": "ja,zh-CN;q=0.9,en-US;q=0.8,en;q=0.7",
        },
        proxy=settings.proxy_url,
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=0,
        ),
    )


def _maybe_sync_nas(*, data_dir: Path, dry_run: bool) -> int:
    script = ROOT / "scripts" / "sync_catalog_to_nas.sh"
    if not script.is_file():
        print(f"sync script missing: {script}", file=sys.stderr)
        return 2
    env = os.environ.copy()
    env["SOURCE_DATA_DIR"] = str(data_dir)
    cmd = [str(script)]
    if dry_run:
        cmd.append("--dry-run")
    print(f"==> post-seed NAS sync: {' '.join(cmd)}")
    completed = subprocess.run(cmd, cwd=str(ROOT), env=env, check=False)
    return int(completed.returncode)


async def _run(arguments: argparse.Namespace) -> int:
    updates: dict[str, object] = {}
    if arguments.data_dir is not None:
        updates["data_dir"] = arguments.data_dir
    if arguments.database_url is not None:
        updates["database_url"] = arguments.database_url
    settings = Settings()
    if updates:
        settings = settings.model_copy(update=updates)
    settings.ensure_directories()

    database = Database(settings.database_url)
    database.initialize()

    client = _http_client(settings, max_connections=settings.provider_concurrency + 2)
    javdb = JavDBProvider(client, settings.javdb_base_url, settings.request_retries)
    fanza = FanzaProvider(client, settings.fanza_base_url, settings.request_retries)
    providers = ProviderRegistry(
        [javdb, fanza],
        max_concurrent_calls=settings.provider_concurrency,
    )
    javdb_api = build_javdb_app_api(settings, client)
    javdb.bind_app_api(javdb_api)
    discover = DiscoverService(
        providers,
        javdb,
        fanza,
        r18_settings=settings,
        javdb_api=javdb_api,
    )

    try:
        with database.session() as session:
            result = await seed_weekly_vr(
                discover=discover,
                repo=Repository(session),
                data_dir=settings.data_dir,
                http_client=client,
                fanza=fanza,
                limit=arguments.limit,
                dry_run=arguments.dry_run,
                download_posters=not arguments.no_posters,
                artwork_max_bytes=settings.artwork_max_bytes,
                persist_log=not arguments.no_log,
            )
        offline_stats = None
        if arguments.auto_offline and not result.dry_run:
            new_ids = [item.work_id for item in result.seeded if item.created]
            offline_stats = await auto_offline_new_works(
                settings=settings, database=database, discover=discover, work_ids=new_ids
            )
    finally:
        await discover.aclose()
        await client.aclose()

    summary = {
        "run_date": result.run_date,
        "dry_run": result.dry_run,
        "sources": [
            {
                "source": item.source,
                "ok": item.ok,
                "items": item.items,
                "detail": item.detail[:200],
            }
            for item in result.sources
        ],
        "considered": len(result.considered),
        "seeded": [
            {
                "rank": item.rank,
                "code": item.code,
                "title": item.title,
                "actors": list(item.actors),
                "score": item.score,
                "created": item.created,
                "tags": list(item.tags),
                "source_provider": item.source_provider,
            }
            for item in result.seeded
        ],
        "skipped": len(result.skipped),
        "failures": [
            {"key": f.key, "code": f.code, "title": f.title, "error": f.error}
            for f in result.failures
        ],
        "run_log_path": result.run_log_path,
    }

    if arguments.json:
        print(result.model_dump_json(indent=2))
    else:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        worked = [s.source for s in result.sources if s.ok]
        skipped_sources = [s.source for s in result.sources if not s.ok]
        print(
            f"\nweekly-vr {result.run_date}: "
            f"considered={len(result.considered)} seeded={len(result.seeded)} "
            f"skipped={len(result.skipped)} failures={len(result.failures)} "
            f"sources_ok={worked} sources_skipped={skipped_sources}"
            + (" [dry-run]" if result.dry_run else "")
        )

    if offline_stats is not None:
        print("auto-offline: " + json.dumps(offline_stats.as_dict(), ensure_ascii=False))

    sync_rc = 0
    want_sync = arguments.sync_nas or os.environ.get("SHADOW_MDC_SYNC_NAS", "").strip() in {
        "1",
        "true",
        "yes",
    }
    if want_sync:
        if result.dry_run:
            print("skipping --sync-nas because this was a dry-run")
        elif not result.seeded:
            print("skipping --sync-nas because nothing was seeded")
        else:
            sync_rc = _maybe_sync_nas(data_dir=settings.data_dir, dry_run=False)

    if sync_rc != 0:
        return sync_rc
    hard_failures = [f for f in result.failures if not (f.error or "").startswith("source_skipped:")]
    return 1 if hard_failures and not result.seeded else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, help="max works to seed (default 10)")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="data directory (env SHADOW_MDC_DATA_DIR / Settings.data_dir)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="SQLAlchemy URL (env SHADOW_MDC_DATABASE_URL)",
    )
    parser.add_argument("--dry-run", action="store_true", help="score and select only; no DB writes")
    parser.add_argument("--no-posters", action="store_true", help="skip artwork download")
    parser.add_argument("--no-log", action="store_true", help="do not write data/weekly-vr-runs/*.json")
    parser.add_argument("--json", action="store_true", help="print full structured result JSON")
    parser.add_argument(
        "--sync-nas",
        action="store_true",
        help="after a successful non-dry seed, run scripts/sync_catalog_to_nas.sh",
    )
    parser.add_argument(
        "--auto-offline",
        dest="auto_offline",
        action="store_true",
        default=True,
        help="queue OpenList/115 offline (best code-matched magnet) for seeded works (default on)",
    )
    parser.add_argument("--no-auto-offline", dest="auto_offline", action="store_false")
    arguments = parser.parse_args()
    if arguments.limit < 1:
        raise SystemExit("--limit must be >= 1")
    raise SystemExit(asyncio.run(_run(arguments)))


if __name__ == "__main__":
    run_script_with_post_ingest(main)
