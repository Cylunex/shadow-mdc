from collections.abc import Iterator

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from shadow_mdc.db.models import Base, CatalogWorkVersion, Work
from shadow_mdc.services.catalog_versions import VersionRequest, VersionView, versions


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Work(id=name, title=name) for name in "abcd")
        session.commit()
        yield session
    engine.dispose()


def apply(db: Session, anchor: str, request: VersionRequest) -> VersionView:
    preview = versions(db, anchor, request)
    assert preview.token
    db.commit()
    result = versions(db, anchor, request.model_copy(update={"token": preview.token}))
    db.commit()
    return result


@pytest.mark.parametrize(("child", "parent"), [("b", "c"), ("c", "a")])
def test_undo_cannot_turn_a_root_into_an_intermediate_version(db: Session, child: str, parent: str) -> None:
    apply(db, "a", VersionRequest(action="link", parent_id="b"))
    unlinked = apply(db, "a", VersionRequest(action="unlink", child_id="a"))
    assert unlinked.undo_id
    undo = VersionRequest(action="undo", change_id=unlinked.undo_id)
    previous = versions(db, "a", undo)
    apply(db, child, VersionRequest(action="link", parent_id=parent))
    with pytest.raises(HTTPException) as error:
        versions(db, "a", undo)
    assert error.value.status_code == 409
    db.commit()
    with pytest.raises(HTTPException) as stale:
        versions(db, "a", undo.model_copy(update={"token": previous.token}))
    assert stale.value.status_code == 409
    db.rollback()
    assert db.get_one(CatalogWorkVersion, "a").parent_id is None


def test_sibling_and_detached_child_remain_undoable_from_parent(db: Session) -> None:
    for key in "ac":
        apply(db, key, VersionRequest(action="link", parent_id="b"))
    detached = apply(db, "b", VersionRequest(action="unlink", child_id="a"))
    assert detached.undo_id
    restored = apply(db, "b", VersionRequest(action="undo", change_id=detached.undo_id))
    assert {edge.child_id for edge in restored.links} == {"a", "c"}
    assert not restored.repairs


def test_legacy_chain_repair_keeps_valid_siblings_and_avoids_unrelated_rows(db: Session) -> None:
    db.add_all(
        CatalogWorkVersion(work_id=x, parent_id=y)
        for x, y in (("a", "b"), ("b", "c"), ("d", "c"), ("x", "y"))
    )
    db.commit()
    loaded: set[str] = set()

    @event.listens_for(db, "loaded_as_persistent")
    def record_loaded(session: Session, obj: object) -> None:
        if isinstance(obj, CatalogWorkVersion):
            loaded.add(obj.work_id)

    view = versions(db, "c")
    assert [edge.child_id for edge in view.repairs] == ["a"]
    fixed = apply(db, "c", VersionRequest(action="repair"))
    assert {edge.child_id for edge in fixed.links} == {"b", "d"}
    assert not fixed.repairs and "x" not in loaded
    assert fixed.undo_id
    undo = VersionRequest(action="undo", change_id=fixed.undo_id)
    with pytest.raises(HTTPException) as invalid:
        versions(db, "c", undo)
    assert invalid.value.status_code == 409
    apply(db, "b", VersionRequest(action="unlink", child_id="b"))
    restored = apply(db, "c", undo)
    assert not restored.repairs and db.get_one(CatalogWorkVersion, "a").parent_id == "b"


def test_version_cycle_and_missing_endpoint_are_repairable(db: Session) -> None:
    db.add_all(
        CatalogWorkVersion(work_id=x, parent_id=y) for x, y in (("a", "b"), ("b", "a"), ("c", "missing"))
    )
    db.commit()
    for key in ["a", "c"]:
        assert versions(db, key).repairs
        assert not apply(db, key, VersionRequest(action="repair")).repairs
