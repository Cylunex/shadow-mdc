"""Actor credits keyed by profile and native IDs. Never infer an external link from a name."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime
from itertools import batched
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text, tuple_
from sqlalchemy.orm import Session, load_only

from ..db.models import CatalogFilmographySource, CatalogFilmographyUndo, ExternalIdentity, MediaAsset, Work
from ..enums import IdentityKind
from .catalog_people import PersonDocument

CreditRole = Literal["actor", "director"]
Shelf = Literal["all", "catalog", "verified", "actor", "director", "files", "metadata", "missing", "undated"]


class SourceWork(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    native_work_id: str = Field(min_length=1, max_length=500)
    title: str = Field(min_length=1, max_length=1000)
    code: str | None = Field(default=None, max_length=100)
    release_date: date | None = None
    credited_as: str | None = Field(default=None, max_length=300)
    roles: list[CreditRole] = Field(min_length=1, max_length=2)


class StoredWork(SourceWork):
    monitor: bool = False


class SourceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}$")
    native_person_id: str = Field(min_length=1, max_length=300)
    person_revision: int = Field(ge=1)
    revision: int = Field(ge=0)
    token: str | None = Field(default=None, min_length=64, max_length=64)


class SourceSync(SourceSelection):
    confirmed: Literal[True]
    stream: Literal["history", "new"] = "history"
    complete: bool = False
    confirm_empty: bool = False
    entries: list[SourceWork] = Field(max_length=5000)

    @model_validator(mode="after")
    def validate_snapshot(self) -> SourceSync:
        if self.stream == "new" and self.complete:
            raise ValueError("追新只增补记录。完整替换请使用历史补齐")
        if not self.entries and not (self.complete and self.confirm_empty):
            raise ValueError("不能用未确认的空页覆盖片单")
        if len({entry.native_work_id for entry in self.entries}) != len(self.entries):
            raise ValueError("同一作品的多个署名请合并到同一条记录")
        return self


class SourceSnapshot(BaseModel):
    entries: list[StoredWork]
    synced_at: datetime
    last_complete_at: datetime | None
    complete: bool


class SourceChange(BaseModel):
    before: StoredWork | None
    after: StoredWork | None


class SyncPreview(BaseModel):
    token: str
    added: int
    removed: int
    updated: int
    changes: list[SourceChange]


class SourceStatus(BaseModel):
    provider: str
    native_person_id: str
    revision: int
    count: int
    synced_at: datetime
    complete: bool
    last_complete_at: datetime | None
    can_undo: bool = False
    monitored: int = 0


class CreditEvidence(BaseModel):
    provider: str
    native_person_id: str
    native_work_id: str
    credited_as: str | None
    monitored: bool


class FilmCredit(BaseModel):
    key: str
    work_id: str | None
    title: str
    code: str | None
    release_date: date | None
    roles: list[CreditRole]
    has_file: bool = False
    evidence: list[CreditEvidence] = Field(default_factory=list)

    def shelves(self) -> list[Shelf]:
        result: list[Shelf] = ["all"]
        result.extend(self.roles)
        if self.work_id:
            result.extend(["catalog", "files" if self.has_file else "metadata"])
        else:
            result.append("missing")
        if self.evidence:
            result.append("verified")
        if self.release_date is None:
            result.append("undated")
        return result


class Filmography(BaseModel):
    person_id: str
    revision: int
    counts: dict[str, int]
    sources: list[SourceStatus]
    items: list[FilmCredit]
    last_sync: datetime | None


def _members(session: Session, person_id: str) -> set[str]:
    # Bind sources to their original profile so undoing a merge also restores
    # its filmography. Never move source ownership to a merged root.
    return set(
        session.scalars(
            text("""
        WITH RECURSIVE family(id) AS (
            SELECT id FROM catalog_people WHERE id=:root AND merged_into IS NULL
            UNION SELECT p.id FROM catalog_people p JOIN family f ON p.merged_into=f.id
        ) SELECT id FROM family
    """),
            {"root": person_id},
        )
    )


def _source_for(
    session: Session,
    person: PersonDocument,
    payload: SourceSelection,
) -> CatalogFilmographySource | None:
    if person.revision != payload.person_revision:
        raise HTTPException(409, "人物档案已变化。请重新打开演员资料")
    source = session.get(CatalogFilmographySource, (payload.provider, payload.native_person_id))
    if source and source.person_id not in _members(session, person.id):
        raise HTTPException(409, "该来源人物 ID 已关联其他演员。请先核实人物身份")
    if payload.revision != (source.revision if source else 0):
        raise HTTPException(409, "来源片单已更新。请重新载入后再保存")
    return source


def _preview(
    person_id: str,
    payload: SourceSelection,
    before: dict[str, StoredWork],
    after: dict[str, StoredWork],
) -> SyncPreview:
    changes = [
        SourceChange(before=before.get(key), after=after.get(key))
        for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key)
    ]
    fingerprint = json.dumps(
        [
            person_id,
            payload.model_dump(mode="json", exclude={"token"}),
            [edge.model_dump(mode="json") for edge in changes],
        ],
        sort_keys=True,
    )
    return SyncPreview(
        token=hashlib.sha256(fingerprint.encode()).hexdigest(),
        changes=changes,
        added=sum(edge.before is None for edge in changes),
        removed=sum(edge.after is None for edge in changes),
        updated=sum(edge.before is not None and edge.after is not None for edge in changes),
    )


def sync_filmography(
    session: Session,
    person: PersonDocument,
    payload: SourceSync,
    *,
    preview: bool = False,
) -> SyncPreview:
    """Only an explicitly complete historical snapshot can replace a filmography."""
    source = _source_for(session, person, payload)
    old = SourceSnapshot.model_validate(source, from_attributes=True) if source else None
    previous = {entry.native_work_id: entry for entry in old.entries} if old else {}
    entries = {} if payload.complete else previous.copy()
    for entry in payload.entries:
        existing = previous.get(entry.native_work_id)
        values = entry.model_dump(exclude_none=True)
        if existing and not payload.complete:
            values = {**existing.model_dump(), **values}
            values["roles"] = list(dict.fromkeys([*existing.roles, *entry.roles]))
        # Importing an archive never opts a work into monitoring, and never
        # revokes a previous opt-in when another page supplies more metadata.
        values["monitor"] = payload.stream == "new" or bool(existing and existing.monitor)
        entries[entry.native_work_id] = StoredWork.model_validate(values)
    plan = _preview(person.id, payload, previous, entries)
    if preview:
        return plan
    if payload.token != plan.token and (
        payload.token or payload.complete or len(payload.entries) > 1 or payload.stream == "new"
    ):
        raise HTTPException(409, "请先预览当前片单变化并重新确认")
    if source is None:
        source = CatalogFilmographySource(
            person_id=person.id,
            provider=payload.provider,
            native_person_id=payload.native_person_id,
            entries=[],
            revision=0,
        )
        session.add(source)
    session.merge(
        CatalogFilmographyUndo(
            provider=source.provider,
            native_person_id=source.native_person_id,
            revision=source.revision + 1,
            person_id=source.person_id,
            previous=old.model_dump(mode="json") if old else None,
        )
    )
    now = datetime.now(UTC)
    source.entries = [item.model_dump(mode="json") for item in entries.values()]
    source.synced_at = now
    source.complete = payload.complete
    if payload.complete:
        source.last_complete_at = now
    source.revision += 1
    session.flush()
    return plan


def undo_filmography(
    session: Session,
    person: PersonDocument,
    payload: SourceSelection,
) -> SyncPreview:
    source = _source_for(session, person, payload)
    undo = session.get(CatalogFilmographyUndo, (payload.provider, payload.native_person_id))
    if (
        source is None
        or undo is None
        or source.person_id != undo.person_id
        or undo.revision != source.revision
    ):
        raise HTTPException(409, "没有可撤销的同步记录")
    old = SourceSnapshot.model_validate(undo.previous) if undo.previous is not None else None
    current = SourceSnapshot.model_validate(source, from_attributes=True)
    plan = _preview(
        person.id,
        payload,
        {e.native_work_id: e for e in current.entries},
        {e.native_work_id: e for e in old.entries} if old else {},
    )
    if not payload.token:
        return plan
    if payload.token != plan.token:
        raise HTTPException(409, "片单已变化。请重新预览")
    if old is None:
        session.delete(source)
    else:
        source.entries = [item.model_dump(mode="json") for item in old.entries]
        source.synced_at = old.synced_at
        source.complete = old.complete
        source.last_complete_at = old.last_complete_at
        source.revision += 1
    session.delete(undo)
    session.flush()
    return plan


def _source_status(source: CatalogFilmographySource) -> SourceStatus:
    return SourceStatus(
        provider=source.provider,
        native_person_id=source.native_person_id,
        revision=source.revision,
        count=len(source.entries),
        complete=source.complete,
        synced_at=source.synced_at.replace(tzinfo=UTC),
        last_complete_at=source.last_complete_at.replace(tzinfo=UTC) if source.last_complete_at else None,
        monitored=sum(entry.get("monitor") is True for entry in source.entries),
    )


def _library_credits(
    session: Session,
    person: PersonDocument,
    identities: set[tuple[str, str]],
) -> tuple[dict[str, FilmCredit], dict[tuple[str, str], str]]:
    linked: dict[tuple[str, str], str] = {}
    for batch in batched(identities, 300):
        rows = session.execute(
            select(
                ExternalIdentity.provider,
                ExternalIdentity.value,
                ExternalIdentity.work_id,
            ).where(
                ExternalIdentity.kind == IdentityKind.PROVIDER_ID.value,
                tuple_(ExternalIdentity.provider, ExternalIdentity.value).in_(batch),
            )
        )
        for provider, native_id, work_id in rows:
            linked[provider, native_id] = work_id
    actors = set(person.work_ids)
    directors = set(person.directed_work_ids)
    credits: dict[str, FilmCredit] = {}
    has_file = select(MediaAsset.id).where(MediaAsset.work_id == Work.id, MediaAsset.visible).exists()
    for ids in batched(actors | directors | set(linked.values()), 500):
        works = session.execute(
            select(
                Work.id,
                Work.title,
                Work.primary_code,
                Work.release_date,
                has_file,
            ).where(Work.id.in_(ids))
        )
        for key, title, code, released, available in works:
            roles: list[CreditRole] = []
            if key in actors:
                roles.append("actor")
            if key in directors:
                roles.append("director")
            credits[key] = FilmCredit(
                key=key,
                work_id=key,
                title=title,
                code=code,
                release_date=released,
                roles=roles,
                has_file=available,
            )
    return credits, linked


def filmography(
    session: Session,
    person: PersonDocument,
    shelf: Shelf = "all",
    offset: int = 0,
    limit: int = 12,
) -> Filmography:
    sources = list(
        session.scalars(
            select(CatalogFilmographySource)
            .where(
                CatalogFilmographySource.person_id.in_(_members(session, person.id)),
            )
            .order_by(CatalogFilmographySource.provider, CatalogFilmographySource.native_person_id)
        )
    )
    statuses = [_source_status(source) for source in sources]
    if sources:
        undoable = {
            (row.provider, row.native_person_id, row.revision)
            for row in session.scalars(
                select(CatalogFilmographyUndo)
                .where(
                    CatalogFilmographyUndo.person_id.in_({source.person_id for source in sources}),
                )
                .options(
                    load_only(
                        CatalogFilmographyUndo.provider,
                        CatalogFilmographyUndo.native_person_id,
                        CatalogFilmographyUndo.revision,
                    )
                )
            )
        }
        for status in statuses:
            status.can_undo = (status.provider, status.native_person_id, status.revision) in undoable
    external = [(source, StoredWork.model_validate(item)) for source in sources for item in source.entries]
    identities = {(source.provider, entry.native_work_id) for source, entry in external}
    credits, linked = _library_credits(session, person, identities)
    excluded = set(person.excluded_work_ids)
    for source, entry in external:
        work_id = linked.get((source.provider, entry.native_work_id))
        roles = [role for role in entry.roles if role != "actor" or work_id not in excluded]
        if not roles:
            continue
        key = work_id or json.dumps([source.provider, entry.native_work_id], ensure_ascii=False)
        if key not in credits:
            credits[key] = FilmCredit(
                key=key,
                work_id=None,
                title=entry.title,
                code=entry.code,
                release_date=entry.release_date,
                roles=[],
            )
        credit = credits[key]
        credit.roles = list(dict.fromkeys([*credit.roles, *roles]))
        credit.code = credit.code or entry.code
        credit.release_date = credit.release_date or entry.release_date
        credit.evidence.append(
            CreditEvidence(
                provider=source.provider,
                native_person_id=source.native_person_id,
                native_work_id=entry.native_work_id,
                credited_as=entry.credited_as,
                monitored=entry.monitor,
            )
        )
    counts: Counter[str] = Counter()
    items: list[FilmCredit] = []
    for credit in credits.values():
        if credit.roles:
            shelves = credit.shelves()
            counts.update(shelves)
            if shelf in shelves:
                items.append(credit)
    items.sort(key=lambda item: (-(item.release_date or date.min).toordinal(), item.title, item.key))
    return Filmography(
        person_id=person.id,
        revision=person.revision,
        counts=dict(counts),
        sources=statuses,
        items=items[offset : offset + limit],
        last_sync=max((s.synced_at for s in statuses), default=None),
    )
