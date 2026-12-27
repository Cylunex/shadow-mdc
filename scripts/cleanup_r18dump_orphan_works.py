#!/usr/bin/env python3
"""Back up + remove catalog works created solely by r18dump enrich.

A work is removed only when ALL hold:
  - every ``field_sources`` value is ``r18dump``
  - ``created_at`` date >= --since (default 2026-09-24)
  - no rows in work_magnets / media_assets / pan_offline_tasks
  - no external_identities outside {r18dump, global}
  - no source_snapshots outside {r18dump}
  - no locked fields, explicit player links, Emby bindings or person credits

The JSON plan includes related rows and is never overwritten. Supply a fresh
--backup path when applying a previously previewed cleanup.

Example::

    PYTHONPATH=src .venv/bin/python scripts/cleanup_r18dump_orphan_works.py \\
      --database /data/project/shadow-mdc/shared/data/shadow-mdc.db --dry-run
    PYTHONPATH=src .venv/bin/python scripts/cleanup_r18dump_orphan_works.py \\
      --database /data/project/shadow-mdc/shared/data/shadow-mdc.db --apply
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime
from pathlib import Path


def _only_r18dump(sources_raw: str | None) -> bool:
    try:
        sources = json.loads(sources_raw or "{}")
    except (ValueError, TypeError):
        return False
    if not isinstance(sources, dict) or not sources:
        return False
    return all(value == "r18dump" for value in sources.values())


def _created_date(value: object) -> date | None:
    if value is None:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


def _plan(
    connection: sqlite3.Connection, since: date
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, list[dict[str, object]]]]:
    """Check each relation in bulk and retain the affected rows in the backup."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    columns = {row[1] for row in connection.execute("PRAGMA table_info(works)")}
    locks = "field_locks" if "field_locks" in columns else "'[]'"
    keep: list[dict[str, object]] = []
    connection.execute("CREATE TEMP TABLE orphan_candidates (work_id TEXT PRIMARY KEY)")
    candidates: dict[str, str | None] = {}
    for work_id, code, raw, created_at, locked in connection.execute(
        f"SELECT id, primary_code, field_sources, created_at, {locks} FROM works"
    ):
        if not _only_r18dump(raw):
            continue
        created = _created_date(created_at)
        if created is None or created < since:
            keep.append({"id": work_id, "code": code, "reason": "before_since"})
        elif locked and str(locked).strip() != "[]":
            keep.append({"id": work_id, "code": code, "reason": "field_locks"})
        else:
            candidates[work_id] = code
    connection.executemany("INSERT INTO orphan_candidates VALUES (?)", ((key,) for key in candidates))
    blocked: dict[str, list[str]] = {}
    checks = {
        "work_magnets": "magnets",
        "media_assets": "media_assets",
        "pan_offline_tasks": "pan_offline",
    }
    for table in ("swipe_work_links", "media_emby_bindings", "catalog_person_credits"):
        if table in tables:
            checks[table] = table
    for table, reason in checks.items():
        for (work_id,) in connection.execute(
            f"SELECT DISTINCT work_id FROM {table} JOIN orphan_candidates USING(work_id)"
        ):
            blocked.setdefault(work_id, []).append(reason)
    for table, reason, allowed in (
        ("external_identities", "identity", "('r18dump', 'global')"),
        ("source_snapshots", "snapshot", "('r18dump')"),
    ):
        for work_id, provider in connection.execute(
            f"SELECT work_id, MIN(provider) FROM {table} JOIN orphan_candidates USING(work_id) "
            f"WHERE provider IS NULL OR provider NOT IN {allowed} GROUP BY work_id"
        ):
            blocked.setdefault(work_id, []).append(f"{reason}:{provider}")
    for work_id, reasons in blocked.items():
        keep.append({"id": work_id, "code": candidates[work_id], "reason": ",".join(reasons)})
    connection.executemany("DELETE FROM orphan_candidates WHERE work_id=?", ((key,) for key in blocked))
    removed = [dict(row) for row in connection.execute("SELECT * FROM works WHERE id IN orphan_candidates")]
    related = {}
    for table in (
        "work_actors",
        "work_collections",
        "external_identities",
        "source_snapshots",
        "work_taxonomy",
        "work_classifications",
        "catalog_work_organizations",
        "catalog_work_series",
    ):
        if table in tables:
            related[table] = [
                dict(row)
                for row in connection.execute(f"SELECT * FROM {table} WHERE work_id IN orphan_candidates")
            ]
    return removed, keep, related


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--since", default="2026-09-24")
    parser.add_argument("--backup", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    if arguments.dry_run == arguments.apply:
        print("pass exactly one of --dry-run / --apply", file=sys.stderr)
        return 2

    since = date.fromisoformat(arguments.since)
    database = arguments.database
    if not database.is_file():
        print(f"database missing: {database}", file=sys.stderr)
        return 2
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    backup_path = arguments.backup or (
        database.parent / "r18-dumps" / f"orphan-works-backup-{since.isoformat()}-{stamp}.json"
    )
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        # Block new attachments between the eligibility check and deletion.
        connection.execute("BEGIN IMMEDIATE" if arguments.apply else "BEGIN")
        removed, keep, related = _plan(connection, since)
        payload = {
            "database": str(database),
            "since": since.isoformat(),
            "removed_count": len(removed),
            "kept_count": len(keep),
            "kept": keep,
            "removed": removed,
            "related": related,
        }
        try:
            with backup_path.open("x", encoding="utf-8") as backup:
                json.dump(payload, backup, ensure_ascii=False, indent=2, default=str)
                print(file=backup)
        except FileExistsError:
            print(f"backup already exists: {backup_path}", file=sys.stderr)
            return 2
        print(f"Backup: {backup_path}")
        print(json.dumps({"remove": len(removed), "keep": len(keep), "dry_run": arguments.dry_run}, indent=2))
        if arguments.dry_run:
            return 0
        for table, rows in related.items():
            if rows:
                connection.execute(f"DELETE FROM {table} WHERE work_id IN orphan_candidates")
        connection.execute("DELETE FROM works WHERE id IN orphan_candidates")
    print(json.dumps({"applied": True, "removed": len(removed), "kept": len(keep)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
