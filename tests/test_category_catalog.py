"""Category cover catalog mapping, manifest, and API."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shadow_mdc.api import app
from shadow_mdc.services.category_catalog import (
    CategoryCoverEntry,
    build_category_list,
    load_manifest,
    slugify_label,
    write_manifest,
)
from shadow_mdc.tags import canonicalize_tag, current_registry


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("素人", "素人"),
        ("Amateur", "素人"),
        ("巨乳", "巨乳"),
        ("Big Tits", "巨乳"),
        ("内射中出", "中出"),
        ("Creampie", "中出"),
        ("第一视角", "POV"),
        ("POV", "POV"),
        ("辣妈", "MILF"),
        ("MILF", "MILF"),
        ("肥臀", "美尻"),
        ("虚拟现实", "VR"),
        ("VR Porn", "VR"),
        ("Students", "学生"),
        ("nurses", "护士"),
        ("Bondage", "捆绑"),
        ("Hentai", "里番"),
        ("Cosplay", "Cosplay"),
        ("BBC", "BBC"),
        ("BDSM", "BDSM"),
        ("Titty Fucking", "乳交"),
        ("Cum Swallowing", "吞精"),
        ("Doggy Style", "后入"),
        ("Cowgirl", "骑乘"),
        ("Missionary", "正常位"),
        ("Cheating", "不伦"),
        ("出轨", "不伦"),
        ("Oiled", "油腻"),
        ("Lactating", "母乳"),
        ("Stepsister", "姐妹"),
        ("Housewife", "人妻"),
        ("Shaving", "刮毛"),
        ("Dirty Talk", "淫语"),
        ("Humiliation", "羞辱"),
        ("Virgin", "童贞"),
        ("Doctor", "女医"),
        ("Webcam", "摄像头"),
        ("Bathroom", "浴室"),
    ],
)
def test_category_source_titles_map_to_canonical(raw: str, expected: str) -> None:
    assert canonicalize_tag(raw) == expected


def test_featured_labels_resolve_without_duplicates() -> None:
    labels = current_registry().rules.featured_labels
    assert labels and len(labels) == len(set(labels))
    assert all(canonicalize_tag(label) is not None for label in labels)


def test_manifest_roundtrip_and_build_list(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    covers = data_dir / "category-covers"
    covers.mkdir(parents=True)
    image = covers / "素人-abcdef1234.jpg"
    image.write_bytes(b"\xff\xd8\xff" + b"x" * 64)
    write_manifest(
        data_dir,
        [
            CategoryCoverEntry(
                slug=slugify_label("素人"),
                label="素人",
                image_file=image.name,
                aliases=("Amateur",),
                source="pornhub",
                source_title="素人",
            ),
            CategoryCoverEntry(
                slug=slugify_label("巨乳"),
                label="巨乳",
                image_file=None,
                aliases=("Big Tits",),
            ),
        ],
    )
    loaded = load_manifest(data_dir)
    assert [item.label for item in loaded] == ["素人", "巨乳"]
    rows = build_category_list(
        data_dir,
        facet_counts={"素人": 12, "巨乳": 0},
        only_with_works=False,
    )
    by_label = {row.label: row for row in rows}
    assert by_label["素人"].work_count == 12
    assert by_label["素人"].image_url == f"/api/category-covers/{image.name}"
    only = build_category_list(
        data_dir,
        facet_counts={"素人": 12, "巨乳": 0},
        only_with_works=True,
    )
    assert [row.label for row in only] == ["素人"]


def test_categories_api_returns_manifest_and_cover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("SHADOW_MDC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SHADOW_MDC_DATABASE_URL", f"sqlite:///{data_dir / 'cat.db'}")
    monkeypatch.setenv("SHADOW_MDC_REDIS_URL", "")
    covers = data_dir / "category-covers"
    covers.mkdir(parents=True)
    image = covers / "pov-test.jpg"
    image.write_bytes(b"\xff\xd8\xfffixture")
    write_manifest(
        data_dir,
        [
            CategoryCoverEntry(
                slug="pov",
                label="POV",
                image_file=image.name,
                aliases=("第一视角",),
            )
        ],
    )

    with TestClient(app) as client:
        payload = client.get("/api/categories").json()
        assert "categories" in payload
        labels = {item["label"] for item in payload["categories"]}
        assert "POV" in labels
        pov = next(item for item in payload["categories"] if item["label"] == "POV")
        assert pov["image_url"] == "/api/category-covers/pov-test.jpg"
        assert pov["work_count"] == 0
        image_response = client.get("/api/category-covers/pov-test.jpg")
        assert image_response.status_code == 200
        assert image_response.content.startswith(b"\xff\xd8\xff")
        missing = client.get("/api/category-covers/nope.jpg")
        assert missing.status_code == 404


def test_categories_include_library_tags_missing_from_curated_manifest(tmp_path: Path) -> None:
    write_manifest(tmp_path, [CategoryCoverEntry(slug="pov", label="POV", image_file=None)])
    rows = build_category_list(tmp_path, facet_counts={"POV": 2, "自定义分类": 5, "空分类": 0})
    assert [(row.label, row.work_count) for row in rows] == [("POV", 2), ("自定义分类", 5)]
    assert rows[1].image_url is None
    assert rows[1].slug == slugify_label("自定义分类")
    assert any(
        row.label == "自定义分类"
        for row in build_category_list(
            tmp_path / "without-manifest",
            facet_counts={"自定义分类": 5},
            only_with_works=True,
        )
    )


def test_custom_manifest_preserves_display_spelling_with_a_stable_id(tmp_path: Path) -> None:
    write_manifest(tmp_path, [CategoryCoverEntry(slug="custom", label="Custom Genre", image_file=None)])
    loaded = load_manifest(tmp_path)
    assert loaded[0].label == "Custom Genre"
    assert loaded[0].id == "raw:custom%20genre"
    rows = build_category_list(tmp_path, facet_counts={"custom genre": 2, "CUSTOM GENRE": 1})
    assert len(rows) == 1
    assert (rows[0].id, rows[0].label, rows[0].work_count) == ("raw:custom%20genre", "Custom Genre", 3)
