"""Optional local search over a bounded, explicitly selected set of works."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal

from .library_search import normalize_query, score_work_fields
from .scene_images import Fingerprint
from .scene_sources import LocalSources, Materials, Origin, PreparedWork, prepare_work

MAX_WORKS = 48
MAX_BATCH = 8


@dataclass(frozen=True, slots=True)
class IndexState:
    work_ids: list[str]
    partial_ids: list[str]
    trigram: bool
    index_bytes: int = 0
    media_seconds: float | None = None
    read_bytes_per_hour: float | None = None
    index_bytes_per_hour: float | None = None
    max_works: int = MAX_WORKS
    max_batch: int = MAX_BATCH


@dataclass(frozen=True, slots=True)
class IndexUpdate:
    state: IndexState
    updated: int
    skipped: int
    frames: int
    cues: int
    read_bytes: int
    elapsed_ms: int


@dataclass(frozen=True, slots=True)
class SceneHit:
    kind: Literal["code", "title", "actor", "source", "plot", "subtitle", "frame"]
    excerpt: str
    label: str = ""
    asset_id: str | None = None
    version_id: str | None = None
    content_revision: str | None = None
    track_id: str | None = None
    track_revision: str | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    sample_url: str | None = None
    frame_key: str | None = None
    origin_key: str | None = None


@dataclass(frozen=True, slots=True)
class ReferenceFrame:
    frame_key: str
    sample_url: str


@dataclass(frozen=True, slots=True)
class SceneResult:
    work_id: str
    title: str
    code: str | None
    hits: list[SceneHit]
    reference: ReferenceFrame | None = None
    text_rank: int | None = None
    image_rank: int | None = None


@dataclass(frozen=True, slots=True)
class ScenePage:
    items: list[SceneResult]
    needs_refresh: bool
    compared: bool = False
    elapsed_ms: int = 0


def _initialize(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS selected(id TEXT PRIMARY KEY, partial INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS costs(
            work TEXT PRIMARY KEY REFERENCES selected(id) ON DELETE CASCADE,
            read_bytes INTEGER NOT NULL, duration REAL
        );
        CREATE TABLE IF NOT EXISTS sources(
            key TEXT PRIMARY KEY, work TEXT NOT NULL REFERENCES selected(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS work_sources ON sources(work);
        CREATE TABLE IF NOT EXISTS lines(
            id INTEGER PRIMARY KEY, source TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE,
            raw TEXT NOT NULL, body TEXT NOT NULL, start_ms INTEGER, end_ms INTEGER
        );
        CREATE INDEX IF NOT EXISTS source_lines ON lines(source);
        CREATE TABLE IF NOT EXISTS images(
            source TEXT PRIMARY KEY REFERENCES sources(key) ON DELETE CASCADE,
            gradient TEXT NOT NULL, colors BLOB NOT NULL
        );
    """)
    if _has_fts(db):
        return
    try:
        db.execute("CREATE VIRTUAL TABLE phrases USING fts5(body,content='lines',tokenize='trigram')")
    except sqlite3.OperationalError as exc:
        if "no such tokenizer" in str(exc) or "no such module" in str(exc):
            return
        raise
    db.execute("""
        CREATE TRIGGER index_line AFTER INSERT ON lines BEGIN
            INSERT INTO phrases(rowid, body) VALUES (new.id, new.body);
        END
    """)
    db.execute("""
        CREATE TRIGGER remove_line AFTER DELETE ON lines BEGIN
            INSERT INTO phrases(phrases, rowid, body) VALUES ('delete', old.id, old.body);
        END
    """)
    db.execute("INSERT INTO phrases(phrases) VALUES ('rebuild')")
    db.commit()


def _has_fts(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='phrases'").fetchone())


def _state(db: sqlite3.Connection) -> IndexState:
    rows = db.execute("SELECT id, partial FROM selected ORDER BY id").fetchall()
    # Count live SQLite pages instead of double-counting WAL copies or free pages.
    live_pages = db.execute("PRAGMA page_count").fetchone()[0]
    live_pages -= db.execute("PRAGMA freelist_count").fetchone()[0]
    size = live_pages * db.execute("PRAGMA page_size").fetchone()[0]
    seconds = read_per_hour = index_per_hour = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='costs'").fetchone():
        count, duration, read = db.execute(
            "SELECT count(duration),sum(duration),sum(read_bytes) FROM costs"
        ).fetchone()
        if count == len(rows) and duration and duration > 0:
            seconds = float(duration)
            read_per_hour = read * 3600 / seconds
            index_per_hour = size * 3600 / seconds
    return IndexState(
        [row[0] for row in rows],
        [row[0] for row in rows if row[1]],
        _has_fts(db),
        size,
        seconds,
        read_per_hour,
        index_per_hour,
    )


def _replace(db: sqlite3.Connection, current: Materials, prepared: PreparedWork) -> None:
    work_id = current.work_id
    db.execute(
        "INSERT INTO selected VALUES (?,?) ON CONFLICT(id) DO UPDATE SET partial=excluded.partial",
        (work_id, int(prepared.partial)),
    )
    db.execute(
        "INSERT OR REPLACE INTO costs VALUES (?,?,?)",
        (work_id, prepared.read_bytes, prepared.media_seconds),
    )
    # A transient read error need not discard a previously built source that
    # still has precisely the same revision. Never retain a revoked revision.
    keep = current.keys.difference(prepared.keys)
    old = db.execute("SELECT key FROM sources WHERE work=?", (work_id,)).fetchall()
    db.executemany("DELETE FROM sources WHERE key=?", ((key,) for (key,) in old if key not in keep))
    db.executemany("INSERT INTO sources VALUES (?,?)", ((key, work_id) for key in prepared.keys))
    db.executemany(
        "INSERT INTO lines(source, raw, body, start_ms, end_ms) VALUES (?,?,?,?,?)",
        ((line.key, line.text, line.normalized, line.start_ms, line.end_ms) for line in prepared.lines),
    )
    db.executemany(
        "INSERT INTO images VALUES (?,?,?)",
        ((key, format(fp.gradient, "016x"), fp.colors) for key, fp in prepared.images.items()),
    )


def _matching_lines(db: sqlite3.Connection, needle: str) -> Iterator[tuple[str, str, int | None, int | None]]:
    # Quote as a literal MATCH phrase. Short terms use a bounded substring scan.
    if len(needle) >= 3 and _has_fts(db):
        predicate = "lines.id IN (SELECT rowid FROM phrases WHERE phrases MATCH ?)"
        term = '"' + needle.replace('"', '""') + '"'
    else:
        predicate = "instr(lines.body, ?) > 0"
        term = needle
    rows = db.execute(
        f"""
        WITH candidates AS (
            SELECT lines.id, row_number() OVER (
                PARTITION BY source ORDER BY start_ms, lines.id
            ) AS pos
            FROM lines JOIN visible ON visible.key=lines.source WHERE {predicate}
        )
        SELECT source,raw,start_ms,end_ms FROM candidates JOIN lines USING(id)
        WHERE candidates.pos <= 6 ORDER BY source, start_ms, id
    """,
        (term,),
    )
    yield from rows


def _excerpt(raw: str, needle: str) -> str:
    # Normalization can collapse a run of separators, so retain the display text
    # when possible and fall back to normalized context for long passages.
    if len(raw) <= 160:
        return raw
    body = normalize_query(raw)
    start = max(0, body.find(needle) - 48)
    end = start + max(160, len(needle) + 60)
    return ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")


def _rank(
    db: sqlite3.Connection,
    works: dict[str, Materials],
    visible: dict[str, Origin],
    needle: str,
    image: Fingerprint | None,
    reference: str | None,
) -> list[SceneResult]:
    evidence: dict[str, list[SceneHit]] = defaultdict(list)
    names: dict[str, float] = {}
    text: dict[str, float] = {}
    visual: dict[str, float] = {}
    exact: set[str] = set()
    if needle:
        for work in works.values():
            if work.origins[0].key not in visible:
                continue
            hit = score_work_fields(
                needle,
                work_id=work.work_id,
                title=work.title,
                original_title=work.original,
                primary_code=work.code,
                actors=work.actors,
                studio=None,
                series=None,
                tags=None,
                sources=work.providers,
            )
            if hit:
                names[work.work_id] = hit.score
                if hit.reason == "code_exact":
                    exact.add(work.work_id)
                if hit.reason.startswith("code_"):
                    evidence[work.work_id].append(SceneHit("code", work.code or ""))
                elif hit.reason.startswith("title_"):
                    title = work.title if needle in normalize_query(work.title) else work.original
                    evidence[work.work_id].append(SceneHit("title", title or work.title))
                actors = [name for name in work.actors if needle in normalize_query(name)]
                sources = [name for name in work.providers if needle in normalize_query(name)]
                if actors:
                    evidence[work.work_id].append(SceneHit("actor", "、".join(actors[:6])))
                if sources:
                    evidence[work.work_id].append(SceneHit("source", "、".join(sources[:6])))
        for key, raw, start, end in _matching_lines(db, needle):
            origin = visible[key]
            wid = origin.work_id
            text[wid] = max(text.get(wid, 0), 2 if needle == normalize_query(raw) else 1)
            evidence[wid].append(
                SceneHit(
                    origin.kind,
                    _excerpt(raw, needle),
                    origin.label,
                    origin.asset_id,
                    origin.version_id,
                    origin.content_revision,
                    origin.track_id,
                    origin.track_revision,
                    start,
                    end,
                    origin_key=key,
                )
            )
    if image is not None or reference:
        frames = {
            key: Fingerprint(int(gradient, 16), colors)
            for key, gradient, colors in db.execute(
                "SELECT source,gradient,colors FROM images JOIN visible ON visible.key=images.source"
            )
        }
        if reference:
            image = frames.get(reference)
        if image is None:
            raise ValueError("参考截图已失效。请重新建立索引")
        distances = sorted((image.distance(fp), key) for key, fp in frames.items() if key != reference)
        for distance, key in distances:
            origin = visible[key]
            wid = origin.work_id
            visual.setdefault(wid, -distance)
            evidence[wid].append(
                SceneHit(
                    "frame",
                    "",
                    origin.label,
                    origin.asset_id,
                    origin.version_id,
                    origin.content_revision,
                    start_ms=origin.frame_ms,
                    sample_url=origin.sample_url,
                    frame_key=key,
                    origin_key=key,
                )
            )
    # Reciprocal rank fusion operates on independent work rankings. Ties get
    # identical rank, so a work with fifty similar frames receives one vote.
    combined: dict[str, float] = defaultdict(float)
    text_ranks: dict[str, int] = {}
    image_ranks: dict[str, int] = {}
    for scores in (names, text, visual):
        if scores is visual:
            baseline = sorted(combined, key=lambda wid: (wid not in exact, -combined[wid], wid))
            text_ranks = {wid: n for n, wid in enumerate(baseline, 1)}
        previous: float | None = None
        rank = 0
        for position, (wid, score) in enumerate(sorted(scores.items(), key=lambda pair: -pair[1]), 1):
            if score != previous:
                rank = position
                previous = score
            combined[wid] += 1 / (40 + rank)
            if scores is visual:
                image_ranks[wid] = rank
    ordered = sorted(combined, key=lambda wid: (wid not in exact, -combined[wid], wid))
    references: dict[str, ReferenceFrame] = {}
    if not visual:
        for origin in visible.values():
            if origin.kind == "frame" and origin.sample_url:
                references.setdefault(origin.work_id, ReferenceFrame(origin.key, origin.sample_url))
    results: list[SceneResult] = []
    for wid in ordered:
        work = works[wid]
        # Keep one point per cut and evidence kind before filling extra slots.
        first: dict[tuple[str | None, str], SceneHit] = {}
        more: list[SceneHit] = []
        for item in evidence[wid]:
            group = (item.asset_id, item.kind)
            if group not in first:
                first[group] = item
            else:
                more.append(item)
        results.append(
            SceneResult(
                wid,
                work.title,
                work.code,
                [*first.values(), *more][:12],
                references.get(wid),
                text_ranks.get(wid),
                image_ranks.get(wid),
            )
        )
    return results


@dataclass(frozen=True, slots=True)
class SceneIndex:
    path: Path
    sources: LocalSources

    @contextmanager
    def _open(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("索引路径不可用")
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            if create:
                _initialize(db)
            yield db

    def state(self) -> IndexState:
        if not self.path.exists():
            return IndexState([], [], False)
        with self._open() as db:
            return _state(db)

    def remove(self, ids: Sequence[str]) -> IndexState:
        if not self.path.exists():
            return self.state()
        with self._open() as db, db:
            db.executemany("DELETE FROM selected WHERE id=?", ((wid,) for wid in ids))
            return _state(db)

    def rebuild(self, ids: Sequence[str]) -> IndexUpdate:
        started = monotonic()
        updated = skipped = cues = frames = read_bytes = 0
        with self._open(create=True) as db:
            if len(set(ids).union(_state(db).work_ids)) > MAX_WORKS:
                raise ValueError(f"本地索引最多容纳 {MAX_WORKS} 部作品。请先移除不需要的索引")
            for wid in ids:
                try:
                    snapshot = self.sources.read(wid)
                    if snapshot is None:
                        skipped += 1
                        continue
                    prepared = prepare_work(snapshot)
                    read_bytes += prepared.read_bytes
                    # Publish one complete work atomically. A second session
                    # rechecks the scanner revision, library root and ownership.
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        current = self.sources.read(wid)
                        if not current or current.keys != snapshot.keys:
                            skipped += 1
                            continue
                        _replace(db, current, prepared)
                    updated += 1
                    frames += len(prepared.images)
                    cues += sum(line.start_ms is not None for line in prepared.lines)
                except (ValueError, OSError):
                    skipped += 1
            return IndexUpdate(
                _state(db),
                updated,
                skipped,
                frames,
                cues,
                read_bytes,
                round((monotonic() - started) * 1000),
            )

    def resolve(self, work_id: str, key: str, start: int, end: int | None) -> SceneHit | None:
        """Revalidate a specific cue or frame, including its actual indexed timestamp."""
        if not self.path.exists():
            return None
        with self._open() as db:
            work = self.sources.read(work_id)
            if not work:
                return None
            source = next((item for item in work.origins if item.key == key), None)
            if not source or not source.version_id or not source.content_revision:
                return None
            if source.kind == "frame":
                if (
                    end is not None
                    or start != source.frame_ms
                    or not db.execute(
                        "SELECT 1 FROM images WHERE source=?",
                        (key,),
                    ).fetchone()
                ):
                    return None
            elif source.kind == "subtitle":
                if not db.execute(
                    "SELECT 1 FROM lines WHERE source=? AND start_ms=? AND end_ms=?",
                    (key, start, end),
                ).fetchone():
                    return None
            else:
                return None
            return SceneHit(
                source.kind,
                "",
                source.label,
                source.asset_id,
                source.version_id,
                source.content_revision,
                source.track_id,
                source.track_revision,
                start,
                end,
                origin_key=key,
            )

    def search(self, query: str, image: Fingerprint | None, reference: str | None) -> ScenePage:
        started = monotonic()
        needle = normalize_query(query)
        if not needle and image is None and not reference:
            raise ValueError("请输入关键词或选择参考图")
        if not self.path.exists():
            if reference:
                raise ValueError("参考截图已失效。请重新建立索引")
            return ScenePage([], False)
        with self._open() as db:
            db.execute("BEGIN")
            state = _state(db)
            source_keys = "SELECT key FROM sources" if needle else "SELECT source FROM images"
            indexed = {row[0] for row in db.execute(source_keys)}
            works = self.sources.read_many(state.work_ids, frames_only=not needle)
            visible: dict[str, Origin] = {}
            stale = len(works) != len(state.work_ids)
            for work in works.values():
                for item in work.origins:
                    if not needle and item.kind != "frame":
                        continue
                    if item.key in indexed:
                        visible[item.key] = item
                    else:
                        stale = True
            db.execute("CREATE TEMP TABLE visible(key TEXT PRIMARY KEY) WITHOUT ROWID")
            db.executemany("INSERT INTO visible VALUES (?)", ((key,) for key in visible))
            results = _rank(db, works, visible, needle, image, reference)
            return ScenePage(
                results,
                stale or len(indexed) != len(visible),
                bool(needle and any(result.image_rank is not None for result in results)),
                round((monotonic() - started) * 1000),
            )
