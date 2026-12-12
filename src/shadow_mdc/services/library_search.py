"""Local library search ranking for codes, titles, actors, and tags."""

from __future__ import annotations

import heapq
import re
import threading
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.catalog_index import library_version
from ..db.models import Work
from ..normalize_code import normalize_code, to_comparison_key
from ..tag_models import TagRegistry
from ..tags import current_registry, display_chips, normalize_tags, work_matches_tags

_WS = re.compile(r"\s+")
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


def normalize_query(raw: str) -> str:
    return _WS.sub(" ", unicodedata.normalize("NFKC", raw or "").strip()).casefold()


def _prepare_query(query: str) -> _PreparedQuery | None:
    needle = normalize_query(query)
    if not needle:
        return None
    q_code, q_key = _code_forms(query)
    return _PreparedQuery(
        needle=needle,
        q_code=q_code,
        q_key=q_key,
        is_codeish=bool(_CODEISH.match(needle)),
    )


def _code_forms(code: str | None) -> tuple[str, str]:
    normalized = normalize_code(code)
    return normalized.lower(), to_comparison_key(normalized).lower()


def _score_prepared_work_fields(
    prepared: _PreparedQuery,
    *,
    work_id: str,
    title: str,
    original_title: str | None,
    code_forms: tuple[str, str],
    actors: list[str] | tuple[str, ...] | None,
    studio: str | None,
    series: str | None,
    tags: list[str] | tuple[str, ...] | None,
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
    title_l = (title or "").casefold()
    original_l = (original_title or "").casefold()
    if needle == title_l or (original_l and needle == original_l):
        return RankedHit(work_id, 75.0, "title_exact")
    if title_l.startswith(needle) or (original_l and original_l.startswith(needle)):
        best, reason = 65.0, "title_prefix"
    elif needle in title_l or needle in original_l:
        best, reason = 48.0, "title_contains"

    for actor in actors or ():
        name = str(actor).strip().casefold()
        if not name:
            continue
        if name == needle:
            return RankedHit(work_id, 70.0, "actor_exact")
        if best < 52 and (needle in name or (len(name) >= 2 and name in needle)):
            best, reason = 52.0, "actor_contains"

    if best:
        return RankedHit(work_id, best, reason)
    if needle in (studio or "").casefold():
        return RankedHit(work_id, 36.0, "studio")
    if needle in (series or "").casefold():
        return RankedHit(work_id, 34.0, "series")
    for tag in tags or ():
        if needle in str(tag).casefold():
            return RankedHit(work_id, 30.0, "tag")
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
) -> RankedHit | None:
    """Return a ranked hit when ``query`` matches any indexed field.

    Ranking (higher is better):
    - exact / comparison-key code match
    - code prefix
    - exact title, then exact actor name
    - title prefix, then actor / title contains
    - studio / series / tag contains
    """

    prepared = _prepare_query(query)
    if prepared is None:
        return None
    return _score_prepared_work_fields(
        prepared,
        work_id=work_id,
        title=title,
        original_title=original_title,
        code_forms=_code_forms(primary_code),
        actors=actors,
        studio=studio,
        series=series,
        tags=tags,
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
        actors = raw_actors if isinstance(raw_actors, (list, tuple)) else ()
        raw_tags = row.get("display_tags") or row.get("tags")
        tags = raw_tags if isinstance(raw_tags, (list, tuple)) else ()
        hit = _score_prepared_work_fields(
            prepared,
            work_id=str(row.get("id") or ""),
            title=str(row.get("title") or ""),
            original_title=str(row["original_title"]) if row.get("original_title") else None,
            code_forms=_code_forms(str(row.get("primary_code") or "")),
            actors=actors,
            studio=str(row["studio"]) if row.get("studio") else None,
            series=str(row["series"]) if row.get("series") else None,
            tags=tags,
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


class LibrarySearchIndex:
    """Share one lightweight search projection per runtime, never whole work cards."""

    def __init__(self, *, max_entries: int = 25_000) -> None:
        self._snapshot: _Snapshot | None = None
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def _entries(self, session: Session) -> dict[str, _Entry]:
        registry = current_registry()
        version = library_version(session, "search")
        with self._lock:
            cache = self._snapshot
            if cache is not None and cache.version == version and cache.registry is registry:
                return cache.entries
            self._snapshot = None
            entries = self._load(session)
            if len(entries) <= self._max_entries:
                self._snapshot = _Snapshot(version, registry, entries)
            return entries

    @staticmethod
    def _load(session: Session) -> dict[str, _Entry]:
        @lru_cache(maxsize=2048)
        def genres(tags: tuple[str, ...]) -> frozenset[str]:
            return frozenset(normalize_tags(tags))

        statement = select(
            Work.id, Work.title, Work.original_title, Work.primary_code, Work.actors, Work.studio,
            Work.series, Work.category, Work.tags, Work.label, Work.family, Work.release_date,
        ).order_by(Work.created_at.desc(), Work.id.desc())
        entries: dict[str, _Entry] = {}
        for row in session.execute(statement.execution_options(yield_per=512)):
            tags = tuple(row.tags or ())
            # Search every credit and genre, even those beyond the preview card limits.
            actors = tuple(
                unicodedata.normalize("NFKC", actor).casefold().strip()
                for actor in row.actors or () if isinstance(actor, str) and actor.strip()
            )
            chips = display_chips(
                category=row.category, family=row.family, studio=row.studio, series=row.series,
                label=row.label, tags=tags, max_genres=max(12, len(tags)), max_total=max(16, len(tags) + 5),
            )
            entries[row.id] = _Entry(
                row.id, row.title, row.original_title, _code_forms(row.primary_code), actors, row.studio,
                row.series, row.category, tags, tuple(chips) or tags, genres(tags),
                -row.release_date.toordinal() if row.release_date else 0,
            )
        return entries

    def search(
        self, session: Session, query: str, *, category: str | None, tags: tuple[str, ...],
        offset: int, limit: int,
    ) -> tuple[list[str], int]:
        prepared = _prepare_query(query)
        if prepared is None:
            return [], 0
        # Scores come from a fixed set. Keep just enough ids per score for the
        # requested page, preserving newest-first order within ties.
        groups: dict[float, list[str]] = {}
        total = 0
        for entry in self._entries(session).values():
            if category and category != "all" and category != entry.category:
                continue
            hit = _score_prepared_work_fields(
                prepared, work_id=entry.id, title=entry.title, original_title=entry.original_title,
                code_forms=entry.code_forms, actors=entry.actors, studio=entry.studio,
                series=entry.series, tags=entry.chips,
            )
            if hit is None or (tags and not work_matches_tags(entry.tags, tags)):
                continue
            total += 1
            group = groups.setdefault(hit.score, [])
            if len(group) < offset + limit:
                group.append(entry.id)
        ordered = [key for score in sorted(groups, reverse=True) for key in groups[score]]
        return ordered[offset:offset + limit], total

    def related(
        self, session: Session, work_id: str, limit: int,
    ) -> tuple[list[str], list[str]] | None:
        entries = self._entries(session)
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
                if row.id != work_id and (count := len(
                    actors.intersection(row.actors) if by_actor else genres.intersection(row.genres)
                ))
            )
            return [match[3] for match in heapq.nsmallest(limit, matches, key=lambda item: item[:3])]

        return rank(True) if actors else [], rank(False) if genres else []
