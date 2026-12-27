#!/usr/bin/env python3
"""Fill JAV catalog gaps from the R18 service or a local dump.

Strictly update-only — never creates works. Uses ``Repository.merge_provider_into_work``
on existing catalog candidates only.

Example::

    PYTHONPATH=src .venv/bin/python scripts/enrich_from_r18_dump.py --limit 500
    PYTHONPATH=src .venv/bin/python scripts/enrich_from_r18_dump.py --codes SSIS-001,SONE-118
    PYTHONPATH=src .venv/bin/python scripts/enrich_from_r18_dump.py --year 2021 --limit 300
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path
from uuid import UUID, uuid4

if str(Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shadow_mdc.config import Settings
from shadow_mdc.db.repository import Database
from shadow_mdc.enums import ContentFamily
from shadow_mdc.identity import extract_code
from shadow_mdc.providers.r18_dump import R18ServiceProvider, build_r18_provider
from shadow_mdc.services.actress_names import normalize_actress_key
from shadow_mdc.services.r18_dump import R18DumpStore
from shadow_mdc.services.r18_dump_refresh import enrich_existing_jav_from_dump
from shadow_mdc.services.r18_service_enrich import enrich_existing_jav_from_service


async def _enrich_from_service(settings: Settings, arguments: argparse.Namespace) -> int:
    requested = [extract_code(value.strip()) for value in arguments.codes.split(",") if value.strip()]
    if arguments.codes and (
        not requested
        or any(
            code is None or family is not ContentFamily.JAV or code.startswith("FC2-")
            for code, family in requested
        )
    ):
        print("invalid --codes; expected recognized JAV codes", file=sys.stderr)
        return 2
    codes = frozenset(code for code, _ in requested if code is not None)
    provider = build_r18_provider(settings)
    assert isinstance(provider, R18ServiceProvider)
    run_id = str(arguments.resume) if arguments.resume else (None if arguments.dry_run else str(uuid4()))
    if run_id:
        print(f"R18 run ID: {run_id}", file=sys.stderr, flush=True)
    try:
        outcome = await enrich_existing_jav_from_service(
            Database(settings.database_url),
            provider,
            codes=codes,
            year=arguments.year,
            limit=arguments.limit,
            offset=arguments.offset,
            dry_run=arguments.dry_run,
            commit_every=arguments.commit_every,
            run_id=run_id,
            resume=arguments.resume is not None,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        await provider.aclose()
    print(json.dumps(asdict(outcome), ensure_ascii=False, indent=2))
    return 1 if outcome.error else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--sqlite", type=Path, default=None, help="r18_dump.db path")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--codes", default="", help="Comma-separated codes to force")
    parser.add_argument("--year", type=int, default=None, help="Prefer works with this release year")
    parser.add_argument("--only-gaps", action="store_true", default=True)
    parser.add_argument("--include-complete", action="store_true", help="Also touch works with no gaps")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", type=UUID, help="Resume the original selection by R18 service run ID")
    parser.add_argument("--commit-every", type=int, default=50)
    parser.add_argument("--update-actress-aliases", action="store_true")
    arguments = parser.parse_args()
    if arguments.limit < 0 or arguments.offset < 0 or arguments.commit_every < 1:
        parser.error("--limit and --offset must be nonnegative and --commit-every must be positive")

    updates: dict[str, object] = {}
    if arguments.data_dir is not None:
        updates["data_dir"] = arguments.data_dir
    if arguments.database_url is not None:
        updates["database_url"] = arguments.database_url
    settings = Settings()
    if updates:
        settings = settings.model_copy(update=updates)
    if settings.r18_service_config is not None and arguments.sqlite is None:
        if arguments.include_complete or arguments.update_actress_aliases:
            parser.error("--include-complete and --update-actress-aliases require --sqlite in service mode")
        return asyncio.run(_enrich_from_service(settings, arguments))
    if arguments.resume:
        parser.error("--resume requires R18 service mode")
    settings.ensure_directories()

    sqlite_path = arguments.sqlite or settings.resolved_r18_dump_db()
    if not sqlite_path.is_file():
        print(f"r18 dump sqlite missing: {sqlite_path}", file=sys.stderr)
        print("Run scripts/import_r18_dump.py first.", file=sys.stderr)
        return 2

    codes = frozenset(part.strip().upper() for part in arguments.codes.split(",") if part.strip())
    if arguments.codes and not codes:
        parser.error("--codes requires at least one code")
    outcome = enrich_existing_jav_from_dump(
        settings,
        sqlite_path=sqlite_path,
        limit=arguments.limit,
        offset=arguments.offset,
        dry_run=arguments.dry_run,
        commit_every=arguments.commit_every,
        codes=codes,
        year=arguments.year,
        include_complete=arguments.include_complete,
    )
    if arguments.update_actress_aliases and not arguments.dry_run:
        with R18DumpStore(sqlite_path) as store:
            alias_path = settings.data_dir / "r18-dumps" / "actress_aliases_from_dump.json"
            existing: dict[str, str] = {}
            if alias_path.is_file():
                existing = json.loads(alias_path.read_text(encoding="utf-8"))
            added = 0
            for alias, kanji in store.iter_actress_alias_pairs():
                key = normalize_actress_key(alias)
                if not key or key in existing:
                    continue
                existing[key] = kanji
                added += 1
            alias_path.write_text(
                json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(f"Actress aliases written: +{added} → {alias_path} (total {len(existing)})")

    print(json.dumps(asdict(outcome), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
