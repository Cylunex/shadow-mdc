"""Local library search ranking for codes, titles, actors, and tags."""

from __future__ import annotations

import heapq
import re
import threading
from dataclasses import dataclass, replace
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.catalog_index import library_version
from ..db.models import Work
from ..normalize_code import normalize_code, to_comparison_key
from ..normalize_code import normalize_query as normalize_query
from ..tag_models import TagRegistry
from ..tags import current_registry, display_chips, normalize_tags, work_matches_tags

_CODEISH = re.compile(r"^[A-Za-z]{1,10}[-_\s]?\d{2,7}[A-Za-z]?$", re.ASCII)


@dataclass(frozen=True)
class RankedHit:
    """Scored match for a library work card."""

    work_id: str
    score: float
    reason: str


@dataclass(frozen=True)
class _PreparedQuery:
    needle: str
    q_code: str
    q_key: str
    is_codeish: bool


def _prepare_query(query: str) -> _PreparedQuery | None:
    needle = normalize_query(query)
    if not needle:
        return None
    q_code, q_key = _code_forms(needle)
    return _PreparedQuery(
        needle=needle,
        q_code=q_code,
        q_key=q_key,
        is_codeish=bool(_CODEISH.match(needle)),
    )


def _code_forms(code: str | None) -> tuple[str, str]:
    normalized = normalize_code(normalize_query(code or ""))
    return normalized.lower(), to_comparison_key(normalized).lower()


def _normalized_terms(terms: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    return tuple(term for value in terms or () if isinstance(value, str) and (term := normalize_query(value)))


def source_names(field_sources: object) -> tuple[str, ...]:
    """Index source labels, excluding URL and file-valued provenance."""
    if not isinstance(field_sources, dict):
        return ()
    return tuple(
        dict.fromkeys(
            value.strip()
            for value in field_sources.values()
            if isinstance(value, str) and re.fullmatch(r"[\w .·-]{1,100}", value) and value.strip()
        )
    )


def _score_prepared_work_fields(
    prepared: _PreparedQuery,
    *,
    work_id: str,
    title: str,
    original_title: str | None,
    code_forms: tuple[str, str],
    actors: tuple[str, ...],
    studio: str | None,
    series: str | None,
    tags: tuple[str, ...],
    directors: tuple[str, ...],
    plots: tuple[str, ...],
    sources: tuple[str, ...] = (),
) -> RankedHit | None:
    needle = prepared.needle
    q_code = prepared.q_code
    q_key = prepared.q_key

    code_norm, code_key = code_forms

    # All code matches outrank every text field. Check a normalized prefix
    # before containment so a separator cannot turn a prefix into a weaker hit.
    if code_norm and q_code and (code_norm == q_code or (code_key and code_key == q_key)):
        return RankedHit(work_id, 100.0, "code_exact")
    if code_norm and q_code and code_norm.startswith(q_code):
        return RankedHit(work_id, 92.0, "code_prefix")
    if prepared.is_codeish and q_key and code_key.startswith(q_key):
        return RankedHit(work_id, 88.0, "code_prefix")
    if q_key and q_key in code_key:
        return RankedHit(work_id, 84.0, "code_contains")

    best = 0.0
    reason = ""
    original = original_title or ""
    if needle in (title, original):
        return RankedHit(work_id, 75.0, "title_exact")
    if title.startswith(needle) or original.startswith(needle):
        best, reason = 65.0, "title_prefix"
    elif needle in title or needle in original:
        best, reason = 48.0, "title_contains"

    for name in actors:
        if name == needle:
            return RankedHit(work_id, 70.0, "actor_exact")
        if best < 52 and needle in name:
            best, reason = 52.0, "actor_contains"

    if best:
        return RankedHit(work_id, best, reason)
    if any(needle in director for director in directors):
        return RankedHit(work_id, 40.0, "director")
    if needle in (studio or ""):
        return RankedHit(work_id, 36.0, "studio")
    if needle in (series or ""):
        return RankedHit(work_id, 34.0, "series")
    if any(needle in tag for tag in tags):
        return RankedHit(work_id, 30.0, "tag")
    if any(needle in source for source in sources):
        return RankedHit(work_id, 25.0, "source")
    if any(needle in plot for plot in plots):
        return RankedHit(work_id, 20.0, "plot")
    return None


def score_work_fields(
    query: str,
    *,
    work_id: str,
    title: str,
    original_title: str | None,
    primary_code: str | None,
    actors: list[str] | tuple[str, ...] | None,
    studio: str | None,
    series: str | None,
    tags: list[str] | tuple[str, ...] | None,
    directors: list[str] | tuple[str, ...] | None = None,
    plot: str | None = None,
    original_plot: str | None = None,
    sources: list[str] | tuple[str, ...] | None = None,
) -> RankedHit | None:
    """Return a ranked hit when ``query`` matches any indexed field.

    Ranking (higher is better):
    - exact / comparison-key code match
    - code prefix
    - exact title, then exact actor name
    - title prefix, then actor / title contains
    - director / studio / series / tag / plot contains
    """

    prepared = _prepare_query(query)
    if prepared is None:
        return None
    return _score_prepared_work_fields(
        prepared,
        work_id=work_id,
        title=normalize_query(title),
        original_title=normalize_query(original_title or ""),
        code_forms=_code_forms(primary_code),
        actors=_normalized_terms(actors),
        studio=normalize_query(studio or ""),
        series=normalize_query(series or ""),
        tags=_normalized_terms(tags),
        directors=_normalized_terms(directors),
        plots=_normalized_terms((plot or "", original_plot or "")),
        sources=_normalized_terms(sources),
    )


def rank_work_dicts(
    query: str,
    rows: list[dict[str, object]],
    *,
    limit: int = 48,
    offset: int = 0,
) -> tuple[list[dict[str, object]], int]:
    """Rank already-serialized work card dicts; return page + total hits."""

    prepared = _prepare_query(query)
    if prepared is None:
        return [], 0

    scored: list[tuple[float, int, dict[str, object]]] = []
    for index, row in enumerate(rows):
        raw_actors = row.get("actors")
        raw_directors = row.get("directors")
        raw_tags = row.get("display_tags") or row.get("tags")
        hit = _score_prepared_work_fields(
            prepared,
            work_id=str(row.get("id") or ""),
            title=normalize_query(str(row.get("title") or "")),
            original_title=normalize_query(str(row.get("original_title") or "")),
            code_forms=_code_forms(str(row.get("primary_code") or "")),
            actors=_normalized_terms(raw_actors) if isinstance(raw_actors, list | tuple) else (),
            studio=normalize_query(str(row.get("studio") or "")),
            series=normalize_query(str(row.get("series") or "")),
            tags=_normalized_terms(raw_tags) if isinstance(raw_tags, list | tuple) else (),
            directors=_normalized_terms(raw_directors) if isinstance(raw_directors, list | tuple) else (),
            plots=_normalized_terms((str(row.get("plot") or ""), str(row.get("original_plot") or ""))),
            sources=_normalized_terms(source_names(row.get("field_sources"))),
        )
        if hit is None:
            continue
        scored.append((hit.score, index, row))
    scored.sort(key=lambda item: (-item[0], item[1]))
    total = len(scored)
    page = [item[2] for item in scored[offset : offset + limit]]
    return page, total


@dataclass(frozen=True, slots=True)
class _Entry:
    id: str
    title: str
    original_title: str | None
    code_forms: tuple[str, str]
    actors: tuple[str, ...]
    directors: tuple[str, ...]
    studio: str | None
    series: str | None
    category: str
    tags: tuple[str, ...]
    chips: tuple[str, ...]
    genres: frozenset[str]
    release_order: int


@dataclass(frozen=True, slots=True)
class _Snapshot:
    version: str
    registry: TagRegistry
    entries: dict[str, _Entry]
    plots: dict[str, tuple[str, ...]] | None = None
    providers: dict[str, tuple[str, ...]] | None = None


class LibrarySearchIndex:
    """Share one lightweight search projection per runtime, never whole work cards."""

    def __init__(self, *, max_entries: int = 25_000) -> None:
        self._snapshot: _Snapshot | None = None
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def _projection(self, session: Session, *, include_plots: bool = False) -> _Snapshot:
        registry = current_registry()
        version = library_version(session, "search")
        with self._lock:
            cache = self._snapshot
            if cache is None or cache.version != version or cache.registry is not registry:
                self._snapshot = None
                cache = _Snapshot(version, registry, self._load(session))
            # Related cards need only the shared lightweight projection. Upgrade
            # it on the first search without rebuilding credits or genre chips.
            if include_plots and cache.plots is None:
                statement = select(Work.id, Work.plot, Work.original_plot, Work.field_sources)
                plots: dict[str, tuple[str, ...]] = {}
                providers: dict[str, tuple[str, ...]] = {}
                for row in session.execute(statement.execution_options(yield_per=256)):
                    if row.plot or row.original_plot:
                        plots[row.id] = _normalized_terms((row.plot or "", row.original_plot or ""))
                    if labels := source_names(row.field_sources):
                        providers[row.id] = _normalized_terms(labels)
                cache = replace(cache, plots=plots, providers=providers)
            if len(cache.entries) <= self._max_entries:
                self._snapshot = cache
            return cache

    @staticmethod
    def _load(session: Session) -> dict[str, _Entry]:
        @lru_cache(maxsize=2048)
        def genres(tags: tuple[str, ...]) -> frozenset[str]:
            return frozenset(normalize_tags(tags))

        statement = select(
            Work.id,
            Work.title,
            Work.original_title,
            Work.primary_code,
            Work.actors,
            Work.studio,
            Work.series,
            Work.category,
            Work.tags,
            Work.label,
            Work.family,
            Work.release_date,
            Work.directors,
        ).order_by(Work.created_at.desc(), Work.id.desc())
        entries: dict[str, _Entry] = {}
        for row in session.execute(statement.execution_options(yield_per=512)):
            tags = tuple(row.tags or ())
            # Search every credit and genre, even those beyond the preview card limits.
            chips = display_chips(
                category=row.category,
                family=row.family,
                studio=row.studio,
                series=row.series,
                label=row.label,
                tags=tags,
                max_genres=max(12, len(tags)),
                max_total=max(16, len(tags) + 5),
            )
            entries[row.id] = _Entry(
                id=row.id,
                title=normalize_query(row.title),
                original_title=normalize_query(row.original_title or ""),
                code_forms=_code_forms(row.primary_code),
                actors=_normalized_terms(row.actors),
                directors=_normalized_terms(row.directors),
                studio=normalize_query(row.studio or ""),
                series=normalize_query(row.series or ""),
                category=row.category,
                tags=tags,
                chips=_normalized_terms(tuple(chips) or tags),
                genres=genres(tags),
                release_order=-row.release_date.toordinal() if row.release_date else 0,
            )
        return entries

    def search(
        self,
        session: Session,
        query: str,
        *,
        category: str | None,
        tags: tuple[str, ...],
        offset: int,
        limit: int,
    ) -> tuple[list[str], int]:
        hits, total = self.search_ranked(
            session,
            query,
            category=category,
            tags=tags,
            offset=offset,
            limit=limit,
        )
        return [hit.work_id for hit in hits], total

    def search_ranked(
        self,
        session: Session,
        query: str,
        *,
        category: str | None,
        tags: tuple[str, ...],
        offset: int,
        limit: int,
    ) -> tuple[list[RankedHit], int]:
        prepared = _prepare_query(query)
        if prepared is None:
            return [], 0
        # Scores come from a fixed set. Keep just enough ids per score for the
        # requested page, preserving newest-first order within ties.
        groups: dict[float, list[RankedHit]] = {}
        total = 0
        projection = self._projection(session, include_plots=True)
        plots = projection.plots or {}
        providers = projection.providers or {}
        for entry in projection.entries.values():
            if category and category != "all" and category != entry.category:
                continue
            hit = _score_prepared_work_fields(
                prepared,
                work_id=entry.id,
                title=entry.title,
                original_title=entry.original_title,
                code_forms=entry.code_forms,
                actors=entry.actors,
                studio=entry.studio,
                series=entry.series,
                tags=entry.chips,
                directors=entry.directors,
                plots=plots.get(entry.id, ()),
                sources=providers.get(entry.id, ()),
            )
            if hit is None or (tags and not work_matches_tags(entry.tags, tags)):
                continue
            total += 1
            group = groups.setdefault(hit.score, [])
            if len(group) < offset + limit:
                group.append(hit)
        ordered = [key for score in sorted(groups, reverse=True) for key in groups[score]]
        return ordered[offset : offset + limit], total

    def related(
        self,
        session: Session,
        work_id: str,
        limit: int,
    ) -> tuple[list[str], list[str]] | None:
        entries = self._projection(session).entries
        work = entries.get(work_id)
        if work is None:
            return None
        actors = set(work.actors)
        genres = work.genres

        def rank(by_actor: bool) -> list[str]:
            # Stable ties retain the newest-first order of the snapshot.
            matches = (
                (-count, row.release_order, row.title, row.id)
                for row in entries.values()
                if row.id != work_id
                and (
                    count := len(
                        actors.intersection(row.actors) if by_actor else genres.intersection(row.genres)
                    )
                )
            )
            return [match[3] for match in heapq.nsmallest(limit, matches, key=lambda item: item[:3])]

        return rank(True) if actors else [], rank(False) if genres else []
