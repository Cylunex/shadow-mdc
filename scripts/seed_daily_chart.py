#!/usr/bin/env python3
"""Seed today's top chart works (+ actors) from multi-list discover rankings.

Preferred when NAS cannot reach JavDB: run on the **box** (FANZA/DMM GraphQL
rankings work), then push with ``scripts/sync_catalog_to_nas.sh`` or pass
``--sync-nas``.

NAS direct (if JavDB reachable)::

    ssh nas 'cd /data/project/shadow-mdc/current && \\
      SHADOW_MDC_DATA_DIR=/data/project/shadow-mdc/shared/data \\
      SHADOW_MDC_DATABASE_URL=sqlite:////data/project/shadow-mdc/shared/data/shadow-mdc.db \\
      PYTHONPATH=src .venv/bin/python scripts/seed_daily_chart.py --limit 10'
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import get_args

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from shadow_mdc.config import Settings
from shadow_mdc.http_clients import ExternalAsyncClient  # noqa: E402
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.providers.base import ProviderRegistry
from shadow_mdc.providers.fanza import FanzaProvider
from shadow_mdc.providers.javdb import JavDBProvider
from shadow_mdc.providers.javdb_api import build_javdb_app_api  # noqa: E402
from shadow_mdc.providers.sukebei import SukebeiClient
from shadow_mdc.services.daily_chart_seed import DEFAULT_BROWSE_PROVIDERS, DEFAULT_LISTS, seed_daily_chart
from shadow_mdc.services.discover import DiscoverList, DiscoverService
from shadow_mdc.services.pan import PanService
from shadow_mdc.services.seed_auto_offline import (
    collect_new_seed_work_ids,
    enqueue_seeded_offline,
)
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


def _parse_lists(raw: str | None) -> tuple[DiscoverList, ...]:
    if not raw:
        return DEFAULT_LISTS
    allowed = set(get_args(DiscoverList))
    lists: list[DiscoverList] = []
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        if name not in allowed:
            raise SystemExit(f"unknown list: {name}; choose from {sorted(allowed)}")
        lists.append(name)  # type: ignore[arg-type]
    if not lists:
        raise SystemExit("at least one --lists value is required")
    return tuple(lists)


def _parse_providers(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_BROWSE_PROVIDERS
    allowed = {"javdb", "fanza"}
    providers: list[str] = []
    for part in raw.split(","):
        name = part.strip().casefold()
        if not name:
            continue
        if name not in allowed:
            raise SystemExit(f"unknown provider: {name}; choose from {sorted(allowed)}")
        if name not in providers:
            providers.append(name)
    if not providers:
        raise SystemExit("at least one --providers value is required")
    return tuple(providers)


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
    if settings.r18_service_config is None and not settings.resolved_r18_dump_db().is_file():
        print(
            f"note: r18 dump not found at {settings.resolved_r18_dump_db()}; "
            "offline intake fallback disabled",
            file=sys.stderr,
        )
    javdb_api = build_javdb_app_api(settings, client)
    javdb.bind_app_api(javdb_api)
    discover = DiscoverService(
        providers,
        javdb,
        fanza,
        r18_settings=settings,
        javdb_api=javdb_api,
        sukebei=SukebeiClient(client, retries=settings.request_retries),
    )
    browse_providers = _parse_providers(arguments.providers)

    offline_stats = None
    try:
        with database.session() as session:
            result = await seed_daily_chart(
                discover=discover,
                repo=Repository(session),
                data_dir=settings.data_dir,
                http_client=client,
                limit=arguments.limit,
                dry_run=arguments.dry_run,
                lists=_parse_lists(arguments.lists),
                provider=browse_providers,
                download_posters=not arguments.no_posters,
                artwork_max_bytes=settings.artwork_max_bytes,
                persist_log=not arguments.no_log,
            )
        # Auto-offline before closing discover (needs JavDB/Sukebei magnet fetch).
        if arguments.auto_offline and not arguments.dry_run:
            new_ids = collect_new_seed_work_ids(seeded=result.seeded, created_only=True)
            if new_ids:
                pan = PanService(data_dir=settings.data_dir, proxy_url=settings.proxy_url)
                offline_stats = await enqueue_seeded_offline(
                    database=database,
                    pan=pan,
                    discover=discover,
                    work_ids=new_ids,
                    data_dir=settings.data_dir,
                )
            else:
                offline_stats = None
    finally:
        await discover.aclose()
        await client.aclose()

    summary = {
        "run_date": result.run_date,
        "dry_run": result.dry_run,
        "lists_scanned": list(result.lists_scanned),
        "browse_sources": list(result.browse_sources),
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
                "source_fallback": item.source_fallback,
            }
            for item in result.seeded
        ],
        "skipped": len(result.skipped),
        "failures": [{"key": f.key, "error": f.error} for f in result.failures],
        "run_log_path": result.run_log_path,
    }

    if arguments.json:
        print(result.model_dump_json(indent=2))
    else:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print(
            f"\ndaily-chart {result.run_date}: "
            f"considered={len(result.considered)} seeded={len(result.seeded)} "
            f"skipped={len(result.skipped)} failures={len(result.failures)}"
            + (" [dry-run]" if result.dry_run else "")
        )

    if arguments.dry_run:
        print("auto-offline: skipped (dry-run)")
    elif not arguments.auto_offline:
        print("auto-offline: disabled")
    elif offline_stats is None:
        print("auto-offline: no newly created works")
    else:
        print("auto-offline: " + json.dumps(offline_stats.as_dict(), ensure_ascii=False))
        will_sync = bool(getattr(arguments, "sync_nas", False)) or os.environ.get(
            "SHADOW_MDC_SYNC_NAS", ""
        ).strip().casefold() in {"1", "true", "yes"}
        if offline_stats.skipped_pan and will_sync:
            print(
                "note: box pan/OpenList not ready — skipped local offline; "
                "NAS post-sync enqueue will submit 115 via OpenList",
                file=sys.stderr,
            )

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
    return 1 if result.failures and not result.seeded else 0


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
    parser.add_argument(
        "--lists",
        default=None,
        help=(
            "comma-separated discover lists (default: rankings_daily,weekly,monthly,latest). "
            "JavDB-only extras: rankings_<daily|weekly|monthly>_<uncensored|western|fc2>, "
            "top250 (needs SHADOW_MDC_JAVDB_API_TOKEN)"
        ),
    )
    parser.add_argument(
        "--providers",
        default=None,
        help="comma-separated browse providers (default: javdb,fanza)",
    )
    parser.add_argument("--dry-run", action="store_true", help="score and select only; no DB writes")
    parser.add_argument("--no-posters", action="store_true", help="skip artwork download")
    parser.add_argument("--no-log", action="store_true", help="do not write data/daily-chart-runs/*.json")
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
        help="after seeding new works, pick best magnet (code-match) and queue OpenList/115 offline (default on)",
    )
    parser.add_argument(
        "--no-auto-offline",
        dest="auto_offline",
        action="store_false",
        help="do not auto-submit offline for newly seeded works",
    )
    arguments = parser.parse_args()
    if arguments.limit < 1:
        raise SystemExit("--limit must be >= 1")
    raise SystemExit(asyncio.run(_run(arguments)))


if __name__ == "__main__":
    run_script_with_post_ingest(main)
