"""Local library search ranking for codes, titles, actors, and tags."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from ..normalize_code import normalize_code, to_comparison_key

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
    return _WS.sub(" ", unicodedata.normalize("NFKC", raw or "").strip()).lower()


def _prepare_query(query: str) -> _PreparedQuery | None:
    needle = normalize_query(query)
    if not needle:
        return None
    return _PreparedQuery(
        needle=needle,
        q_code=normalize_code(query).lower(),
        q_key=to_comparison_key(query).lower(),
        is_codeish=bool(_CODEISH.match(needle)),
    )


def _score_prepared_work_fields(
    prepared: _PreparedQuery,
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
    needle = prepared.needle
    q_code = prepared.q_code
    q_key = prepared.q_key

    code = (primary_code or "").strip()
    code_norm = normalize_code(code).lower() if code else ""
    code_key = to_comparison_key(code).lower() if code else ""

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
    title_l = (title or "").lower()
    original_l = (original_title or "").lower()
    if needle == title_l or (original_l and needle == original_l):
        return RankedHit(work_id, 75.0, "title_exact")
    if title_l.startswith(needle) or (original_l and original_l.startswith(needle)):
        best, reason = 65.0, "title_prefix"
    elif needle in title_l or needle in original_l:
        best, reason = 48.0, "title_contains"

    for actor in actors or ():
        name = str(actor).strip().lower()
        if not name:
            continue
        if name == needle:
            return RankedHit(work_id, 70.0, "actor_exact")
        if best < 52 and (needle in name or (len(name) >= 2 and name in needle)):
            best, reason = 52.0, "actor_contains"

    if best:
        return RankedHit(work_id, best, reason)
    if needle in (studio or "").lower():
        return RankedHit(work_id, 36.0, "studio")
    if needle in (series or "").lower():
        return RankedHit(work_id, 34.0, "series")
    for tag in tags or ():
        if needle in str(tag).lower():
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
        primary_code=primary_code,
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
            primary_code=str(row["primary_code"]) if row.get("primary_code") else None,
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
