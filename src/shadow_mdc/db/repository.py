import hashlib
import json
import re
import shutil
import tempfile
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from itertools import batched
from pathlib import Path
from types import EllipsisType
from typing import Any

from sqlalchemy import (
    Engine,
    create_engine,
    delete,
    event,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, load_only, sessionmaker

from ..actress_aliases import merge_actor_names
from ..catalog_series import migrate_series, sync_field_series, sync_nfo_series, work_series_names
from ..classification import category_for_family
from ..collection_names import normalize_collection_name
from ..domain import (
    IdentityHints,
    LocalMediaFile,
    MatchEvidence,
    MediaTechnicalInfo,
    NfoDetails,
    ProviderRecord,
    ReviewHighlight,
    ScoredCandidate,
)
from ..enums import (
    TERMINAL_TASK_STATUSES,
    AssetState,
    CandidateState,
    CollectionKind,
    ContentFamily,
    IdentityKind,
    MatchDecision,
    MediaCategory,
    QueryMode,
    RecognitionScope,
    TaskStatus,
)
from ..filename_tags import filename_tags
from ..identity import normalize_identity_value
from ..matching import candidate_sort_key
from ..normalize_code import catalog_code_key, is_format_equivalent, normalize_query, ranking_code_key
from ..tags import canonicalize_tag, tag_id, tag_matches, tag_tree_ids
from .catalog_index import initialize_catalog_index
from .classification_migration import migrate_classifications
from .models import (
    Actor,
    Base,
    CatalogPersonCredit,
    CatalogWorkOrganization,
    CatalogWorkSeries,
    Collection,
    ExternalIdentity,
    JobCheckpoint,
    Library,
    LibraryScanItem,
    MatchCandidateRow,
    MatchFeedback,
    MediaAsset,
    MediaEmbyBinding,
    OrganizeJournalRecord,
    PanOfflineTask,
    SourceSnapshot,
    SwipeWorkLink,
    TaskRun,
    Work,
    WorkActor,
    WorkClassification,
    WorkCollection,
    WorkMagnet,
    WorkTaxonomy,
    new_id,
    utc_now,
)
from .people_index_schema import init_people_index
from .person_keys import resolve_person_ids
from .tag_index import initialize_tag_index

LOCKABLE_WORK_FIELDS = frozenset(
    {
        "title",
        "original_title",
        "actors",
        "studio",
        "series",
        "tags",
        "plot",
        "original_plot",
        "label",
        "release_date",
        "runtime_seconds",
    }
)

_JAV_ACTOR_PROVIDER_PRIORITY = {
    "onepondo": -1,
    "fanza": 0,
    "jav321": 1,
    "mgstage": 2,
    "javlibrary": 3,
    "r18dump": 4,
    "r18dev": 4,
    "javdb": 5,
    "javbus": 6,
    "airav": 7,
    "avsox": 8,
    "freejavbt": 100,
}
TRUSTED_JAV_ACTOR_SOURCES = frozenset(
    provider for provider, priority in _JAV_ACTOR_PROVIDER_PRIORITY.items() if priority < 100
)


_SQLITE_CONNECTION_PRAGMAS: tuple[str, ...] = (
    # Sort / DISTINCT / temp B-trees stay in RAM. A failed temp-file open surfaces as
    # the misleading "unable to open database file", which used to break list queries
    # that join + ORDER BY over a full work id set.
    "PRAGMA temp_store=MEMORY",
    # 16 MiB page cache per pooled connection (default is 2 MiB).
    "PRAGMA cache_size=-16384",
    # 256 MiB read-only mmap window; cheap on Linux and Windows.
    "PRAGMA mmap_size=268435456",
    # WAL + NORMAL: one fsync per checkpoint instead of one per commit.
    "PRAGMA synchronous=NORMAL",
)


def _shuffle_key(work_id: str, seed: int) -> str:
    """The same full ID and seed sort consistently across pages and connections."""
    return hashlib.blake2s(f"{seed}:{work_id}".encode(), digest_size=8).hexdigest()


def _apply_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    """Apply connection-scoped SQLite tuning on every pooled connection.

    ``journal_mode`` is stored in the database file, but ``temp_store``,
    ``cache_size``, ``mmap_size`` and ``synchronous`` are per connection — setting
    them once on the migration connection (as before) left every serving connection
    on defaults.
    """

    dbapi_connection.create_function("mdc_code_key", 1, catalog_code_key, deterministic=True)
    dbapi_connection.create_function("mdc_query", 1, normalize_query, deterministic=True)
    dbapi_connection.create_function("mdc_ranking_key", 1, ranking_code_key, deterministic=True)
    dbapi_connection.create_function("mdc_shuffle_key", 2, _shuffle_key, deterministic=True)
    dbapi_connection.create_function("mdc_casefold", 1, str.casefold, deterministic=True)
    dbapi_connection.create_function("mdc_canonical_tag", 1, canonicalize_tag, deterministic=True)
    dbapi_connection.create_function("mdc_tag_id", 1, tag_id, deterministic=True)
    dbapi_connection.create_function("mdc_tag_matches", 2, tag_matches, deterministic=True)
    dbapi_connection.create_function("mdc_tag_tree_ids", 1, tag_tree_ids, deterministic=True)
    cursor = dbapi_connection.cursor()
    try:
        for statement in _SQLITE_CONNECTION_PRAGMAS:
            cursor.execute(statement)
    finally:
        cursor.close()


class Database:
    def __init__(self, url: str):
        connect_args = {"check_same_thread": False, "timeout": 30.0} if url.startswith("sqlite") else {}
        self.engine: Engine = create_engine(url, connect_args=connect_args)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)
        if self.engine.dialect.name == "sqlite":
            event.listen(self.engine, "connect", _apply_sqlite_pragmas)

    def initialize(self) -> None:
        Base.metadata.create_all(self.engine)
        if self.engine.dialect.name == "sqlite":
            self._migrate_sqlite()
            migrate_classifications(self.engine)
            migrate_series(self.engine)

    def _migrate_sqlite(self) -> None:
        with self.engine.begin() as connection:
            tvbox_columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(tvbox_sites)")}
            for name, sql_type in (
                ("protocol_type", "INTEGER NOT NULL DEFAULT 1"),
                ("hidden", "BOOLEAN NOT NULL DEFAULT 0"),
                ("pinned", "BOOLEAN NOT NULL DEFAULT 0"),
            ):
                if name not in tvbox_columns:
                    connection.exec_driver_sql(f"ALTER TABLE tvbox_sites ADD COLUMN {name} {sql_type}")
            packs = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(tvbox_packs)")}
            if "sync_minutes" not in packs:
                connection.exec_driver_sql(
                    "ALTER TABLE tvbox_packs ADD COLUMN sync_minutes INTEGER NOT NULL DEFAULT 1440"
                )
            revisions = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(tvbox_revisions)")}
            for name, sql_type in (("protocol_type", "INTEGER"), ("allow_http", "BOOLEAN")):
                if name not in revisions:
                    connection.exec_driver_sql(f"ALTER TABLE tvbox_revisions ADD COLUMN {name} {sql_type}")
            groups = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(tvbox_groups)")}
            if "site_aliases" not in groups:
                connection.exec_driver_sql(
                    "ALTER TABLE tvbox_groups ADD COLUMN site_aliases JSON NOT NULL DEFAULT '{}'"
                )
            bindings = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(tvbox_bindings)")}
            if "needs_rotation" not in bindings:
                connection.exec_driver_sql(
                    "ALTER TABLE tvbox_bindings ADD COLUMN needs_rotation BOOLEAN NOT NULL DEFAULT 0"
                )
            columns = {
                row[1]
                for row in connection.exec_driver_sql(
                    "PRAGMA table_info(catalog_classification_terms)",
                )
            }
            if "tag_id" not in columns:
                connection.exec_driver_sql("ALTER TABLE catalog_classification_terms ADD COLUMN tag_id TEXT")
        with self.engine.begin() as connection:
            merge_columns = {
                str(row[1]) for row in connection.exec_driver_sql("PRAGMA table_info(catalog_person_merges)")
            }
            if "previous_revisions" not in merge_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE catalog_person_merges ADD COLUMN "
                    "previous_revisions JSON NOT NULL DEFAULT '{}'"
                )
        with self.engine.begin() as connection:
            initialize_tag_index(connection)
            initialize_catalog_index(connection)
        with self.engine.begin() as connection:
            init_people_index(connection)
            for prefix, tables in (
                (
                    "catalog_projection",
                    (
                        "catalog_people",
                        "catalog_person_references",
                        "catalog_person_credits",
                    ),
                ),
                ("catalog_people", ("actors", "works", "work_actors")),
            ):
                for table in tables:
                    for operation in ("insert", "update", "delete"):
                        connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {prefix}_{table}_{operation}")
            connection.exec_driver_sql("DROP TABLE IF EXISTS catalog_source_revisions")
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_works_mobile_created_at_id ON works (created_at, id)"
            )
        with self.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.exec_driver_sql("PRAGMA busy_timeout=30000")
            connection.commit()
        with self.engine.begin() as connection:
            library_columns = {
                str(row[1]) for row in connection.exec_driver_sql("PRAGMA table_info(libraries)")
            }
            if "category" not in library_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE libraries ADD COLUMN category VARCHAR(30) NOT NULL DEFAULT 'Other'"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_libraries_category ON libraries (category)"
                )
            if "recognition_scope" not in library_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE libraries ADD COLUMN recognition_scope VARCHAR(30) NOT NULL DEFAULT 'all'"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_libraries_recognition_scope "
                    "ON libraries (recognition_scope)"
                )
            work_columns = {str(row[1]) for row in connection.exec_driver_sql("PRAGMA table_info(works)")}
            if "category" not in work_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE works ADD COLUMN category VARCHAR(30) NOT NULL DEFAULT 'Other'"
                )
                connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_works_category ON works (category)")
            # Seek directly into a category in the same order as the catalog cursor.
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_works_category_added ON works (category, created_at, id)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_works_code_id ON works (coalesce(primary_code, ''), id)"
            )
            connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_works_title_id ON works (title, id)")
            # Count by release year without loading the large work records.
            # The ID is needed for per-work taxonomy overrides.
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_works_release_id ON works (release_date, id)"
            )
            # Keep the related-works projection in its stable tie-break order.
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_works_related "
                "ON works (created_at, id, release_date, title, actors, tags)"
            )
            # Trigram FTS cannot serve one- or two-character searches. Scan
            # only public text, keeping plots, artwork and other large JSON off the path.
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_works_search_text "
                "ON works (id, title, original_title, primary_code, studio, label, series)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_work_series_lookup ON catalog_work_series(series_id, work_id)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_org_parent ON catalog_organizations(parent_id, id)"
            )
            if "field_sources" not in work_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE works ADD COLUMN field_sources JSON NOT NULL DEFAULT '{}'"
                )
            if "field_locks" not in work_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE works ADD COLUMN field_locks JSON NOT NULL DEFAULT '[]'"
                )
            if "nfo_details" not in work_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE works ADD COLUMN nfo_details JSON NOT NULL DEFAULT '{}'"
                )
            if "rating_value" not in work_columns:
                connection.exec_driver_sql("ALTER TABLE works ADD COLUMN rating_value FLOAT")
            if "rating_max" not in work_columns:
                connection.exec_driver_sql("ALTER TABLE works ADD COLUMN rating_max FLOAT")
            if "rating_count" not in work_columns:
                connection.exec_driver_sql("ALTER TABLE works ADD COLUMN rating_count INTEGER")
            if "rating_source" not in work_columns:
                connection.exec_driver_sql("ALTER TABLE works ADD COLUMN rating_source VARCHAR(100)")
            if "reviews" not in work_columns:
                connection.exec_driver_sql("ALTER TABLE works ADD COLUMN reviews JSON NOT NULL DEFAULT '[]'")
            if "original_plot" not in work_columns:
                connection.exec_driver_sql("ALTER TABLE works ADD COLUMN original_plot TEXT")
            connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_works_created_at ON works (created_at)")
            asset_columns = {
                str(row[1]) for row in connection.exec_driver_sql("PRAGMA table_info(media_assets)")
            }
            if "sidecar_state" not in asset_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE media_assets ADD COLUMN sidecar_state JSON NOT NULL DEFAULT '{}'"
                )
            if "modified_ns" not in asset_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE media_assets ADD COLUMN modified_ns INTEGER NOT NULL DEFAULT 0"
                )
            if "local_file_id" not in asset_columns:
                connection.exec_driver_sql("ALTER TABLE media_assets ADD COLUMN local_file_id VARCHAR(64)")
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_media_assets_local_file_id ON media_assets (local_file_id)"
                )
            if "scan_revision" not in asset_columns:
                connection.exec_driver_sql("ALTER TABLE media_assets ADD COLUMN scan_revision VARCHAR(64)")
            if "media_info" not in asset_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE media_assets ADD COLUMN media_info JSON NOT NULL DEFAULT '{}'"
                )
            actor_columns = {str(row[1]) for row in connection.exec_driver_sql("PRAGMA table_info(actors)")}
            if "x_handle" not in actor_columns:
                connection.exec_driver_sql("ALTER TABLE actors ADD COLUMN x_handle VARCHAR(100)")
            offline_columns = {
                str(row[1]) for row in connection.exec_driver_sql("PRAGMA table_info(pan_offline_tasks)")
            }
            # Nullable ADD COLUMN is a metadata-only change in SQLite (no table rewrite).
            if "created_at" in offline_columns:
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_pan_offline_created ON pan_offline_tasks(created_at)"
                )
            if {"status", "work_id"} <= offline_columns:
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_pan_offline_status_work "
                    "ON pan_offline_tasks(status, work_id)"
                )
            if "strm_path" in offline_columns:
                # Status comes first so both availability filters and single pages use the index.
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_pan_offline_export "
                    "ON pan_offline_tasks(status, work_id, strm_path) WHERE strm_path IS NOT NULL"
                )
            if offline_columns and "backend" not in offline_columns:
                connection.exec_driver_sql("ALTER TABLE pan_offline_tasks ADD COLUMN backend VARCHAR(20)")
            if offline_columns and "remote_task_id" not in offline_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE pan_offline_tasks ADD COLUMN remote_task_id VARCHAR(64)"
                )
            if offline_columns and "recovery_json" not in offline_columns:
                connection.exec_driver_sql("ALTER TABLE pan_offline_tasks ADD COLUMN recovery_json JSON")
            connection.exec_driver_sql(
                """
                UPDATE libraries
                SET category = CASE
                    WHEN name LIKE '%国产%' OR lower(name) LIKE '%china%' THEN 'China'
                    WHEN name LIKE '%韩国%' OR name LIKE '%韓國%' OR lower(name) LIKE '%korea%' THEN 'Korea'
                    WHEN name LIKE '%欧美%' OR lower(name) LIKE '%europe%' THEN 'Europe'
                    WHEN name LIKE '%日本%' OR lower(name) LIKE '%japan%' OR lower(name) = 'jav' THEN 'Japan'
                    ELSE category
                END
                WHERE category = 'Other'
                """
            )
            connection.exec_driver_sql(
                """
                UPDATE libraries
                SET organize_template = '{group}/{subgroup}/{actor}/{folder_name}/{media_name}.{ext}'
                WHERE organize_template IN (
                    '{studio}/{code_or_title}/{code_or_title}.{ext}',
                    '{category}/{family}/{actor}/{code_or_title}/{code_or_title}.{ext}'
                )
                """
            )
            # Even a no-op UPDATE fires the works revision trigger and invalidates the search cache.
            connection.exec_driver_sql(
                """
                UPDATE works
                SET category = CASE family
                    WHEN 'jav' THEN 'Japan'
                    WHEN 'chinese' THEN 'China'
                    WHEN 'korean' THEN 'Korea'
                    WHEN 'western' THEN 'Europe'
                    ELSE category
                END
                WHERE category = 'Other' AND family IN ('jav', 'chinese', 'korean', 'western')
                """
            )

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self._sessions()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


_KANA_RE = re.compile(r"[\u3040-\u30ff]")


def _looks_japanese(text: str | None) -> bool:
    return bool(text and _KANA_RE.search(text))


def _merge_plot_fields(
    work: Work,
    record_plot: str,
    *,
    provider: str,
    sources: dict[str, str],
    overwrite: bool,
) -> None:
    """Prefer keeping a Japanese synopsis as original_plot when Chinese plot wins."""

    incoming = record_plot.strip()
    if not incoming:
        return
    current = (work.plot or "").strip()
    current_original = (getattr(work, "original_plot", None) or "").strip()

    if _looks_japanese(incoming):
        if not current_original and not _field_locked(work, "original_plot"):
            work.original_plot = incoming
            sources["original_plot"] = provider
        # If we only have Chinese (or empty) plot, also keep Japanese as display until translated.
        if not current or (_looks_japanese(current) and (overwrite or not current)):
            work.plot = incoming
            sources["plot"] = provider
        return

    # Incoming looks non-Japanese (often zh from jav321/airav).
    if overwrite or not current:
        if _looks_japanese(current) and not current_original and not _field_locked(work, "original_plot"):
            work.original_plot = current
            sources["original_plot"] = sources.get("plot", "unknown")
        work.plot = incoming
        sources["plot"] = provider


def _provider_presence(source: Work | ProviderRecord) -> dict[str, bool]:
    synopsis = (source.plot or "").strip()
    if isinstance(source, Work):
        original_plot = (source.original_plot or "").strip()
        cover = source.has_cover
    else:
        original_plot = synopsis if source.language == "ja" or _looks_japanese(synopsis) else ""
        cover = any(image.kind.lower() != "sample" for image in source.artwork)
    present = {
        "title": (source.title or "").strip(),
        "original_title": (source.original_title or "").strip(),
        "release_date": source.release_date,
        "runtime_seconds": (source.runtime_seconds or 0) > 0,
        "studio": (source.studio or "").strip(),
        "label": (source.label or "").strip(),
        "series": (source.series or "").strip(),
        "plot": synopsis,
        "original_plot": original_plot,
        "actors": _named_actor_list(source.actors),
        "directors": any(isinstance(name, str) and name.strip() for name in source.directors or ()),
        "tags": any(isinstance(name, str) and name.strip() for name in source.tags or ()),
        "artwork": cover,
    }
    return {name: bool(value) for name, value in present.items()}


def _protected_provider_fields(work: Work) -> frozenset[str]:
    return frozenset(work.field_locks or ()) | frozenset(
        name for name, source in (work.field_sources or {}).items() if source in {"manual", "local-manual"}
    )


@dataclass(frozen=True)
class ProviderFillPlan:
    fields: frozenset[str]
    protected: frozenset[str]


def provider_fill_plan(work: Work, record: ProviderRecord) -> ProviderFillPlan:
    existing = _provider_presence(work)
    offered = frozenset(
        name for name, value in _provider_presence(record).items() if value and not existing[name]
    )
    protected = offered & _protected_provider_fields(work)
    return ProviderFillPlan(offered - protected, protected)


def missing_provider_fields(work: Work) -> frozenset[str]:
    """Return vacant catalog fields that a metadata provider may fill."""
    vacant = frozenset(name for name, value in _provider_presence(work).items() if not value)
    return vacant - _protected_provider_fields(work)


class ProviderIdentityConflict(ValueError):
    """A provider ID points at a different catalog work or edition."""


@dataclass(frozen=True, slots=True)
class SubscriptionCredit:
    work_id: str
    release_date: date | None
    cast_count: int
    title: str
    code: str | None


class Repository:
    def __init__(self, session: Session):
        self._session = session

    def create_library(
        self,
        *,
        name: str,
        root_path: str,
        category: MediaCategory = MediaCategory.OTHER,
        recursive: bool,
        organize_template: str,
        recognition_scope: RecognitionScope = RecognitionScope.ALL,
    ) -> Library:
        library = Library(
            name=name,
            root_path=str(Path(root_path).resolve()),
            category=category.value,
            recursive=recursive,
            recognition_scope=recognition_scope.value,
            organize_template=organize_template,
        )
        self._session.add(library)
        self._session.flush()
        return library

    def update_library_recognition_scope(
        self,
        library: Library,
        recognition_scope: RecognitionScope,
    ) -> Library:
        library.recognition_scope = recognition_scope.value
        self._session.flush()
        return library

    def list_libraries(self) -> list[Library]:
        return list(self._session.scalars(select(Library).order_by(Library.name)))

    def get_library(self, library_id: str) -> Library | None:
        return self._session.get(Library, library_id)

    def create_task_run(self, *, kind: str, scope: str) -> TaskRun:
        task = TaskRun(kind=kind, scope=scope)
        self._session.add(task)
        self._session.flush()
        return task

    def finish_task_run(
        self,
        task: TaskRun,
        *,
        status: str,
        summary: dict[str, object],
        error: str | None = None,
    ) -> None:
        state = TaskStatus(status)
        if not state.terminal:
            raise ValueError("finishing a task requires a terminal TaskRun status")
        task.status = state.value
        task.summary = summary
        task.error = error
        task.finished_at = utc_now()
        self._session.flush()

    def list_task_runs(self, *, limit: int = 100) -> list[TaskRun]:
        statement = select(TaskRun).order_by(TaskRun.created_at.desc()).limit(limit)
        return list(self._session.scalars(statement))

    def get_task_run(self, task_id: str) -> TaskRun | None:
        return self._session.get(TaskRun, task_id)

    def list_unfinished_task_runs(self) -> list[TaskRun]:
        return list(self._session.scalars(select(TaskRun).where(TaskRun.finished_at.is_(None))))

    def library_scan_items(self, task_id: str) -> list[LibraryScanItem]:
        return list(self._session.scalars(select(LibraryScanItem).where(LibraryScanItem.task_id == task_id)))

    def save_library_scan_item(self, task_id: str, key: str, obsolete_codes: tuple[str, ...]) -> None:
        self._session.add(LibraryScanItem(task_id=task_id, path_key=key, obsolete_codes=list(obsolete_codes)))

    def inherit_library_scan_items(self, task_id: str, previous_task_id: str) -> None:
        self._session.execute(
            sqlite_insert(LibraryScanItem).from_select(
                ["task_id", "path_key", "obsolete_codes"],
                select(literal(task_id), LibraryScanItem.path_key, LibraryScanItem.obsolete_codes).where(
                    LibraryScanItem.task_id == previous_task_id
                ),
            )
        )

    def clear_library_scan_items(self, task_id: str) -> None:
        self._session.execute(delete(LibraryScanItem).where(LibraryScanItem.task_id == task_id))

    def get_checkpoint(self, key: str) -> JobCheckpoint | None:
        return self._session.get(JobCheckpoint, key)

    def list_checkpoints(self, kind: str | None = None) -> list[JobCheckpoint]:
        statement = select(JobCheckpoint)
        if kind is not None:
            statement = statement.where(JobCheckpoint.kind == kind)
        return list(self._session.scalars(statement.order_by(JobCheckpoint.updated_at.desc())))

    def save_checkpoint(
        self,
        key: str,
        *,
        kind: str,
        status: str,
        cursor: dict[str, object] | None = None,
        stats: dict[str, object] | None = None,
        task_id: str | None = None,
    ) -> JobCheckpoint:
        checkpoint = self._session.get(JobCheckpoint, key)
        if checkpoint is None:
            checkpoint = JobCheckpoint(key=key, kind=kind, cursor={}, stats={})
            self._session.add(checkpoint)
        checkpoint.status = status
        if cursor is not None:
            checkpoint.cursor = dict(cursor)
        if stats is not None:
            checkpoint.stats = dict(stats)
        if task_id is not None:
            checkpoint.task_id = task_id
        checkpoint.updated_at = utc_now()
        self._session.flush()
        return checkpoint

    def add_organize_journal(
        self, *, task_id: str, library_id: str | None, mode: str, entries: list[dict[str, object]]
    ) -> OrganizeJournalRecord:
        record = OrganizeJournalRecord(task_id=task_id, library_id=library_id, mode=mode, entries=entries)
        self._session.add(record)
        self._session.flush()
        return record

    def get_organize_journal(self, journal_id: str) -> OrganizeJournalRecord | None:
        return self._session.get(OrganizeJournalRecord, journal_id)

    def get_organize_journal_for_task(self, task_id: str) -> OrganizeJournalRecord | None:
        return self._session.scalars(
            select(OrganizeJournalRecord).where(OrganizeJournalRecord.task_id == task_id)
        ).first()

    def list_organize_journals(self, limit: int = 50) -> list[OrganizeJournalRecord]:
        return list(
            self._session.scalars(
                select(OrganizeJournalRecord).order_by(OrganizeJournalRecord.created_at.desc()).limit(limit)
            )
        )

    def update_task_progress(self, task: TaskRun, summary: dict[str, object]) -> None:
        """Persist live progress without finishing the task."""

        if task.finished_at is not None or task.status in TERMINAL_TASK_STATUSES:
            return
        merged = dict(task.summary or {})
        merged.update(summary)
        task.summary = merged
        if task.status != TaskStatus.CANCEL_REQUESTED:
            task.status = TaskStatus.RUNNING.value
        self._session.flush()

    def request_task_cancel(self, task: TaskRun) -> TaskRun:
        if task.finished_at is not None or task.status in TERMINAL_TASK_STATUSES:
            raise ValueError("task is already finished")
        task.status = TaskStatus.CANCEL_REQUESTED.value
        summary = dict(task.summary or {})
        summary["cancel_requested"] = True
        task.summary = summary
        self._session.flush()
        return task

    def commit(self) -> None:
        self._session.commit()

    def rollback(self) -> None:
        self._session.rollback()

    def begin_work_update(self, work_id: str) -> Work | None:
        """Lock before re-reading fields in a fresh, short write transaction."""
        self._session.expire_all()
        if self._session.get_bind().dialect.name == "sqlite":
            self._session.execute(text("BEGIN IMMEDIATE"))
            return self.get_work(work_id)
        return self._session.get(Work, work_id, with_for_update=True)

    def is_task_cancel_requested(self, task_id: str) -> bool:
        statement = select(TaskRun.status, TaskRun.summary).where(TaskRun.id == task_id)
        row = self._session.execute(statement).first()
        return row is not None and (
            row.status == "cancel_requested" or bool((row.summary or {}).get("cancel_requested"))
        )

    def upsert_asset(
        self,
        *,
        library_id: str,
        path: str,
        size: int,
        modified_ns: int = 0,
        duration_seconds: float | None,
        oshash: str | None,
        hints: IdentityHints,
        media_info: MediaTechnicalInfo | None = None,
    ) -> tuple[MediaAsset, bool]:
        absolute = str(Path(path).resolve())
        existing = self._session.scalar(select(MediaAsset).where(MediaAsset.path == absolute))
        if existing is not None:
            existing.size = size
            existing.modified_ns = modified_ns
            existing.duration_seconds = duration_seconds
            existing.media_info = (media_info or MediaTechnicalInfo()).model_dump(mode="json")
            existing.oshash = oshash
            decision = existing.hints.get("alias_evidence")
            if existing.work_id and decision in (["manual-independent"], ["manual-choice"]):
                # Later siblings may look like a volume stack. Preserve the
                # resolved identity while refreshing technical and path hints.
                code = existing.hints.get("code")
                hints = hints.model_copy(
                    update={
                        "term": existing.hints["term"],
                        "mode": QueryMode.CODE if code else QueryMode.TEXT,
                        "code": code,
                        "possible_volume_code": None,
                        "ambiguous_move": False,
                        "alias_evidence": tuple(decision),
                    }
                )
            existing.hints = hints.model_dump(mode="json")
            if existing.state == AssetState.IGNORED.value:
                existing.state = AssetState.NEW.value
                existing.error = None
            if (
                filename_tags(absolute)
                and existing.work_id is not None
                and (work := self.get_work(existing.work_id)) is not None
            ):
                self._merge_filename_tags(work, (absolute,))
            return existing, False
        asset = MediaAsset(
            library_id=library_id,
            path=absolute,
            size=size,
            modified_ns=modified_ns,
            duration_seconds=duration_seconds,
            media_info=(media_info or MediaTechnicalInfo()).model_dump(mode="json"),
            oshash=oshash,
            hints=hints.model_dump(mode="json"),
        )
        self._session.add(asset)
        self._session.flush()
        return asset, True

    def get_asset(self, asset_id: str, *, refresh: bool = False) -> MediaAsset | None:
        return self._session.get(MediaAsset, asset_id, populate_existing=refresh)

    def get_asset_by_path(self, path: str) -> MediaAsset | None:
        absolute = str(Path(path).resolve())
        return self._session.scalar(select(MediaAsset).where(MediaAsset.path == absolute))

    def scan_assets_by_path(self, paths: list[Path]) -> dict[Path, MediaAsset]:
        """Read one discovered batch. The scanner already resolved the root and skipped links."""
        if not paths:
            return {}
        statement = (
            select(MediaAsset)
            .where(MediaAsset.path.in_([str(path) for path in paths]))
            .options(
                load_only(
                    MediaAsset.path,
                    MediaAsset.size,
                    MediaAsset.modified_ns,
                    MediaAsset.state,
                    MediaAsset.work_id,
                    MediaAsset.sidecar_state,
                    MediaAsset.error,
                    MediaAsset.scan_revision,
                )
            )
        )
        return {Path(asset.path): asset for asset in self._session.scalars(statement)}

    def library_has_assets(self, library_id: str) -> bool:
        return (
            self._session.scalar(
                select(MediaAsset.id)
                .where(
                    MediaAsset.library_id == library_id,
                    MediaAsset.visible,
                )
                .limit(1)
            )
            is not None
        )

    def scan_move_candidates(self, library_id: str, local_file_id: str) -> list[MediaAsset]:
        """Consult the previous scan within this library only. Two hits already veto a move."""
        return list(
            self._session.scalars(
                select(MediaAsset)
                .where(
                    MediaAsset.library_id == library_id,
                    MediaAsset.local_file_id == local_file_id,
                )
                .limit(2)
            )
        )

    def list_assets(self, *, state: str | None = None) -> list[MediaAsset]:
        statement = select(MediaAsset)
        if state is not None:
            statement = statement.where(MediaAsset.state == state)
        else:
            statement = statement.where(MediaAsset.visible)
        return list(self._session.scalars(statement.order_by(MediaAsset.created_at.desc())))

    def list_library_assets(self, library_id: str, *, identified_only: bool = False) -> list[MediaAsset]:
        statement = select(MediaAsset).where(
            MediaAsset.library_id == library_id,
            MediaAsset.visible,
        )
        if identified_only:
            statement = statement.where(MediaAsset.work_id.is_not(None))
        return list(self._session.scalars(statement.order_by(MediaAsset.path)))

    def list_unverified_local_assets(self) -> list[MediaAsset]:
        remote_evidence = exists(
            select(SourceSnapshot.id).where(
                SourceSnapshot.work_id == Work.id,
                SourceSnapshot.provider != "local-path",
            )
        )
        accepted_evidence = exists(
            select(MatchCandidateRow.id)
            .join(MediaAsset, MatchCandidateRow.asset_id == MediaAsset.id)
            .where(
                MediaAsset.work_id == Work.id,
                MatchCandidateRow.provider != "local-path",
                MatchCandidateRow.state == CandidateState.ACCEPTED.value,
            )
        )
        statement = (
            select(MediaAsset)
            .join(Work, MediaAsset.work_id == Work.id)
            .where(MediaAsset.visible, ~remote_evidence, ~accepted_evidence)
            .order_by(MediaAsset.path)
        )
        return list(self._session.scalars(statement))

    def ignore_asset_by_path(self, path: str, reason: str) -> bool:
        absolute = str(Path(path).resolve())
        asset = self._session.scalar(select(MediaAsset).where(MediaAsset.path == absolute))
        if asset is None:
            return False
        if not asset.visible and asset.error in {"user-skipped", "user-junk"}:
            return True
        asset.state = AssetState.IGNORED.value
        asset.error = reason
        self._session.flush()
        return True

    def update_asset_path(self, asset: MediaAsset, path: str) -> None:
        asset.path = str(Path(path).resolve())
        self._session.flush()

    def update_asset_hints(self, asset: MediaAsset, hints: IdentityHints) -> None:
        asset.hints = hints.model_dump(mode="json")
        asset.error = None
        self._session.flush()

    def save_candidates(
        self, asset: MediaAsset, candidates: list[ScoredCandidate]
    ) -> list[MatchCandidateRow]:
        saved: list[MatchCandidateRow] = []
        for candidate in candidates:
            record = candidate.record
            row = self._session.scalar(
                select(MatchCandidateRow).where(
                    MatchCandidateRow.asset_id == asset.id,
                    MatchCandidateRow.provider == record.provider,
                    MatchCandidateRow.external_id == record.external_id,
                )
            )
            if row is None:
                row = MatchCandidateRow(
                    asset_id=asset.id,
                    provider=record.provider,
                    external_id=record.external_id,
                    score=candidate.score,
                    decision=candidate.decision.value,
                    record=record.model_dump(mode="json"),
                    evidence=[item.model_dump(mode="json") for item in candidate.evidence],
                )
                self._session.add(row)
            else:
                row.score = candidate.score
                row.decision = candidate.decision.value
                row.record = record.model_dump(mode="json")
                row.evidence = [item.model_dump(mode="json") for item in candidate.evidence]
            saved.append(row)
        if asset.work_id is not None:
            asset.state = AssetState.IDENTIFIED.value
            asset.error = None if saved else "no remote candidates"
        else:
            asset.state = AssetState.REVIEW.value if saved else AssetState.ERROR.value
            asset.error = None if saved else "no candidates"
        self._session.flush()
        return saved

    def list_candidates(self, asset_id: str) -> list[MatchCandidateRow]:
        statement = select(MatchCandidateRow).where(MatchCandidateRow.asset_id == asset_id)
        return sorted(
            self._session.scalars(statement),
            key=lambda row: candidate_sort_key(row.score, row.provider, row.external_id),
        )

    def get_candidate(self, candidate_id: str) -> MatchCandidateRow | None:
        return self._session.get(MatchCandidateRow, candidate_id)

    def save_match_feedback(self, feedback: MatchFeedback) -> None:
        self._session.merge(feedback)

    def match_feedback(self) -> list[MatchFeedback]:
        return list(self._session.scalars(select(MatchFeedback)))

    def accept_candidate(self, candidate_id: str, *, ranked_cast: bool = False) -> Work:
        candidate = self.get_candidate(candidate_id)
        if candidate is None:
            raise LookupError(f"candidate {candidate_id} not found")
        asset = self.get_asset(candidate.asset_id)
        if asset is None:
            raise LookupError(f"asset {candidate.asset_id} not found")
        record = ProviderRecord.model_validate(candidate.record)
        work = self._resolve_existing_work(record)
        if work is None:
            work = self._create_work(record)
        else:
            self._merge_provider_record(work, record, ranked_cast=ranked_cast)
        self._add_record_identities(work, record)
        self._upsert_snapshot(work, record)
        self.attach_asset_to_work(asset, work)
        candidate.state = CandidateState.ACCEPTED.value
        if any(item.get("kind") == "manual_independent" for item in candidate.evidence):
            asset.hints = {
                **asset.hints,
                "term": record.title,
                "mode": "text",
                "code": None,
                "possible_volume_code": None,
                "ambiguous_move": False,
                "alias_evidence": ["manual-independent"],
            }
        elif asset.hints.get("possible_volume_code") or asset.hints.get("ambiguous_move"):
            asset.hints = {
                **asset.hints,
                "term": record.code or record.title,
                "code": record.code,
                "mode": "code" if record.code else "text",
                "possible_volume_code": None,
                "ambiguous_move": False,
                "alias_evidence": ["manual-choice"],
            }
        for other in self.list_candidates(asset.id):
            if other.id != candidate.id and other.state == CandidateState.PENDING.value:
                other.state = CandidateState.REJECTED.value
        self._session.flush()
        return work

    def merge_candidate_into_work(self, candidate_id: str, work_id: str) -> Work:
        candidate = self.get_candidate(candidate_id)
        work = self.get_work(work_id)
        if candidate is None:
            raise LookupError(f"candidate {candidate_id} not found")
        if work is None:
            raise LookupError(f"work {work_id} not found")
        record = ProviderRecord.model_validate(candidate.record)
        self._merge_provider_record(work, record, overwrite=False, ranked_cast=True)
        self._add_record_identities(work, record)
        self._upsert_snapshot(work, record)
        candidate.state = CandidateState.ACCEPTED.value
        self._session.flush()
        return work

    def catalog_asset(self, asset: MediaAsset, record: ProviderRecord) -> Work:
        work = self.get_work(asset.work_id) if asset.work_id is not None else None
        if work is None:
            work = self._resolve_existing_work(record)
        if work is None:
            work = self._create_work(record)
        else:
            self._merge_local_record(work, record)
        self._add_record_identities(work, record)
        self._upsert_snapshot(work, record)
        self.attach_asset_to_work(asset, work)
        self._session.flush()
        return work

    def refresh_local_catalog_asset(self, asset: MediaAsset, record: ProviderRecord) -> Work:
        """Replace path-derived fields after a user confirms a broader directory rule."""

        work = self.get_work(asset.work_id) if asset.work_id is not None else None
        if work is None:
            return self.catalog_asset(asset, record)
        self._replace_local_record(work, record)
        self._add_record_identities(work, record)
        self._upsert_snapshot(work, record)
        asset.state = AssetState.IDENTIFIED.value
        asset.error = None
        self._session.flush()
        return work

    def queue_local_candidate(self, asset: MediaAsset, record: ProviderRecord) -> bool:
        """Queue path-derived metadata unless the asset is already backed by verified evidence."""

        candidate = ScoredCandidate(
            record=record,
            score=0.6,
            decision=MatchDecision.REVIEW,
            evidence=(
                MatchEvidence(
                    kind="local_path",
                    contribution=0.6,
                    detail="filename and directory hints; not a verified metadata match",
                ),
            ),
        )
        work = self.get_work(asset.work_id) if asset.work_id is not None else None
        if work is not None:
            if self._work_has_verified_evidence(work.id):
                self._merge_local_record(work, record)
            else:
                self._replace_local_record(work, record)
            self._add_record_identities(work, record)
            self._upsert_snapshot(work, record)
            asset.state = AssetState.IDENTIFIED.value
            asset.error = None
            self.save_candidates(asset, [candidate])
            return False
        self.save_candidates(asset, [candidate])
        return True

    def accept_local_candidate(self, asset_id: str) -> Work | None:
        asset = self.get_asset(asset_id)
        if asset is None:
            raise LookupError(f"asset {asset_id} not found")
        if asset.work_id is not None:
            return self.get_work(asset.work_id)
        candidate = self._session.scalar(
            select(MatchCandidateRow)
            .where(
                MatchCandidateRow.asset_id == asset.id,
                MatchCandidateRow.provider == "local-path",
            )
            .order_by(MatchCandidateRow.created_at.desc())
            .limit(1)
        )
        if candidate is None:
            return None
        return self.accept_candidate(candidate.id)

    def local_candidate_record(self, asset_id: str) -> ProviderRecord | None:
        candidate = self._session.scalar(
            select(MatchCandidateRow)
            .where(
                MatchCandidateRow.asset_id == asset_id,
                MatchCandidateRow.provider == "local-path",
            )
            .order_by(MatchCandidateRow.created_at.desc())
            .limit(1)
        )
        return ProviderRecord.model_validate(candidate.record) if candidate is not None else None

    def upsert_provider_record(
        self,
        record: ProviderRecord,
        *,
        overwrite: bool,
        ranked_cast: bool = False,
    ) -> Work:
        work = self._resolve_existing_work(record)
        if work is None:
            work = self._create_work(record)
        else:
            self._merge_provider_record(work, record, overwrite=overwrite, ranked_cast=ranked_cast)
        self._add_record_identities(work, record)
        self._upsert_snapshot(work, record)
        self.sync_work_collections(work)
        self._session.flush()
        return work

    def append_work_reviews(self, work: Work, reviews: tuple[ReviewHighlight, ...]) -> bool:
        """Merge a review-only response without replacing the provider's full snapshot."""
        current = work.reviews or []
        if _field_locked(work, "reviews") or len(current) >= 20:
            return False
        merged = _merge_reviews(current, reviews, replace=False)
        if merged == current:
            return False
        work.reviews = merged
        work.field_sources = {"reviews": str(merged[len(current)]["provider"]), **(work.field_sources or {})}
        self._session.flush()
        return True

    def merge_provider_into_work(
        self,
        work: Work,
        record: ProviderRecord,
        *,
        overwrite: bool = False,
        ranked_cast: bool = False,
        only_missing: bool = False,
    ) -> Work:
        """Fill/merge provider fields into an existing work — never creates rows."""

        if only_missing and overwrite:
            raise ValueError("cannot overwrite fields in a gap fill")
        self._merge_provider_record(
            work, record, overwrite=overwrite, ranked_cast=ranked_cast, only_missing=only_missing
        )
        self._add_record_identities(work, record)
        self._upsert_snapshot(work, record)
        self.sync_work_collections(work)
        self._session.flush()
        return work

    def provider_import_target(self, record: ProviderRecord) -> Work | None:
        """Resolve a remote lookup before it can modify an existing catalog entry."""
        provider_owner = self.find_work_by_provider_identity(record.provider, record.external_id, exact=True)
        code_owner = self.find_work_by_code(record.code) if record.code else None
        if provider_owner is not None and (
            (code_owner is not None and provider_owner.id != code_owner.id)
            or (
                provider_owner.primary_code
                and record.code
                and not is_format_equivalent(provider_owner.primary_code, record.code)
            )
        ):
            raise ProviderIdentityConflict("provider identity conflicts with the catalog code")
        return provider_owner or code_owner

    def can_merge_provider_record(self, work: Work, record: ProviderRecord) -> bool:
        """Guard a fixed target against code conflicts and identities owned by another work."""

        if work.primary_code and record.code and not is_format_equivalent(work.primary_code, record.code):
            return False
        provider_work = self.find_work_by_provider_identity(record.provider, record.external_id)
        if provider_work is not None and provider_work.id != work.id:
            return False
        code_work = self.find_work_by_code(record.code) if record.code else None
        return code_work is None or code_work.id == work.id

    def delete_work(self, work_id: str) -> bool:
        """Delete a work and explicitly clean dependent rows (SQLite FK cascade is off by default)."""

        work = self.get_work(work_id)
        if work is None:
            return False
        self._session.execute(update(MediaAsset).where(MediaAsset.work_id == work_id).values(work_id=None))
        for model in (
            ExternalIdentity,
            WorkActor,
            WorkMagnet,
            WorkCollection,
            SourceSnapshot,
            SwipeWorkLink,
            PanOfflineTask,
            MediaEmbyBinding,
            WorkTaxonomy,
            WorkClassification,
            CatalogWorkOrganization,
            CatalogWorkSeries,
            CatalogPersonCredit,
        ):
            self._session.execute(delete(model).where(model.work_id == work_id))
        self._session.delete(work)
        self._session.flush()
        return True

    def list_works(
        self,
        *,
        work_ids: Iterable[str] | None = None,
        collection_id: str | None = None,
        collection_kind: CollectionKind | str | None = None,
        collection_name: str | None = None,
        lean: bool = False,
        exclude_jav: bool = False,
    ) -> list[Work]:
        """List works newest-first.

        ``lean=True`` skips heavy JSON columns (plot/reviews/field_sources)
        that list/search cards never display — cuts SQLite decode cost on large catalogs.
        """

        statement = select(Work)
        if work_ids is not None:
            ids = tuple(dict.fromkeys(work_ids))
            if not ids:
                return []
            statement = statement.where(Work.id.in_(ids))
        if exclude_jav:
            statement = statement.where(
                Work.family != ContentFamily.JAV.value,
                or_(
                    Work.category != MediaCategory.JAPAN.value,
                    Work.primary_code.is_(None),
                    Work.primary_code == "",
                ),
            )
        if lean:
            statement = statement.options(
                load_only(
                    Work.id,
                    Work.title,
                    Work.original_title,
                    Work.primary_code,
                    Work.family,
                    Work.category,
                    Work.release_date,
                    Work.runtime_seconds,
                    Work.studio,
                    Work.label,
                    Work.series,
                    Work.actors,
                    Work.directors,
                    Work.tags,
                    Work.artwork,
                    Work.field_locks,
                    Work.rating_value,
                    Work.rating_max,
                    Work.rating_count,
                    Work.rating_source,
                    Work.created_at,
                    Work.updated_at,
                )
            )
        if collection_id or collection_kind or collection_name:
            statement = statement.join(WorkCollection, WorkCollection.work_id == Work.id).join(
                Collection, Collection.id == WorkCollection.collection_id
            )
            if collection_id:
                statement = statement.where(Collection.id == collection_id)
            if collection_kind is not None:
                kind = (
                    collection_kind.value
                    if isinstance(collection_kind, CollectionKind)
                    else str(collection_kind)
                )
                statement = statement.where(
                    Collection.kind.in_(
                        ("studio", "organization") if kind == "studio" else (kind,),
                    )
                )
            if collection_name:
                statement = statement.where(
                    Collection.normalized_name == normalize_collection_name(collection_name)
                )
            statement = statement.distinct()
        return list(self._session.scalars(statement.order_by(Work.created_at.desc())))

    def work_tags(self) -> list[list[str] | tuple[str, ...] | None]:
        """Every work's tag list — one column instead of full lean rows."""

        return list(self._session.scalars(select(Work.tags)))

    def sync_all_work_actors(self) -> None:
        """Reconcile ``work_actors`` for every work in two batched passes.

        Used to issue one ``work_actors`` query plus one ``actors`` lookup per work
        (~18k statements on the production catalog). Existing links and the actor
        name index are now loaded once and reused.
        """

        works = list(self._session.scalars(select(Work).options(load_only(Work.id, Work.actors))))
        if not works:
            return
        links_by_work: dict[str, dict[str, WorkActor]] = {}
        for link in self._session.scalars(select(WorkActor)):
            links_by_work.setdefault(link.work_id, {})[link.actor_id] = link
        actor_index = dict(self._session.execute(select(Actor.normalized_name, Actor.id)).tuples().all())
        for work in works:
            self._sync_work_actors(
                work,
                existing_links=links_by_work.get(work.id, {}),
                actor_index=actor_index,
            )
        self._session.flush()

    def repair_jav_actor_sources(self) -> int:
        """Rebuild JAV actor lists from the most trustworthy stored source snapshot."""

        repaired = 0
        jav_snapshots: dict[str, list[ProviderRecord]] = {}
        prioritized = tuple(_JAV_ACTOR_PROVIDER_PRIORITY)
        for snapshot in self._session.scalars(
            select(SourceSnapshot).where(SourceSnapshot.provider.in_(prioritized))
        ):
            record = ProviderRecord.model_validate(snapshot.payload)
            if not record.actors:
                continue
            jav_snapshots.setdefault(snapshot.work_id, []).append(record)
        if not jav_snapshots:
            return 0
        for work in self.list_works():
            records = jav_snapshots.get(work.id)
            if not records:
                continue
            best = min(records, key=lambda record: _JAV_ACTOR_PROVIDER_PRIORITY[record.provider])
            if _field_locked(work, "actors"):
                continue
            actors = list(best.actors)
            sources = dict(work.field_sources or {})
            changed = work.actors != actors or sources.get("actors") != best.provider
            if not changed:
                continue
            work.actors = actors
            sources["actors"] = best.provider
            work.field_sources = sources
            self._sync_work_actors(work)
            repaired += 1
        self._session.flush()
        return repaired

    def list_actor_work_relations(self, *, lean: bool = False) -> list[tuple[Actor, Work]]:
        """Actor↔work relations for catalog building.

        ``lean=True`` loads only the columns the actor cards read — the heavy JSON
        blobs (plot/reviews/field_sources) dominate the 10k-row load otherwise.
        """

        statement = (
            select(Actor, Work)
            .join(WorkActor, WorkActor.actor_id == Actor.id)
            .join(Work, Work.id == WorkActor.work_id)
            .order_by(Actor.name, WorkActor.position, Work.release_date, Work.title)
        )
        if lean:
            statement = statement.options(
                load_only(
                    Work.id,
                    Work.title,
                    Work.primary_code,
                    Work.category,
                    Work.artwork,
                    Work.field_locks,
                    Work.release_date,
                    Work.studio,
                ),
                load_only(Actor.id, Actor.name, Actor.aliases, Actor.image_url, Actor.x_handle),
            )
        return [(actor, work) for actor, work in self._session.execute(statement)]

    def subscription_credits(
        self,
        names: Mapping[str, str],
        *,
        details: bool = False,
    ) -> dict[str, list[SubscriptionCredit]]:
        """Resolve stable actor IDs first, with a name fallback for legacy subscriptions."""
        if not names:
            return {}
        profiles = resolve_person_ids(self._session, names)
        result = self._profile_subscription_credits(profiles, details=details) if profiles else {}
        names = {key: name for key, name in names.items() if key not in profiles}
        if not names:
            return result
        # A single JSON parameter keeps large selections below SQLite's bind limit.
        requested = func.json_each(
            json.dumps({key: _normalize_actor_name(name) for key, name in names.items()})
        ).table_valued("key", "value")
        by_id = select(Actor.id).where(Actor.id == requested.c.key).correlate(requested)
        by_name = select(Actor.id).where(Actor.normalized_name == requested.c.value).correlate(requested)
        resolved = (
            select(
                requested.c.key.label("actor_key"),
                func.coalesce(by_id.scalar_subquery(), by_name.scalar_subquery()).label("actor_id"),
            )
            .select_from(requested)
            .cte()
            .prefix_with("MATERIALIZED")
        )
        statement = (
            select(
                resolved.c.actor_key,
                Work.id,
                Work.release_date,
                func.json_array_length(Work.actors),
                Work.title if details else literal(""),
                Work.primary_code if details else literal(None),
            )
            .select_from(resolved)
            .join(WorkActor, WorkActor.actor_id == resolved.c.actor_id)
            .join(Work, Work.id == WorkActor.work_id)
            .where(resolved.c.actor_id.is_not(None))
        )
        if details:
            statement = statement.order_by(WorkActor.position, Work.release_date, Work.title, Work.id)
        for key in names:
            result[key] = []
        for key, work_id, released, count, title, code in self._session.execute(statement):
            result[key].append(SubscriptionCredit(work_id, released, count or 0, title, code))
        return result

    def _profile_subscription_credits(
        self,
        profiles: Mapping[str, str],
        *,
        details: bool,
    ) -> dict[str, list[SubscriptionCredit]]:
        """Use the profile's full family and manual exclusions, even before the card index refreshes."""
        links = self._session.execute(
            text("""
            WITH RECURSIVE family(actor_key, person_id) AS (
                SELECT key, value FROM json_each(:profiles)
                UNION
                SELECT f.actor_key, p.id FROM family f JOIN catalog_people p ON p.merged_into=f.person_id
            ), credits(actor_key, work_id) AS (
                SELECT f.actor_key, c.work_id FROM family f
                JOIN catalog_person_credits c ON c.person_id=f.person_id AND c.role='actor'
                UNION
                SELECT f.actor_key, a.work_id FROM family f
                JOIN work_actors a ON a.actor_id=f.person_id
                UNION
                SELECT f.actor_key, w.value FROM family f JOIN catalog_people p ON p.id=f.person_id
                JOIN json_each(coalesce(json_extract(p.edits,'$.work_ids'),
                                        json_extract(p.document,'$.work_ids'))) w
                UNION
                SELECT f.actor_key, x.work_id FROM family f
                JOIN catalog_filmography_sources s ON s.person_id=f.person_id
                JOIN json_each(s.entries) e
                JOIN external_identities x ON x.provider=s.provider AND x.kind='provider_id'
                    AND x.value=json_extract(e.value,'$.native_work_id')
                WHERE json_extract(e.value,'$.monitor')=1
                    AND EXISTS (SELECT 1 FROM json_each(e.value,'$.roles') r WHERE r.value='actor')
            )
            SELECT actor_key, work_id FROM credits
            EXCEPT
            SELECT f.actor_key, w.value FROM family f JOIN catalog_people p ON p.id=f.person_id
            JOIN json_each(coalesce(json_extract(p.edits,'$.excluded_work_ids'),
                                    json_extract(p.document,'$.excluded_work_ids'))) w
        """),
            {"profiles": json.dumps(dict(profiles))},
        )
        owners: dict[str, list[str]] = {}
        for key, work_id in links:
            owners.setdefault(work_id, []).append(key)
        result: dict[str, list[SubscriptionCredit]] = {key: [] for key in profiles}
        if not owners:
            return result
        ids = func.json_each(json.dumps(list(owners))).table_valued("value")
        statement = select(
            Work.id,
            Work.release_date,
            func.json_array_length(Work.actors),
            Work.title if details else literal(""),
            Work.primary_code if details else literal(None),
        ).where(Work.id.in_(select(ids.c.value)))
        if details:
            statement = statement.order_by(Work.release_date, Work.title, Work.id)
        for work_id, released, count, title, code in self._session.execute(statement):
            for key in owners[work_id]:
                result[key].append(SubscriptionCredit(work_id, released, count or 0, title, code))
        return result

    def release_dates_for_actor(self, *, name: str, actor_id: str | None = None) -> list[date | None]:
        key = actor_id or ""
        return [item.release_date for item in self.subscription_credits({key: name}).get(key, ())]

    def actors_for_work(self, work_id: str) -> list[Actor]:
        statement = (
            select(Actor)
            .join(WorkActor, WorkActor.actor_id == Actor.id)
            .where(WorkActor.work_id == work_id)
            .order_by(WorkActor.position)
        )
        return list(self._session.scalars(statement))

    def works_for_actor(
        self,
        *,
        actor_id: str | None = None,
        name: str | None = None,
    ) -> list[Work]:
        """Works linked to an actor (by id and/or display name), newest release first."""

        if not actor_id and not (name and name.strip()):
            return []
        conditions = []
        if actor_id:
            conditions.append(Actor.id == actor_id)
        if name and name.strip():
            conditions.append(Actor.name == name.strip())
        statement = (
            select(Work)
            .join(WorkActor, WorkActor.work_id == Work.id)
            .join(Actor, Actor.id == WorkActor.actor_id)
            .where(or_(*conditions))
            .order_by(Work.release_date.desc(), Work.created_at.desc(), Work.title)
        )
        return list(self._session.scalars(statement))

    def work_ids_with_local_media(self, work_ids: Iterable[str] | None = None) -> set[str]:
        statement = (
            select(MediaAsset.work_id)
            .where(
                MediaAsset.visible,
                MediaAsset.work_id.is_not(None),
            )
            .distinct()
        )
        if work_ids is not None:
            ids = set(work_ids)
            if not ids:
                return set()
            statement = statement.where(MediaAsset.work_id.in_(ids))
        return {item for item in self._session.scalars(statement) if item}

    def playback_files(self, work_id: str) -> list[LocalMediaFile]:
        """Detach the path snapshot before scanning directories in the playback worker."""
        rows = self._session.execute(
            select(MediaAsset.id, MediaAsset.path, Library.root_path)
            .join(Library, Library.id == MediaAsset.library_id)
            .where(MediaAsset.work_id == work_id, MediaAsset.visible)
            .order_by(MediaAsset.path)
        )
        return [LocalMediaFile(identity, path, root) for identity, path, root in rows]

    def list_assets_for_work(self, work_id: str, *, include_ignored: bool = False) -> list[MediaAsset]:
        statement = select(MediaAsset).where(MediaAsset.work_id == work_id)
        if not include_ignored:
            statement = statement.where(MediaAsset.visible)
        return list(self._session.scalars(statement.order_by(MediaAsset.path)))

    def ignore_asset(self, asset_id: str, reason: str = "user-skipped") -> MediaAsset:
        asset = self.get_asset(asset_id)
        if asset is None:
            raise LookupError(f"asset {asset_id} not found")
        asset.state = AssetState.IGNORED.value
        asset.error = reason
        self._session.flush()
        return asset

    def top_pending_candidate(self, asset_id: str) -> MatchCandidateRow | None:
        return next(
            (item for item in self.list_candidates(asset_id) if item.state == CandidateState.PENDING.value),
            None,
        )

    def update_work_fields(
        self,
        work: Work,
        *,
        title: str | None = None,
        actors: list[str] | None = None,
        studio: str | None = None,
        series: str | None = None,
        tags: list[str] | None = None,
        plot: str | None = None,
        runtime_seconds: int | None = None,
        release_date: date | None = None,
        only_missing: bool = False,
        lock_edited: bool = True,
    ) -> Work:
        """Apply manual Work edits without mutating SourceSnapshot rows."""

        sources = dict(work.field_sources or {})
        locks = list(work.field_locks or [])
        if runtime_seconds is not None and (type(runtime_seconds) is not int or runtime_seconds <= 0):
            raise ValueError("runtime_seconds must be a positive integer in seconds")
        if only_missing:
            title = title if not work.title and "title" not in locks else None
            actors = actors if not work.actors and "actors" not in locks else None
            studio = studio if not work.studio and "studio" not in locks else None
            series = series if not work.series and "series" not in locks else None
            tags = tags if not work.tags and "tags" not in locks else None
            plot = plot if not work.plot and "plot" not in locks else None
            if work.runtime_seconds or "runtime_seconds" in locks:
                runtime_seconds = None
            if work.release_date is not None or "release_date" in locks:
                release_date = None
        if title is not None:
            work.title = title.strip()
            sources["title"] = "manual"
            if lock_edited and "title" not in locks:
                locks.append("title")
        if actors is not None:
            cleaned = [item.strip() for item in actors if item.strip()]
            current_named = _named_actor_list(work.actors)
            if _reject_actor_wipe(current_named, cleaned):
                raise ValueError("refusing to clear named actors to an empty cast")
            work.actors = cleaned
            sources["actors"] = "manual"
            if lock_edited and "actors" not in locks:
                locks.append("actors")
            self._sync_work_actors(work)
        if studio is not None:
            work.studio = studio.strip() or None
            sources["studio"] = "manual"
            if lock_edited and "studio" not in locks:
                locks.append("studio")
        if series is not None:
            work.series = series.strip() or None
            sources["series"] = "manual"
            if lock_edited and "series" not in locks:
                locks.append("series")
        if tags is not None:
            cleaned = [item.strip() for item in tags if item.strip()]
            work.tags = cleaned
            sources["tags"] = "manual"
            if lock_edited and "tags" not in locks:
                locks.append("tags")
        if plot is not None:
            work.plot = plot.strip() or None
            sources["plot"] = "manual"
            if lock_edited and "plot" not in locks:
                locks.append("plot")
        if runtime_seconds is not None:
            work.runtime_seconds = runtime_seconds
            sources["runtime_seconds"] = "manual"
            if lock_edited and "runtime_seconds" not in locks:
                locks.append("runtime_seconds")
        if release_date is not None:
            work.release_date = release_date
            sources["release_date"] = "manual"
            if lock_edited and "release_date" not in locks:
                locks.append("release_date")
        work.field_sources = sources
        work.field_locks = locks
        self.sync_work_collections(work)
        self._session.flush()
        return work

    def set_field_locks(self, work: Work, locks: list[str]) -> Work:
        cleaned = sorted({field for field in locks if field in LOCKABLE_WORK_FIELDS})
        work.field_locks = cleaned
        self._session.flush()
        return work

    def prefer_work_poster(self, work: Work, *, artwork_index: int, artwork_root: Path) -> Work:
        if artwork_index < 0 or artwork_index >= len(work.artwork):
            raise ValueError("artwork index out of range")
        selected = dict(work.artwork[artwork_index])
        local_path = selected.get("local_path")
        source = Path(str(local_path)) if isinstance(local_path, str) else None
        if source is None or not source.is_file():
            raise ValueError("selected artwork has no cached local file")
        # Samples and older cached artwork may live outside the canonical directory.
        work_root = artwork_root / work.id
        suffix = source.suffix if source.suffix else ".jpg"
        target = work_root / f"poster{suffix}"
        if target.is_symlink():
            raise ValueError("preferred poster target cannot be a symlink")
        if source.resolve() != target.resolve():
            work_root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=work_root, prefix=".poster-", delete=False) as stream:
                temporary = Path(stream.name)
            try:
                shutil.copy2(source, temporary)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        selected["local_path"] = str(target)
        for stale in work_root.glob("poster.*"):
            if stale != target:
                stale.unlink(missing_ok=True)
        for stale_thumb in work_root.glob("thumb.*"):
            stale_thumb.unlink(missing_ok=True)
        selected["kind"] = "poster"
        selected["preferred"] = True
        updated: list[dict[str, object]] = [selected]
        for index, item in enumerate(work.artwork):
            if index == artwork_index:
                continue
            value = dict(item)
            value.pop("preferred", None)
            updated.append(value)
        work.artwork = updated
        self._session.flush()
        return work

    def first_asset_for_work(self, work_id: str) -> MediaAsset | None:
        return self._session.scalar(
            select(MediaAsset)
            .where(MediaAsset.work_id == work_id, MediaAsset.visible)
            .order_by(MediaAsset.created_at)
            .limit(1)
        )

    def get_work(self, work_id: str) -> Work | None:
        return self._session.get(Work, work_id)

    def find_work_by_code(self, code: str) -> Work | None:
        identity = self._session.scalar(
            select(ExternalIdentity).where(
                ExternalIdentity.provider == "global",
                ExternalIdentity.kind == IdentityKind.CODE.value,
                ExternalIdentity.normalized_value == normalize_identity_value(code),
            )
        )
        if identity is not None:
            return self.get_work(identity.work_id)
        return self._session.scalar(
            select(Work).where(Work.primary_code == code).order_by(Work.created_at).limit(1)
        )

    def find_work_by_provider_identity(
        self,
        provider: str,
        value: str,
        *,
        exact: bool = False,
    ) -> Work | None:
        normalized = normalize_identity_value(value)
        identity = self._session.scalar(
            select(ExternalIdentity).where(
                ExternalIdentity.provider == provider,
                ExternalIdentity.kind == IdentityKind.PROVIDER_ID.value,
                ExternalIdentity.normalized_value == normalized,
            )
        )
        if identity is None and not exact:
            identity = self._session.scalar(
                select(ExternalIdentity).where(
                    ExternalIdentity.provider == provider,
                    ExternalIdentity.normalized_value == normalized,
                )
            )
        if identity is None:
            return None
        return self.get_work(identity.work_id)

    def find_works_by_codes(self, codes: Iterable[str], *, lean: bool = False) -> dict[str, Work]:
        """Batch the same global-identity-first lookup as find_work_by_code."""

        requested = tuple(dict.fromkeys(codes))
        if not requested:
            return {}
        normalized = {code: normalize_identity_value(code) for code in requested}
        statement = (
            select(ExternalIdentity.normalized_value, Work)
            .join(Work, Work.id == ExternalIdentity.work_id)
            .where(
                ExternalIdentity.provider == "global",
                ExternalIdentity.kind == IdentityKind.CODE.value,
                ExternalIdentity.normalized_value.in_(set(normalized.values())),
            )
        )
        card_fields = (Work.id, Work.primary_code, Work.artwork, Work.field_locks)
        if lean:
            statement = statement.options(load_only(*card_fields))
        identities = {key: work for key, work in self._session.execute(statement)}
        found = {code: identities[key] for code, key in normalized.items() if key in identities}
        missing = [code for code in requested if code not in found]
        if missing:
            fallback = select(Work).where(Work.primary_code.in_(missing)).order_by(Work.created_at)
            if lean:
                fallback = fallback.options(load_only(*card_fields))
            for work in self._session.scalars(fallback):
                if work.primary_code is not None:
                    found.setdefault(work.primary_code, work)
        return found

    def list_work_magnets(self, work_id: str) -> list[WorkMagnet]:
        return list(
            self._session.scalars(
                select(WorkMagnet).where(WorkMagnet.work_id == work_id).order_by(WorkMagnet.created_at.desc())
            )
        )

    def save_work_magnets(
        self,
        work: Work,
        magnets: list[dict[str, object]],
        *,
        provider: str,
    ) -> tuple[int, int]:
        """Keep the first valid entry per work and hash. Returns (created, skipped)."""

        created = 0
        seen: set[str] | None = None
        for item in magnets:
            uri = item.get("uri")
            info_hash = item.get("info_hash")
            if not isinstance(uri, str) or not isinstance(info_hash, str):
                continue
            digest = info_hash.strip().upper()
            if seen is None:
                # Read the work's covering index once, before any inserts can autoflush.
                seen = set(
                    self._session.scalars(select(WorkMagnet.info_hash).where(WorkMagnet.work_id == work.id))
                )
            if digest in seen:
                continue
            seen.add(digest)
            name = item.get("name")
            size = item.get("size_bytes")
            files = item.get("files_count")
            self._session.add(
                WorkMagnet(
                    work_id=work.id,
                    provider=str(item.get("provider") or provider),
                    info_hash=digest,
                    uri=uri.strip(),
                    name=name if isinstance(name, str) else None,
                    size_bytes=int(size) if isinstance(size, int) else None,
                    has_subtitle=bool(item.get("has_subtitle")),
                    hd=bool(item.get("hd")),
                    files_count=int(files) if isinstance(files, int) else None,
                )
            )
            created += 1
        if created:
            work.updated_at = utc_now()
        self._session.flush()
        return created, len(magnets) - created

    def delete_work_magnet(self, work_id: str, magnet_id: str) -> bool:
        row = self._session.get(WorkMagnet, magnet_id)
        if row is None or row.work_id != work_id:
            return False
        self._session.delete(row)
        self._session.flush()
        return True

    def create_pan_offline_task(
        self,
        *,
        work_id: str,
        info_hash: str,
        directory_id: str,
        url: str | None = None,
        magnet_id: str | None = None,
        remote_name: str | None = None,
        status: str = "running",
        progress: float = 0.0,
        backend: str | None = None,
        remote_task_id: str | None = None,
        recovery_json: dict[str, object] | None = None,
    ) -> PanOfflineTask:
        row = PanOfflineTask(
            work_id=work_id,
            magnet_id=magnet_id,
            info_hash=info_hash.strip().upper(),
            url=url,
            directory_id=directory_id,
            status=status,
            progress=progress,
            remote_name=remote_name,
            backend=backend,
            remote_task_id=remote_task_id,
            recovery_json=recovery_json,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def get_pan_offline_task(self, task_id: str) -> PanOfflineTask | None:
        return self._session.get(PanOfflineTask, task_id)

    def list_pan_offline_tasks(
        self,
        *,
        work_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[PanOfflineTask]:
        stmt = select(PanOfflineTask).order_by(PanOfflineTask.created_at.desc()).limit(limit)
        if work_id is not None:
            stmt = stmt.where(PanOfflineTask.work_id == work_id)
        if status is not None:
            stmt = stmt.where(PanOfflineTask.status == status)
        return list(self._session.scalars(stmt))

    def list_running_pan_offline_tasks(
        self, *, backend: str | None = None, include_existing_results: bool = False
    ) -> list[PanOfflineTask]:
        """Running rows, optionally including accepted duplicates awaiting their files."""

        pending = PanOfflineTask.status == "running"
        if include_existing_results:
            pending = pending | (
                (PanOfflineTask.status == "done")
                & PanOfflineTask.recovery_json["existing_result_pending"].as_boolean().is_(True)
            )
        stmt = select(PanOfflineTask).where(pending)
        if backend == "openlist":
            stmt = stmt.where(PanOfflineTask.backend == "openlist")
        elif backend is not None:
            stmt = stmt.where(or_(PanOfflineTask.backend.is_(None), PanOfflineTask.backend != "openlist"))
        return list(self._session.scalars(stmt))

    def find_pan_offline_by_hash(self, work_id: str, info_hash: str) -> PanOfflineTask | None:
        digest = info_hash.strip().upper()
        return self._session.scalar(
            select(PanOfflineTask).where(
                PanOfflineTask.work_id == work_id,
                PanOfflineTask.info_hash == digest,
            )
        )

    def find_retained_pan_offline_task(self, work_id: str) -> PanOfflineTask | None:
        """Find the work's in-progress or completed download for automatic selection."""
        return self._session.scalar(
            select(PanOfflineTask)
            .where(
                PanOfflineTask.work_id == work_id,
                PanOfflineTask.status.in_(("running", "done", "completed")),
            )
            .order_by((PanOfflineTask.status == "running").desc(), PanOfflineTask.created_at.desc())
            .limit(1)
        )

    def openlist_export_candidates(self, path: str) -> list[str]:
        """STRM locations for tasks whose confirmed remote result could contain a file."""

        parts = path.strip("/").split("/")
        parents = ["/" + "/".join(parts[:end]) for end in range(1, len(parts) + 1)]
        stmt = (
            select(PanOfflineTask.strm_path)
            .where(
                PanOfflineTask.backend == "openlist",
                PanOfflineTask.status.in_(("done", "completed")),
                PanOfflineTask.remote_path.in_(parents),
                PanOfflineTask.strm_path.is_not(None),
            )
            .distinct()
        )
        return [value for value in self._session.scalars(stmt) if value]

    def find_pan_offline_task_by_info_hash(self, info_hash: str) -> PanOfflineTask | None:
        """Any work's offline task for this btih (prefer running, then done/completed)."""

        digest = info_hash.strip().upper()
        rows = list(
            self._session.scalars(
                select(PanOfflineTask)
                .where(PanOfflineTask.info_hash == digest)
                .order_by(PanOfflineTask.updated_at.desc())
                .limit(20)
            )
        )
        if not rows:
            return None
        for status in ("running", "done", "completed"):
            for row in rows:
                if row.status == status:
                    return row
        return rows[0]

    def find_work_magnet_by_info_hash(self, info_hash: str) -> WorkMagnet | None:
        digest = info_hash.strip().upper()
        return self._session.scalar(
            select(WorkMagnet)
            .where(WorkMagnet.info_hash == digest)
            .order_by(WorkMagnet.created_at.desc())
            .limit(1)
        )

    def update_pan_offline_task(
        self,
        task: PanOfflineTask,
        *,
        status: str | None = None,
        progress: float | None = None,
        file_id: str | None = None,
        remote_name: str | None = None,
        remote_path: str | None = None,
        strm_path: str | None = None,
        error: str | EllipsisType | None = ...,
        remote_task_id: str | EllipsisType | None = ...,
        info_hash: str | None = None,
        url: str | None = None,
        magnet_id: str | None = None,
        recovery_json: dict[str, object] | EllipsisType | None = ...,
    ) -> PanOfflineTask:
        if status is not None:
            task.status = status
        if progress is not None:
            task.progress = progress
        if file_id is not None:
            task.file_id = file_id
        if remote_name is not None:
            task.remote_name = remote_name
        if remote_path is not None:
            task.remote_path = remote_path
        if strm_path is not None:
            task.strm_path = strm_path
        if error is not ...:
            task.error = error
        if remote_task_id is not ...:
            task.remote_task_id = remote_task_id
        if info_hash is not None:
            task.info_hash = info_hash.strip().upper()
        if url is not None:
            task.url = url
        if magnet_id is not None:
            task.magnet_id = magnet_id
        if recovery_json is not ...:
            task.recovery_json = recovery_json
        task.updated_at = utc_now()
        self._session.flush()
        return task

    def rebase_pan_offline_strm_paths(self, moves: dict[str, str]) -> int:
        """Point ``strm_path`` of finished offline rows at migrated export folders.

        ``moves`` maps an old export directory to its new location.
        """

        if not moves:
            return 0
        changed = 0
        rows = self._session.scalars(select(PanOfflineTask).where(PanOfflineTask.strm_path.is_not(None)))
        for row in rows:
            current = row.strm_path or ""
            parent = str(Path(current).parent)
            target = moves.get(parent)
            if target is None:
                continue
            row.strm_path = str(Path(target) / Path(current).name)
            changed += 1
        if changed:
            self._session.flush()
        return changed

    def attach_asset_to_work(self, asset: MediaAsset, work: Work) -> None:
        asset.work_id = work.id
        asset.state = AssetState.IDENTIFIED.value
        asset.error = None
        self._merge_filename_tags(work, (asset.path,))
        self._session.flush()

    def _merge_filename_tags(self, work: Work, paths: Iterable[str]) -> None:
        if _field_locked(work, "tags"):
            return
        markers = {tag for path in paths for tag in filename_tags(path)}
        if not markers:
            return
        current = list(work.tags or [])
        known = {tag_id(tag) or tag.casefold() for tag in current}
        for tag in sorted(markers):
            key = tag_id(tag) or tag.casefold()
            if key not in known:
                current.append(canonicalize_tag(tag) or tag)
                known.add(key)
        if current != list(work.tags or []):
            work.tags = current

    def identities_for_work(self, work_id: str) -> list[ExternalIdentity]:
        return list(
            self._session.scalars(select(ExternalIdentity).where(ExternalIdentity.work_id == work_id))
        )

    def update_artwork_local_paths(self, work: Work, local_paths: dict[str, str]) -> None:
        updated: list[dict[str, object]] = []
        for item in work.artwork:
            value = dict(item)
            url = value.get("url")
            if isinstance(url, str) and url in local_paths:
                value["local_path"] = local_paths[url]
            updated.append(value)
        work.artwork = updated
        self._session.flush()

    def set_generated_artwork(
        self,
        work: Work,
        *,
        asset_id: str,
        fanart_path: str,
        poster_path: str,
        timestamp_seconds: float,
    ) -> None:
        """Attach asset-derived artwork without mixing it with provider snapshots."""

        retained = [
            dict(item)
            for item in work.artwork
            if not (item.get("source") == "local-screenshot" and item.get("asset_id") == asset_id)
        ]
        generated = [
            {
                "kind": kind,
                "local_path": path,
                "source": "local-screenshot",
                "asset_id": asset_id,
                "timestamp_seconds": timestamp_seconds,
            }
            for kind, path in (("fanart", fanart_path), ("poster", poster_path))
        ]
        work.artwork = [*generated, *retained]
        self._session.flush()

    def set_sample_frames(
        self,
        work: Work,
        *,
        samples: list[dict[str, object]],
        replace_local: bool = False,
    ) -> None:
        """Register sample stills (provider URLs or local ffmpeg) under work.artwork."""

        if replace_local:
            retained = [
                dict(item)
                for item in work.artwork
                if not (
                    str(item.get("kind", "")).casefold() == "sample"
                    and str(item.get("source", "")).startswith("local-")
                )
            ]
            work.artwork = [*retained, *[dict(item) for item in samples]]
            self._session.flush()
            return

        retained = [dict(item) for item in work.artwork]
        existing_urls = {str(item.get("url")) for item in retained if isinstance(item.get("url"), str)}
        existing_paths = {
            str(item.get("local_path")) for item in retained if isinstance(item.get("local_path"), str)
        }
        merged = list(retained)
        for sample in samples:
            url = sample.get("url")
            path_value = sample.get("local_path")
            if isinstance(url, str) and url in existing_urls:
                continue
            if isinstance(path_value, str) and path_value in existing_paths:
                continue
            merged.append(dict(sample))
        work.artwork = merged
        self._session.flush()

    def apply_title_translation(
        self,
        work: Work,
        *,
        source: str,
        translated: str,
        provider: str,
    ) -> None:
        if _field_locked(work, "title"):
            return
        sources = dict(work.field_sources or {})
        if work.original_title is None and not _field_locked(work, "original_title"):
            work.original_title = source
            sources["original_title"] = sources.get("title", "unknown")
        work.title = translated
        sources["title"] = f"translation:{provider}"
        work.field_sources = sources
        self._session.flush()

    def apply_plot_translation(
        self,
        work: Work,
        *,
        source: str,
        translated: str,
        provider: str,
    ) -> None:
        if _field_locked(work, "plot"):
            return
        sources = dict(work.field_sources or {})
        if work.original_plot is None and not _field_locked(work, "original_plot"):
            work.original_plot = source
            sources["original_plot"] = sources.get("plot", "unknown")
        work.plot = translated
        sources["plot"] = f"translation:{provider}"
        work.field_sources = sources
        self._session.flush()

    def get_actor(self, actor_id: str) -> Actor | None:
        return self._session.get(Actor, actor_id)

    def update_actor_x_handle(self, actor: Actor, x_handle: str | None) -> Actor:
        from ..services.x_handle import sanitize_stored_x_handle

        # Callers must verify before persist; sanitize drops demo/invalid leftovers.
        actor.x_handle = sanitize_stored_x_handle(x_handle)
        self._session.flush()
        return actor

    def work_has_external_identity(self, work_id: str, *, remote_only: bool = True) -> bool:
        statement = select(ExternalIdentity.id).where(ExternalIdentity.work_id == work_id)
        if remote_only:
            statement = statement.where(
                ExternalIdentity.provider.notin_(("global", "local-path", "nfo-import"))
            )
        return self._session.scalar(statement.limit(1)) is not None

    def _work_has_verified_evidence(self, work_id: str) -> bool:
        remote_snapshot = self._session.scalar(
            select(SourceSnapshot.id)
            .where(
                SourceSnapshot.work_id == work_id,
                SourceSnapshot.provider != "local-path",
            )
            .limit(1)
        )
        if remote_snapshot is not None:
            return True
        accepted_candidate = self._session.scalar(
            select(MatchCandidateRow.id)
            .join(MediaAsset, MatchCandidateRow.asset_id == MediaAsset.id)
            .where(
                MediaAsset.work_id == work_id,
                MatchCandidateRow.provider != "local-path",
                MatchCandidateRow.state == CandidateState.ACCEPTED.value,
            )
            .limit(1)
        )
        return accepted_candidate is not None

    def work_has_verified_evidence(self, work_id: str) -> bool:
        """Return whether a work has accepted metadata from a non-local source."""

        return self._work_has_verified_evidence(work_id)

    def _resolve_existing_work(self, record: ProviderRecord) -> Work | None:
        checks = [(record.provider, IdentityKind.PROVIDER_ID, record.external_id)]
        if record.code:
            checks.append(("global", IdentityKind.CODE, record.code))
        for provider, kind, value in checks:
            normalized = normalize_identity_value(value)
            identity = self._session.scalar(
                select(ExternalIdentity).where(
                    ExternalIdentity.provider == provider,
                    ExternalIdentity.kind == kind.value,
                    ExternalIdentity.normalized_value == normalized,
                )
            )
            if identity is not None:
                return self.get_work(identity.work_id)
        return None

    def _create_work(self, record: ProviderRecord) -> Work:
        category = record.category
        if category is MediaCategory.OTHER:
            category = category_for_family(record.family)
        work = Work(
            title=record.title,
            original_title=record.original_title,
            primary_code=record.code,
            family=record.family.value,
            category=category.value,
            release_date=record.release_date,
            runtime_seconds=record.runtime_seconds,
            studio=record.studio,
            label=record.label,
            series=record.series,
            plot=record.plot,
            actors=list(record.actors),
            directors=list(record.directors),
            tags=list(record.tags),
            artwork=[item.model_dump(mode="json") for item in record.artwork],
            field_sources=_record_field_sources(record),
        )
        self._session.add(work)
        self._session.flush()
        self._sync_work_actors(work, existing_links={})
        self.sync_work_collections(work)
        return work

    def _merge_local_record(self, work: Work, record: ProviderRecord) -> None:
        # A code-less work must never retain a legacy JAV classification that
        # came only from its library or directory name.  Verified descriptive
        # fields remain intact; only the inferred family/category are repaired.
        if work.primary_code is None:
            work.family = record.family.value
            work.category = record.category.value
        if record.category is not MediaCategory.OTHER:
            work.category = record.category.value
        if work.family == "unknown" and record.family.value != "unknown":
            work.family = record.family.value
        if not work.actors and record.actors and not _field_locked(work, "actors"):
            work.actors = list(record.actors)
        if work.studio is None and record.studio and not _field_locked(work, "studio"):
            work.studio = record.studio
        if work.series is None and record.series and not _field_locked(work, "series"):
            work.series = record.series
        if not work.tags and record.tags and not _field_locked(work, "tags"):
            work.tags = list(record.tags)
        self._sync_work_actors(work)

    def _replace_local_record(self, work: Work, record: ProviderRecord) -> None:
        sources = dict(work.field_sources or {})
        incoming = _record_field_sources(record)
        if not _field_locked(work, "title"):
            work.title = record.title
            sources["title"] = incoming.get("title", record.provider)
        if not _field_locked(work, "original_title"):
            work.original_title = record.original_title
            if record.original_title:
                sources["original_title"] = incoming.get("original_title", record.provider)
        work.primary_code = record.code
        work.family = record.family.value
        work.category = record.category.value
        if not _field_locked(work, "release_date"):
            work.release_date = record.release_date
            if record.release_date:
                sources["release_date"] = incoming.get("release_date", record.provider)
        if not _field_locked(work, "runtime_seconds"):
            work.runtime_seconds = record.runtime_seconds
            if record.runtime_seconds:
                sources["runtime_seconds"] = incoming.get("runtime_seconds", record.provider)
        if not _field_locked(work, "studio"):
            work.studio = record.studio
            if record.studio:
                sources["studio"] = incoming.get("studio", record.provider)
        if not _field_locked(work, "label"):
            work.label = record.label
            if record.label:
                sources["label"] = incoming.get("label", record.provider)
        if not _field_locked(work, "series"):
            work.series = record.series
            if record.series:
                sources["series"] = incoming.get("series", record.provider)
        if not _field_locked(work, "plot") and record.plot:
            _merge_plot_fields(
                work,
                record.plot,
                provider=incoming.get("plot", record.provider),
                sources=sources,
                overwrite=True,
            )
        if not _field_locked(work, "actors"):
            current_named = _named_actor_list(work.actors)
            incoming_named = _named_actor_list(record.actors)
            if _reject_actor_wipe(current_named, incoming_named):
                # Forced replace with absent/empty cast must not wipe curation.
                pass
            else:
                work.actors = list(incoming_named)
                if incoming_named:
                    sources["actors"] = incoming.get("actors", record.provider)
        work.directors = list(record.directors)
        if not _field_locked(work, "tags"):
            work.tags = list(record.tags)
            if record.tags:
                sources["tags"] = incoming.get("tags", record.provider)
        if record.artwork and not work.artwork:
            work.artwork = [item.model_dump(mode="json") for item in record.artwork]
        work.field_sources = sources
        self._sync_work_actors(work)

    def _merge_provider_record(
        self,
        work: Work,
        record: ProviderRecord,
        *,
        overwrite: bool = True,
        ranked_cast: bool = False,
        only_missing: bool = False,
    ) -> None:
        sources = dict(work.field_sources or {})
        missing = provider_fill_plan(work, record).fields if only_missing else frozenset()

        def can_write(field: str, default: bool = True) -> bool:
            return field in missing if only_missing else default and not _field_locked(work, field)

        if can_write("title", overwrite or not work.title):
            work.title = record.title
            sources["title"] = record.provider
        if record.original_title and can_write("original_title", overwrite or not work.original_title):
            work.original_title = record.original_title
            sources["original_title"] = record.provider
        if not only_missing and record.code and (overwrite or not work.primary_code):
            work.primary_code = record.code
            sources["primary_code"] = record.provider
        if not only_missing and record.family.value != "unknown" and (overwrite or work.family == "unknown"):
            work.family = record.family.value
            sources["family"] = record.provider
        category = record.category
        if category is MediaCategory.OTHER:
            category = category_for_family(record.family)
        if (
            not only_missing
            and category is not MediaCategory.OTHER
            and (overwrite or work.category == MediaCategory.OTHER.value)
        ):
            work.category = category.value
            sources["category"] = record.provider
        if record.release_date and can_write("release_date", overwrite or work.release_date is None):
            work.release_date = record.release_date
            sources["release_date"] = record.provider
        if record.runtime_seconds and can_write("runtime_seconds", overwrite or work.runtime_seconds is None):
            work.runtime_seconds = record.runtime_seconds
            sources["runtime_seconds"] = record.provider
        if record.studio and can_write("studio", overwrite or not work.studio):
            work.studio = record.studio
            sources["studio"] = record.provider
        if record.label and can_write("label", overwrite or not work.label):
            work.label = record.label
            sources["label"] = record.provider
        if record.series and can_write("series", overwrite or not work.series):
            work.series = record.series
            sources["series"] = record.provider
        if only_missing:
            synopsis = (record.plot or "").strip()
            if synopsis and "plot" in missing:
                work.plot = synopsis
                sources["plot"] = record.provider
            if (
                synopsis
                and "original_plot" in missing
                and (record.language == "ja" or _looks_japanese(synopsis))
            ):
                work.original_plot = synopsis
                sources["original_plot"] = record.provider
        elif record.plot and can_write("plot"):
            _merge_plot_fields(
                work,
                record.plot,
                provider=record.provider,
                sources=sources,
                overwrite=overwrite,
            )

        if can_write("actors"):
            current_named = _named_actor_list(work.actors)
            incoming_named = _named_actor_list(record.actors)
            actor_source = str(sources.get("actors", ""))
            # Absent / blank cast is not evidence — never wipe named or manual credits.
            if ranked_cast or only_missing:
                if incoming_named and (overwrite or not current_named):
                    work.actors = merge_actor_names([], incoming_named, replace=True)
                    sources["actors"] = record.provider
            elif _reject_actor_wipe(current_named, incoming_named):
                pass
            elif incoming_named:
                incoming_priority = _JAV_ACTOR_PROVIDER_PRIORITY.get(record.provider)
                current_priority = _JAV_ACTOR_PROVIDER_PRIORITY.get(actor_source)
                if actor_source == "manual" and not overwrite:
                    work.actors = merge_actor_names(work.actors, incoming_named, replace=False)
                elif incoming_priority is None:
                    # Alias-aware (javinizer-go actress_merger): "Mio Ishikawa" and
                    # "石川澪" from different sources are one performer.
                    work.actors = merge_actor_names(work.actors, incoming_named, replace=overwrite)
                    if overwrite or sources.get("actors") in {None, "", "local-path", "local-manual"}:
                        sources["actors"] = record.provider
                elif current_priority is None or incoming_priority < current_priority:
                    work.actors = merge_actor_names([], incoming_named, replace=True)
                    sources["actors"] = record.provider
                elif incoming_priority == current_priority:
                    work.actors = merge_actor_names([], incoming_named, replace=True)
        if record.directors and (not only_missing or "directors" in missing):
            work.directors = _merge_unique(work.directors, record.directors, replace=overwrite)
            if only_missing:
                sources["directors"] = record.provider
        if record.tags and can_write("tags"):
            work.tags = _merge_unique(work.tags, record.tags, replace=overwrite)
            if only_missing or overwrite or "tags" not in sources:
                sources["tags"] = record.provider
            if overwrite:
                self._merge_filename_tags(work, (asset.path for asset in self.list_assets_for_work(work.id)))
        if record.artwork and can_write("artwork") and not work.artwork_locked:
            if fill_missing_cover(work, record):
                if only_missing:
                    sources["artwork"] = record.provider
            elif not only_missing:
                samples = tuple(item for item in record.artwork if item.kind == "sample")
                if samples:
                    work.artwork = _merge_artwork(
                        work.artwork,
                        record.model_copy(update={"artwork": samples}),
                        replace=False,
                    )
        if not only_missing and record.rating is not None and (overwrite or work.rating_value is None):
            work.rating_value = float(record.rating)
            work.rating_max = float(record.rating_max) if record.rating_max is not None else None
            work.rating_count = int(record.rating_count) if record.rating_count is not None else None
            work.rating_source = record.provider
            sources["rating"] = record.provider
        if not only_missing and record.reviews:
            work.reviews = _merge_reviews(list(work.reviews or []), record.reviews, replace=overwrite)
            if overwrite or "reviews" not in sources:
                sources["reviews"] = record.provider
        work.field_sources = sources
        self._sync_work_actors(work)

    def _sync_work_actors(
        self,
        work: Work,
        *,
        existing_links: dict[str, WorkActor] | None = None,
        actor_index: dict[str, str] | None = None,
    ) -> None:
        """Reconcile one work's actor links.

        ``existing_links`` / ``actor_index`` let bulk callers pass pre-loaded maps so
        this stays query-free inside full-catalog loops.
        """

        if existing_links is None:
            existing_links = {
                link.actor_id: link
                for link in self._session.scalars(select(WorkActor).where(WorkActor.work_id == work.id))
            }
        # Multiple spellings in one source may map to the same unique link.
        # Keep its first billing position without rewriting the source credits.
        cast: dict[str, tuple[int, str]] = {}
        for position, raw_name in enumerate(work.actors):
            name = raw_name.strip()
            normalized = _normalize_actor_name(name)
            if normalized:
                cast.setdefault(normalized, (position, name))
        if actor_index is None:
            actor_index = {}
            for keys in batched(cast, 500):
                actors = select(Actor.normalized_name, Actor.id).where(Actor.normalized_name.in_(keys))
                actor_index.update(self._session.execute(actors).tuples().all())
        desired_ids: set[str] = set()
        for normalized, (position, name) in cast.items():
            actor_id = actor_index.get(normalized)
            if actor_id is None:
                # Assign the usual UUID upfront so new actors and links can flush together.
                actor_id = new_id()
                self._session.add(Actor(id=actor_id, name=name, normalized_name=normalized))
                actor_index[normalized] = actor_id
            desired_ids.add(actor_id)
            link = existing_links.get(actor_id)
            if link is None:
                self._session.add(WorkActor(work_id=work.id, actor_id=actor_id, position=position))
            else:
                link.position = position
        for actor_id, link in existing_links.items():
            if actor_id not in desired_ids:
                self._session.delete(link)

    def _add_record_identities(self, work: Work, record: ProviderRecord) -> None:
        entries: list[tuple[str, IdentityKind, str, str | None]] = [
            (record.provider, IdentityKind.PROVIDER_ID, record.external_id, record.source_url),
        ]
        if record.code:
            entries.append(("global", IdentityKind.CODE, record.code, None))
        if record.source_url:
            entries.append((record.provider, IdentityKind.SOURCE_URL, record.source_url, record.source_url))
        entries.extend(
            (algorithm, IdentityKind.FINGERPRINT, value, None)
            for algorithm, value in record.fingerprints.items()
        )
        # Look up the complete unique key, including identities owned by other works.
        # Three binds per key fit even SQLite builds limited to 999 parameters.
        columns = (ExternalIdentity.provider, ExternalIdentity.kind, ExternalIdentity.normalized_value)
        for batch in batched(entries, 300):
            pending = {
                (provider, kind.value, normalize_identity_value(value)): (value, url)
                for provider, kind, value, url in batch
            }
            existing = select(*columns).where(tuple_(*columns).in_(list(pending)))
            for key in self._session.execute(existing).tuples():
                del pending[key]
            # Explicit UUIDs let the ORM use executemany instead of a single
            # multi-row statement with seven placeholders per identity.
            self._session.add_all(
                ExternalIdentity(
                    id=new_id(),
                    work_id=work.id,
                    provider=provider,
                    kind=kind,
                    normalized_value=normalized,
                    value=value,
                    source_url=url,
                )
                for (provider, kind, normalized), (value, url) in pending.items()
            )

    def _upsert_snapshot(self, work: Work, record: ProviderRecord) -> None:
        snapshot = self._session.scalar(
            select(SourceSnapshot).where(
                SourceSnapshot.work_id == work.id,
                SourceSnapshot.provider == record.provider,
                SourceSnapshot.external_id == record.external_id,
            )
        )
        payload = record.model_dump(
            mode="json",
            exclude={"nfo_details"} if record.nfo_details is None else None,
        )
        if snapshot is None:
            self._session.add(
                SourceSnapshot(
                    work_id=work.id,
                    provider=record.provider,
                    external_id=record.external_id,
                    payload=payload,
                )
            )
        else:
            snapshot.payload = payload
        if record.provider == "nfo-import" and record.nfo_details is not None:
            self.apply_nfo_details(work, record.nfo_details)

    def apply_nfo_details(self, work: Work, details: NfoDetails) -> None:
        """Apply verified sidecar credits without altering edited canonical names or actor portraits."""
        work.nfo_details = details.model_dump(mode="json")
        if not _field_locked(work, "series"):
            sync_nfo_series(self._session, work, details.series)

    def series_names_for_work(self, work_id: str) -> tuple[str, ...]:
        return work_series_names(self._session, work_id)

    def list_collections(
        self,
        *,
        kind: CollectionKind | str | None = None,
        q: str | None = None,
    ) -> list[Collection]:
        statement = select(Collection)
        if kind is not None:
            kind_value = kind.value if isinstance(kind, CollectionKind) else str(kind)
            statement = statement.where(
                Collection.kind.in_(
                    ("studio", "organization") if kind_value == "studio" else (kind_value,),
                )
            )
        if q:
            needle = f"%{normalize_collection_name(q)}%"
            statement = statement.where(Collection.normalized_name.like(needle))
        return list(self._session.scalars(statement.order_by(Collection.kind, Collection.name)))

    def get_collection(self, collection_id: str) -> Collection | None:
        return self._session.get(Collection, collection_id)

    def collections_for_work(self, work_id: str) -> list[Collection]:
        statement = (
            select(Collection)
            .join(WorkCollection, WorkCollection.collection_id == Collection.id)
            .where(WorkCollection.work_id == work_id)
            .order_by(Collection.kind, Collection.name)
        )
        return list(self._session.scalars(statement))

    def collections_by_work_ids(self, work_ids: list[str] | tuple[str, ...]) -> dict[str, list[Collection]]:
        """Batch-load collections for many works (avoids N+1 on list endpoints)."""

        ids = [str(item) for item in work_ids if item]
        if not ids:
            return {}
        statement = (
            select(WorkCollection.work_id, Collection)
            .join(Collection, Collection.id == WorkCollection.collection_id)
            .where(WorkCollection.work_id.in_(ids))
            .order_by(Collection.kind, Collection.name)
        )
        result: dict[str, list[Collection]] = {work_id: [] for work_id in ids}
        for work_id, collection in self._session.execute(statement):
            result.setdefault(str(work_id), []).append(collection)
        return result

    def work_counts_by_collection(self) -> dict[str, int]:
        """Linked-work count per collection in one grouped query.

        The collections list used to run a full ``list_works`` (DISTINCT + ORDER BY)
        per collection — 2.2k statements for a 2.2k-collection catalog.
        """

        statement = (
            select(WorkCollection.collection_id, func.count())
            .select_from(WorkCollection)
            .join(Work, Work.id == WorkCollection.work_id)
            .group_by(WorkCollection.collection_id)
        )
        return {str(collection_id): int(total) for collection_id, total in self._session.execute(statement)}

    def work_count_for_collection(self, collection_id: str) -> int:
        statement = (
            select(func.count())
            .select_from(WorkCollection)
            .join(Work, Work.id == WorkCollection.work_id)
            .where(WorkCollection.collection_id == collection_id)
        )
        return int(self._session.scalar(statement) or 0)

    def upsert_collection(
        self,
        *,
        name: str,
        kind: CollectionKind,
        aliases: list[str] | None = None,
        description: str | None = None,
    ) -> Collection:
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("collection name is required")
        normalized = normalize_collection_name(cleaned)
        existing = self._named_collection(cleaned, kinds=(kind.value,))
        if existing is None:
            existing = Collection(
                name=cleaned,
                normalized_name=normalized,
                kind=kind.value,
                aliases=[],
                description=description,
            )
            self._session.add(existing)
        else:
            if description and not existing.description:
                existing.description = description
        if aliases:
            merged = list(existing.aliases or [])
            seen = {normalize_collection_name(item) for item in merged}
            for alias in aliases:
                value = alias.strip()
                key = normalize_collection_name(value)
                if value and key not in seen and key != normalized:
                    merged.append(value)
                    seen.add(key)
            existing.aliases = merged
        self._session.flush()
        return existing

    def _named_collection(self, name: str, *, kinds: tuple[str, ...]) -> Collection | None:
        matches = list(
            self._session.scalars(
                select(Collection).where(
                    Collection.kind.in_(kinds),
                    Collection.normalized_name == normalize_collection_name(name),
                )
            )
        )
        if not matches:
            aliases = func.json_each(Collection.aliases).table_valued("value")
            matches = list(
                self._session.scalars(
                    select(Collection).where(
                        Collection.kind.in_(kinds),
                        exists(
                            select(1)
                            .select_from(aliases)
                            .where(
                                aliases.c.value == name.strip(),
                            )
                        ),
                    )
                )
            )
        return matches[0] if len(matches) == 1 else None

    def link_work_collection(self, work: Work, collection: Collection) -> None:
        exists_row = self._session.scalar(
            select(WorkCollection).where(
                WorkCollection.work_id == work.id,
                WorkCollection.collection_id == collection.id,
            )
        )
        if exists_row is None:
            self._session.add(WorkCollection(work_id=work.id, collection_id=collection.id))
            self._session.flush()

    def merge_actors(self, *, keep_actor_id: str, drop_actor_id: str) -> Actor:
        """Merge drop_actor into keep_actor and reassign WorkActor links."""

        if keep_actor_id == drop_actor_id:
            raise ValueError("keep and drop actor ids must differ")
        keep = self._session.get(Actor, keep_actor_id)
        drop = self._session.get(Actor, drop_actor_id)
        if keep is None or drop is None:
            raise LookupError("actor not found")
        keep_links = {
            row.work_id: row
            for row in self._session.scalars(select(WorkActor).where(WorkActor.actor_id == keep.id))
        }
        drop_links = list(self._session.scalars(select(WorkActor).where(WorkActor.actor_id == drop.id)))
        affected_work_ids = {row.work_id for row in drop_links}
        for row in drop_links:
            if row.work_id in keep_links:
                self._session.delete(row)
                continue
            row.actor_id = keep.id
        if affected_work_ids:
            drop_names = {
                name.casefold() for name in [drop.name, *(drop.aliases or [])] if name and name.strip()
            }
            for work in self._session.scalars(select(Work).where(Work.id.in_(affected_work_ids))):
                rewritten: list[str] = []
                seen_names: set[str] = set()
                for actor_name in work.actors or []:
                    replacement = keep.name if actor_name.casefold() in drop_names else actor_name
                    folded = replacement.casefold()
                    if replacement and folded not in seen_names:
                        rewritten.append(replacement)
                        seen_names.add(folded)
                if rewritten != list(work.actors or []):
                    work.actors = rewritten
        aliases = list(keep.aliases or [])
        seen = {item.casefold() for item in aliases}
        for alias in [drop.name, *(drop.aliases or [])]:
            key = alias.casefold()
            if alias and key not in seen and key != keep.name.casefold():
                aliases.append(alias)
                seen.add(key)
        keep.aliases = aliases
        if not keep.image_url and drop.image_url:
            keep.image_url = drop.image_url
        if not keep.x_handle and drop.x_handle:
            keep.x_handle = drop.x_handle
        self._session.delete(drop)
        self._session.flush()
        return keep

    def sync_work_collections(self, work: Work) -> list[Collection]:
        """Ensure Work.studio / series / label string fields map to Collection links."""

        linked: list[Collection] = []
        if work.studio:
            # The historical field means maker/production credit, not proof that
            # the business is a studio, subsidiary or publishing platform.
            known = self._named_collection(work.studio, kinds=("organization", "studio"))
            collection = (
                known
                if known is not None
                else self.upsert_collection(
                    name=work.studio,
                    kind=CollectionKind.ORGANIZATION,
                )
            )
            self.link_work_collection(work, collection)
            self._session.execute(
                sqlite_insert(CatalogWorkOrganization)
                .values(
                    organization_id=collection.id,
                    work_id=work.id,
                    role="studio",
                )
                .on_conflict_do_nothing()
            )
            linked.append(collection)
        series = sync_field_series(self._session, work)
        if series is not None:
            series_collection = self._session.get(Collection, series.id)
            if series_collection is not None:
                linked.append(series_collection)
        if work.label:
            collection = self.upsert_collection(name=work.label, kind=CollectionKind.LABEL)
            self.link_work_collection(work, collection)
            linked.append(collection)
        return linked

    def seed_collections_from_works(self) -> dict[str, int]:
        """Idempotent migrate: create Collections from existing studio/series/label strings."""

        existing_ids = {item.id for item in self.list_collections()}
        links_before = int(self._session.scalar(select(func.count()).select_from(WorkCollection)) or 0)
        for work in list(self._session.scalars(select(Work))):
            self.sync_work_collections(work)
        self._session.flush()
        links_after = int(self._session.scalar(select(func.count()).select_from(WorkCollection)) or 0)
        created = 0
        by_kind = {kind.value: 0 for kind in CollectionKind}
        for collection in self.list_collections():
            by_kind[collection.kind] = by_kind.get(collection.kind, 0) + 1
            if collection.id not in existing_ids:
                created += 1
        return {
            "collections_total": sum(by_kind.values()),
            "collections_created": created,
            "links_added": max(0, links_after - links_before),
            **{f"kind_{key}": value for key, value in by_kind.items()},
        }


def _named_actor_list(actors: list[str] | tuple[str, ...] | None) -> list[str]:
    """Non-blank performer names (absent cast stays empty; blanks are ignored)."""

    if not actors:
        return []
    return [item.strip() for item in actors if isinstance(item, str) and item.strip()]


def _reject_actor_wipe(current: list[str], incoming: list[str]) -> bool:
    """True when applying ``incoming`` would wipe curated/named cast to empty."""

    return bool(current) and not incoming


def _field_locked(work: Work, field: str) -> bool:
    locks = work.field_locks or []
    return field in locks


def _normalize_actor_name(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _record_field_sources(record: ProviderRecord) -> dict[str, str]:
    fields = {
        "title": record.title,
        "original_title": record.original_title,
        "primary_code": record.code,
        "family": record.family.value if record.family.value != "unknown" else None,
        "category": record.category.value if record.category is not MediaCategory.OTHER else None,
        "release_date": record.release_date,
        "runtime_seconds": record.runtime_seconds,
        "studio": record.studio,
        "label": record.label,
        "series": record.series,
        "plot": record.plot,
        "actors": record.actors,
    }
    return {field: record.provider for field, value in fields.items() if value not in {None, ""}}


def _merge_unique(current: list[str], incoming: tuple[str, ...], *, replace: bool) -> list[str]:
    values = [] if replace else [value for value in current if isinstance(value, str) and value.strip()]
    seen = {value.casefold() for value in values}
    for value in incoming:
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            values.append(value)
    return values


def fill_missing_cover(work: Work, record: ProviderRecord) -> bool:
    """Keep samples and their cache paths when adding the first usable cover."""
    if work.has_cover or work.artwork_locked:
        return False
    if not any(image.kind.lower() != "sample" for image in record.artwork):
        return False
    work.artwork = _merge_artwork(work.artwork, record, replace=False)
    return True


def _merge_artwork(
    current: list[dict[str, object]],
    record: ProviderRecord,
    *,
    replace: bool,
) -> list[dict[str, object]]:
    values = [] if replace else [item for item in current or () if isinstance(item, dict)]
    seen = {(str(item.get("kind")), str(item.get("url"))) for item in values}
    for artwork in record.artwork:
        payload = artwork.model_dump(mode="json")
        key = (str(payload.get("kind")), str(payload.get("url")))
        if key not in seen:
            seen.add(key)
            values.append(payload)
    return values


def _merge_reviews(
    current: list[dict[str, object]],
    incoming: tuple[ReviewHighlight | Mapping[str, object], ...],
    *,
    replace: bool,
) -> list[dict[str, object]]:
    values: list[dict[str, object]] = [] if replace else [dict(item) for item in current]
    seen = {(str(item.get("provider", "")), str(item.get("text", "")).strip()) for item in values}
    for item in incoming:
        payload = item.model_dump(mode="json") if isinstance(item, ReviewHighlight) else item
        text = str(payload.get("text", "")).strip()
        provider = str(payload.get("provider", "")).strip()
        if not text or not provider:
            continue
        key = (provider, text)
        if key in seen:
            continue
        seen.add(key)
        values.append(
            {
                "provider": provider,
                "text": text[:2000],
                "author": payload.get("author"),
                "score": payload.get("score"),
            }
        )
        if len(values) >= 20:
            break
    return values
