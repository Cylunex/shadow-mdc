"""SQLite lookup indexes for public titles and catalogue numbers."""

from typing import Literal

from sqlalchemy import String, column, table, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

work_codes = table("mdc_work_codes", column("work_id", String), column("code_key", String))


def initialize_catalog_index(connection: Connection) -> None:
    # The caller owns a BEGIN IMMEDIATE transaction, including the initial backfill.
    if not connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mdc_work_codes'"
    ).first():
        connection.exec_driver_sql(
            "CREATE TABLE mdc_work_codes (work_id TEXT PRIMARY KEY, code_key TEXT) WITHOUT ROWID"
        )
        connection.exec_driver_sql(
            "INSERT INTO mdc_work_codes SELECT id, mdc_code_key(primary_code) FROM works "
            "WHERE primary_code IS NOT NULL"
        )
        connection.exec_driver_sql("CREATE INDEX mdc_work_code_lookup ON mdc_work_codes(code_key)")
        # Keep triggers usable from ordinary SQLite connections with no Python UDF.
        add = "INSERT INTO mdc_work_codes(work_id) SELECT new.id WHERE new.primary_code IS NOT NULL;"
        remove = "DELETE FROM mdc_work_codes WHERE work_id=old.id;"
        for suffix, operation, body in (
            ("insert", "INSERT", "DELETE FROM mdc_work_codes WHERE work_id=new.id;" + add),
            ("delete", "DELETE", remove),
            ("update", "UPDATE OF primary_code, id", remove + add),
        ):
            connection.exec_driver_sql(
                f"CREATE TRIGGER mdc_work_code_{suffix} AFTER {operation} ON works BEGIN {body} END"
            )
    _initialize_fts(connection)
    _initialize_library_revisions(connection)


def _initialize_library_revisions(connection: Connection) -> None:
    """Version reads atomically with writes, including imports from other processes."""
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS mdc_library_revisions (
            id INTEGER PRIMARY KEY CHECK (id = 1), library TEXT NOT NULL,
            works INTEGER DEFAULT 0, collections INTEGER DEFAULT 0,
            actors INTEGER DEFAULT 0, media INTEGER DEFAULT 0
        )
    """)
    connection.exec_driver_sql(
        "INSERT OR IGNORE INTO mdc_library_revisions(id, library) VALUES (1, hex(randomblob(16)))"
    )
    # Random tokens prevent an uncommitted read from sharing a version with
    # an unrelated change made after a rollback.
    for table_name, counter in (
        ("works", "works"),
        ("collections", "collections"),
        ("work_collections", "collections"),
        ("actors", "actors"),
        ("work_actors", "actors"),
        ("media_assets", "media"),
    ):
        for operation in ("INSERT", "DELETE", "UPDATE"):
            suffix = ""
            if table_name == "media_assets":
                # Scan timestamps and unlinked assets do not affect local availability.
                if operation == "UPDATE":
                    suffix = " WHEN new.work_id IS NOT old.work_id"
                else:
                    ref = "new" if operation == "INSERT" else "old"
                    suffix = f" WHEN {ref}.work_id IS NOT NULL"
            connection.exec_driver_sql(
                f"CREATE TRIGGER IF NOT EXISTS mdc_version_{table_name}_{operation.lower()} "
                f"AFTER {operation} ON {table_name}{suffix} BEGIN "
                f"UPDATE mdc_library_revisions SET {counter}=random() WHERE id=1; END"
            )


def library_version(
    session: Session,
    scope: Literal["search", "works", "collections", "actors"],
) -> str:
    # sqlite3 legacy mode does not open a read transaction for SELECT.
    # Pin the version, candidate ids and hydrated rows to the same snapshot.
    if not session.in_transaction():
        session.connection().exec_driver_sql("BEGIN")
    session.flush()
    library, works, collections, actors, media = session.execute(
        text("SELECT library, works, collections, actors, media FROM mdc_library_revisions WHERE id=1")
    ).one()
    if scope == "collections":
        return f"{library}:{collections}"
    if scope == "actors":
        return f"{library}:{works}:{actors}"
    if scope == "works":
        return f"{library}:{works}:{collections}:{media}"
    return f"{library}:{works}"


def refresh_work_codes(session: Session) -> None:
    """Normalize only changed rows. An empty key is an already checked, unsupported code."""
    session.flush()
    if session.scalar(text("SELECT 1 FROM mdc_work_codes WHERE code_key IS NULL LIMIT 1")):
        session.execute(
            text(
                "UPDATE mdc_work_codes SET code_key=(SELECT mdc_code_key(primary_code) FROM works "
                "WHERE id=mdc_work_codes.work_id) WHERE code_key IS NULL"
            )
        )


def _initialize_fts(connection: Connection) -> None:
    current = connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='mdc_works_fts'"
    ).scalar()
    if current and "original_title" in current:
        return
    # Rebuild only this derived index, preserving the old one on a failed migration.
    columns = "title, original_title, primary_code, studio, label, series"
    if current:
        for suffix in ("insert", "delete", "update"):
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS mdc_works_fts_{suffix}")
        connection.exec_driver_sql("DROP TABLE mdc_works_fts")
    try:
        connection.exec_driver_sql(
            f"CREATE VIRTUAL TABLE mdc_works_fts USING fts5({columns}, content='', tokenize='trigram')"
        )
    except OperationalError as exc:
        if current or not any(reason in str(exc) for reason in ("no such tokenizer", "no such module")):
            raise
        return  # SQLite without FTS5 or the trigram tokenizer uses containment queries.
    connection.exec_driver_sql(
        f"INSERT INTO mdc_works_fts(rowid,{columns}) SELECT rowid,{columns} FROM works"
    )
    new = ", ".join("new." + column for column in columns.split(", "))
    old = ", ".join("old." + column for column in columns.split(", "))
    add = f"INSERT INTO mdc_works_fts(rowid,{columns}) VALUES(new.rowid,{new});"
    drop = f"INSERT INTO mdc_works_fts(mdc_works_fts,rowid,{columns}) VALUES('delete',old.rowid,{old});"
    for suffix, operation, statements in (
        ("insert", "INSERT", add),
        ("delete", "DELETE", drop),
        ("update", f"UPDATE OF {columns}", drop + add),
    ):
        connection.exec_driver_sql(
            f"CREATE TRIGGER mdc_works_fts_{suffix} AFTER {operation} ON works BEGIN {statements} END"
        )
