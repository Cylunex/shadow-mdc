"""Shared clients and optional NAS sync for catalog maintenance scripts."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx

from shadow_mdc.config import Settings
from shadow_mdc.db.models import Work
from shadow_mdc.db.repository import Repository
from shadow_mdc.domain import IdentityHints
from shadow_mdc.enums import MatchDecision, MediaCategory, QueryMode
from shadow_mdc.http_clients import ExternalAsyncClient
from shadow_mdc.identity import extract_code
from shadow_mdc.matching import rank_candidates
from shadow_mdc.providers.airav import AirAvProvider
from shadow_mdc.providers.base import Provider, ProviderRegistry
from shadow_mdc.providers.fanza import FanzaProvider
from shadow_mdc.providers.jav321 import Jav321Provider
from shadow_mdc.providers.javbus import JavBusProvider
from shadow_mdc.providers.javdb import JavDBProvider
from shadow_mdc.providers.javlibrary import JavLibraryProvider
from shadow_mdc.providers.r18dev import R18DevProvider
from shadow_mdc.services.discover import DiscoverService
from shadow_mdc.services.javranking_client import BROWSER_UA

ROOT = Path(__file__).resolve().parents[1]


def catalog_client(settings: Settings, *, max_connections: int) -> httpx.AsyncClient:
    return ExternalAsyncClient(
        timeout=settings.request_timeout_seconds,
        follow_redirects=True,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept-Language": "ja,zh-CN;q=0.9,en-US;q=0.8,en;q=0.7",
        },
        proxy=settings.proxy_url,
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=0,
        ),
    )


@asynccontextmanager
async def ranking_clients(
    settings: Settings,
) -> AsyncIterator[tuple[httpx.AsyncClient, ProviderRegistry, DiscoverService]]:
    """Open only the clients used by enabled providers, including during partial setup."""
    async with AsyncExitStack() as stack:

        async def open_client(connections: int) -> httpx.AsyncClient:
            return await stack.enter_async_context(catalog_client(settings, max_connections=connections))

        client = await open_client(settings.provider_concurrency + 4)
        connections = settings.identify_concurrency + 2
        retries = settings.request_retries
        fanza = FanzaProvider(await open_client(connections), settings.fanza_base_url, retries)
        providers: list[Provider] = [
            R18DevProvider(await open_client(connections), settings.r18dev_base_url, retries),
            fanza,
            JavBusProvider(await open_client(connections), settings.javbus_base_url, retries),
            Jav321Provider(await open_client(connections), settings.jav321_base_url, retries),
        ]
        javdb = None
        if settings.proxy_url:
            javdb = JavDBProvider(await open_client(connections), settings.javdb_base_url, retries)
            providers.extend(
                [
                    javdb,
                    JavLibraryProvider(await open_client(connections), settings.javlibrary_base_url, retries),
                    AirAvProvider(await open_client(connections), settings.airav_base_url, retries),
                ]
            )
        registry = ProviderRegistry(providers, max_concurrent_calls=min(8, settings.provider_concurrency))
        discover = DiscoverService(registry, javdb, fanza, r18_settings=settings)
        stack.push_async_callback(discover.aclose)
        yield client, registry, discover


async def refresh_work_metadata(
    *,
    providers: ProviderRegistry,
    repo: Repository,
    work: Work,
) -> Work:
    code_raw = work.primary_code or ""
    code, family = extract_code(
        code_raw, MediaCategory(work.category) if work.category else MediaCategory.JAPAN
    )
    if code is None:
        return work
    hints = IdentityHints(
        term=code,
        mode=QueryMode.CODE,
        family=family,
        category=MediaCategory(work.category) if work.category else MediaCategory.JAPAN,
        code=code,
    )
    batch = await providers.search(hints)
    ranked = rank_candidates(hints, list(batch.records))
    updated = work
    for candidate in ranked:
        if candidate.decision is not MatchDecision.ACCEPT:
            continue
        updated = repo.upsert_provider_record(candidate.record, overwrite=True)
    return updated


def sync_nas(*, data_dir: Path, dry_run: bool) -> int:
    script = ROOT / "scripts" / "sync_catalog_to_nas.sh"
    if not script.is_file():
        print(f"sync script missing: {script}", file=sys.stderr)
        return 2
    env = os.environ.copy()
    env["SOURCE_DATA_DIR"] = str(data_dir)
    cmd = [str(script)]
    if dry_run:
        cmd.append("--dry-run")
    print(f"==> catalog NAS sync: {' '.join(cmd)}")
    return int(subprocess.run(cmd, cwd=str(ROOT), env=env, check=False).returncode)
