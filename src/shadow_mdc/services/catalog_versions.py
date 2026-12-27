"""Explicit, reversible version links. No changes to works, files or user decisions."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from itertools import batched
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ..db.models import CatalogVersionChange, CatalogWorkVersion, Work


class VersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["link", "unlink", "repair", "undo"]
    child_id: str | None = Field(default=None, max_length=36)
    parent_id: str | None = Field(default=None, max_length=36)
    change_id: str | None = Field(default=None, max_length=36)
    token: str | None = Field(default=None, min_length=64, max_length=64)


class VersionEdge(BaseModel):
    child_id: str
    before: str | None
    after: str | None
    reason: str


class VersionWork(BaseModel):
    id: str
    title: str
    code: str | None


class VersionView(BaseModel):
    works: list[VersionWork]
    links: list[VersionEdge]
    repairs: list[VersionEdge]
    changes: list[VersionEdge] = Field(default_factory=list)
    undo_id: str | None = None
    token: str | None = None


def _component(anchor: str, links: dict[str, str]) -> set[str]:
    neighbours: dict[str, set[str]] = defaultdict(set)
    for child, parent in links.items():
        neighbours[child].add(parent)
        neighbours[parent].add(child)
    found = {anchor}
    pending = [anchor]
    while pending:
        key = pending.pop()
        pending.extend(neighbours[key] - found)
        found.update(neighbours[key])
    return found


def _repairs(links: dict[str, str], known: set[str]) -> list[VersionEdge]:
    """Break each cycle at a stable entry point. Keep unrelated links."""
    broken: dict[str, str] = {}
    done: set[str] = set()
    for start in sorted(links):
        path: dict[str, int] = {}
        key = start
        while key in links and key not in done:
            if key in path:
                root = min(list(path)[path[key] :])
                broken[root] = "自身引用" if root == links[root] else "循环引用"
                break
            path[key] = len(path)
            if key not in known or links[key] not in known:
                broken[key] = "版本不存在" if key not in known else "主作品不存在"
                break
            key = links[key]
        done.update(path)
    return [
        VersionEdge(child_id=key, before=links[key], after=None, reason=reason)
        for key, reason in sorted(broken.items())
    ]


def _works(session: Session, ids: set[str]) -> dict[str, VersionWork]:
    works: dict[str, VersionWork] = {}
    for keys in batched(sorted(ids), 500):
        for key, title, code in session.execute(
            select(Work.id, Work.title, Work.primary_code).where(Work.id.in_(keys)).order_by(Work.id)
        ):
            works[key] = VersionWork(id=key, title=title, code=code)
    return works


def _undoable(session: Session, anchor: str, revisions: dict[str, str]) -> CatalogVersionChange | None:
    entries = session.scalars(
        select(CatalogVersionChange)
        .where(
            CatalogVersionChange.anchor_id == anchor,
            CatalogVersionChange.undone.is_(False),
            CatalogVersionChange.action != "undo",
        )
        .order_by(CatalogVersionChange.created_at.desc())
        .limit(10)
    )
    return next(
        (
            entry
            for entry in entries
            if all(revisions.get(str(edge["child_id"])) == entry.id for edge in entry.changes)
        ),
        None,
    )


def versions(session: Session, anchor: str, request: VersionRequest | None = None) -> VersionView:
    """Plan against the latest graph and revalidate the exact preview before applying."""
    if request and request.token:
        # This endpoint owns a fresh SQLite session. Serialize read/validate/write
        # so concurrent A→B and B→A confirmations cannot introduce a cycle.
        session.execute(text("BEGIN IMMEDIATE"))
    rows = {row.work_id: row for row in session.scalars(select(CatalogWorkVersion))}
    links = {key: row.parent_id for key, row in rows.items() if row.parent_id is not None}
    revisions = {key: row.change_id for key, row in rows.items()}
    group = _component(anchor, links)
    visible = {key: links[key] for key in sorted(group) if key in links}
    latest = _undoable(session, anchor, revisions)
    ids = group.copy()
    if request and request.action == "link" and request.parent_id:
        ids.update(_component(request.parent_id, links))
    if request and request.action == "undo" and latest:
        for item in latest.changes:
            edge = VersionEdge.model_validate(item)
            ids.update(_component(edge.child_id, links))
            if edge.before:
                ids.update(_component(edge.before, links))
    works = _works(session, ids)
    if anchor not in works:
        raise HTTPException(404, "作品不存在")
    view = VersionView(
        works=list(works.values()),
        undo_id=latest.id if latest else None,
        links=[
            VersionEdge(child_id=key, before=parent, after=parent, reason="已关联")
            for key, parent in visible.items()
        ],
        repairs=_repairs(visible, set(works)),
    )
    if not request:
        return view
    if request.action == "link":
        parent = request.parent_id
        if not parent or parent not in works or parent == anchor:
            raise HTTPException(400, "请选择另一部已入库的作品")
        if anchor in links or anchor in links.values() or parent in links:
            raise HTTPException(409, "不能覆盖或串联已有版本关系。请先逐条解除后再关联")
        view.changes = [VersionEdge(child_id=anchor, before=None, after=parent, reason="关联版本")]
    elif request.action == "unlink":
        child = request.child_id
        if not child or child not in visible:
            raise HTTPException(409, "版本关系已变化。请重新查看")
        view.changes = [VersionEdge(child_id=child, before=links[child], after=None, reason="解除关联")]
    elif request.action == "repair":
        view.changes = view.repairs
    else:
        if not latest or latest.id != request.change_id:
            raise HTTPException(409, "原关系已变化。请重新查看")
        for item in latest.changes:
            edge = VersionEdge.model_validate(item)
            view.changes.append(
                VersionEdge(
                    child_id=edge.child_id,
                    before=edge.after,
                    after=edge.before,
                    reason=f"撤销{edge.reason}",
                )
            )
        if latest.action != "repair":
            restored = {key: value for key, value in links.items() if key in ids}
            for edge in view.changes:
                if edge.after:
                    restored[edge.child_id] = edge.after
                else:
                    restored.pop(edge.child_id, None)
            if _repairs(restored, set(works)):
                raise HTTPException(409, "撤销会形成无效引用。请先检查相关作品")
    if not view.changes:
        raise HTTPException(409, "没有需要变更的关系")
    signature = json.dumps(
        [
            anchor,
            request.model_dump(exclude={"token"}),
            view.model_dump(),
            [(key, revisions.get(key)) for key in sorted(ids)],
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    view.token = hashlib.sha256(signature.encode()).hexdigest()
    if not request.token:
        return view
    if request.token != view.token:
        raise HTTPException(409, "版本或作品资料已变更。请重新预览")
    change_id = str(uuid4())
    for edge in view.changes:
        row = rows.get(edge.child_id)
        if row is None:
            row = CatalogWorkVersion(work_id=edge.child_id)
            session.add(row)
        row.parent_id = edge.after
        row.change_id = change_id
    if request.action == "undo" and latest:
        latest.undone = True
    session.add(
        CatalogVersionChange(
            id=change_id,
            anchor_id=anchor,
            action=request.action,
            changes=[edge.model_dump() for edge in view.changes],
        )
    )
    session.flush()
    return versions(session, anchor)
