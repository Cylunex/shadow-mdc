"""Unified catalog projection shared by the Web and authenticated mobile views."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal
from typing import cast as type_cast
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.params import Depends
from fastapi.responses import FileResponse
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field
from sqlalchemy import (
    Integer,
    Select,
    SQLColumnExpression,
    String,
    and_,
    bindparam,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    literal_column,
    or_,
    select,
    text,
    true,
    union_all,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only
from sqlalchemy.sql.elements import ColumnElement

from .catalog_duration import DURATION_BANDS, duration_condition, work_duration
from .catalog_gaps import GAP_NAMES, MetadataGap, catalog_year, gap_conditions
from .catalog_management import (
    CatalogFilter,
    build_management_router,
    organization_relationships,
    playlist_owner,
)
from .catalog_series import ORGANIZATION_KINDS, find_series, series_relationships
from .classifications import DURATION_FORM_IDS, ClassificationSelection, classification_dimensions
from .db.catalog_index import refresh_work_codes, work_codes
from .db.models import (
    Actor,
    CatalogClassificationTerm,
    CatalogOrganization,
    CatalogPersonCredit,
    CatalogPersonMerge,
    CatalogPersonRecord,
    CatalogPersonReference,
    CatalogPlaylist,
    CatalogPlaylistRule,
    CatalogSeries,
    CatalogWorkOrganization,
    CatalogWorkSeries,
    Collection,
    MediaAsset,
    MediaEmbyBinding,
    PanOfflineTask,
    Work,
    WorkActor,
    WorkClassification,
    WorkCollection,
    WorkTaxonomy,
)
from .db.tag_index import work_tags
from .media.artwork import resolve_work_display_images
from .normalize_code import catalog_code_key, ranking_code_key
from .services.actor_images import actor_images, valid_key
from .services.catalog_classifications import classification_rows, validate_selection, work_classifications
from .services.catalog_people import (
    Collaboration,
    MergeRequest,
    PersonDocument,
    PersonEdit,
    create_person,
    edit_person,
    import_people,
    merge_people,
    undo_merge,
)
from .services.catalog_people import (
    people as stored_people,
)
from .services.catalog_people import (
    person as stored_person,
)
from .services.catalog_versions import VersionRequest, VersionView, versions
from .services.filmography import (
    Filmography,
    Shelf,
    SourceSelection,
    SourceSync,
    SyncPreview,
    filmography,
    sync_filmography,
    undo_filmography,
)
from .services.javranking_client import JavRankingIndexCache, WorkJavRankingInfo
from .services.library_prefs import LibraryPrefs
from .services.people_index import (
    PersonCard,
    file_signature,
    fold_name,
    page_cards,
    refresh_cards,
    resolve_person_ids,
    set_state,
    state_value,
    take_dirty,
    update_work_names,
    web_cards,
    work_ids_by_name,
)
from .tag_models import TagReference, fold_tag
from .tags import current_registry, resolve_tag, tag_refs

if TYPE_CHECKING:
    from .api import Runtime


class PersonWorkEdit(BaseModel):
    work_id: str
    role: Literal["actor", "director"] = "actor"
    included: bool = True
    revision: int


class PersonPreference(BaseModel):
    favorite: bool = False
    blacklist: bool = False


class TaxonomyEdit(ClassificationSelection):
    release_year: int | None = Field(default=None, ge=1800, le=2200)


class TaxonomyOut(TaxonomyEdit):
    classification_refs: dict[str, list[TagReference]] = Field(default_factory=dict)


class ClassificationTermEdit(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    aliases: list[str] = Field(default_factory=list, max_length=100)
    revision: int = Field(default=1, ge=1)


class ClassificationTermCreate(ClassificationTermEdit):
    dimension: str


class ClassificationTermOut(ClassificationTermEdit):
    id: str
    count: int = 0


class ClassificationDimensionOut(BaseModel):
    id: str
    name: str
    description: str
    values: list[ClassificationTermOut]


class ClassificationsOut(BaseModel):
    dimensions: list[ClassificationDimensionOut]
    legacy_terms: dict[str, list[ClassificationTermOut]] = Field(default_factory=dict)


class CatalogCard(BaseModel):
    id: str
    title: str
    code: str | None
    year: int | None
    actors: list[str]
    tags: list[str]
    tag_refs: list[TagReference] = Field(default_factory=list)
    classification_refs: dict[str, list[TagReference]] = Field(default_factory=dict)
    studio: str | None
    label: str | None
    series: str | None
    overview: str | None = None
    duration_ms: int | None
    poster: str
    category: str = "Other"
    release_date: str | None = None
    has_local_media: bool = False
    has_strm: bool = False
    rating_value: float | None = None
    rating_max: float | None = None
    javranking_rank: int | None = None
    javranking_score: float | None = None


class CatalogPage(BaseModel):
    items: list[CatalogCard]
    next_cursor: str | None
    total: int


@dataclass(frozen=True, slots=True)
class _WorkOrder:
    column: SQLColumnExpression[str] | SQLColumnExpression[datetime]
    ascending: bool
    honors: dict[str, WorkJavRankingInfo] | None = None
    rank_digest: bytes = b""


class PlaylistPage(BaseModel):
    name: str
    revision: int
    items: list[CatalogCard]
    total: int
    next_offset: int | None


CatalogPerson = PersonDocument


class PeoplePage(BaseModel):
    items: list[PersonCard]
    next_offset: int | None
    total: int = 0
    labels: dict[str, str] = Field(default_factory=dict)


class MobilePeoplePage(BaseModel):
    items: list[PersonCard]
    next_cursor: str | None


class WorkFilterLink(BaseModel):
    dimension: Literal["actor", "series", "studio", "label"]
    id: str
    name: str


class Facet(BaseModel):
    id: str
    name: str
    count: int
    role: str = ""


class TagFacet(Facet):
    aliases: list[str] = Field(default_factory=list)
    group: str = ""
    parent_id: str | None = None
    path: list[TagReference] = Field(default_factory=list)
    redirect_ids: tuple[str, ...] = ()


def _card(work: Work, *, year: int | None, actors: list[str], poster: str) -> CatalogCard:
    references = tag_refs(work.tags)
    return CatalogCard(
        id=work.id,
        title=work.title,
        code=work.primary_code,
        year=year or (work.release_date.year if work.release_date else None),
        actors=actors,
        tags=[tag.name for tag in references],
        tag_refs=references,
        studio=work.studio,
        label=work.label,
        series=work.series,
        category=work.category,
        release_date=str(work.release_date) if work.release_date else None,
        rating_value=work.rating_value,
        rating_max=work.rating_max,
        duration_ms=work.runtime_seconds * 1000 if work.runtime_seconds else None,
        poster=poster,
    )


def _legacy_people(
    runtime_state: Runtime,
    session: Session,
    *,
    actor_ids: set[str] | None = None,
    affected_names: set[str] | None = None,
) -> list[CatalogPerson]:
    credits = select(WorkActor.actor_id, WorkActor.work_id)
    actors = select(Actor)
    if actor_ids is not None:
        credits = credits.where(WorkActor.actor_id.in_(actor_ids))
        actors = actors.where(Actor.id.in_(actor_ids))
    relations: dict[str, list[str]] = {}
    for actor_id, work_id in session.execute(credits):
        relations.setdefault(actor_id, []).append(work_id)
    result = {
        actor.id: CatalogPerson(
            id=actor.id,
            ref=f"jav:{actor.id}",
            name=actor.name,
            aliases=actor.aliases,
            image_url=actor.image_url,
            x_handle=actor.x_handle,
            work_ids=relations.get(actor.id, []),
        )
        for actor in session.scalars(actors)
    }
    for profile in runtime_state.actor_store.load():
        key = profile.id or str(uuid5(NAMESPACE_URL, f"mdc:actor:{profile.name}"))
        if actor_ids is not None and key not in actor_ids:
            continue
        if key in result:
            result[key].work_ids = sorted(set(result[key].work_ids) | {w.id for w in profile.works})
            result[key].aliases = sorted(set(result[key].aliases) | set(profile.aliases))
            result[key].image_url = result[key].image_url or profile.image_url
            result[key].x_handle = result[key].x_handle or profile.x_handle
            continue
        result[key] = CatalogPerson(
            id=key,
            ref=f"jav:{profile.id or profile.name}",
            name=profile.name,
            aliases=list(profile.aliases),
            image_url=profile.image_url,
            x_handle=profile.x_handle,
            work_ids=[w.id for w in profile.works],
        )
    # Keep curated names in their original namespace, including zero-work entries.
    # Reuse the existing matching rules rather than merging names across catalogs.
    curated_names: dict[str, set[str]] = {}
    for curated in runtime_state.non_jav_actor_store.load().actors:
        names = {fold_name(name) for name in (curated.name, *curated.aliases, *curated.match_names)}
        if affected_names is not None and not (names & affected_names):
            continue
        key = str(uuid5(NAMESPACE_URL, f"mdc:curated:{curated.name}"))
        result[key] = CatalogPerson(
            id=key,
            ref=f"nj:{curated.name}",
            name=curated.name,
            aliases=list(curated.aliases),
            biography=curated.biography,
            x_handle=curated.x_handle,
            notes=curated.notes or "",
            match_names=list(curated.match_names),
            groups=list(curated.groups),
            image_url=f"/api/non-jav-actor-images/{curated.image_file}" if curated.image_file else None,
        )
        curated_names[key] = names
    by_name = work_ids_by_name(session, {name for group in curated_names.values() for name in group})
    for key, names in curated_names.items():
        result[key].work_ids = sorted({wid for name in names for wid in by_name.get(name, ())})
    if actor_ids is not None:
        for actor_id in actor_ids - result.keys():
            ref = f"jav:{actor_id}"
            reference = session.get(CatalogPersonReference, ref)
            old = session.get(CatalogPersonRecord, reference.person_id if reference else actor_id)
            if old is not None:
                doc = PersonDocument.model_validate(old.document)
                if doc.ref == ref:
                    result[actor_id] = doc.model_copy(update={"work_ids": []})
    return list(result.values())


def _sync_people(runtime_state: Runtime, session: Session) -> None:
    data_dir = runtime_state.settings.data_dir
    signature = file_signature([data_dir / "actor-catalog.json", data_dir / "non-jav-actors.json"])
    previous = state_value(session, "legacy_files")
    actor_ids = take_dirty(session, "actor")
    work_ids = take_dirty(session, "work")
    if previous != signature:
        update_work_names(session, None)
        import_people(session, _legacy_people(runtime_state, session))
        set_state(session, "legacy_files", signature)
        return
    affected = update_work_names(session, work_ids)
    if actor_ids or affected:
        import_people(
            session, _legacy_people(runtime_state, session, actor_ids=actor_ids, affected_names=affected)
        )


def _person_tags(person: CatalogPerson, prefs: LibraryPrefs) -> tuple[bool, bool]:
    keys = [person.id, *[ref.split(":", 1)[-1] for ref in person.refs]]
    states = [prefs.actor_tags[key] for key in keys if key in prefs.actor_tags]
    return any(state.favorite for state in states), any(state.blacklist for state in states)


def _card_snapshot(runtime_state: Runtime, session: Session) -> int:
    _sync_people(runtime_state, session)
    refresh_cards(session)
    session.commit()
    # The sqlite3 driver does not open a transaction for a SELECT by default.
    # Read the revision and the page from the same SQLite snapshot.
    session.connection().exec_driver_sql("BEGIN")
    return int(state_value(session, "cards") or "0")


def read_catalog_people(
    runtime_state: Runtime,
    session: Session,
    *,
    private: bool = False,
    root_ids: set[str] | None = None,
) -> list[CatalogPerson]:
    _sync_people(runtime_state, session)
    items = stored_people(session, private=private, root_ids=root_ids)
    if private:
        prefs = runtime_state.library_prefs_store.load()
        for item in items:
            item.image_url = actor_images().display_url(item.image_url)
            item.favorite, item.blacklist = _person_tags(item, prefs)
    if not private:
        return [
            item.model_copy(
                update={
                    "image_url": f"/api/media/v1/catalog/people/{item.id}/image",
                }
            )
            for item in items
        ]
    return items


def read_single_catalog_person(
    runtime_state: Runtime,
    session: Session,
    key: str,
    *,
    private: bool = False,
) -> CatalogPerson:
    _sync_people(runtime_state, session)
    item = stored_person(session, key, private=private)
    if private:
        prefs = runtime_state.library_prefs_store.load()
        item.image_url = actor_images().display_url(item.image_url)
        item.favorite, item.blacklist = _person_tags(item, prefs)
        return item
    return item.model_copy(
        update={
            "image_url": f"/api/media/v1/catalog/people/{item.id}/image",
        }
    )


def catalog_credit_names(
    runtime_state: Runtime,
    session: Session,
    works: list[Work],
) -> dict[str, list[str]]:
    work_ids = [work.id for work in works]
    if not work_ids:
        return {}
    # Separate EXISTS probes let SQLite use the small edited and merge indexes.
    overrides = session.scalar(
        text(
            "SELECT EXISTS(SELECT 1 FROM catalog_people WHERE edits != '{}') "
            "OR EXISTS(SELECT 1 FROM catalog_people WHERE merged_into IS NOT NULL)"
        )
    )
    explicit = session.scalar(select(exists().where(CatalogPersonCredit.work_id.in_(work_ids))))
    if not overrides and not explicit:
        return {}
    _sync_people(runtime_state, session)
    refresh_cards(session)
    # The refreshed projection already resolves merges, removals and explicit
    # credits. Only fetch links for this page, never profiles and their full filmographies.
    links = session.execute(
        text("""
            WITH page AS (SELECT value AS id FROM json_each(:works))
            SELECT person_id, work_id, 1 FROM mdc_people_card_works WHERE work_id IN (SELECT id FROM page)
            UNION
            SELECT person_id, work_id, 0 FROM mdc_people_excluded_names WHERE work_id IN (SELECT id FROM page)
        """),
        {"works": json.dumps(work_ids)},
    ).all()
    touching_ids = {row[0] for row in links}
    if not touching_ids:
        return {}
    has_page_override = explicit or bool(
        session.scalar(
            select(
                exists().where(
                    or_(
                        and_(CatalogPersonRecord.id.in_(touching_ids), CatalogPersonRecord.edits != {}),
                        CatalogPersonRecord.merged_into.in_(touching_ids),
                    )
                )
            )
        )
    )
    if not has_page_override:
        return {}
    cards = {
        person_id: (name, {name, *json.loads(aliases)})
        for person_id, name, aliases in session.execute(
            text(
                "SELECT id,name,aliases FROM mdc_people_cards WHERE id IN (SELECT value FROM json_each(:ids))"
            ),
            {"ids": json.dumps(sorted(touching_ids))},
        )
    }
    originals = {work.id: set(work.actors) for work in works}
    by_work: dict[str, list[tuple[str, set[str], set[str], bool]]] = {}
    candidates: set[str] = set()
    for person_id, work_id, included in links:
        if person_id not in cards:
            continue
        name, aliases = cards[person_id]
        # Exact matches need no disambiguation. A folded name can only
        # affect order or suppress a legacy credit when the spelling differs.
        folded = {fold_name(value) for value in originals[work_id] - aliases}
        if folded:
            folded.intersection_update(fold_name(alias) for alias in aliases)
            candidates.update(folded)
        by_work.setdefault(work_id, []).append((name, aliases, folded, bool(included)))
    ambiguous: set[str] = set()
    if candidates:
        claimed: set[str] = set()
        for search in session.scalars(text("SELECT search FROM mdc_people_cards")):
            if search:
                hits = candidates.intersection(search.split("\n"))
                hits.discard("")
                ambiguous.update(claimed & hits)
                claimed.update(hits)
    names: dict[str, list[str]] = {}
    for work in works:
        matched_profiles = by_work.get(work.id)
        if not matched_profiles:
            continue
        original = {name: position for position, name in enumerate(work.actors)}
        entries: list[tuple[int, str]] = []
        known_aliases: set[str] = set()
        known_folded: set[str] = set()
        for name, aliases, folded, is_included in matched_profiles:
            folded.difference_update(ambiguous)
            known_aliases.update(aliases)
            known_folded.update(folded)
            if is_included:
                position = min(
                    (
                        position
                        for alias, position in original.items()
                        if alias in aliases or fold_name(alias) in folded
                    ),
                    default=1000000,
                )
                entries.append((position, name))
        # Preserve legacy text credits that have not yet acquired an entity relationship.
        entries.extend(
            (position, name)
            for name, position in original.items()
            if name not in known_aliases and fold_name(name) not in known_folded
        )
        names[work.id] = [name for _, name in sorted(entries)]
    return names


def _json_name_contains(names: SQLColumnExpression[list[str]], query: str) -> ColumnElement[bool]:
    values = func.json_each(names).table_valued("value")
    return exists(
        select(1)
        .select_from(values)
        .where(
            func.instr(func.mdc_casefold(values.c.value), query.casefold()) > 0,
        )
    )


def _actor_text_match(query: str) -> ColumnElement[bool]:
    # Detached credits can still exist in the original scraped cast. Only suppress
    # that specific name on that work; another credited person can share its alias.
    actor_works = text("""
        SELECT work_id FROM mdc_people_card_works WHERE person_id IN (
            SELECT id FROM mdc_people_cards WHERE instr(search,:name_query)>0
        )
        UNION ALL
        SELECT n.work_id FROM mdc_people_work_names n WHERE instr(n.name,:name_query)>0 AND NOT EXISTS (
            SELECT 1 FROM mdc_people_excluded_names x WHERE x.work_id=n.work_id AND x.name=n.name
        )
    """).bindparams(bindparam("name_query", fold_name(query), unique=True))
    return Work.id.in_(actor_works)


def _actor_id_match(session: Session, actors: list[str], *, match_all: bool) -> ColumnElement[bool]:
    resolved = resolve_person_ids(session, actors)
    if not resolved or (match_all and len(resolved) != len(set(actors))):
        return false()
    # A merged actor selected via two different links counts once. The index
    # contains a single row per (person_id, work_id), after manual exclusions.
    roots = sorted(set(resolved.values()))
    sql = """
        SELECT work_id FROM mdc_people_card_works
        WHERE person_id IN (SELECT value FROM json_each(:actor_ids))
    """
    if match_all and len(roots) > 1:
        sql += " GROUP BY work_id HAVING count(*) = :actor_count"
        matches = text(sql).bindparams(actor_count=len(roots))
    else:
        matches = text(sql)
    return Work.id.in_(matches.bindparams(actor_ids=json.dumps(roots)))


def catalog_text_match(
    runtime_state: Runtime,
    session: Session,
    query: str,
    *,
    actor_name: str = "",
    actors: list[str] | None = None,
    actors_all: bool = False,
    scope: Literal["catalog", "playlist_page"] = "catalog",
) -> ColumnElement[bool]:
    """Match public catalog names and credits for Web, mobile and aggregate search."""
    _sync_people(runtime_state, session)
    refresh_cards(session)
    actor_filter: ColumnElement[bool] = _actor_text_match(actor_name) if actor_name else true()
    if actors:
        actor_filter = and_(actor_filter, _actor_id_match(session, actors, match_all=actors_all))
    if not query:
        return actor_filter

    # Start with matching names, then follow only their memberships. Expanding
    # every credit and its ancestors on each keystroke was the dominant cost.
    # A saved rule and the search within its page share one SQL statement.
    # Cloning an anonymous CTE for UNION or MATERIALIZED can reuse its alias.
    matched_orgs = (
        select(Collection.id)
        .where(
            Collection.kind.in_(ORGANIZATION_KINDS),
            or_(
                Collection.name.icontains(query, autoescape=True),
                _json_name_contains(Collection.aliases, query),
            ),
        )
        .cte(f"{scope}_matched_orgs", recursive=True)
    )
    matched_orgs = matched_orgs.union(
        select(CatalogOrganization.id)
        .join(matched_orgs, matched_orgs.c.id == CatalogOrganization.parent_id)
        .join(Collection, Collection.id == CatalogOrganization.id)
        .where(Collection.kind.in_(ORGANIZATION_KINDS))
    )
    org_ids = select(matched_orgs.c.id)
    organizations = union_all(
        select(WorkCollection.work_id).where(WorkCollection.collection_id.in_(org_ids)),
        select(CatalogWorkOrganization.work_id).where(
            CatalogWorkOrganization.organization_id.in_(org_ids),
            CatalogWorkOrganization.role != "series",
        ),
    )
    matched_series = (
        select(CatalogSeries.id)
        .where(
            or_(
                CatalogSeries.name.icontains(query, autoescape=True),
                _json_name_contains(CatalogSeries.aliases, query),
            )
        )
        .cte(f"{scope}_matched_series")
        .prefix_with("MATERIALIZED")
    )
    series_ids = select(matched_series.c.id)
    series = union_all(
        select(CatalogWorkSeries.work_id).where(CatalogWorkSeries.series_id.in_(series_ids)),
        select(WorkCollection.work_id).where(
            WorkCollection.collection_id.in_(
                select(Collection.id).where(Collection.kind == "series", Collection.id.in_(series_ids))
            )
        ),
    )
    local_match = or_(
        Work.title.icontains(query, autoescape=True),
        Work.original_title.icontains(query, autoescape=True),
        Work.primary_code.icontains(query, autoescape=True),
        Work.studio.icontains(query, autoescape=True),
        Work.label.icontains(query, autoescape=True),
        Work.series.icontains(query, autoescape=True),
    )
    if (
        len(query) >= 3
        and "\x00" not in query
        and session.scalar(text("SELECT 1 FROM sqlite_master WHERE name = 'mdc_works_fts'"))
    ):
        phrase = '"' + query.replace('"', '""') + '"'
        candidates = (
            select(literal_column("rowid", Integer))
            .select_from(text("mdc_works_fts"))
            .where(
                # A dynamic playlist rule and its in-page search can both use FTS.
                text("mdc_works_fts MATCH :catalog_query").bindparams(
                    bindparam("catalog_query", phrase, unique=True),
                )
            )
        )
        local_match = and_(literal_column("works.rowid").in_(candidates), local_match)
    # Resolve indexed branches separately so an alias match cannot force a full
    # scan of the works table. Keep literal text matching even for code-like input.
    local = select(Work.id).where(local_match)
    if key := catalog_code_key(query):
        refresh_work_codes(session)
        matches = union_all(local, select(work_codes.c.work_id).where(work_codes.c.code_key == key))
        local_ids = Work.id.in_(matches)
    else:
        local_ids = Work.id.in_(local)
    return and_(
        actor_filter,
        or_(
            local_ids,
            _actor_text_match(query),
            Work.id.in_(organizations),
            Work.id.in_(series),
        ),
    )


def _year_facets(session: Session, statement: Select[tuple[Work]]) -> tuple[list[Facet], list[Facet]]:
    rows = statement.subquery()
    year = func.coalesce(
        cast(
            select(WorkTaxonomy.release_year).where(WorkTaxonomy.work_id == rows.c.id).scalar_subquery(),
            String,
        ),
        func.strftime("%Y", rows.c.release_date),
        "unknown",
    )
    year_counts = list(
        session.execute(
            select(year, func.count()).select_from(rows).group_by(year),
        )
    )
    decades: Counter[str] = Counter()
    for value, count in year_counts:
        decades[str(int(value) // 10 * 10) if value != "unknown" else value] += count
    return (
        [Facet(id=k, name=k, count=v) for k, v in year_counts],
        [Facet(id=k, name=k, count=v) for k, v in sorted(decades.items(), reverse=True)],
    )


def _dimension_counts(
    session: Session,
    dimension: str,
    statement: Select[tuple[Work]] | None = None,
) -> dict[str, int]:
    values = classification_rows(dimension)
    query = select(values.c.term_id, func.count(func.distinct(values.c.work_id)))
    if statement is not None:
        rows = statement.subquery()
        query = query.join(rows, rows.c.id == values.c.work_id)
    return {key: count for key, count in session.execute(query.group_by(values.c.term_id))}


def build_catalog_router(
    runtime: Callable[[Request], Runtime],
    *,
    prefix: str = "/api/catalog",
    dependencies: list[Depends] | None = None,
) -> APIRouter:
    """Use a compatibility projection so legacy identities and preferences remain addressable."""
    router = APIRouter(prefix=prefix, dependencies=dependencies)

    def people(request: Request, session: Session) -> list[CatalogPerson]:
        return read_catalog_people(runtime(request), session, private=prefix == "/api/catalog")

    def filtered_statement(
        filters: CatalogFilter,
        request: Request,
        session: Session,
        text_match: ColumnElement[bool] | None = None,
        *,
        in_added_order: bool = False,
    ) -> Select[tuple[Work]]:
        statement = select(Work)
        if filters.category != "all":
            statement = statement.where(Work.category == filters.category)
        if filters.collection:
            kind, _, name = filters.collection.partition(":")
            canonical_series = find_series(session, name) if kind == "series" else None
            if canonical_series is not None:
                memberships = series_relationships()
                statement = statement.where(
                    Work.id.in_(
                        select(memberships.c.work_id).where(
                            memberships.c.series_id == canonical_series.id,
                        )
                    )
                )
            else:
                statement = statement.where(
                    Work.id.in_(
                        select(WorkCollection.work_id)
                        .join(
                            Collection,
                            Collection.id == WorkCollection.collection_id,
                        )
                        .where(
                            Collection.kind.in_(("studio", "organization") if kind == "studio" else (kind,)),
                            Collection.name == name,
                        )
                    )
                )
        if filters.q.strip() or filters.actor_name or filters.actors:
            if text_match is None:
                text_match = catalog_text_match(
                    runtime(request),
                    session,
                    filters.q.strip(),
                    actor_name=filters.actor_name,
                    actors=filters.actors,
                    actors_all=filters.actors_all,
                )
            statement = statement.where(text_match)
        if filters.studio_name:
            statement = statement.where(Work.studio == filters.studio_name)
        if filters.series_name:
            canonical_series = find_series(session, filters.series_name)
            if canonical_series is not None:
                memberships = series_relationships()
                statement = statement.where(
                    Work.id.in_(
                        select(memberships.c.work_id).where(
                            memberships.c.series_id == canonical_series.id,
                        )
                    )
                )
            else:
                statement = statement.where(Work.series == filters.series_name)
        if filters.series:
            memberships = series_relationships()
            statement = statement.where(
                Work.id.in_(
                    select(memberships.c.work_id).where(
                        memberships.c.series_id.in_(filters.series),
                    )
                )
            )
        if filters.tags or filters.exclude_tags or filters.genres:
            spellings = select(work_tags.c.raw).distinct().cte("filter_tags").prefix_with("MATERIALIZED")

            def tagged(tag: str) -> ColumnElement[bool]:
                matches = select(spellings.c.raw).where(func.mdc_tag_matches(spellings.c.raw, tag))
                # The ID is already text. Casting prevents SQLite from seeking every
                # matching row by primary key and sorting large artwork JSON values.
                # It can instead walk (created_at, id) and stop at the page limit.
                key = cast(Work.id, String) if in_added_order else Work.id
                return key.in_(select(work_tags.c.work_id).where(work_tags.c.raw.in_(matches)))

            predicates = [tagged(tag) for tag in filters.tags]
            if predicates:
                statement = (
                    statement.where(*predicates) if filters.tags_all else statement.where(or_(*predicates))
                )
            for tag in filters.exclude_tags:
                statement = statement.where(~tagged(tag))
            if filters.genres:
                terms = list(
                    session.scalars(
                        select(CatalogClassificationTerm).where(
                            CatalogClassificationTerm.dimension == "genres",
                        )
                    )
                )
                lookup = {
                    fold_tag(value): term for term in terms for value in (term.id, term.name, *term.aliases)
                }
                genre_predicates: list[ColumnElement[bool]] = []
                for value in filters.genres:
                    if value == "genres:unknown":
                        known = {term.tag_id for term in terms if term.tag_id}
                        known.update(
                            tag.id
                            for tag in current_registry().definitions
                            if current_registry().in_branch(tag.id, "题材")
                        )
                        genre_predicates.append(
                            ~or_(*(tagged(identity) for identity in known)) if known else true()
                        )
                        continue
                    term = lookup.get(fold_tag(value))
                    resolved_genre = current_registry().resolve(value)
                    identity = (
                        term.tag_id
                        if term is not None
                        else (
                            resolved_genre.id
                            if resolved_genre is not None
                            and current_registry().in_branch(resolved_genre.id, "题材")
                            else None
                        )
                    )
                    if identity is None:
                        raise HTTPException(422, "invalid legacy genre ID")
                    genre_predicates.append(tagged(identity))
                statement = statement.where(or_(*genre_predicates))
        legacy_forms = [identity for identity in filters.forms if identity in DURATION_FORM_IDS]
        active = filters.model_copy(
            update={
                "forms": [identity for identity in filters.forms if identity not in DURATION_FORM_IDS],
            }
        )
        validate_selection(session, active)
        for dimension, selected in active.selections().items():
            if dimension == "forms" and legacy_forms:
                # Historical form selections retain OR semantics; new menus use duration.
                values = classification_rows("forms")
                statement = statement.where(
                    or_(
                        Work.id.in_(
                            select(WorkClassification.work_id).where(
                                WorkClassification.term_id.in_(legacy_forms),
                            )
                        ),
                        exists(
                            select(1)
                            .select_from(values)
                            .where(
                                values.c.work_id == Work.id,
                                values.c.term_id.in_(selected),
                            )
                        ),
                    )
                )
                continue
            if selected:
                values = classification_rows(dimension)
                statement = statement.where(
                    exists(
                        select(1)
                        .select_from(values)
                        .where(
                            values.c.work_id == Work.id,
                            values.c.term_id.in_(selected),
                        )
                    )
                )
        if filters.subtitle_languages:
            valid = set(
                session.scalars(
                    select(CatalogClassificationTerm.id).where(
                        CatalogClassificationTerm.dimension == "subtitle_languages",
                    )
                )
            )
            if any(identity not in valid for identity in filters.subtitle_languages):
                raise HTTPException(422, "invalid legacy subtitle ID")
            values = classification_rows("subtitle_languages")
            statement = statement.where(
                exists(
                    select(1)
                    .select_from(values)
                    .where(
                        values.c.work_id == Work.id,
                        values.c.term_id.in_(filters.subtitle_languages),
                    )
                )
            )
        duration = work_duration()
        if filters.unknown_duration:
            statement = statement.where(duration.is_(None))
        if filters.duration_min is not None:
            statement = statement.where(duration >= filters.duration_min)
        if filters.duration_max is not None:
            statement = statement.where(duration < filters.duration_max)
        if filters.organizations:
            links = organization_relationships()
            matching = select(links.c.work_id).where(
                links.c.organization_id.in_(filters.organizations),
            )
            if filters.organization_role:
                matching = matching.where(links.c.role == filters.organization_role)
            condition: ColumnElement[bool] = Work.id.in_(matching)
            # Old clients saved series Collection IDs under "organizations".
            # Adapt those memberships without exposing series as organizations.
            if filters.organization_role in ("", "series"):
                memberships = series_relationships()
                condition = or_(
                    condition,
                    Work.id.in_(
                        select(memberships.c.work_id).where(
                            memberships.c.series_id.in_(filters.organizations),
                        )
                    ),
                )
            statement = statement.where(condition)
        for identities, kind in ((filters.labels, "label"), (filters.platforms, "platform")):
            if identities:
                links = organization_relationships()
                statement = statement.where(
                    Work.id.in_(
                        select(links.c.work_id)
                        .join(
                            Collection,
                            Collection.id == links.c.organization_id,
                        )
                        .where(links.c.organization_id.in_(identities), Collection.kind == kind)
                    )
                )
        if filters.missing_metadata is not None:
            statement = statement.where(gap_conditions()[filters.missing_metadata])
        year = catalog_year()
        if filters.unknown_year:
            statement = statement.where(year.is_(None))
        if filters.year_from is not None:
            statement = statement.where(year >= filters.year_from)
        if filters.year_to is not None:
            statement = statement.where(year <= filters.year_to)
        local = exists(select(1).where(MediaAsset.work_id == Work.id, MediaAsset.visible))
        # A finished export is a file receipt, not proof of Emby indexing or playback.
        exported = Work.id.in_(select(PanOfflineTask.work_id).where(*_export_conditions()))
        files = or_(local, exported)
        emby = exists(select(1).where(MediaEmbyBinding.work_id == Work.id))
        if filters.wanted_filter is not None:
            wanted = Work.id.in_(runtime(request).library_prefs_store.load().want_list)
            statement = statement.where(wanted if filters.wanted_filter else ~wanted)
        if filters.media_availability == "undownloaded":
            statement = statement.where(~files)
        elif filters.media_availability == "files":
            statement = statement.where(files)
        elif filters.media_availability == "local":
            statement = statement.where(local)
        elif filters.media_availability == "strm":
            statement = statement.where(exported)
        elif filters.media_availability == "emby":
            statement = statement.where(emby)
        elif filters.media_availability == "metadata":
            statement = statement.where(~files, ~emby)
        return statement

    def work_order(filters: CatalogFilter, request: Request) -> _WorkOrder:
        order_column: SQLColumnExpression[str] | SQLColumnExpression[datetime]
        if filters.sort == "ranked":
            honors = JavRankingIndexCache(runtime(request).settings.data_dir / "javranking").read_honors_map()
            # Match the comparison keys used by badges. A materialized lookup
            # avoids binding two CASE parameters per entry for each cursor comparison.
            ranks = {key: f"{info.rank:09d}" for key, info in honors.items() if info.rank}
            # Only the rank mapping affects pagination. Ignore changes to scores
            # and the order of entries in the source file.
            payload = json.dumps(ranks, sort_keys=True, separators=(",", ":"))
            if ranks:
                source = func.json_each(payload).table_valued("key", "value")
                lookup = select(source.c.key, source.c.value).cte().prefix_with("MATERIALIZED")
                rank = (
                    select(lookup.c.value)
                    .where(
                        lookup.c.key == func.mdc_ranking_key(Work.primary_code),
                    )
                    .scalar_subquery()
                )
                order_column = func.coalesce(rank, "999999999")
            else:
                order_column = cast("999999999", String)
            return _WorkOrder(order_column, True, honors, hashlib.sha256(payload.encode()).digest())
        if filters.sort == "swipe":
            missing_cover = gap_conditions()[MetadataGap.COVER]
            local = exists(select(1).where(MediaAsset.work_id == Work.id, MediaAsset.visible))
            bucket = case((missing_cover, "2"), else_="0").op("||")(case((local, "0"), else_="1"))
            order_column = cast(bucket, String) + func.mdc_shuffle_key(Work.id, filters.seed)
            ascending = True
        elif filters.sort == "random":
            order_column = func.mdc_shuffle_key(Work.id, filters.seed)
            ascending = True
        elif filters.sort == "code":
            # Match the SQLite expression index exactly, including the null sort key.
            order_column = func.coalesce(Work.primary_code, literal_column("''"))
            ascending = True
        elif filters.sort == "title":
            order_column = Work.title
            ascending = True
        elif filters.sort in ("newest", "oldest"):
            ascending = filters.sort == "oldest"
            explicit_year = (
                select(WorkTaxonomy.release_year)
                .where(
                    WorkTaxonomy.work_id == Work.id,
                )
                .scalar_subquery()
            )
            order_column = func.coalesce(
                case((explicit_year.is_not(None), func.printf("%04d-01-01", explicit_year))),
                cast(Work.release_date, String),
                "9999-12-31" if ascending else "0000-01-01",
            )
        else:
            order_column = Work.created_at
            ascending = False
        return _WorkOrder(order_column, ascending)

    def ordered_playlist_works(
        filters: CatalogFilter,
        request: Request,
        session: Session,
    ) -> Select[tuple[Work]]:
        order = work_order(filters, request)
        return filtered_statement(filters, request, session).order_by(
            order.column.asc() if order.ascending else order.column.desc(),
            Work.id.asc() if order.ascending else Work.id.desc(),
        )

    def card_query(statement: Select[tuple[Work]]) -> Select[tuple[Work]]:
        artwork = (Work.artwork, Work.field_locks) if prefix == "/api/catalog" else ()
        return statement.options(
            load_only(
                Work.id,
                Work.title,
                Work.primary_code,
                Work.release_date,
                Work.actors,
                Work.tags,
                Work.studio,
                Work.label,
                Work.series,
                Work.family,
                Work.category,
                Work.runtime_seconds,
                Work.rating_value,
                Work.rating_max,
                *artwork,
                raiseload=True,
            )
        )

    def page_text_match(
        filters: CatalogFilter, request: Request, session: Session, *, in_added_order: bool = False
    ) -> ColumnElement[bool] | None:
        q = filters.q.strip()
        if not (q or filters.actor_name or filters.actors):
            return None
        condition = catalog_text_match(
            runtime(request),
            session,
            q,
            actor_name=filters.actor_name,
            actors=filters.actors,
            actors_all=filters.actors_all,
        )
        # The same search feeds the count, page and many independent facet
        # dimensions. Keep one request-local set without SQLite variable limits.
        ids = list(session.scalars(select(Work.id).where(condition)))
        if not ids:
            return false()
        # Keep primary-key lookups for small result sets. For broad searches,
        # prefer the same ordered index walk as tag filtering.
        key = cast(Work.id, String) if in_added_order and len(ids) > filters.limit + 1 else Work.id
        return key.in_(select(func.json_each(json.dumps(ids)).table_valued("value").c.value))

    def query_works(filters: CatalogFilter, request: Request, session: Session) -> CatalogPage:
        started = time.perf_counter()
        in_added_order = filters.sort == "added"
        match = page_text_match(filters, request, session, in_added_order=in_added_order)
        statement = filtered_statement(filters, request, session, match, in_added_order=in_added_order)
        order = work_order(filters, request)
        order_column, ascending = order.column, order.ascending
        scope_fields = {"cursor", "limit"}
        if filters.missing_metadata is None:
            scope_fields.add("missing_metadata")
        scope_data = filters.model_dump_json(exclude=scope_fields).encode()
        if filters.sort in ("random", "swipe"):
            # A cursor from the former ID-suffix ordering cannot resume this sequence.
            scope_data = b"shuffle-v2:" + scope_data
        elif filters.sort == "ranked":
            scope_data = b"ranked-v3:" + order.rank_digest + scope_data
        scope = hashlib.sha256(scope_data).hexdigest()
        count = statement.with_only_columns(func.count(), maintain_column_froms=True)
        if filters.cursor:
            try:
                cursor_scope, value, last_id = json.loads(base64.urlsafe_b64decode(filters.cursor))
                if cursor_scope != scope or not isinstance(value, str) or not isinstance(last_id, str):
                    raise ValueError("invalid scope")
                comparison = datetime.fromisoformat(value) if filters.sort == "added" else value
                statement = statement.where(
                    or_(
                        order_column > comparison if ascending else order_column < comparison,
                        and_(
                            order_column == comparison, Work.id > last_id if ascending else Work.id < last_id
                        ),
                    )
                )
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, "invalid catalog cursor") from exc
        order_key: ColumnElement[str | datetime] = order_column.label("order_key")
        if filters.sort in ("newest", "oldest"):
            # A taxonomy year can override the date. Sort only IDs and effective
            # dates, then load artwork and other card JSON for one bounded page.
            ordered_ids = (
                statement.with_only_columns(Work.id, order_key)
                .order_by(
                    order_key.asc() if ascending else order_key.desc(),
                    Work.id.asc() if ascending else Work.id.desc(),
                )
                .limit(filters.limit + 1)
                .cte()
                .prefix_with("MATERIALIZED")
            )
            statement = select(Work).join(ordered_ids, Work.id == ordered_ids.c.id)
            order_key = ordered_ids.c.order_key
        page = (
            card_query(statement)
            .add_columns(order_key)
            .order_by(
                order_key.asc() if ascending else order_key.desc(),
                Work.id.asc() if ascending else Work.id.desc(),
            )
        )
        rows = session.execute(page.limit(filters.limit + 1)).all()
        selected = time.perf_counter()
        # A complete first page already gives the exact count, including empty searches.
        total = (
            len(rows) if not filters.cursor and len(rows) <= filters.limit else (session.scalar(count) or 0)
        )
        next_cursor = None
        if len(rows) > filters.limit:
            last, key = rows[filters.limit - 1]
            value = key.isoformat() if isinstance(key, datetime) else str(key)
            encoded = json.dumps([scope, value, last.id]).encode()
            next_cursor = base64.urlsafe_b64encode(encoded).decode()
        counted = time.perf_counter()
        cards = work_cards(request, session, [work for work, _ in rows[: filters.limit]], order.honors)
        finished = time.perf_counter()
        if finished - started >= 1:
            logging.getLogger(__name__).warning(
                "Slow catalog query sort=%s cursor=%s rows=%d select_ms=%.0f count_ms=%.0f cards_ms=%.0f",
                filters.sort,
                bool(filters.cursor),
                len(cards),
                (selected - started) * 1000,
                (counted - selected) * 1000,
                (finished - counted) * 1000,
            )
        return CatalogPage(items=cards, next_cursor=next_cursor, total=total)

    def _export_conditions() -> tuple[ColumnElement[bool], ...]:
        return (
            PanOfflineTask.status.in_(("done", "completed")),
            PanOfflineTask.strm_path.is_not(None),
            PanOfflineTask.strm_path != "",
        )

    def work_cards(
        request: Request,
        session: Session,
        rows: list[Work],
        honors: dict[str, WorkJavRankingInfo] | None = None,
    ) -> list[CatalogCard]:
        if not rows:
            return []
        runtime_state = runtime(request)
        work_ids = [work.id for work in rows]
        years = dict(
            session.execute(
                select(WorkTaxonomy.work_id, WorkTaxonomy.release_year).where(
                    WorkTaxonomy.work_id.in_(work_ids),
                )
            )
            .tuples()
            .all()
        )
        names = catalog_credit_names(runtime_state, session, rows)
        refs = work_classifications(session, rows)
        web = prefix == "/api/catalog"
        data_dir = runtime_state.settings.data_dir
        images = resolve_work_display_images(rows, data_dir=data_dir) if web else {}
        local_ids = set(
            session.scalars(
                select(MediaAsset.work_id).where(
                    MediaAsset.work_id.in_(work_ids),
                    MediaAsset.visible,
                )
            )
        )
        exported_ids = set(
            session.scalars(
                select(PanOfflineTask.work_id).where(
                    PanOfflineTask.work_id.in_(work_ids),
                    *_export_conditions(),
                )
            )
        )
        if web and honors is None:
            honors = JavRankingIndexCache(data_dir / "javranking").read_honors_map()
        cards: list[CatalogCard] = []
        for work in rows:
            poster = (images.get(work.id) or "") if web else f"/api/media/v1/works/{work.id}/poster"
            card = _card(work, year=years.get(work.id), actors=names.get(work.id, work.actors), poster=poster)
            card.classification_refs.update(refs[work.id].items())
            card.has_local_media = work.id in local_ids
            card.has_strm = work.id in exported_ids
            if web and honors and (honor := honors.get(ranking_code_key(card.code))):
                card.javranking_rank, card.javranking_score = honor.rank, honor.score
            cards.append(card)
        return cards

    if prefix != "/api/catalog":

        @router.get("/playlists/{playlist_id}/page")
        def playlist_page(
            playlist_id: str,
            request: Request,
            x_catalog_owner: str | None = Header(default=None),
            offset: int = Query(default=0, ge=0),
            limit: int = Query(default=48, ge=1, le=100),
            revision: int | None = Query(default=None, ge=1),
            q: str = Query(default="", max_length=200),
        ) -> PlaylistPage:
            namespace = playlist_owner(x_catalog_owner)
            with runtime(request).database.session() as session:
                playlist = session.get(CatalogPlaylist, playlist_id)
                if playlist is None or playlist.owner != namespace:
                    raise HTTPException(404, "playlist not found")
                if revision is not None and playlist.revision != revision:
                    raise HTTPException(409, "片单已更新。请从第一页重新读取")
                rule = session.get(CatalogPlaylistRule, playlist_id)
                if rule is None:
                    # Page in saved order without binding thousands of ids or returning every member.
                    members = func.json_each(CatalogPlaylist.work_ids).table_valued("key", "value")
                    statement = (
                        select(Work)
                        .select_from(CatalogPlaylist)
                        .join(members, true())
                        .join(
                            Work,
                            Work.id == members.c.value,
                        )
                        .where(CatalogPlaylist.id == playlist_id, CatalogPlaylist.owner == namespace)
                        .order_by(
                            members.c.key,
                        )
                    )
                else:
                    filters = CatalogFilter.model_validate(rule.filters)
                    statement = ordered_playlist_works(filters, request, session)
                if q.strip():
                    statement = statement.where(
                        catalog_text_match(runtime(request), session, q.strip(), scope="playlist_page")
                    )
                matching = statement.with_only_columns(Work.id).order_by(None).subquery()
                total = session.scalar(select(func.count()).select_from(matching)) or 0
                rows = list(session.scalars(card_query(statement).offset(offset).limit(limit)))
                end = offset + len(rows)
                return PlaylistPage(
                    name=playlist.name,
                    revision=playlist.revision,
                    items=work_cards(request, session, rows),
                    total=total,
                    next_offset=end if rows and end < total else None,
                )

    @router.post("/works/query")
    def works(filters: CatalogFilter, request: Request) -> CatalogPage:
        with runtime(request).database.session() as session:
            return query_works(filters, request, session)

    @router.get("/people")
    def list_people(request: Request, q: str = "", work_id: str | None = None) -> list[CatalogPerson]:
        with runtime(request).database.session() as session:
            items = people(request, session)
            return sorted(
                [
                    p
                    for p in items
                    if (not q or q.casefold() in " ".join([p.name, *p.aliases, *p.refs]).casefold())
                    and (work_id is None or work_id in p.work_ids or work_id in p.directed_work_ids)
                ],
                key=lambda p: (-len(p.work_ids), p.name, p.id),
            )

    if prefix != "/api/catalog":

        @router.get("/works/{work_id}/filters")
        def work_filter_links(work_id: str, request: Request) -> list[WorkFilterLink]:
            with runtime(request).database.session() as session:
                if session.get(Work, work_id) is None:
                    raise HTTPException(404, "work not found")
                _card_snapshot(runtime(request), session)
                people = session.execute(
                    text("""
                    SELECT p.id, p.name FROM mdc_people_card_works w
                    JOIN mdc_people_cards p ON p.id=w.person_id
                    WHERE w.work_id=:work_id ORDER BY p.sort_name,p.id
                """),
                    {"work_id": work_id},
                )
                links = [WorkFilterLink(dimension="actor", id=key, name=name) for key, name in people]
                series = series_relationships()
                links.extend(
                    WorkFilterLink(dimension="series", id=key, name=name)
                    for key, name in session.execute(
                        select(CatalogSeries.id, CatalogSeries.name)
                        .join(series, series.c.series_id == CatalogSeries.id)
                        .where(series.c.work_id == work_id)
                        .distinct()
                        .order_by(CatalogSeries.name)
                    )
                )
                orgs = organization_relationships()
                for key, name, kind in session.execute(
                    select(Collection.id, Collection.name, Collection.kind)
                    .join(orgs, orgs.c.organization_id == Collection.id)
                    .where(
                        orgs.c.work_id == work_id, Collection.kind.in_(("organization", "studio", "label"))
                    )
                    .distinct()
                    .order_by(Collection.name)
                ):
                    links.append(
                        WorkFilterLink(dimension="label" if kind == "label" else "studio", id=key, name=name)
                    )
                return links

        @router.get("/people-cards")
        def mobile_person_cards(
            request: Request,
            q: str = Query(default="", max_length=200),
            sort: Literal["works", "name"] = "works",
            limit: int = Query(default=48, ge=1, le=100),
            cursor: str | None = Query(default=None, max_length=512),
        ) -> MobilePeoplePage:
            query = fold_name(q)
            with runtime(request).database.session() as session:
                revision = _card_snapshot(runtime(request), session)
                scope = hashlib.sha256(json.dumps([query, sort, revision]).encode()).hexdigest()
                offset = 0
                if cursor:
                    try:
                        offset, fingerprint = json.loads(base64.urlsafe_b64decode(cursor))
                        if type(offset) is not int or not 0 <= offset <= 2**63 - 2 or fingerprint != scope:
                            raise ValueError("stale pagination")
                    except (ValueError, TypeError) as error:
                        raise HTTPException(400, "person catalog changed; restart pagination") from error
                items = page_cards(session, query, sort, offset, limit + 1)
            next_cursor = (
                base64.urlsafe_b64encode(json.dumps([offset + limit, scope]).encode()).decode()
                if len(items) > limit
                else None
            )
            return MobilePeoplePage(items=items[:limit], next_cursor=next_cursor)

    if prefix == "/api/catalog":

        @router.get("/people-cards")
        def person_cards(
            request: Request,
            q: str = Query(default="", max_length=300),
            sort: Literal["works", "name"] = "works",
            followed: bool = False,
            offset: int = Query(default=0, ge=0),
            limit: int = Query(default=48, ge=1, le=100),
            ids: Annotated[list[str] | None, Query(alias="id", max_length=100)] = None,
        ) -> PeoplePage:
            runtime_state = runtime(request)
            query = fold_name(q)
            with runtime_state.database.session() as session:
                _card_snapshot(runtime_state, session)
                if ids:
                    resolved_targets = resolve_person_ids(session, ids)
                    unique_ids = sorted(set(resolved_targets.values()))
                    card_names = {
                        str(cid): str(cname)
                        for cid, cname in session.execute(
                            text(
                                "SELECT id, name FROM mdc_people_cards "
                                "WHERE id IN (SELECT value FROM json_each(:ids))"
                            ),
                            {"ids": json.dumps(unique_ids)},
                        )
                    }
                    return PeoplePage(
                        items=[],
                        next_offset=None,
                        labels={
                            raw_key: card_names[target_id]
                            for raw_key, target_id in resolved_targets.items()
                            if target_id in card_names
                        },
                    )
                favorites = None
                if followed:
                    prefs = runtime_state.library_prefs_store.load()
                    favorites = [key for key, state in prefs.actor_tags.items() if state.favorite]
                cards, total = web_cards(session, query, sort, offset, limit, favorites=favorites)
                for card in cards:
                    card.image_url = actor_images().display_url(card.image_url)
                return PeoplePage(
                    items=cards,
                    total=total,
                    next_offset=offset + limit if offset + limit < total else None,
                )

    @router.post("/metadata-gaps")
    def metadata_gaps(filters: CatalogFilter, request: Request) -> list[Facet]:
        with runtime(request).database.session() as session:
            gap_base = filtered_statement(
                filters.model_copy(update={"missing_metadata": None}),
                request,
                session,
            )
            gaps = gap_conditions()
            gap_counts = session.execute(
                gap_base.with_only_columns(
                    *(func.count(case((condition, 1))) for condition in gaps.values()),
                    maintain_column_froms=True,
                )
            ).one()
            return [
                Facet(id=gap, name=GAP_NAMES[gap], count=n) for gap, n in zip(gaps, gap_counts, strict=True)
            ]

    @router.post("/facets")
    def facets(filters: CatalogFilter, request: Request) -> dict[str, list[Facet | TagFacet]]:
        with runtime(request).database.session() as session:
            text_match = page_text_match(filters, request, session)

            def matching(selected: CatalogFilter) -> Select[tuple[Work]]:
                return filtered_statement(selected, request, session, text_match)

            year_filters = filters.model_copy(
                update={
                    "year_from": None,
                    "year_to": None,
                    "unknown_year": False,
                }
            )
            years, decades = _year_facets(session, matching(year_filters))
            tag_filters = filters if filters.tags_all else filters.model_copy(update={"tags": []})
            tag_base = matching(tag_filters).subquery()
            spellings = select(work_tags.c.raw).distinct().cte("facet_tags").prefix_with("MATERIALIZED")
            ancestors = func.json_each(func.mdc_tag_tree_ids(spellings.c.raw)).table_valued("value")
            paths = (
                select(spellings.c.raw, ancestors.c.value.label("identity"))
                .select_from(
                    spellings.join(ancestors, true()),
                )
                .cte("facet_tag_paths")
                .prefix_with("MATERIALIZED")
            )
            tags = list(
                session.execute(
                    select(
                        paths.c.identity,
                        func.min(paths.c.raw),
                        func.count(func.distinct(work_tags.c.work_id)),
                    )
                    .select_from(
                        paths.join(work_tags, work_tags.c.raw == paths.c.raw).join(
                            tag_base, tag_base.c.id == work_tags.c.work_id
                        )
                    )
                    .group_by(paths.c.identity),
                )
            )
            tag_counts = {key: count for key, _raw, count in tags}
            tag_facets = {
                key: TagFacet(
                    id=key,
                    name=tag.name,
                    count=count,
                    aliases=list(tag.aliases),
                    group=tag.group,
                    parent_id=tag.parent_id,
                    path=list(current_registry().path(tag.id)),
                    redirect_ids=current_registry().redirect_ids(tag.id),
                )
                for key, raw, count in tags
                if (tag := resolve_tag(key if key in current_registry().ids else raw)) is not None
            }
            # Keep selected/excluded labels readable even when other filters hide all their works.
            for raw in [*filters.tags, *filters.exclude_tags]:
                tag = resolve_tag(raw)
                if tag is None:
                    explicit = current_registry().resolve(raw)
                    tag = explicit if explicit is not None and explicit.id in current_registry().ids else None
                if tag is not None:
                    for ancestor_id in current_registry().ancestor_ids(tag.id):
                        node = tag if ancestor_id == tag.id else resolve_tag(ancestor_id)
                        if node is not None and ancestor_id not in tag_facets:
                            tag_facets[ancestor_id] = TagFacet(
                                id=node.id,
                                name=node.name,
                                count=tag_counts.get(node.id, 0),
                                aliases=list(node.aliases),
                                group=node.group,
                                parent_id=node.parent_id,
                                path=list(current_registry().path(node.id)),
                                redirect_ids=current_registry().redirect_ids(node.id),
                            )
            organization_filters = filters.model_copy(update={"organizations": [], "organization_role": ""})
            organization_rows = matching(organization_filters).subquery()
            relationships = organization_relationships()
            organizations = list(
                session.execute(
                    select(
                        Collection.id,
                        Collection.name,
                        Collection.kind,
                        func.count(func.distinct(relationships.c.work_id)),
                    )
                    .join(relationships, relationships.c.organization_id == Collection.id)
                    .join(organization_rows, organization_rows.c.id == relationships.c.work_id)
                    .group_by(Collection.id),
                )
            )
            organization_facets: dict[str, list[Facet]] = {}
            for field, kind in (("labels", "label"), ("platforms", "platform")):
                # With neither dimension selected, the organization aggregate
                # already contains the exact counts for labels and platforms.
                selected_organizations = filters.labels if field == "labels" else filters.platforms
                if not selected_organizations and not filters.organizations and not filters.organization_role:
                    organization_facets[field] = [
                        Facet(id=k, name=n, role=kind, count=v)
                        for k, n, role, v in organizations
                        if role == kind
                    ]
                    continue
                matching_rows = matching(filters.model_copy(update={field: []})).subquery()
                credit_counts = session.execute(
                    select(
                        Collection.id,
                        Collection.name,
                        func.count(func.distinct(relationships.c.work_id)),
                    )
                    .join(relationships, relationships.c.organization_id == Collection.id)
                    .join(matching_rows, matching_rows.c.id == relationships.c.work_id)
                    .where(Collection.kind == kind)
                    .group_by(Collection.id)
                ).all()
                organization_facets[field] = [
                    Facet(id=k, name=n, role=kind, count=v) for k, n, v in credit_counts
                ]
            memberships = series_relationships()
            series_rows = matching(filters.model_copy(update={"series": []})).subquery()
            series_facets = session.execute(
                select(
                    CatalogSeries.id,
                    CatalogSeries.name,
                    func.count(func.distinct(memberships.c.work_id)),
                )
                .join(memberships, memberships.c.series_id == CatalogSeries.id)
                .join(series_rows, series_rows.c.id == memberships.c.work_id)
                .group_by(CatalogSeries.id)
            ).all()
            taxonomy: dict[str, list[Facet | TagFacet]] = {}
            terms = {term.id: term for term in session.scalars(select(CatalogClassificationTerm))}
            for dimension in classification_dimensions():
                base = matching(filters.model_copy(update={dimension.id: []}))
                counts = _dimension_counts(session, dimension.id, base)
                for selected in filters.selections()[dimension.id]:
                    if selected not in DURATION_FORM_IDS:
                        counts.setdefault(selected, 0)
                taxonomy[dimension.id] = [
                    TagFacet(
                        id=identity,
                        name=terms[identity].name,
                        count=count,
                        aliases=terms[identity].aliases,
                    )
                    for identity, count in counts.items()
                ]
            collection_base = matching(filters.model_copy(update={"collection": ""})).subquery()
            collections = session.execute(
                select(Collection.kind, Collection.name, func.count())
                .join(
                    WorkCollection,
                    WorkCollection.collection_id == Collection.id,
                )
                .join(collection_base, collection_base.c.id == WorkCollection.work_id)
                .group_by(
                    Collection.kind,
                    Collection.name,
                )
            ).all()
            duration_base = matching(
                filters.model_copy(
                    update={
                        "duration_min": None,
                        "duration_max": None,
                        "unknown_duration": False,
                    }
                )
            ).subquery()
            runtime_seconds = duration_base.c.runtime_seconds
            counts_by_band = session.execute(
                select(
                    *(
                        func.count(case((duration_condition(runtime_seconds, band), 1)))
                        for band in DURATION_BANDS
                    )
                ).select_from(duration_base)
            ).one()
            duration_counts = [
                Facet(id=band.id, name=band.name, count=count)
                for band, count in zip(DURATION_BANDS, counts_by_band, strict=True)
            ]
            legacy_facets = {
                dimension: [
                    Facet(id=identity, name=terms[identity].name, count=0)
                    for identity in selected
                    if identity in terms
                ]
                for dimension, selected in (
                    ("genres", filters.genres),
                    ("subtitle_languages", filters.subtitle_languages),
                )
            }
            # Older mobile clients still ask for genres; these choices read the
            # same grouped tags, without restoring a separate genre vocabulary.
            grouped_tags = {
                tag.id: tag for tag in tag_facets.values() if current_registry().in_branch(tag.id, "题材")
            }
            for facet in legacy_facets["genres"]:
                term = terms[facet.id]
                tag_facet = tag_facets.get(term.tag_id or "")
                if tag_facet is not None:
                    grouped_tags[facet.id] = tag_facet.model_copy(update={"id": facet.id})
            legacy_facets["genres"] = list(grouped_tags.values())
            return {
                "collections": [
                    Facet(id=f"{kind}:{name}", name=name, count=count) for kind, name, count in collections
                ],
                **taxonomy,
                "years": years,
                "decades": decades,
                "tags": sorted(tag_facets.values(), key=lambda tag: (-tag.count, tag.name.casefold())),
                "organizations": [
                    Facet(id=k, name=n, role=r, count=v)
                    for k, n, r, v in organizations
                    if r in ("organization", "studio")
                ],
                **organization_facets,
                "series": [Facet(id=k, name=n, count=v) for k, n, v in series_facets],
                "durations": duration_counts,
                **legacy_facets,
            }

    def _person_image_url(runtime_state: Runtime, person_id: str) -> str | None:
        with runtime_state.database.session() as session:
            _sync_people(runtime_state, session)
            return stored_person(session, person_id).image_url

    @router.get("/people/{person_id}/image")
    async def person_image(person_id: str, request: Request) -> FileResponse:
        # A portrait grid issues many of these at once. Keep the index sync and
        # SQLite reads off the event loop so streams and other requests stay responsive.
        image_url = await asyncio.to_thread(_person_image_url, runtime(request), person_id)
        url = actor_images().display_url(image_url) or ""
        lazy_prefix = "/api/actor-images/remote/"
        if url.startswith(lazy_prefix) and valid_key(url[len(lazy_prefix) :]):
            path = await actor_images().localize(url[len(lazy_prefix) :])
            if path is not None:
                return FileResponse(path)
        for route in ("/api/actor-images/", "/api/non-jav-actor-images/"):
            if url.startswith(route):
                name = url[len(route) :].split("?", 1)[0]
                if Path(name).name == name and name not in ("", ".", ".."):
                    path = runtime(request).settings.data_dir / "actor-images" / name
                    if path.is_file():
                        return FileResponse(path)
        raise HTTPException(404, "portrait is not locally available")

    @router.get("/people/{person_id}")
    def person_detail(person_id: str, request: Request) -> CatalogPerson:
        with runtime(request).database.session() as session:
            runtime_state = runtime(request)
            _sync_people(runtime_state, session)
            refresh_cards(session)
            result = read_single_catalog_person(
                runtime_state,
                session,
                person_id,
                private=prefix == "/api/catalog",
            )
            ids = set(result.work_ids)
            collab_rows = session.execute(
                text("""
                SELECT c.id, c.name, count(*) AS shared
                FROM mdc_people_card_works self_w
                JOIN mdc_people_card_works other_w ON other_w.work_id = self_w.work_id
                JOIN mdc_people_cards c ON c.id = other_w.person_id
                WHERE self_w.person_id = :person_id AND other_w.person_id <> :person_id
                GROUP BY c.id, c.name
                ORDER BY shared DESC, c.name ASC
                LIMIT 20
            """),
                {"person_id": result.id},
            )
            result.collaborators = [
                Collaboration(id=str(cid), name=str(cname), count=int(shared))
                for cid, cname, shared in collab_rows
            ]
            result.years = (
                sorted(
                    {
                        release_date.year
                        for release_date in session.scalars(
                            select(Work.release_date).where(Work.id.in_(ids), Work.release_date.is_not(None))
                        )
                        if release_date is not None
                    },
                    reverse=True,
                )
                if ids
                else []
            )
            relationships = organization_relationships()
            linked = session.execute(
                select(
                    Collection.id,
                    Collection.name,
                    func.count(func.distinct(relationships.c.work_id)),
                )
                .join(relationships, relationships.c.organization_id == Collection.id)
                .where(
                    relationships.c.work_id.in_(ids),
                )
                .group_by(Collection.id)
            )
            result.organizations = [
                Collaboration(id=key, name=name, count=count) for key, name, count in linked
            ]
            memberships = series_relationships()
            linked_series = session.execute(
                select(
                    CatalogSeries.id,
                    CatalogSeries.name,
                    func.count(func.distinct(memberships.c.work_id)),
                )
                .join(memberships, memberships.c.series_id == CatalogSeries.id)
                .where(memberships.c.work_id.in_(ids))
                .group_by(CatalogSeries.id)
            )
            result.series = [
                Collaboration(id=key, name=name, count=count) for key, name, count in linked_series
            ]
            return result

    if prefix == "/api/catalog":

        @router.get("/works/{work_id}/versions")
        def work_versions(work_id: str, request: Request) -> VersionView:
            with runtime(request).database.session() as session:
                return versions(session, work_id)

        @router.post("/works/{work_id}/versions")
        def change_version(work_id: str, payload: VersionRequest, request: Request) -> VersionView:
            with runtime(request).database.session() as session:
                return versions(session, work_id, payload)

        @router.get("/people/{person_id}/filmography")
        def person_filmography(
            person_id: str,
            request: Request,
            shelf: Shelf = "all",
            offset: int = Query(0, ge=0),
            limit: int = Query(12, ge=1, le=100),
        ) -> Filmography:
            with runtime(request).database.session() as session:
                _sync_people(runtime(request), session)
                current = stored_person(session, person_id, private=True)
                if current.id != person_id:
                    raise HTTPException(409, "请通过当前人物档案打开片单")
                return filmography(session, current, shelf, offset, limit)

        @router.post("/people/{person_id}/filmography/preview")
        def preview_person_filmography(person_id: str, payload: SourceSync, request: Request) -> SyncPreview:
            with runtime(request).database.session() as session:
                current = stored_person(session, person_id, private=True)
                if current.id != person_id:
                    raise HTTPException(409, "人物档案已变化。请重新打开演员资料")
                return sync_filmography(session, current, payload, preview=True)

        @router.post("/people/{person_id}/filmography/undo")
        def undo_person_filmography(
            person_id: str,
            payload: SourceSelection,
            request: Request,
        ) -> SyncPreview:
            with runtime(request).database.session() as session:
                if payload.token:
                    session.execute(text("BEGIN IMMEDIATE"))
                current = stored_person(session, person_id, private=True)
                if current.id != person_id:
                    raise HTTPException(409, "人物档案已变化。请重新打开演员资料")
                return undo_filmography(session, current, payload)

        @router.put("/people/{person_id}/filmography")
        def update_person_filmography(person_id: str, payload: SourceSync, request: Request) -> Filmography:
            with runtime(request).database.session() as session:
                session.execute(text("BEGIN IMMEDIATE"))
                current = stored_person(session, person_id, private=True)
                if current.id != person_id:
                    raise HTTPException(409, "人物档案已变化。请重新打开演员资料")
                sync_filmography(session, current, payload)
                return filmography(session, current)

        @router.put("/people/{person_id}/works")
        def edit_credit(person_id: str, payload: PersonWorkEdit, request: Request) -> CatalogPerson:
            with runtime(request).database.session() as session:
                _sync_people(runtime(request), session)
                current = stored_person(session, person_id, private=True)
                if session.get(Work, payload.work_id) is None:
                    raise HTTPException(404, "work not found")
                record = session.get(CatalogPersonRecord, current.id)
                assert record is not None
                excluded = set(current.excluded_work_ids)
                if payload.role == "actor":
                    if payload.included:
                        excluded.discard(payload.work_id)
                    else:
                        excluded.add(payload.work_id)
                changed = session.execute(
                    update(CatalogPersonRecord)
                    .where(
                        CatalogPersonRecord.id == current.id,
                        CatalogPersonRecord.revision == payload.revision,
                    )
                    .values(
                        edits={**record.edits, "excluded_work_ids": sorted(excluded)},
                        revision=payload.revision + 1,
                    )
                )
                if type_cast(CursorResult[tuple[object, ...]], changed).rowcount != 1:
                    raise HTTPException(409, "person changed; reload")
                if payload.included:
                    statement = insert(CatalogPersonCredit).values(
                        person_id=current.id,
                        work_id=payload.work_id,
                        role=payload.role,
                    )
                    session.execute(statement.on_conflict_do_nothing())
                else:
                    session.execute(
                        delete(CatalogPersonCredit).where(
                            CatalogPersonCredit.person_id == current.id,
                            CatalogPersonCredit.work_id == payload.work_id,
                            CatalogPersonCredit.role == payload.role,
                        )
                    )
                session.flush()
                session.expire_all()
                return stored_person(session, current.id, private=True)

        @router.put("/people/{person_id}/preference")
        def person_preference(
            person_id: str,
            payload: PersonPreference,
            request: Request,
        ) -> PersonPreference:
            with runtime(request).database.session() as session:
                _sync_people(runtime(request), session)
                current = stored_person(session, person_id)
                keys = [current.id, *[ref.split(":", 1)[-1] for ref in current.refs]]
                runtime(request).library_prefs_store.set_actor_tag_group(
                    keys,
                    favorite=payload.favorite,
                    blacklist=payload.blacklist,
                )
            return payload

        @router.get("/migration")
        def migration_report(request: Request) -> dict[str, int]:
            with runtime(request).database.session() as session:
                before = len(stored_people(session))
                migrated = people(request, session)
                return {
                    "people": len(migrated),
                    "new_people": len(migrated) - before,
                    "works": session.scalar(select(func.count()).select_from(Work)) or 0,
                    "emby_bindings": (
                        session.scalar(select(func.count()).select_from(MediaEmbyBinding)) or 0
                    ),
                }

        @router.post("/people/{person_id}/image")
        async def upload_person_image(
            person_id: str,
            revision: int,
            request: Request,
        ) -> CatalogPerson:
            content = bytearray()
            async for chunk in request.stream():
                content.extend(chunk)
                if len(content) > 5 * 1024 * 1024:
                    raise HTTPException(413, "portrait must be at most 5 MiB")
            return await asyncio.to_thread(
                _store_person_image,
                runtime(request),
                person_id,
                revision,
                bytes(content),
            )

        def _store_person_image(
            runtime_state: Runtime,
            person_id: str,
            revision: int,
            content: bytes,
        ) -> CatalogPerson:
            extension = (
                ".png"
                if content.startswith(b"\x89PNG\r\n\x1a\n")
                else ".jpg"
                if content.startswith(b"\xff\xd8\xff")
                else ".webp"
                if content.startswith(b"RIFF") and content[8:12] == b"WEBP"
                else None
            )
            if extension is None:
                raise HTTPException(415, "only PNG, JPEG and WebP portraits are supported")
            try:
                with Image.open(BytesIO(content)) as image:
                    if image.width * image.height > 25_000_000:
                        raise HTTPException(413, "portrait dimensions exceed the limit")
                    image.verify()
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                raise HTTPException(415, "invalid image") from exc
            with runtime_state.database.session() as session:
                _sync_people(runtime_state, session)
                current = stored_person(session, person_id, private=True)
                if current.revision != revision:
                    raise HTTPException(409, "person changed; reload")
                filename = "person-" + hashlib.sha256(content).hexdigest() + extension
                directory = runtime_state.settings.data_dir / "actor-images"
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / filename
                if not path.exists():
                    temporary = path.with_suffix(path.suffix + "." + uuid4().hex + ".tmp")
                    try:
                        temporary.write_bytes(content)
                        temporary.replace(path)
                    finally:
                        temporary.unlink(missing_ok=True)
                edit = PersonEdit(
                    name=current.name,
                    aliases=current.aliases,
                    biography=current.biography,
                    image_url="/api/actor-images/" + filename,
                    notes=current.notes,
                    groups=current.groups,
                    match_names=current.match_names,
                    revision=revision,
                )
                return edit_person(session, current.id, edit)

        @router.post("/people", status_code=201)
        def add_person(payload: PersonEdit, request: Request) -> CatalogPerson:
            with runtime(request).database.session() as session:
                return create_person(session, payload)

        @router.put("/people/{person_id}")
        def update_person(person_id: str, payload: PersonEdit, request: Request) -> CatalogPerson:
            with runtime(request).database.session() as session:
                _sync_people(runtime(request), session)
                current = stored_person(session, person_id, private=True)
                if (
                    "image_url" in payload.model_fields_set
                    and payload.image_url == actor_images().display_url(current.image_url)
                ):
                    payload = payload.model_copy(update={"image_url": current.image_url})
                return edit_person(session, person_id, payload)

        @router.post("/people-merge")
        def merge_person(payload: MergeRequest, request: Request) -> dict[str, str]:
            with runtime(request).database.session() as session:
                _sync_people(runtime(request), session)
                entry = merge_people(session, payload)
                return {"merge_id": entry.id}

        @router.get("/people-merges")
        def person_merges(request: Request) -> list[dict[str, object]]:
            with runtime(request).database.session() as session:
                return [
                    {
                        "id": entry.id,
                        "target_id": entry.target_id,
                        "members": entry.members,
                        "undone": entry.undone,
                    }
                    for entry in session.scalars(
                        select(CatalogPersonMerge)
                        .order_by(
                            CatalogPersonMerge.created_at.desc(),
                        )
                        .limit(100)
                    )
                ]

        @router.post("/people-merges/{merge_id}/undo", status_code=204)
        def undo_person_merge(merge_id: str, request: Request) -> None:
            with runtime(request).database.session() as session:
                undo_merge(session, merge_id)

    def taxonomy_document(work_id: str, session: Session) -> TaxonomyOut:
        work = session.get(Work, work_id)
        if work is None:
            raise HTTPException(404, "work not found")
        refs = work_classifications(session, [work])[work.id]
        year = session.get(WorkTaxonomy, work_id)
        return TaxonomyOut(
            **{key: [term.id for term in values] for key, values in refs.items()},
            release_year=year.release_year if year else None,
            classification_refs={key: value for key, value in refs.items()},
        )

    @router.get("/works/{work_id}/taxonomy")
    def read_taxonomy(work_id: str, request: Request) -> TaxonomyOut:
        with runtime(request).database.session() as session:
            return taxonomy_document(work_id, session)

    @router.get("/classifications")
    def classifications(request: Request) -> ClassificationsOut:
        # Keep the picker independent of unrelated tag, organization and series aggregations.
        with runtime(request).database.session() as session:
            definitions = classification_dimensions()
            counts = {dim.id: _dimension_counts(session, dim.id) for dim in definitions}
            _, decades = _year_facets(session, select(Work))
            terms = list(
                session.scalars(
                    select(CatalogClassificationTerm).order_by(
                        CatalogClassificationTerm.name,
                        CatalogClassificationTerm.id,
                    )
                )
            )
            dimensions = [
                ClassificationDimensionOut(
                    id=dimension.id,
                    name=dimension.name,
                    description=dimension.description,
                    values=[
                        ClassificationTermOut(
                            id=term.id,
                            name=term.name,
                            aliases=term.aliases,
                            revision=term.revision,
                            count=counts[dimension.id].get(term.id, 0),
                        )
                        for term in terms
                        if term.dimension == dimension.id and term.id not in DURATION_FORM_IDS
                    ],
                )
                for dimension in definitions
            ]
            dimensions.append(
                ClassificationDimensionOut(
                    id="decades",
                    name="年代",
                    description="按发行年归类、支持年代与其它维度组合筛选。",
                    values=[
                        ClassificationTermOut(
                            id=f"decades:{facet.id}",
                            name="年代待补" if facet.id == "unknown" else f"{facet.id} 年代",
                            count=facet.count,
                        )
                        for facet in decades
                    ],
                )
            )
            legacy_terms = {
                dimension: [
                    ClassificationTermOut(
                        id=term.id,
                        name=term.name,
                        aliases=term.aliases,
                        revision=term.revision,
                    )
                    for term in terms
                    if term.dimension == dimension and (dimension != "forms" or term.id in DURATION_FORM_IDS)
                ]
                for dimension in ("genres", "subtitle_languages", "forms")
            }
            return ClassificationsOut(dimensions=dimensions, legacy_terms=legacy_terms)

    if prefix == "/api/catalog":

        @router.put("/works/{work_id}/taxonomy")
        def edit_taxonomy(work_id: str, payload: TaxonomyEdit, request: Request) -> TaxonomyOut:
            with runtime(request).database.session() as session:
                if session.get(Work, work_id) is None:
                    raise HTTPException(404, "work not found")
                validate_selection(session, payload)
                for dimension, identities in payload.selections().items():
                    if dimension not in payload.model_fields_set:
                        continue
                    session.execute(
                        delete(WorkClassification).where(
                            WorkClassification.work_id == work_id,
                            WorkClassification.term_id.in_(
                                select(CatalogClassificationTerm.id).where(
                                    CatalogClassificationTerm.dimension == dimension,
                                    CatalogClassificationTerm.id.not_in(DURATION_FORM_IDS),
                                )
                            ),
                        )
                    )
                    session.add_all(
                        [
                            WorkClassification(work_id=work_id, term_id=identity)
                            for identity in dict.fromkeys(identities)
                        ]
                    )
                if "release_year" in payload.model_fields_set:
                    session.merge(WorkTaxonomy(work_id=work_id, release_year=payload.release_year))
                session.flush()
                return taxonomy_document(work_id, session)

        def check_term_name(
            session: Session,
            dimension: str,
            payload: ClassificationTermEdit,
            identity: str = "",
        ) -> None:
            if dimension not in {item.id for item in classification_dimensions()}:
                raise HTTPException(422, "invalid classification dimension")
            names = {fold_tag(name) for name in [payload.name, *payload.aliases]}
            if "" in names:
                raise HTTPException(422, "classification names cannot be blank")
            for term in session.scalars(
                select(CatalogClassificationTerm).where(
                    CatalogClassificationTerm.dimension == dimension,
                    CatalogClassificationTerm.id != identity,
                )
            ):
                if names.intersection(fold_tag(name) for name in [term.name, *term.aliases]):
                    raise HTTPException(409, "classification name or alias already exists")

        @router.post("/classifications/terms", status_code=201)
        def create_term(payload: ClassificationTermCreate, request: Request) -> ClassificationTermOut:
            with runtime(request).database.session() as session:
                check_term_name(session, payload.dimension, payload)
                term = CatalogClassificationTerm(
                    id=f"{payload.dimension}:custom-{uuid4()}",
                    dimension=payload.dimension,
                    name=payload.name.strip(),
                    aliases=[name.strip() for name in payload.aliases],
                    revision=1,
                    normalized_name=fold_tag(payload.name),
                )
                session.add(term)
                try:
                    session.flush()
                except IntegrityError as exc:
                    raise HTTPException(409, "classification name already exists") from exc
                return ClassificationTermOut(
                    id=term.id,
                    name=term.name,
                    aliases=term.aliases,
                    revision=term.revision,
                )

        @router.put("/classifications/terms/{term_id}")
        def edit_term(
            term_id: str,
            payload: ClassificationTermEdit,
            request: Request,
        ) -> ClassificationTermOut:
            with runtime(request).database.session() as session:
                term = session.get(CatalogClassificationTerm, term_id)
                if term is None:
                    raise HTTPException(404, "classification not found")
                check_term_name(session, term.dimension, payload, term_id)
                requested = payload.aliases if "aliases" in payload.model_fields_set else term.aliases
                aliases = list(dict.fromkeys([*requested, term.name]))
                try:
                    changed = session.execute(
                        update(CatalogClassificationTerm)
                        .where(
                            CatalogClassificationTerm.id == term_id,
                            CatalogClassificationTerm.revision == payload.revision,
                        )
                        .values(
                            name=payload.name.strip(),
                            normalized_name=fold_tag(payload.name),
                            aliases=aliases,
                            revision=payload.revision + 1,
                        )
                    )
                except IntegrityError as exc:
                    raise HTTPException(409, "classification name already exists") from exc
                if type_cast(CursorResult[tuple[()]], changed).rowcount != 1:
                    raise HTTPException(409, "classification revision conflict")
                return ClassificationTermOut(
                    id=term_id,
                    name=payload.name.strip(),
                    aliases=aliases,
                    revision=payload.revision + 1,
                )

    router.include_router(
        build_management_router(
            runtime,
            ordered_playlist_works,
            prefix="",
            writable=prefix == "/api/catalog",
        )
    )
    return router
