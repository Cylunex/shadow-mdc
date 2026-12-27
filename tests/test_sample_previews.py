"""Exercise managed sample URLs and extraction against synthetic, replaceable files."""

import os
from base64 import b64encode
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event, update

from shadow_mdc.api import Runtime, app
from shadow_mdc.db.models import Library, MediaAsset, Work
from shadow_mdc.media import screenshots


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    def reject_external(request: httpx.Request) -> httpx.Response:
        raise AssertionError("sample tests must remain offline")

    monkeypatch.setattr(
        "shadow_mdc.api._http_client",
        lambda *args, **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(reject_external)),
    )
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{tmp_path / 'samples.db'}")
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    with TestClient(app) as client:
        monkeypatch.setattr("shadow_mdc.media.screenshots.shutil.which", lambda _: "fixture")
        runtime: Runtime = app.state.runtime
        path = tmp_path / "clip.mp4"
        path.write_bytes(b"first cut")
        with runtime.database.session() as session:
            session.add(Library(id="library", name="Local", root_path=str(tmp_path)))
            session.add(Work(id="w", title="Fixture"))
            session.flush()
            session.add(
                MediaAsset(
                    id="cut-a",
                    work_id="w",
                    library_id="library",
                    path=str(path),
                    size=path.stat().st_size,
                    modified_ns=path.stat().st_mtime_ns,
                    duration_seconds=7200,
                    hints={"term": "Fixture", "mode": "text"},
                    oshash="1234567812345678",
                )
            )
        yield client


@pytest.mark.parametrize("index", [0, 1, 2])
def test_mixed_remote_and_local_images_round_trip_in_display_order(
    client: TestClient,
    tmp_path: Path,
    index: int,
) -> None:
    root = tmp_path / "artwork" / "w"
    root.mkdir(parents=True, exist_ok=True)
    artwork: list[dict[str, object]] = []
    for name in ("one", "two"):
        path = root / (name + ".jpg")
        path.write_text(name)
        artwork.append({"kind": "sample", "local_path": str(path)})
    remote = "https://example.com/image.jpg"
    artwork.insert(index, {"kind": "sample", "url": remote, "timestamp_seconds": 8})
    artwork.insert(0, {"kind": "sample", "local_path": str(root / "missing.jpg")})
    with app.state.runtime.database.session() as session:
        session.execute(update(Work).values(artwork=artwork))
    body = client.get("/api/works/w").raise_for_status().json()
    urls = body["sample_urls"]
    actual = [url if url == remote else client.get(url).raise_for_status().text for url in urls]
    expected = ["one", "two"]
    expected.insert(index, remote)
    assert actual == expected
    previews = body["sample_previews"]
    assert [p["url"] for p in previews] == urls
    assert all(p["timestamp_seconds"] is None and p["version_id"] is None for p in previews)


@pytest.mark.parametrize("change", ["modified_ns", "size", "oshash", "duration_seconds", "file", "ignored"])
def test_sample_generation_rejects_changes_to_the_same_path(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    def extract(executable: str, source: Path, dest: Path, at: float) -> None:
        dest.write_bytes(b"stale")
        if change == "file":
            source.write_bytes(b"second cut")
            return
        with app.state.runtime.database.session() as session:
            values: dict[str, object] = {
                "modified_ns": 2,
                "size": 17,
                "oshash": "abcdefabcdef1234",
                "duration_seconds": 30,
            }
            edit = {"state": "ignored"} if change == "ignored" else {change: values[change]}
            session.execute(update(MediaAsset).values(**edit))

    monkeypatch.setattr(screenshots, "_run_ffmpeg_frame", extract)
    body = client.post("/api/works/w/samples?target_count=1").raise_for_status().json()
    assert body["local_generated"] == 0 and body["errors"]
    assert not list((tmp_path / "artwork" / "w").rglob("*.jpg"))
    assert client.get("/api/works/w").raise_for_status().json()["sample_urls"] == []


def test_revision_guard_covers_cached_preview_url_and_local_playback(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def extract(executable: str, source: Path, dest: Path, at: float) -> None:
        dest.write_bytes(b"frame")

    monkeypatch.setattr(screenshots, "_run_ffmpeg_frame", extract)
    endpoint = "/api/works/w/samples?target_count=1"
    assert client.post(endpoint).raise_for_status().json()["local_generated"] == 1
    (preview,) = client.get("/api/works/w").raise_for_status().json()["sample_previews"]
    assert preview["version_id"] == preview["asset_id"] == "cut-a"
    assert preview["timestamp_seconds"] == 720
    video = "/api/works/w/local/cut-a"
    revision = {"revision": preview["content_revision"]}
    assert client.get(video, params=revision).content == b"first cut"
    assert client.get(preview["url"]).content == b"frame"
    with app.state.runtime.database.session() as session:
        session.execute(update(MediaAsset).values(oshash="fedcba9876543210"))
    assert client.get(video, params=revision).status_code == 409
    assert client.get(video).status_code == 200
    assert client.get(preview["url"]).status_code == 404
    detail = client.get("/api/works/w").raise_for_status().json()
    assert not detail["sample_urls"] and not detail["artwork"]
    assert client.post(endpoint).raise_for_status().json()["local_generated"] == 1
    assert client.get(preview["url"]).status_code == 404


def test_subtitle_hits_are_scoped_to_real_tracks_cuts_and_revisions(
    client: TestClient,
    tmp_path: Path,
) -> None:
    first = tmp_path / "clip.zh.srt"
    first.write_text(
        "1\n00:00:00,000 --> 00:00:01,100\n末班车\n"
        + "".join(f"\n{i}\n00:01:{i - 2:02d},000 --> 00:01:{i - 2:02d},500\n站点\n" for i in range(2, 61))
        + "\n61\n00:02:00,000 --> 00:02:01,100\n列车已离站\n"
    )
    for name in ("second", "hidden"):
        source = tmp_path / (name + ".mp4")
        source.write_bytes(b"another cut")
        source.with_suffix(".vtt").write_text(
            "WEBVTT\n\nNOTE 末班车\n\ncue-id\n00:27.250 --> 00:29.500 align:start\n<b>末班车</b>\n",
        )
        with app.state.runtime.database.session() as session:
            session.add(
                MediaAsset(
                    id=name,
                    work_id="w",
                    library_id="library",
                    path=str(source),
                    state="ignored" if name == "hidden" else "new",
                    size=source.stat().st_size,
                    modified_ns=source.stat().st_mtime_ns,
                    duration_seconds=80,
                    hints={"term": "Fixture", "mode": "text"},
                )
            )
    endpoint = "/api/works/w/subtitle-search"
    response = client.get(endpoint, params={"q": "末班车"}).raise_for_status()
    assert "no-store" in response.headers["cache-control"]
    a, b = response.json()["hits"]
    assert (a["version_id"], a["start_ms"], a["end_ms"]) == ("cut-a", 0, 1100)
    assert (b["version_id"], b["start_ms"], b["end_ms"]) == ("second", 27250, 29500)
    assert b["excerpt"] == "末班车"
    (late,) = client.get(endpoint, params={"q": "列车已离站"}).json()["hits"]
    assert late["start_ms"] == 120000
    params = {
        "track": a["track_id"],
        "track_revision": a["track_revision"],
        "revision": a["content_revision"],
    }
    video = "/api/works/w/local/cut-a"
    assert client.get(video, params=params).status_code == 200
    first.write_text("1\n00:00:00,000 --> 00:00:01,100\n新字幕\n")
    assert client.get(video, params=params).status_code == 409
    assert client.get(video + "/subtitle.vtt", params=params).status_code == 409
    assert client.get(endpoint, params={"q": "末班"}).json()["hits"] == [b]
    with app.state.runtime.database.session() as session:
        session.execute(update(MediaAsset).values(state="ignored"))
    assert not client.get(endpoint, params={"q": "车"}).json()["hits"]


def test_dialogue_budget_excludes_remote_pointers(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "clip.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nOpening line\n")
    with app.state.runtime.database.session() as session:
        for i in range(16):
            session.add(
                MediaAsset(
                    library_id="library",
                    work_id="w",
                    path=str(tmp_path / f"00-{i}.STRM"),
                    size=1,
                    hints={},
                )
            )
    result = client.get("/api/works/w/subtitle-search", params={"q": "opening"}).raise_for_status().json()
    assert not result["partial"]
    assert [item["asset_id"] for item in result["hits"]] == ["cut-a"]


def test_local_search_batches_current_cuts_and_revokes_old_hits(client: TestClient, tmp_path: Path) -> None:
    headers = {"X-Catalog-Owner": "first"}
    track = tmp_path / "clip.srt"
    track.write_text("1\n00:00:00,000 --> 00:00:01,100\n末班车\n")
    runtime: Runtime = app.state.runtime
    ids = ["w", *(f"other-{i}" for i in range(7))]
    with runtime.database.session() as session:
        session.add_all(Work(id=wid, title=wid, plot="末班车") for wid in ids[1:])
        session.flush()
        for i in range(5):
            video = tmp_path / f"other-{i}.mp4"
            video.write_bytes(b"video")
            session.add(
                MediaAsset(
                    library_id="library",
                    work_id=ids[1],
                    path=str(video),
                    size=5,
                    hints={},
                )
            )
    base = "/api/local-search/"
    assert client.get(base + "state").status_code == 400
    update_result = client.post(base + "rebuild", headers=headers, json={"work_ids": ids}).raise_for_status()
    assert update_result.json()["updated"] == len(ids)
    assert update_result.json()["state"]["partial_ids"] == [ids[1]]
    assert client.get(base + "state", headers={"X-Catalog-Owner": "second"}).json()["work_ids"] == []
    queries: list[str] = []

    def capture(connection: object, cursor: object, sql: str, *args: object) -> None:
        if "FROM works" in sql or "FROM media_assets" in sql:
            queries.append(sql)

    event.listen(runtime.database.engine, "before_cursor_execute", capture)
    try:
        with patch("shadow_mdc.media.parts.os.scandir", wraps=os.scandir) as listing:
            result = client.post(base + "query", headers=headers, json={"q": "末班车"}).raise_for_status()
        assert sum(call.args == (tmp_path,) for call in listing.call_args_list) == 1
    finally:
        event.remove(runtime.database.engine, "before_cursor_execute", capture)
    assert len(queries) == 2
    assert "no-store" in result.headers["cache-control"]
    body = result.json()
    assert not body["needs_refresh"] and len(body["items"]) == len(ids)
    (hit,) = next(item for item in body["items"] if item["work_id"] == "w")["hits"]
    assert hit["kind"] == "subtitle" and hit["start_ms"] == 0 and hit["end_ms"] == 1100
    point = {"work_id": "w", "origin_key": hit["origin_key"], "start_ms": 0, "end_ms": 1100}
    assert client.post(base + "resolve", headers=headers, json=point).json()["version_id"] == "cut-a"
    assert client.post(base + "resolve", headers=headers, json={**point, "start_ms": 1}).status_code == 409
    track.write_text("1\n00:00:01,000 --> 00:00:02,000\nNew line\n")
    assert client.post(base + "resolve", headers=headers, json=point).status_code == 409
    after = client.post(base + "query", headers=headers, json={"q": "末班"}).raise_for_status().json()
    assert after["needs_refresh"] and {row["work_id"] for row in after["items"]} == set(ids[1:])
    client.post(base + "rebuild", headers=headers, json={"work_ids": ["w"]}).raise_for_status()
    assert client.post(base + "query", headers=headers, json={"q": "new"}).json()["items"]
    removed = client.post(base + "remove", headers=headers, json={"work_ids": ids}).raise_for_status()
    assert not removed.json()["work_ids"] and track.is_file()
    assert not client.post(base + "query", headers=headers, json={"q": "new"}).json()["items"]


def test_scene_comparison_requires_visible_frames(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = BytesIO()
    Image.new("RGB", (16, 16), "blue").save(image, format="JPEG")

    def extract(executable: str, source: Path, dest: Path, at: float) -> None:
        dest.write_bytes(image.getvalue())

    monkeypatch.setattr(screenshots, "_run_ffmpeg_frame", extract)
    headers = {"X-Catalog-Owner": "first"}
    base = "/api/local-search/"
    query = {"q": "fixture", "image_base64": b64encode(image.getvalue()).decode()}
    selection = {"work_ids": ["w"]}
    client.post(base + "rebuild", headers=headers, json=selection).raise_for_status()
    result = client.post(base + "query", headers=headers, json=query).raise_for_status().json()
    assert result["items"] and not result["compared"]
    client.post("/api/works/w/samples?target_count=1").raise_for_status()
    assert client.post(base + "rebuild", headers=headers, json=selection).json()["frames"] == 1
    result = client.post(base + "query", headers=headers, json=query).raise_for_status().json()
    assert result["compared"] and result["items"][0]["image_rank"] == 1
    hit = next(item for item in result["items"][0]["hits"] if item["kind"] == "frame")
    point = {"work_id": "w", "origin_key": hit["frame_key"], "start_ms": hit["start_ms"]}
    assert client.post(base + "resolve", headers=headers, json=point).json()["version_id"] == "cut-a"
    with app.state.runtime.database.session() as session:
        session.execute(update(MediaAsset).values(state="ignored"))
    assert client.post(base + "resolve", headers=headers, json=point).status_code == 409
    stale = client.post(base + "query", headers=headers, json=query).raise_for_status().json()
    assert stale["needs_refresh"] and not stale["compared"]
    invalid = client.post(base + "query", headers=headers, json={"frame_key": hit["frame_key"]})
    assert invalid.status_code == 422
