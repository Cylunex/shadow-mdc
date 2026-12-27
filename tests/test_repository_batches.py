"""Offline regression tests for cast and external identity reconciliation."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import event, select, text

from shadow_mdc.db.models import Actor, Work, WorkActor
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.enums import IdentityKind


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = Database(f"sqlite:///{tmp_path / 'batch.db'}")
    db.initialize()
    return db


@pytest.fixture
def statements(database: Database) -> Iterator[list[str]]:
    queries: list[str] = []

    def record(*args: object) -> None:
        queries.append(str(args[2]))

    event.listen(database.engine, "before_cursor_execute", record)
    try:
        yield queries
    finally:
        event.remove(database.engine, "before_cursor_execute", record)


def test_duplicate_cast_names_preserve_first_position_and_source_credits(database: Database) -> None:
    credits = ("Alice", "\uff21lice", "alice", "Bob")
    with database.session() as session:
        repo = Repository(session)
        work = repo.upsert_provider_record(
            ProviderRecord(
                provider="fixture",
                external_id="one",
                title="One",
                actors=credits,
            ),
            overwrite=True,
        )
        assert work.actors == list(credits)
        positions = select(Actor.name, WorkActor.position).join(WorkActor).order_by(WorkActor.position)
        assert session.execute(positions).tuples().all() == [("Alice", 0), ("Bob", 3)]
        repo.update_work_fields(work, actors=["Carol", "ALICE", "alice"])
    with database.session() as session:
        assert session.execute(positions).tuples().all() == [("Carol", 0), ("Alice", 1)]


def test_provider_writes_batch_cast_and_identities(database: Database, statements: list[str]) -> None:
    credits = tuple(f"Person {i}" for i in range(100))
    record = ProviderRecord(
        provider="fixture",
        external_id="one",
        title="One",
        code="CAT-123",
        source_url="https://example.com/one",
        actors=credits,
        fingerprints={f"kind-{i}": f"hash-{i}" for i in range(20)},
    )
    with database.session() as session:
        repo = Repository(session)
        work = repo.upsert_provider_record(record, overwrite=True)
        assert sum("FROM actors " in sql for sql in statements) == 1
        assert sum("FROM external_identities " in sql for sql in statements) <= 3
        for table in ("actors", "work_actors", "external_identities"):
            assert sum(sql.startswith(f"INSERT INTO {table} ") for sql in statements) == 1
        assert len(repo.identities_for_work(work.id)) == 23

        statements.clear()
        assert repo.upsert_provider_record(record, overwrite=True).id == work.id
        assert sum("FROM external_identities " in sql for sql in statements) <= 2
        assert not any(sql.startswith("INSERT") for sql in statements)

        statements.clear()
        repo.update_work_fields(work, actors=list(reversed(credits)))
        assert sum("FROM actors " in sql for sql in statements) == 1
        assert sum(sql.startswith("UPDATE work_actors ") for sql in statements) == 1
        assert [actor.name for actor in repo.actors_for_work(work.id)] == list(reversed(credits))


def test_identity_conflicts_keep_original_owner_and_raw_values(database: Database) -> None:
    url = "https://example.com/shared"
    with database.session() as session:
        repo = Repository(session)
        first = repo.upsert_provider_record(
            ProviderRecord(
                provider="fixture",
                external_id="one",
                title="One",
                source_url=url,
                fingerprints={"a": "HASH-1"},
            ),
            overwrite=True,
        )
        second = repo.upsert_provider_record(
            ProviderRecord(
                provider="fixture",
                external_id="two",
                title="Two",
                source_url=url,
                fingerprints={"a": "hash1", "b": "hash1"},
            ),
            overwrite=True,
        )
        assert first.id != second.id
        assert {(x.provider, x.kind, x.value) for x in repo.identities_for_work(first.id)} == {
            ("fixture", IdentityKind.PROVIDER_ID, "one"),
            ("fixture", IdentityKind.SOURCE_URL, url),
            ("a", IdentityKind.FINGERPRINT, "HASH-1"),
        }
        assert {(x.provider, x.kind, x.value) for x in repo.identities_for_work(second.id)} == {
            ("fixture", IdentityKind.PROVIDER_ID, "two"),
            ("b", IdentityKind.FINGERPRINT, "hash1"),
        }


def test_large_batches_stay_within_sqlite_bind_limit(database: Database, statements: list[str]) -> None:
    record = ProviderRecord(
        provider="fixture",
        external_id="large",
        title="Large cast",
        actors=tuple(f"Actor {i}" for i in range(1001)),
        fingerprints={f"kind-{i}": f"hash-{i}" for i in range(600)},
    )
    with database.session() as session:
        repo = Repository(session)
        work = repo.upsert_provider_record(record, overwrite=True)
        assert max(query.count("?") for query in statements) <= 999
        assert len(repo.identities_for_work(work.id)) == 601
        assert [actor.name for actor in repo.actors_for_work(work.id)] == list(record.actors)


def test_startup_sync_batches_new_actors_across_works(database: Database, statements: list[str]) -> None:
    with database.session() as session:
        session.execute(text("PRAGMA foreign_keys=ON"))
        session.add_all(
            Work(id=str(i), title="Fixture", actors=["Shared", "SHARED", f"Guest {i}"]) for i in range(100)
        )
        session.flush()
        repo = Repository(session)
        statements.clear()
        repo.sync_all_work_actors()
        assert len(statements) == 5
        assert len(session.scalars(select(Actor.id)).all()) == 101
        assert len(session.scalars(select(WorkActor.work_id)).all()) == 200
        statements.clear()
        repo.sync_all_work_actors()
        assert len(statements) == 3
        assert all(sql.startswith("SELECT") for sql in statements)
