"""Synchronize incremental coded seed works through the catalog and skill APIs."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

import httpx
from pydantic import BaseModel, HttpUrl

from shadow_mdc.api_models import CatalogImportResultOut
from shadow_mdc.services.catalog_export import export_catalog_bundle
from shadow_mdc.skill_cli import _http_call, _read_config


class SyncSettings(BaseModel, extra="forbid"):
    catalog_base_url: HttpUrl
    skill_config: Path
    target_data_dir: str


class Match(BaseModel):
    code: str
    status: str


class Receipt(BaseModel):
    ok: bool
    result: list[Match]


def verify_codes(config: Path, codes: list[str]) -> None:
    client = _read_config(config)
    if client.transport != "http":
        raise ValueError("HTTP skill configuration required")
    body = json.dumps({"name": "works.resolve_codes", "arguments": {"codes": codes}}).encode()
    receipt = Receipt.model_validate(_http_call(client, config, body))
    if (
        not receipt.ok
        or [m.code for m in receipt.result] != codes
        or any(m.status != "matched" for m in receipt.result)
    ):
        raise ValueError("incomplete catalog readback; baseline unchanged")


def upload(url: str, archive: Path, snapshots: int, *, dry_run: bool) -> None:
    with httpx.Client(trust_env=False, timeout=300) as client, archive.open("rb") as stream:
        response = client.post(
            url,
            params={"dry_run": dry_run, "works_only": True, "include_formal": True},
            files={"file": ("catalog.zip", stream, "application/zip")},
        )
        response.raise_for_status()
        result = CatalogImportResultOut.model_validate_json(response.content)
    if (
        result.dry_run != dry_run
        or result.bundle_kind != "export-bundle"
        or result.formal_works_imported != snapshots
    ):
        raise ValueError("unexpected catalog receipt; baseline unchanged")


def sync(data: Path, database: Path, settings: SyncSettings, *, dry_run: bool) -> None:
    base = settings.catalog_base_url
    target = PurePosixPath(settings.target_data_dir)
    if base.username or base.password or base.query or base.fragment or not target.is_absolute():
        raise ValueError("invalid destination")
    if _read_config(settings.skill_config).transport != "http":
        raise ValueError("HTTP skill configuration required")
    url = str(base).rstrip("/") + "/api/catalog/import/upload"
    state = data / "export-manifest.json"
    with (data / ".catalog-sync.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=data) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pending = Path(tmp) / "pending.json"
        bundle = Path(tmp) / "bundle"
        original = state.read_bytes()
        if not json.loads(original).get("works"):
            raise ValueError("a populated export baseline is required")
        pending.write_bytes(original)
        manifest = export_catalog_bundle(
            source_data_dir=data,
            source_database=database,
            output=bundle,
            target_data_dir=target,
            incremental=True,
            state_file=pending,
        )
        delta = manifest.incremental
        if any(delta[k] for k in ("actors", "actor_images", "portable_files")):
            raise ValueError("unexpected non-work changes; baseline unchanged")
        count = manifest.catalog_counts["works"]
        snapshots = manifest.catalog_counts["source_snapshots"]
        if any(Path(key).parts[0] not in delta["works"] for key in delta["artwork_files"]):
            raise ValueError("standalone artwork changes; baseline unchanged")
        if not count:
            print("No incremental works")
            return
        with sqlite3.connect(bundle / "data/shadow-mdc.db") as conn:
            rows = conn.execute(
                "SELECT w.primary_code, count(s.work_id) FROM works w "
                "LEFT JOIN source_snapshots s ON s.work_id=w.id GROUP BY w.id"
            ).fetchall()
        codes = [str(code) for code, n in rows if code and n]
        if len(set(codes)) != count or count > 500:
            raise ValueError("expected 1-500 distinct codes with provider snapshots")
        archive = Path(tmp) / "catalog.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
            for item in [
                bundle / "manifest.json",
                bundle / "data/shadow-mdc.db",
                *(bundle / "data/artwork").rglob("*"),
            ]:
                if item.is_file():
                    out.write(item, item.relative_to(bundle))
        upload(url, archive, snapshots, dry_run=dry_run)
        if not dry_run:
            verify_codes(settings.skill_config, codes)
            if state.read_bytes() != original:
                raise ValueError("concurrent export; baseline unchanged")
            pending.replace(state)
        print(f"{manifest.created_at} dry_run={dry_run} works={count} snapshots={snapshots}")


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    path = args.data / "catalog-sync.local.json"
    settings = SyncSettings.model_validate_json(path.read_bytes())
    settings.skill_config = path.parent / settings.skill_config
    sync(args.data, args.database, settings, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
