"""Local library search ranking for codes, titles, actors, and tags."""

from __future__ import annotations

import heapq
import logging
import re
import tempfile
import threading
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from ..db.catalog_index import library_version
from ..db.models import Work
from ..normalize_code import normalize_code, to_comparison_key
from ..normalize_code import normalize_query as normalize_query
from ..tag_models import TagRegistry
from ..tags import chips_from_genres, current_registry, normalize_tags, resolve_tag, work_matches_tags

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


@dataclass(frozen=True, slots=True)
class _RelatedEntry:
    id: str
    title: str
    actors: tuple[str, ...]
    genres: frozenset[str]
    release_order: int


@dataclass(frozen=True, slots=True)
class _RelatedSnapshot:
    version: str
    registry: TagRegistry
    entries: dict[str, _RelatedEntry]


_RELATED_ROWS = TypeAdapter(list[_RelatedEntry])
_MAX_BYTES = 32 * 1024 * 1024
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _RelatedFile:
    """One disposable, non-executable snapshot. Never store artwork, plots or source URLs."""

    path: Path
    key: bytes

    def read(self, limit: int) -> dict[str, _RelatedEntry] | None:
        try:
            with self.path.open("rb") as stream:
                if stream.readline(256) != self.key:
                    return None
                checksum = stream.readline(66)
                payload = stream.read(_MAX_BYTES + 1)
            if len(payload) > _MAX_BYTES or sha256(payload).hexdigest().encode() + b"\n" != checksum:
                return None
            rows = _RELATED_ROWS.validate_json(payload)
            if not rows or len(rows) > limit:
                return None
            entries = {row.id: row for row in rows}
            return entries if len(entries) == len(rows) else None
        except (OSError, ValueError):
            return None

    def write(self, entries: dict[str, _RelatedEntry]) -> None:
        if not entries:
            return
        payload = _RELATED_ROWS.dump_json(list(entries.values()))
        if len(payload) > _MAX_BYTES:
            return
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                tmp = Path(stream.name)
                try:
                    stream.write(self.key)
                    stream.write(sha256(payload).hexdigest().encode() + b"\n")
                    stream.write(payload)
                    stream.close()
                    tmp.replace(self.path)
                finally:
                    tmp.unlink(missing_ok=True)
        except OSError:
            logger.warning("Related index cache unavailable, using memory only")


class LibrarySearchIndex:
    """Share one lightweight search projection per runtime, never whole work cards."""

    def __init__(self, *, max_entries: int = 25_000, related_path: Path | None = None) -> None:
        self._related_path = related_path
        self._snapshot: _Snapshot | None = None
        self._related: _RelatedSnapshot | None = None
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def _projection(self, session: Session) -> _Snapshot:
        registry = current_registry()
        version = library_version(session, "search")
        with self._lock:
            cache = self._snapshot
            if cache is not None and cache.version == version and cache.registry is registry:
                return cache
            related = self._related
            if related is not None and (related.version != version or related.registry is not registry):
                related = None
            self._snapshot = None
            self._related = None
            cache = self._load(session, version, registry, related)
            if len(cache.entries) <= self._max_entries:
                self._snapshot = cache
            return cache

    @staticmethod
    def _load(
        session: Session, version: str, registry: TagRegistry, related: _RelatedSnapshot | None
    ) -> _Snapshot:
        @lru_cache(maxsize=2048)
        def genres(tags: tuple[str, ...]) -> tuple[str, ...]:
            return tuple(normalize_tags(tags))

        statement: Select[Any] = select(
            Work.id,
            Work.original_title,
            Work.primary_code,
            Work.studio,
            Work.series,
            Work.category,
            Work.tags,
            Work.label,
            Work.family,
            Work.directors,
            Work.plot,
            Work.original_plot,
            Work.field_sources,
        )
        # A related-first visit already supplies order, normalized titles and
        # credits. Read only missing fields in the same pass as search text.
        if related is None:
            statement = statement.add_columns(Work.title, Work.actors, Work.release_date).order_by(
                Work.created_at.desc(), Work.id.desc()
            )
        entries: dict[str, _Entry] = {}
        plots: dict[str, tuple[str, ...]] = {}
        providers: dict[str, tuple[str, ...]] = {}
        for row in session.execute(statement.execution_options(yield_per=256)):
            prior = related.entries.get(row.id) if related else None
            if row.plot or row.original_plot:
                plots[row.id] = _normalized_terms((row.plot or "", row.original_plot or ""))
            if names := source_names(row.field_sources):
                providers[row.id] = _normalized_terms(names)
            tags = tuple(row.tags or ())
            # Search every credit and genre, even those beyond the preview card limits.
            labels = genres(tags)
            chips = chips_from_genres(
                labels,
                category=row.category,
                family=row.family,
                studio=row.studio,
                series=row.series,
                label=row.label,
                max_total=max(16, len(tags) + 5),
            )
            entries[row.id] = _Entry(
                id=row.id,
                title=prior.title if prior else normalize_query(row.title),
                original_title=normalize_query(row.original_title or ""),
                code_forms=_code_forms(row.primary_code),
                actors=prior.actors if prior else _normalized_terms(row.actors),
                directors=_normalized_terms(row.directors),
                studio=normalize_query(row.studio or ""),
                series=normalize_query(row.series or ""),
                category=row.category,
                tags=tags,
                chips=_normalized_terms(tuple(chips) or tags),
                genres=frozenset(labels),
                release_order=prior.release_order
                if prior
                else (-row.release_date.toordinal() if row.release_date else 0),
            )
        if related is not None:
            entries = {key: entries[key] for key in related.entries}
        return _Snapshot(version, registry, entries, plots, providers)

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
        projection = self._projection(session)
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

    def _related_entries(self, session: Session) -> dict[str, _RelatedEntry] | dict[str, _Entry]:
        registry = current_registry()
        version = library_version(session, "search")
        with self._lock:
            full = self._snapshot
            if full is not None and full.version == version and full.registry is registry:
                return full.entries
            cached = self._related
            if cached is not None and cached.version == version and cached.registry is registry:
                return cached.entries

            started = monotonic()
            saved = None
            if self._related_path is not None:
                # The database revision includes its unique library ID. The format
                # prefix also covers normalization and stable tie-break semantics.
                saved = _RelatedFile(self._related_path, f"v1:{version}:{registry.fingerprint()}\n".encode())
                restored = saved.read(self._max_entries)
                if restored is not None:
                    self._related = _RelatedSnapshot(version, registry, restored)
                    logger.info(
                        "Related index restored rows=%d elapsed_ms=%.0f",
                        len(restored),
                        (monotonic() - started) * 1000,
                    )
                    return restored

            # Most individual tags repeat across works, whereas entire tag
            # lists rarely do. No search fields or chip formatting are needed.
            tag = lru_cache(maxsize=16384)(resolve_tag)
            normalized = lru_cache(maxsize=16384)(normalize_query)
            statement = select(Work.id, Work.title, Work.actors, Work.tags, Work.release_date).order_by(
                Work.created_at.desc(), Work.id.desc()
            )
            entries: dict[str, _RelatedEntry] = {}
            for row in session.execute(statement.execution_options(yield_per=512)):
                labels: dict[str, str] = {}
                for raw in row.tags or ():
                    if definition := tag(raw):
                        labels[definition.id] = min(
                            definition.name, labels.get(definition.id, definition.name)
                        )
                entries[row.id] = _RelatedEntry(
                    row.id,
                    normalized(row.title),
                    tuple(
                        name
                        for item in row.actors or ()
                        if isinstance(item, str) and (name := normalized(item))
                    ),
                    frozenset(labels.values()),
                    -row.release_date.toordinal() if row.release_date else 0,
                )
            if len(entries) <= self._max_entries:
                self._related = _RelatedSnapshot(version, registry, entries)
                if saved is not None:
                    saved.write(entries)
            logger.info(
                "Related index built rows=%d elapsed_ms=%.0f", len(entries), (monotonic() - started) * 1000
            )
            return entries

    def prepare_related(self, session: Session) -> None:
        """Populate the same revision-guarded projection used by detail requests."""
        self._related_entries(session)

    def related(
        self,
        session: Session,
        work_id: str,
        limit: int,
    ) -> tuple[list[str], list[str]] | None:
        entries = self._related_entries(session)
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
