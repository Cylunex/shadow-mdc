#!/usr/bin/env python3
"""Backfill JavDB short reviews into work.reviews (local DB「精选评价」).

Uses the signed app API ``/api/v1/movies/{id}/reviews`` only — does not open or
embed the JavDB website. Existing review rows are merged (no wipe).

Examples:
  .venv/bin/python scripts/backfill_javdb_reviews.py --code SSNI-806 --dry-run
  .venv/bin/python scripts/backfill_javdb_reviews.py --code SSNI-806
  .venv/bin/python scripts/backfill_javdb_reviews.py --limit 50
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

if str(Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shadow_mdc.config import Settings
from shadow_mdc.db.models import ExternalIdentity, Work
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.enums import IdentityKind
from shadow_mdc.http_clients import ExternalAsyncClient
from shadow_mdc.providers.javdb_api import build_javdb_app_api


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--code", action="append", default=[], help="Primary code to refresh (repeatable)")
    parser.add_argument(
        "--limit", type=int, default=0, help="When no --code, process up to N works missing javdb reviews"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--reviews-limit", type=int, default=20)
    return parser.parse_args()


@dataclass(frozen=True, slots=True)
class ReviewTarget:
    work_id: str
    movie_id: str
    code: str | None


def _targets(session: Session, codes: list[str], limit: int) -> tuple[list[ReviewTarget], int]:
    statement = (
        select(Work.id, ExternalIdentity.value, Work.primary_code, Work.reviews, Work.field_locks)
        .join(ExternalIdentity, Work.id == ExternalIdentity.work_id)
        .where(
            ExternalIdentity.provider == "javdb",
            ExternalIdentity.kind == IdentityKind.PROVIDER_ID.value,
            ExternalIdentity.value != "",
        )
        .order_by(Work.created_at.desc(), Work.id, ExternalIdentity.id)
    )
    failed = 0
    targets: dict[str, ReviewTarget] = {}
    if codes:
        repo = Repository(session)
        for code in dict.fromkeys(code.strip().upper() for code in codes):
            work = repo.find_work_by_code(code)
            if work is None:
                print(f"missing work for code {code}", file=sys.stderr)
                failed += 1
                continue
            row = session.execute(statement.where(Work.id == work.id).limit(1)).first()
            if row is None:
                print(f"{code}: no javdb identity", file=sys.stderr)
                failed += 1
                continue
            if "reviews" not in (work.field_locks or []) and len(work.reviews or []) < 20:
                targets[work.id] = ReviewTarget(work.id, row[1], work.primary_code)
    else:
        rows = session.execute(statement.execution_options(yield_per=500))
        for work_id, movie_id, code, reviews, locks in rows:
            if work_id in targets or "reviews" in (locks or []) or len(reviews or []) >= 20:
                continue
            if any(
                isinstance(item, dict)
                and str(item.get("provider", "")).strip() == "javdb"
                and str(item.get("text") or "").strip()
                for item in reviews or []
            ):
                continue
            targets[work_id] = ReviewTarget(work_id, movie_id, code)
            if limit and len(targets) >= limit:
                break
    return list(targets.values()), failed


async def _run(args: argparse.Namespace) -> int:
    settings = Settings()
    database = Database(settings.database_url)
    if not args.dry_run:
        database.initialize()
    async with ExternalAsyncClient(
        timeout=settings.request_timeout_seconds,
        follow_redirects=True,
        proxy=settings.proxy_url,
    ) as client:
        api = build_javdb_app_api(settings, client)
        if api is None:
            print("javdb app API disabled or hosts empty", file=sys.stderr)
            return 2
        updated = 0
        skipped = 0
        with database.session() as session:
            targets, failed = _targets(session, args.code, args.limit)

        for target in targets:
            label = target.code or target.work_id
            try:
                highlights = await api.reviews(target.movie_id, limit=args.reviews_limit)
            except Exception as exc:
                print(f"{label}: reviews failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                failed += 1
                continue
            if not highlights:
                print(f"{label}: no reviews")
                skipped += 1
                continue
            if args.dry_run:
                print(f"{label}: would merge {len(highlights)} reviews")
                updated += 1
                continue
            # Re-validate ownership after the network round trip, outside the scan transaction.
            with database.session() as session:
                repo = Repository(session)
                work = repo.find_work_by_provider_identity("javdb", target.movie_id, exact=True)
                if work is None or work.id != target.work_id:
                    print(f"{label}: identity changed during fetch", file=sys.stderr)
                    failed += 1
                    continue
                if not repo.append_work_reviews(work, highlights):
                    skipped += 1
                    continue
            print(f"{label}: merged reviews")
            updated += 1
        print(f"done updated={updated} skipped={skipped} failed={failed} dry_run={args.dry_run}")
        return 0 if failed == 0 else 1


def main() -> None:
    raise SystemExit(asyncio.run(_run(_parse_args())))


if __name__ == "__main__":
    main()
