#!/usr/bin/env python3
"""Translate works that still lack a zh title/plot (bounded, resumable).

Usage: python scripts/backfill_translations.py [--limit N] [--checkpoint PATH] [--reset] [--dry-run]
Default checkpoint: <data_dir>/jobs/translation-backfill.json (resumes after last work id).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import load_only

if str(Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shadow_mdc.config import Settings
from shadow_mdc.db.models import Work
from shadow_mdc.db.repository import Database
from shadow_mdc.http_clients import ExternalAsyncClient
from shadow_mdc.services.post_ingest import (
    build_work_translator,
    translate_pending_works,
    work_needs_translation,
)


async def _run(args: argparse.Namespace) -> int:

    settings = Settings()
    updates = {}
    if args.data_dir:
        updates["data_dir"] = args.data_dir
    if args.database_url:
        updates["database_url"] = args.database_url
    if updates:
        settings = settings.model_copy(update=updates)
    database = Database(settings.database_url)
    checkpoint = args.checkpoint or settings.data_dir / "jobs" / "translation-backfill.json"
    if args.dry_run:
        statement = (
            select(Work)
            .options(load_only(Work.title, Work.plot, Work.field_sources, Work.field_locks, Work.family))
            .execution_options(yield_per=500)
        )
        with database.session() as session:
            pending = sum(1 for work in session.scalars(statement) if work_needs_translation(work))
        print(json.dumps({"pending": pending, "dry_run": True}))
        return 0
    if not settings.translation_enabled:
        print(json.dumps({"error": "translation disabled"}))
        return 1
    if args.reset:
        checkpoint.unlink(missing_ok=True)
    async with ExternalAsyncClient(
        timeout=settings.request_timeout_seconds, follow_redirects=True, proxy=settings.proxy_url
    ) as client:
        stats = await translate_pending_works(
            database,
            build_work_translator(settings, client),
            limit=args.limit,
            checkpoint=checkpoint,
        )
    print(json.dumps(stats.as_dict(), ensure_ascii=False))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--checkpoint", type=Path, default=None)
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="only count pending works")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--database-url", default=None)
    raise SystemExit(asyncio.run(_run(parser.parse_args())))


if __name__ == "__main__":
    main()
