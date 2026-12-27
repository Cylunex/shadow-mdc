"""Measure local subtitle lookup against a synthetic library in a temporary directory."""

import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import event

from shadow_mdc.db.models import Library, MediaAsset, Work
from shadow_mdc.db.repository import Database
from shadow_mdc.services.scene_index import MAX_BATCH, MAX_WORKS, SceneIndex
from shadow_mdc.services.scene_sources import LocalSources


def _populate(database: Database, root: Path, shared: bool) -> SceneIndex:
    ids = [f"work-{i}" for i in range(MAX_WORKS)]
    with database.session() as session:
        session.add(Library(id="local", name="Fixture", root_path=str(root)))
        session.add_all(Work(id=wid, title=wid, plot="City Lights " * 50) for wid in ids)
        session.flush()
        for wid in ids:
            folder = root / ("shared" if shared else wid)
            folder.mkdir(exist_ok=True)
            video = folder / f"{wid}.mp4"
            video.write_bytes(b"sample")
            video.with_suffix(".srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\nScene here\n", encoding="utf-8"
            )
            session.add(
                MediaAsset(
                    id=f"cut-{wid}",
                    work_id=wid,
                    library_id="local",
                    path=str(video),
                    size=video.stat().st_size,
                    hints={},
                    duration_seconds=600,
                )
            )
    index = SceneIndex(root / "scenes.db", LocalSources(database, root / "artwork", {".mp4"}))
    for offset in range(0, len(ids), MAX_BATCH):
        batch = ids[offset : offset + MAX_BATCH]
        if index.rebuild(batch).updated != len(batch):
            raise RuntimeError("Incomplete fixture index")
    return index


def benchmark(*, shared: bool) -> None:
    """Count reads separately so instrumentation is excluded from the timing loop."""
    with TemporaryDirectory(prefix="mdc-scenes-") as directory:
        root = Path(directory)
        database = Database(f"sqlite:///{root / 'library.db'}")
        try:
            database.initialize()
            index = _populate(database, root, shared)
            selects = 0

            def count(connection: object, cursor: object, sql: str, *args: object) -> None:
                nonlocal selects
                if sql.lstrip().upper().startswith("SELECT"):
                    selects += 1

            event.listen(database.engine, "before_cursor_execute", count)
            with patch("shadow_mdc.media.parts.os.scandir", wraps=os.scandir) as scans:
                index.search("Scene", None, None)
            event.remove(database.engine, "before_cursor_execute", count)
            durations: list[float] = []
            for _ in range(10):
                start = perf_counter()
                result = index.search("Scene", None, None)
                durations.append((perf_counter() - start) * 1000)
                if result.needs_refresh or len(result.items) != MAX_WORKS:
                    raise RuntimeError("Missing or stale search results")
            layout = "shared" if shared else "separate"
            print(
                f"{layout}  works={MAX_WORKS}  sql={selects}  scans={scans.call_count}  "
                f"median={median(durations):.2f} ms"
            )
        finally:
            database.engine.dispose()


if __name__ == "__main__":
    benchmark(shared=False)
    benchmark(shared=True)
