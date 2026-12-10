"""Update existing catalog gaps from bounded R18 requests."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from itertools import batched

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ..db.models import JobCheckpoint, Work
from ..db.repository import Database, Repository, missing_provider_fields
from ..domain import ProviderRecord
from ..enums import ContentFamily
from ..identity import extract_code
from ..providers.base import ProviderError
from ..providers.r18_dump import R18_BATCH_LIMIT, R18ServiceProvider

_CHECKPOINT_KIND = "r18-service-enrich"


class _Target(BaseModel):
    work_id: str
    primary_code: str
    query: str


@dataclass
class R18ServiceEnrichOutcome:
    candidates: int = 0
    matched: int = 0
    not_found: int = 0
    updated: int = 0
    skipped: int = 0
    unsupported_codes: int = 0
    conflicts: int = 0
    batches_completed: int = 0
    filled: dict[str, int] = field(default_factory=dict)
    processed: int = 0
    run_id: str | None = None
    error: str | None = None


def _select_targets(
    database: Database, outcome: R18ServiceEnrichOutcome, codes: frozenset[str],
    year: int | None, limit: int, offset: int,
) -> list[_Target]:
    with database.session() as session:
        works = session.scalars(
            select(Work).where(Work.family == ContentFamily.JAV.value, Work.primary_code.is_not(None))
            .order_by(Work.created_at.desc(), Work.id)
            .execution_options(yield_per=256)
        )
        ranked: list[tuple[int, _Target]] = []
        for work in works:
            primary_code = work.primary_code
            if not primary_code or not missing_provider_fields(work):
                continue
            query, family = extract_code(primary_code)
            if query is None or family is not ContentFamily.JAV or query.startswith("FC2-"):
                if not codes:
                    outcome.unsupported_codes += 1
                continue
            if codes and query not in codes:
                continue
            rank = 0
            if year is not None:
                if work.release_date is None:
                    rank = 1
                elif work.release_date.year != year:
                    rank = 2
            ranked.append((rank, _Target(work_id=work.id, primary_code=primary_code, query=query)))
            if year is None and limit and len(ranked) == offset + limit:
                break
        ranked.sort(key=lambda item: item[0])
        targets = [target for _, target in ranked[offset : offset + limit if limit else None]]
    return targets


def _locked_checkpoint(session: Session, key: str) -> JobCheckpoint | None:
    # Hold the writer lock only while committing catalog changes and their receipt.
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    return session.get(JobCheckpoint, key, with_for_update=True)


async def enrich_existing_jav_from_service(
    database: Database,
    provider: R18ServiceProvider,
    *,
    codes: frozenset[str] = frozenset(),
    year: int | None = None,
    limit: int = 0,
    offset: int = 0,
    dry_run: bool = False,
    commit_every: int = 50,
    run_id: str | None = None,
    resume: bool = False,
) -> R18ServiceEnrichOutcome:
    """Fetch outside write transactions and checkpoint each committed group."""
    if limit < 0 or offset < 0 or commit_every < 1:
        raise ValueError("limit and offset must be nonnegative and commit_every must be positive")
    if (resume and (not run_id or codes or year is not None or limit or offset)) or (dry_run and run_id):
        raise ValueError("resume requires a run ID and uses the original selection")
    key = f"{_CHECKPOINT_KIND}:{run_id}" if run_id else None
    outcome = R18ServiceEnrichOutcome(run_id=run_id)
    if resume:
        assert key is not None
        with database.session() as session:
            checkpoint = session.get(JobCheckpoint, key)
            if checkpoint is None:
                raise ValueError(f"R18 run not found: {run_id}")
            outcome = TypeAdapter(R18ServiceEnrichOutcome).validate_python(checkpoint.stats)
            if checkpoint.status == "done":
                return outcome
            targets = TypeAdapter(list[_Target]).validate_python(checkpoint.cursor.get("targets"))
    else:
        targets = _select_targets(database, outcome, codes, year, limit, offset)
        outcome.candidates = len(targets)
        if key:
            with database.session() as session:
                if _locked_checkpoint(session, key) is not None:
                    raise ValueError(f"R18 run already exists: {run_id}")
                Repository(session).save_checkpoint(
                    key, kind=_CHECKPOINT_KIND, status="running" if targets else "done",
                    cursor={"targets": [item.model_dump() for item in targets]}, stats=asdict(outcome),
                )

    filled = Counter(outcome.filled)
    # Retain the original batch boundaries even after a crash partway through a batch.
    while outcome.processed < len(targets):
        batch_end = min((outcome.processed // R18_BATCH_LIMIT + 1) * R18_BATCH_LIMIT, len(targets))
        batch = targets[outcome.processed:batch_end]
        queries = tuple(dict.fromkeys(item.query for item in batch))
        try:
            results = await provider.search_batch(queries)
        except ProviderError as exc:
            outcome.error = f"{exc.reason}: {exc.detail}"
            break

        by_query = dict(zip(queries, results, strict=True))
        for group in batched(batch, commit_every):
            with database.session() as session:
                if key:
                    checkpoint = _locked_checkpoint(session, key)
                    if checkpoint is None or checkpoint.stats.get("processed") != outcome.processed:
                        raise ValueError(f"R18 run advanced in another process: {run_id}")
                elif not dry_run and database.engine.dialect.name == "sqlite":
                    session.execute(text("BEGIN IMMEDIATE"))
                repo = Repository(session)
                for target in group:
                    match = by_query[target.query]
                    if match.identity_conflict:
                        outcome.conflicts += 1
                    elif match.record is None:
                        outcome.not_found += 1
                    else:
                        outcome.matched += 1
                        if not dry_run:
                            _merge_target(session, repo, target, match.record, outcome, filled)
                outcome.processed += len(group)
                outcome.batches_completed += int(outcome.processed == batch_end)
                outcome.filled = dict(filled)
                if key:
                    repo.save_checkpoint(
                        key, kind=_CHECKPOINT_KIND,
                        status="done" if outcome.processed == len(targets) else "running",
                        stats=asdict(outcome),
                    )
    return outcome


def _merge_target(
    session: Session, repo: Repository, target: _Target, record: ProviderRecord,
    outcome: R18ServiceEnrichOutcome, filled: Counter[str],
) -> None:
    work = session.get(Work, target.work_id, with_for_update=True)
    if (
        work is None or work.primary_code != target.primary_code
        or work.family != ContentFamily.JAV.value
        or not (before := missing_provider_fields(work))
    ):
        outcome.skipped += 1
        return
    if not repo.can_merge_provider_record(work, record):
        outcome.conflicts += 1
        return
    repo.merge_provider_into_work(work, record, only_missing=True)
    newly_filled = before - missing_provider_fields(work)
    if newly_filled:
        outcome.updated += 1
        filled.update(newly_filled)
