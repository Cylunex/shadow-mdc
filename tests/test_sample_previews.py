"""Exercise managed sample URLs and extraction against synthetic, replaceable files."""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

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
            session.add(MediaAsset(
                id="cut-a", work_id="w", library_id="library", path=str(path),
                size=path.stat().st_size, modified_ns=path.stat().st_mtime_ns, duration_seconds=7200,
                hints={"term": "Fixture", "mode": "text"}, oshash="1234567812345678",
            ))
        yield client


@pytest.mark.parametrize("index", [0, 1, 2])
def test_mixed_remote_and_local_images_round_trip_in_display_order(
    client: TestClient, tmp_path: Path, index: int,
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
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    def extract(executable: str, source: Path, dest: Path, at: float) -> None:
        dest.write_bytes(b"stale")
        if change == "file":
            source.write_bytes(b"second cut")
            return
        with app.state.runtime.database.session() as session:
            values: dict[str, object] = {
                "modified_ns": 2, "size": 17, "oshash": "abcdefabcdef1234", "duration_seconds": 30,
            }
            edit = {"state": "ignored"} if change == "ignored" else {change: values[change]}
            session.execute(update(MediaAsset).values(**edit))

    monkeypatch.setattr(screenshots, "_run_ffmpeg_frame", extract)
    body = client.post("/api/works/w/samples?target_count=1").raise_for_status().json()
    assert body["local_generated"] == 0 and body["errors"]
    assert not list((tmp_path / "artwork" / "w").rglob("*.jpg"))
    assert client.get("/api/works/w").raise_for_status().json()["sample_urls"] == []


def test_revision_guard_covers_cached_preview_url_and_local_playback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def extract(executable: str, source: Path, dest: Path, at: float) -> None:
        dest.write_bytes(b"frame")

    monkeypatch.setattr(screenshots, "_run_ffmpeg_frame", extract)
    endpoint = "/api/works/w/samples?target_count=1"
    assert client.post(endpoint).raise_for_status().json()["local_generated"] == 1
    preview, = client.get("/api/works/w").raise_for_status().json()["sample_previews"]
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
    client: TestClient, tmp_path: Path,
) -> None:
    first = tmp_path / "clip.zh.srt"
    first.write_text(
        "1\n00:00:00,000 --> 00:00:01,100\n末班车\n"
        + "".join(f"\n{i}\n00:01:{i-2:02d},000 --> 00:01:{i-2:02d},500\n站点\n" for i in range(2, 61))
        + "\n61\n00:02:00,000 --> 00:02:01,100\n列车已离站\n"
    )
    for name in ("second", "hidden"):
        source = tmp_path / (name + ".mp4")
        source.write_bytes(b"another cut")
        source.with_suffix(".vtt").write_text(
            "WEBVTT\n\nNOTE 末班车\n\ncue-id\n00:27.250 --> 00:29.500 align:start\n<b>末班车</b>\n",
        )
        with app.state.runtime.database.session() as session:
            session.add(MediaAsset(
                id=name, work_id="w", library_id="library", path=str(source),
                state="ignored" if name == "hidden" else "new",
                size=source.stat().st_size, modified_ns=source.stat().st_mtime_ns, duration_seconds=80,
                hints={"term": "Fixture", "mode": "text"},
            ))
    endpoint = "/api/works/w/subtitle-search"
    response = client.get(endpoint, params={"q": "末班车"}).raise_for_status()
    assert "no-store" in response.headers["cache-control"]
    a, b = response.json()["hits"]
    assert (a["version_id"], a["start_ms"], a["end_ms"]) == ("cut-a", 0, 1100)
    assert (b["version_id"], b["start_ms"], b["end_ms"]) == ("second", 27250, 29500)
    assert b["excerpt"] == "末班车"
    late, = client.get(endpoint, params={"q": "列车已离站"}).json()["hits"]
    assert late["start_ms"] == 120000
    params = {
        "track": a["track_id"], "track_revision": a["track_revision"], "revision": a["content_revision"],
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
