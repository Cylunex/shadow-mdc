"""Offline r18.dev PostgreSQL dump → SQLite lookup (structured data is CC0).

Weekly dumps: https://r18.dev/dumps . Keep mirrors on NAS only; never commit dump
files or the SQLite DB to git.
"""

from __future__ import annotations

import gzip
import logging
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, TextIO

from ..dmm_ids import content_id_candidates
from ..domain import Artwork, ProviderRecord
from ..enums import ContentFamily
from ..identity import extract_code
from ..normalize_code import normalize_code, to_comparison_key
from ..remaster import strip_remaster_marker

PROVIDER_ID = "r18dump"
SCHEMA_VERSION = "2"
logger = logging.getLogger(__name__)
DMM_PICS_BASE = "https://pics.dmm.co.jp/"

_TABLE_MAP: dict[str, str] = {
    "derived_video": "videos",
    "derived_actress": "actresses",
    "derived_actor": "actors",
    "derived_director": "directors",
    "derived_maker": "makers",
    "derived_label": "labels",
    "derived_series": "series",
    "derived_category": "categories",
    "derived_video_actress": "video_actresses",
    "derived_video_actor": "video_actors",
    "derived_video_director": "video_directors",
    "derived_video_category": "video_categories",
}

_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS videos (
  content_id TEXT NOT NULL,
  dvd_id TEXT,
  dvd_id_norm TEXT,
  dvd_id_key TEXT,
  title_en TEXT,
  title_ja TEXT,
  comment_en TEXT,
  comment_ja TEXT,
  runtime_mins INTEGER,
  release_date TEXT,
  sample_url TEXT,
  maker_id INTEGER,
  label_id INTEGER,
  series_id INTEGER,
  jacket_full_url TEXT,
  jacket_thumb_url TEXT,
  gallery_full_first TEXT,
  gallery_full_last TEXT,
  gallery_thumb_first TEXT,
  gallery_thumb_last TEXT,
  site_id INTEGER,
  service_code TEXT NOT NULL DEFAULT '',
  content_id_fold TEXT,
  PRIMARY KEY (content_id, service_code)
);
CREATE TABLE IF NOT EXISTS actresses (
  id INTEGER PRIMARY KEY,
  name_romaji TEXT,
  image_url TEXT,
  name_kanji TEXT,
  name_kana TEXT
);
CREATE TABLE IF NOT EXISTS actors (
  id INTEGER PRIMARY KEY,
  name_kanji TEXT,
  name_kana TEXT
);
CREATE TABLE IF NOT EXISTS directors (
  id INTEGER PRIMARY KEY,
  name_kanji TEXT,
  name_kana TEXT,
  name_romaji TEXT
);
CREATE TABLE IF NOT EXISTS makers (
  id INTEGER PRIMARY KEY,
  name_en TEXT,
  name_ja TEXT
);
CREATE TABLE IF NOT EXISTS labels (
  id INTEGER PRIMARY KEY,
  name_en TEXT,
  name_ja TEXT
);
CREATE TABLE IF NOT EXISTS series (
  id INTEGER PRIMARY KEY,
  name_en TEXT,
  name_ja TEXT
);
CREATE TABLE IF NOT EXISTS categories (
  id INTEGER PRIMARY KEY,
  name_en TEXT,
  name_ja TEXT
);
CREATE TABLE IF NOT EXISTS video_actresses (
  content_id TEXT NOT NULL,
  actress_id INTEGER NOT NULL,
  ordinality INTEGER,
  PRIMARY KEY (content_id, actress_id)
);
CREATE TABLE IF NOT EXISTS video_actors (
  content_id TEXT NOT NULL,
  actor_id INTEGER NOT NULL,
  ordinality INTEGER,
  PRIMARY KEY (content_id, actor_id)
);
CREATE TABLE IF NOT EXISTS video_directors (
  content_id TEXT NOT NULL,
  director_id INTEGER NOT NULL,
  PRIMARY KEY (content_id, director_id)
);
CREATE TABLE IF NOT EXISTS video_categories (
  content_id TEXT NOT NULL,
  category_id INTEGER NOT NULL,
  PRIMARY KEY (content_id, category_id)
);
CREATE INDEX IF NOT EXISTS ix_videos_dvd_id_key ON videos(dvd_id_key);
CREATE INDEX IF NOT EXISTS ix_videos_dvd_id_norm ON videos(dvd_id_norm);
CREATE INDEX IF NOT EXISTS ix_videos_content_id_fold ON videos(content_id_fold);
CREATE INDEX IF NOT EXISTS ix_actresses_romaji ON actresses(name_romaji);
CREATE INDEX IF NOT EXISTS ix_actresses_kanji ON actresses(name_kanji);
"""

_COPY_RE = re.compile(
    r"^COPY public\.(?P<table>\w+) \((?P<cols>[^)]+)\) FROM stdin;\s*$"
)
_SERIES_CODE_RE = re.compile(r"^([A-Z]+)(\d+)$")
_CONTENT_ID_RE = re.compile(r"^(\d*)([a-z]+)(\d+)$")
_GALLERY_INDEX_RE = re.compile(r"^(?P<prefix>.*?)(?P<num>\d+)$")


def absolute_dmm_image(path: str | None) -> str | None:
    if not path:
        return None
    value = path.strip()
    if not value or value == "\\N":
        return None
    if value.startswith(("http://", "https://")):
        return value
    if "/" not in value:
        return f"{DMM_PICS_BASE}mono/actjpgs/{value}.jpg"
    if not re.search(r"\.(jpg|jpeg|png|webp)$", value, re.I):
        value = f"{value}.jpg"
    return f"{DMM_PICS_BASE}{value.lstrip('/')}"


def expand_gallery(first: str | None, last: str | None, *, limit: int = 60) -> list[str]:
    if not first:
        return []
    if not last or first == last:
        return [first]
    match_first = _GALLERY_INDEX_RE.match(first)
    match_last = _GALLERY_INDEX_RE.match(last)
    if match_first is None or match_last is None:
        return [first, last]
    if match_first.group("prefix") != match_last.group("prefix"):
        return [first, last]
    start = int(match_first.group("num"))
    end = int(match_last.group("num"))
    if end < start or end - start + 1 > limit:
        return [first, last]
    width = len(match_first.group("num"))
    prefix = match_first.group("prefix")
    if match_first.group("num").startswith("0"):
        return [f"{prefix}{index:0{width}d}" for index in range(start, end + 1)]
    return [f"{prefix}{index}" for index in range(start, end + 1)]


def _pg_value(raw: str) -> str | None:
    if raw == "\\N":
        return None
    return (
        raw.replace("\\t", "\t")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\\\", "\\")
    )


def _open_dump(path: Path) -> TextIO:
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace", newline="\n")
    return path.open("rt", encoding="utf-8", errors="replace", newline="\n")


def iter_copy_rows(
    path: Path, tables: set[str]
) -> Iterator[tuple[str, list[str], list[str | None]]]:
    wanted = set(tables)
    with _open_dump(path) as handle:
        current_table: str | None = None
        columns: list[str] = []
        for line in handle:
            if current_table is None:
                match = _COPY_RE.match(line)
                if match and match.group("table") in wanted:
                    current_table = match.group("table")
                    columns = [part.strip() for part in match.group("cols").split(",")]
                continue
            if line.startswith("\\."):
                current_table = None
                columns = []
                continue
            raw = line[:-1] if line.endswith("\n") else line
            parts = raw.split("\t")
            if len(parts) != len(columns):
                continue
            yield current_table, columns, [_pg_value(part) for part in parts]


def _row_dict(columns: Sequence[str], values: Sequence[str | None]) -> dict[str, str | None]:
    return {column: values[index] for index, column in enumerate(columns)}


def nfkc(value: str) -> str:
    """Normalize full-width letters, separators and digits before parsing a code."""

    return unicodedata.normalize("NFKC", value)


def fold_content_id(content_id: str | None) -> str | None:
    if not content_id:
        return None
    return nfkc(content_id).casefold()


def _dvd_keys(dvd_id: str | None) -> tuple[str | None, str | None]:
    if not dvd_id:
        return None, None
    dvd_id = nfkc(dvd_id)
    code, _family = extract_code(dvd_id)
    seed = code or dvd_id
    normalized = normalize_code(seed) or None
    key = to_comparison_key(seed) or None
    return normalized, key


def _as_int(value: str | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None


@dataclass(slots=True)
class ImportStats:
    source: str
    tables: dict[str, int] = field(default_factory=dict)
    videos: int = 0
    actresses: int = 0


def import_dump_to_sqlite(
    dump_path: Path,
    sqlite_path: Path,
    *,
    progress_every: int = 50_000,
    cancel_check: Callable[[], None] | None = None,
    on_import_start: Callable[[], None] | None = None,
    on_import_done: Callable[[], None] | None = None,
    min_videos: int = 1,
    min_ratio: float = 0.5,
) -> ImportStats:
    """Stream a gzipped pg_dump into a replacement SQLite lookup DB.

    Writes into ``sqlite_path.tmp`` first. On success the temp file replaces the
    live DB; on cancel/error the connection is rolled back synchronously and the
    temp DB is deleted so a retry can reopen cleanly. ``on_import_*`` lets a
    network-stall watchdog pause during local parse/import CPU time.
    """

    dump_path = Path(dump_path)
    sqlite_path = Path(sqlite_path)
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = sqlite_path.with_suffix(sqlite_path.suffix + ".tmp")
    if temporary.exists():
        temporary.unlink()

    if on_import_start is not None:
        on_import_start()
    connection = sqlite3.connect(temporary)
    counts = {name: 0 for name in _TABLE_MAP}
    batch: dict[str, list[tuple[Any, ...]]] = {name: [] for name in _TABLE_MAP.values()}
    batch_limit = 2000

    def flush(table: str) -> None:
        rows = batch[table]
        if not rows:
            return
        placeholders = ",".join("?" for _ in rows[0])
        connection.executemany(
            f"INSERT OR REPLACE INTO {table} VALUES ({placeholders})",
            rows,
        )
        rows.clear()

    committed = False
    try:
        connection.executescript(_SCHEMA_SQL)
        for pg_table, columns, values in iter_copy_rows(dump_path, set(_TABLE_MAP)):
            sqlite_table = _TABLE_MAP[pg_table]
            row = _row_dict(columns, values)
            if sqlite_table == "videos":
                content_id = row.get("content_id")
                if not content_id:
                    continue
                dvd_id = row.get("dvd_id")
                dvd_norm, dvd_key = _dvd_keys(dvd_id)
                batch[sqlite_table].append(
                    (
                        content_id,
                        dvd_id,
                        dvd_norm,
                        dvd_key,
                        row.get("title_en"),
                        row.get("title_ja"),
                        row.get("comment_en"),
                        row.get("comment_ja"),
                        _as_int(row.get("runtime_mins")),
                        row.get("release_date"),
                        row.get("sample_url"),
                        _as_int(row.get("maker_id")),
                        _as_int(row.get("label_id")),
                        _as_int(row.get("series_id")),
                        row.get("jacket_full_url"),
                        row.get("jacket_thumb_url"),
                        row.get("gallery_full_first"),
                        row.get("gallery_full_last"),
                        row.get("gallery_thumb_first"),
                        row.get("gallery_thumb_last"),
                        _as_int(row.get("site_id")),
                        row.get("service_code") or "",
                        fold_content_id(content_id),
                    )
                )
            elif sqlite_table == "actresses":
                actress_id = _as_int(row.get("id"))
                if actress_id is None:
                    continue
                batch[sqlite_table].append(
                    (
                        actress_id,
                        row.get("name_romaji"),
                        row.get("image_url"),
                        row.get("name_kanji"),
                        row.get("name_kana"),
                    )
                )
            elif sqlite_table == "actors":
                actor_id = _as_int(row.get("id"))
                if actor_id is None:
                    continue
                batch[sqlite_table].append(
                    (actor_id, row.get("name_kanji"), row.get("name_kana"))
                )
            elif sqlite_table == "directors":
                director_id = _as_int(row.get("id"))
                if director_id is None:
                    continue
                batch[sqlite_table].append(
                    (
                        director_id,
                        row.get("name_kanji"),
                        row.get("name_kana"),
                        row.get("name_romaji"),
                    )
                )
            elif sqlite_table in {"makers", "labels", "series", "categories"}:
                entity_id = _as_int(row.get("id"))
                if entity_id is None:
                    continue
                batch[sqlite_table].append(
                    (entity_id, row.get("name_en"), row.get("name_ja"))
                )
            elif sqlite_table == "video_actresses":
                if not row.get("content_id") or _as_int(row.get("actress_id")) is None:
                    continue
                batch[sqlite_table].append(
                    (
                        row.get("content_id"),
                        _as_int(row.get("actress_id")),
                        _as_int(row.get("ordinality")),
                    )
                )
            elif sqlite_table == "video_actors":
                if not row.get("content_id") or _as_int(row.get("actor_id")) is None:
                    continue
                batch[sqlite_table].append(
                    (
                        row.get("content_id"),
                        _as_int(row.get("actor_id")),
                        _as_int(row.get("ordinality")),
                    )
                )
            elif sqlite_table == "video_directors":
                if not row.get("content_id") or _as_int(row.get("director_id")) is None:
                    continue
                batch[sqlite_table].append(
                    (row.get("content_id"), _as_int(row.get("director_id")))
                )
            elif sqlite_table == "video_categories":
                if not row.get("content_id") or _as_int(row.get("category_id")) is None:
                    continue
                batch[sqlite_table].append(
                    (row.get("content_id"), _as_int(row.get("category_id")))
                )

            counts[pg_table] += 1
            if len(batch[sqlite_table]) >= batch_limit:
                flush(sqlite_table)
            if progress_every and counts[pg_table] % progress_every == 0:
                print(f"  … {pg_table}: {counts[pg_table]:,}", flush=True)
            if cancel_check is not None:
                cancel_check()

        for table_name in batch:
            flush(table_name)
        connection.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            ("source_dump", dump_path.name),
        )
        connection.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            ("video_count", str(counts.get("derived_video", 0))),
        )
        connection.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            ("schema_version", SCHEMA_VERSION),
        )
        connection.commit()
        # Validate the fresh DB before it may replace the live one; a failed
        # check keeps the previous dump untouched (temp file is discarded).
        validate_dump_db(
            connection,
            previous=sqlite_path if sqlite_path.is_file() else None,
            min_videos=min_videos,
            min_ratio=min_ratio,
        )
        committed = True
    except BaseException:
        committed = False
        with suppress(sqlite3.Error):
            connection.rollback()
        raise
    finally:
        try:
            connection.close()
        finally:
            if on_import_done is not None:
                on_import_done()
            if not committed:
                temporary.unlink(missing_ok=True)

    if not committed:
        raise RuntimeError("r18 dump import aborted before commit")
    temporary.replace(sqlite_path)
    return ImportStats(
        source=str(dump_path),
        tables={_TABLE_MAP[key]: value for key, value in counts.items()},
        videos=counts.get("derived_video", 0),
        actresses=counts.get("derived_actress", 0),
    )


class R18DumpValidationError(RuntimeError):
    """Fresh dump failed row-count/schema checks; the live dump was kept."""


_REQUIRED_VIDEO_COLUMNS = frozenset(
    {"content_id", "service_code", "content_id_fold", "dvd_id", "dvd_id_norm", "dvd_id_key", "title_ja"}
)


def _video_count(connection: sqlite3.Connection) -> int:
    return int(connection.execute("SELECT COUNT(*) FROM videos").fetchone()[0])


def validate_dump_db(
    connection: sqlite3.Connection,
    *,
    previous: Path | None = None,
    min_videos: int = 1,
    min_ratio: float = 0.5,
) -> int:
    """Schema + row-count gate. Returns the new video count or raises."""

    tables = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    missing_tables = set(_TABLE_MAP.values()) - tables
    if missing_tables:
        raise R18DumpValidationError(f"missing tables: {sorted(missing_tables)}")
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(videos)")}
    missing_columns = _REQUIRED_VIDEO_COLUMNS - columns
    if missing_columns:
        raise R18DumpValidationError(f"videos missing columns: {sorted(missing_columns)}")
    count = _video_count(connection)
    if count < min_videos:
        raise R18DumpValidationError(f"videos={count} < min_videos={min_videos}")
    if previous is not None and min_ratio > 0:
        try:
            old = sqlite3.connect(f"file:{previous}?mode=ro", uri=True)
            try:
                old_count = _video_count(old)
            finally:
                old.close()
        except sqlite3.Error:
            old_count = 0  # unreadable/corrupt old DB: never block replacing it
        if old_count and count < old_count * min_ratio:
            raise R18DumpValidationError(
                f"videos={count} < {min_ratio:.0%} of previous {old_count}; keeping old dump"
            )
    return count


@dataclass(slots=True)
class VideoMatch:
    row: Mapping[str, Any] | None
    ambiguous: tuple[str, ...] = ()  # "content_id/service_code" candidates on >1 hit


_SERVICE_RANK = {"digital": 0, "mono": 1}


def _row_norm(row: Any) -> str | None:
    # sqlite3.Row iterates values, so look up columns by name explicitly.
    columns = row.keys()
    norm = row["dvd_id_norm"] if "dvd_id_norm" in columns else None
    if not norm and row["dvd_id"]:
        norm = _dvd_keys(str(row["dvd_id"]))[0]
    return str(norm) if norm else None


def _same_work(left: Any, right: Any) -> bool:
    left_norm, right_norm = _row_norm(left), _row_norm(right)
    if left_norm and right_norm:
        return left_norm == right_norm
    keys = set(left.keys()) & set(right.keys())
    for column in ("title_ja", "title_en", "release_date"):
        if column in keys and left[column] and left[column] == right[column]:
            return True
    return False


def resolve_service_duplicates(rows: Sequence[Any]) -> VideoMatch:
    """Prefer digital > mono > others; merge empty fields from consistent rows.

    Ambiguous (miss) only when the chosen service has >1 rows or any row
    looks like a different work (different normalized dvd_id / no shared facts).
    """

    labels = tuple(f"{row['content_id']}/{row['service_code'] or ''}" for row in rows)
    ranked = sorted(
        rows,
        key=lambda row: (
            _SERVICE_RANK.get(str(row["service_code"] or ""), 2), str(row["service_code"] or ""),
        ),
    )
    chosen = ranked[0]
    service = chosen["service_code"] or ""
    if sum(1 for row in rows if (row["service_code"] or "") == service) > 1:
        return VideoMatch(None, labels)
    others = ranked[1:]
    if not all(_same_work(chosen, other) for other in others):
        return VideoMatch(None, labels)
    merged = dict(chosen)
    for other in others:
        columns = other.keys()
        for key in columns:
            if merged.get(key) in (None, "") and other[key] not in (None, ""):
                merged[key] = other[key]
    merged["_alt_content_ids"] = tuple(str(other["content_id"]) for other in others)
    return VideoMatch(merged)


@dataclass(slots=True)
class ActressRow:
    id: int
    name_kanji: str | None
    name_romaji: str | None
    name_kana: str | None
    image_url: str | None

    @property
    def display_name(self) -> str | None:
        for value in (self.name_kanji, self.name_romaji, self.name_kana):
            if value and value.strip():
                return value.strip()
        return None

    def aliases(self) -> tuple[str, ...]:
        names: list[str] = []
        for value in (self.name_kanji, self.name_romaji, self.name_kana):
            cleaned = (value or "").strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
        return tuple(names)


class R18DumpStore:
    """Read-only lookup against an imported r18.dev SQLite dump."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            f"file:{self.path}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self._fold: bool | None = None
        self.last_ambiguous: tuple[str, ...] = ()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> R18DumpStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def meta(self) -> dict[str, str]:
        with self._lock:
            rows = self._connection.execute("SELECT key, value FROM meta").fetchall()
            return {str(row["key"]): str(row["value"]) for row in rows}

    def _has_fold_column(self) -> bool:
        if self._fold is None:
            columns = {
                str(row[1]) for row in self._connection.execute("PRAGMA table_info(videos)")
            }
            self._fold = "content_id_fold" in columns
            if not self._fold:
                # Legacy (schema v1) dump: still readable; next import rebuilds v2.
                logger.info("r18 dump %s is schema v1; rebuild on next import", self.path)
        return self._fold

    def _unique(self, where: str, value: str, *, bound: int = 10) -> VideoMatch | None:
        """Bounded lookup; same work across services resolves, true conflicts miss."""

        rows = self._connection.execute(
            f"SELECT * FROM videos WHERE {where} = ? LIMIT ?", (value, bound)
        ).fetchall()
        if not rows:
            return None
        if len(rows) == 1:
            return VideoMatch(rows[0])
        return resolve_service_duplicates(rows)

    def match_video(self, code: str) -> VideoMatch:
        with self._lock:
            return self._match_video_locked(code)

    def _match_video_locked(self, code: str) -> VideoMatch:
        code = nfkc(code)
        # Remaster markers (HD/AI/H): probe base 番号 for dvd_id rows, then
        # marker-aware content_id candidates (re-appended folded marker).
        base = strip_remaster_marker(code)
        lookup_codes = (code,) if base == code else (base, code)
        probes: list[tuple[str, str]] = []
        for probe in lookup_codes:
            key = to_comparison_key(probe)
            norm = normalize_code(probe)
            if key:
                probes.append(("dvd_id_key", key))
            if norm:
                probes.append(("dvd_id_norm", norm))
        fold = self._has_fold_column()
        content_ids = list(
            dict.fromkeys([*content_id_candidates(code), *self._sibling_content_id_candidates(code)])
        )
        for candidate in content_ids:
            # Exact (original case) first, then the folded alias column.
            probes.append(("content_id", candidate))
            folded = fold_content_id(candidate)
            if folded:
                probes.append(("content_id_fold" if fold else "lower(content_id)", folded))
        for where, value in probes:
            match = self._unique(where, value)
            if match is None:
                continue
            if match.ambiguous:
                logger.warning(
                    "r18 dump ambiguous for %s (%s=%s): %s",
                    code, where, value, ", ".join(match.ambiguous),
                )
                self.last_ambiguous = match.ambiguous
            else:
                self.last_ambiguous = ()
            return match
        self.last_ambiguous = ()
        return VideoMatch(None)

    def find_video_row(self, code: str) -> Mapping[str, Any] | None:
        return self.match_video(code).row

    def _sibling_content_id_candidates(self, code: str, *, sample: int = 200) -> list[str]:
        """Infer maker-prefixed content_ids (e.g. ``118abf387``) from sibling rows.

        Fresh releases in the dump often have ``dvd_id`` NULL, so neither the
        dvd key nor the naive ``1abf00387`` candidates hit. Older titles in the
        same series usually carry ``dvd_id`` plus a content_id such as
        ``118abf304``; reuse that numeric maker prefix and digit padding.
        """

        matched = _SERIES_CODE_RE.match(to_comparison_key(code))
        if matched is None:
            return []
        series, digits = matched.group(1), matched.group(2)
        low = series
        high = series[:-1] + chr(ord(series[-1]) + 1)
        rows = self._connection.execute(
            "SELECT content_id, dvd_id_key FROM videos "
            "WHERE dvd_id_key >= ? AND dvd_id_key < ? LIMIT ?",
            (low, high, sample),
        ).fetchall()
        counts: dict[tuple[str, int], int] = {}
        lowered = series.lower()
        for row in rows:
            key = str(row["dvd_id_key"] or "")
            sibling = _SERIES_CODE_RE.match(key)
            if sibling is None or sibling.group(1) != series:
                continue
            content = _CONTENT_ID_RE.match(str(row["content_id"] or ""))
            if content is None or content.group(2) != lowered:
                continue
            width = len(content.group(3)) if content.group(3).startswith("0") else 0
            marker = (content.group(1), width)
            counts[marker] = counts.get(marker, 0) + 1
        candidates: list[str] = []
        for (prefix, width), _count in sorted(counts.items(), key=lambda item: -item[1]):
            number = digits.zfill(width) if width else digits
            candidates.append(f"{prefix}{lowered}{number}")
            candidates.append(f"{prefix}{lowered}{digits.zfill(5)}")
            candidates.append(f"{prefix}{lowered}{digits}")
        return list(dict.fromkeys(candidates))[:12]

    def actresses_for(self, content_id: str) -> list[ActressRow]:
        rows = self._connection.execute(
            """
            SELECT a.id, a.name_kanji, a.name_romaji, a.name_kana, a.image_url
            FROM video_actresses va
            JOIN actresses a ON a.id = va.actress_id
            WHERE va.content_id = ?
            ORDER BY COALESCE(va.ordinality, 9999), a.id
            """,
            (content_id,),
        ).fetchall()
        return [
            ActressRow(
                id=int(row["id"]),
                name_kanji=row["name_kanji"],
                name_romaji=row["name_romaji"],
                name_kana=row["name_kana"],
                image_url=row["image_url"],
            )
            for row in rows
        ]

    def directors_for(self, content_id: str) -> list[str]:
        rows = self._connection.execute(
            """
            SELECT d.name_kanji, d.name_romaji, d.name_kana
            FROM video_directors vd
            JOIN directors d ON d.id = vd.director_id
            WHERE vd.content_id = ?
            """,
            (content_id,),
        ).fetchall()
        names: list[str] = []
        for row in rows:
            for key in ("name_kanji", "name_romaji", "name_kana"):
                value = row[key]
                if value and str(value).strip() and str(value).strip() not in names:
                    names.append(str(value).strip())
                    break
        return names

    def categories_for(self, content_id: str) -> list[str]:
        rows = self._connection.execute(
            """
            SELECT c.name_ja, c.name_en
            FROM video_categories vc
            JOIN categories c ON c.id = vc.category_id
            WHERE vc.content_id = ?
            """,
            (content_id,),
        ).fetchall()
        names: list[str] = []
        for row in rows:
            for key in ("name_ja", "name_en"):
                value = row[key]
                if value and str(value).strip() and str(value).strip() not in names:
                    names.append(str(value).strip())
                    break
        return names

    def _named(self, table: str, entity_id: int | None) -> str | None:
        if entity_id is None:
            return None
        row = self._connection.execute(
            f"SELECT name_ja, name_en FROM {table} WHERE id = ?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None
        return row["name_ja"] or row["name_en"] or None

    def build_record(self, code: str) -> ProviderRecord | None:
        row = self.find_video_row(code)
        if row is None:
            return None
        dvd_id = row["dvd_id"] or code
        parsed, family = extract_code(str(dvd_id))
        if parsed is None or family is not ContentFamily.JAV:
            parsed = normalize_code(str(dvd_id)) or code
        title_ja = row["title_ja"]
        title_en = row["title_en"]
        title = title_ja or title_en
        if not title:
            return None
        content_id = str(row["content_id"])
        columns = row.keys()
        related = (content_id, *(row["_alt_content_ids"] if "_alt_content_ids" in columns else ()))
        actresses: list[ActressRow] = []
        directors: list[str] = []
        tags: list[str] = []
        for cid in related:  # merged duplicates: fill empty relations from sibling rows
            actresses = actresses or self.actresses_for(cid)
            directors = directors or self.directors_for(cid)
            tags = tags or self.categories_for(cid)
        actor_names = tuple(
            name for actress in actresses if (name := actress.display_name) is not None
        )
        plot = row["comment_ja"] or row["comment_en"]
        runtime = row["runtime_mins"]
        release_date = None
        if row["release_date"]:
            try:
                release_date = date.fromisoformat(str(row["release_date"])[:10])
            except ValueError:
                release_date = None

        artwork_items: list[Artwork] = []
        seen: set[str] = set()

        def add(url: str | None, kind: str) -> None:
            absolute = absolute_dmm_image(url)
            if absolute and absolute not in seen:
                seen.add(absolute)
                artwork_items.append(Artwork.model_validate({"url": absolute, "kind": kind}))

        add(row["jacket_full_url"], "fanart")
        add(row["jacket_thumb_url"], "poster")
        for gallery_path in expand_gallery(row["gallery_full_first"], row["gallery_full_last"]):
            add(gallery_path, "sample")

        return ProviderRecord(
            provider=PROVIDER_ID,
            external_id=content_id,
            source_url=f"https://r18.dev/videos/vod/movies/detail/-/id={content_id}",
            code=parsed,
            title=str(title),
            original_title=str(title_ja) if title_ja else str(title),
            family=ContentFamily.JAV,
            release_date=release_date,
            runtime_seconds=int(runtime) * 60 if runtime is not None else None,
            studio=self._named("makers", row["maker_id"]),
            label=self._named("labels", row["label_id"]),
            series=self._named("series", row["series_id"]),
            plot=str(plot) if plot else None,
            actors=actor_names,
            directors=tuple(directors),
            tags=tuple(tags),
            artwork=tuple(artwork_items),
            language="ja" if title_ja else "en",
        )

    def iter_actress_alias_pairs(self) -> Iterable[tuple[str, str]]:
        """Yield (alias, canonical_japanese) for romaji→kanji enrichment."""

        rows = self._connection.execute(
            """
            SELECT name_romaji, name_kanji, name_kana
            FROM actresses
            WHERE name_kanji IS NOT NULL AND TRIM(name_kanji) != ''
            """
        )
        for row in rows:
            kanji = str(row["name_kanji"]).strip()
            for alias in (row["name_romaji"], row["name_kana"]):
                if alias and str(alias).strip() and str(alias).strip() != kanji:
                    yield str(alias).strip(), kanji
