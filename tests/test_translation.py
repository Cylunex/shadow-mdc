import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from shadow_mdc.db.models import SourceSnapshot
from shadow_mdc.db.repository import Database, Repository
from shadow_mdc.domain import ProviderRecord
from shadow_mdc.enums import ContentFamily
from shadow_mdc.services.translation import (
    GoogleTitleTranslator,
    GoogleTranslateBackend,
    TranslationCache,
    needs_translation,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("manual_edit", [False, True])
async def test_translation_releases_writer_and_preserves_concurrent_edits(
    tmp_path: Path, manual_edit: bool
) -> None:
    database_path = tmp_path / "translation.db"
    database = Database(f"sqlite:///{database_path}")
    database.initialize()
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        field = "title" if not requests else "plot"
        # The previous ingest/translation write cannot hold the writer lock.
        with sqlite3.connect(database_path, timeout=0.1) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if manual_edit:
                connection.execute(
                    "UPDATE works SET title=?, field_sources=?, field_locks=?",
                    ("人工标题", '{"title":"local-manual"}', '["title"]'),
                )
        requests.append(field)
        return httpx.Response(200, json=[[["中文标题" if field == "title" else "中文剧情"]]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client,
            TranslationCache(tmp_path / "cache.db"),
            enabled=True,
            endpoint="https://translate.example/translate",
            target_language="zh-CN",
        )
        with database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id="one",
                    title="Original title",
                    plot="Original plot",
                    family=ContentFamily.JAV,
                ),
                overwrite=True,
            )
            result = await translator.translate_work(repo, work)
            assert work.title == ("人工标题" if manual_edit else "中文标题")
            assert work.plot == "中文剧情"
            if manual_edit:
                assert work.field_sources["title"] == "local-manual"
            assert result.status == "translated"
            assert requests == ["title", "plot"]


@pytest.mark.asyncio
async def test_title_translation_preserves_source_snapshot_and_uses_cache(tmp_path: Path) -> None:
    requests = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.url.params["sl"] == "auto"
        assert request.url.params["tl"] == "zh-CN"
        return httpx.Response(
            200,
            json=[[["邻居的垃圾房", "隣人のゴミ部屋", None, None]], None, "ja"],
        )

    database = Database(f"sqlite:///{tmp_path / 'translation.db'}")
    database.initialize()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client,
            TranslationCache(tmp_path / "translations.db"),
            enabled=True,
            endpoint="https://translate.example/translate_a/single",
            target_language="zh-CN",
        )
        with database.session() as session:
            repo = Repository(session)
            source = "隣人のゴミ部屋"
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id="fixture-1",
                    code="TEST-001",
                    title=source,
                    original_title=source,
                    family=ContentFamily.JAV,
                    language="ja",
                ),
                overwrite=True,
            )

            first = await translator.translate_work(repo, work)
            second = await translator.translate_work(repo, work)

            assert first.status == "translated"
            assert second.status == "translated"
            assert requests == 1
            assert work.title == "邻居的垃圾房"
            assert work.original_title == source
            assert work.field_sources["title"] == "translation:google"
            snapshot = session.scalar(select(SourceSnapshot).where(SourceSnapshot.work_id == work.id))
            assert snapshot is not None
            assert snapshot.payload["title"] == source


def test_translation_language_gate_skips_existing_chinese() -> None:
    assert needs_translation("这是中文标题", "jav") is False
    assert needs_translation("隣人のゴミ部屋", "jav") is True
    assert needs_translation("Korean title", "western") is True
    assert needs_translation("English title", "chinese") is False


@pytest.mark.asyncio
async def test_local_catalog_title_is_not_translated(tmp_path: Path) -> None:
    requests = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, json=[[["不应调用", str(request.url), None, None]]])

    database = Database(f"sqlite:///{tmp_path / 'translation.db'}")
    database.initialize()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client,
            TranslationCache(tmp_path / "translations.db"),
            enabled=True,
            endpoint="https://translate.example/translate_a/single",
            target_language="zh-CN",
        )
        with database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="local-path",
                    external_id="local-1",
                    title="meowsex_v3-5",
                    family=ContentFamily.UNKNOWN,
                ),
                overwrite=True,
            )

            result = await translator.translate_work(repo, work)

    assert result.status == "skipped"
    assert result.detail == "local title"
    assert requests == 0


@pytest.mark.asyncio
async def test_plot_translation_preserves_original_plot(tmp_path: Path) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        source = request.url.params.get("q") or ""
        translated = "这是中文剧情译文" if "隠された秘密" in source else "邻居的垃圾房"
        return httpx.Response(
            200,
            json=[[[translated, source, None, None]], None, "ja"],
        )

    database = Database(f"sqlite:///{tmp_path / 'translation.db'}")
    database.initialize()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client,
            TranslationCache(tmp_path / "translations.db"),
            enabled=True,
            endpoint="https://translate.example/translate_a/single",
            target_language="zh-CN",
            translate_plot=True,
        )
        with database.session() as session:
            repo = Repository(session)
            source_title = "隣人のゴミ部屋"
            source_plot = "隣人のゴミ部屋に隠された秘密。"
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id="fixture-plot-1",
                    code="TEST-PLOT-001",
                    title=source_title,
                    original_title=source_title,
                    plot=source_plot,
                    family=ContentFamily.JAV,
                    language="ja",
                ),
                overwrite=True,
            )
            result = await translator.translate_work(repo, work)
            assert result.status == "translated"
            assert work.title == "邻居的垃圾房"
            assert work.original_title == source_title
            assert work.original_plot == source_plot
            assert work.plot == "这是中文剧情译文"
            assert work.field_sources["plot"].startswith("translation:")
            assert work.field_sources.get("original_plot")


@pytest.mark.asyncio
async def test_translation_skips_when_work_deleted_mid_request(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'deleted.db'}")
    database.initialize()
    work_id = ""

    def handle(request: httpx.Request) -> httpx.Response:
        with database.session() as other_session:
            Repository(other_session).delete_work(work_id)
        return httpx.Response(200, json=[[["译文", "テストタイトル", None, None]], None, "ja"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client,
            TranslationCache(tmp_path / "translations.db"),
            enabled=True,
            endpoint="https://translate.example/translate_a/single",
            target_language="zh-CN",
            translate_plot=False,
        )
        with database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id="fixture-del-1",
                    code="TEST-DEL-001",
                    title="テストタイトル",
                    original_title="テストタイトル",
                    family=ContentFamily.JAV,
                    language="ja",
                ),
                overwrite=True,
            )
            work_id = work.id
            result = await translator.translate_work(repo, work)
    assert result.status == "skipped"
    assert result.detail == "work deleted during translation"


@pytest.mark.parametrize("failure", ["503", "429", "timeout"])
async def test_google_retries_transient_failure_once(failure: str) -> None:
    requests = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 1:
            if failure == "timeout":
                raise httpx.ConnectTimeout("test timeout", request=request)
            return httpx.Response(int(failure), headers={"Retry-After": "0"})
        return httpx.Response(200, json=[[["译文"]]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        backend = GoogleTranslateBackend(client, "https://example.com/translate")
        assert await backend.translate("Fixture", target_language="zh-CN") == "译文"
    assert requests == 2


@pytest.mark.parametrize(
    ("status", "expected_requests", "second_detail"),
    [(429, 1, "google:cooldown"), (403, 2, "google:HTTP 403"), (502, 4, "google:HTTP 502")],
)
async def test_translation_limits_retries_and_redacts_error_details(
    tmp_path: Path,
    status: int,
    expected_requests: int,
    second_detail: str,
) -> None:
    database = Database(f"sqlite:///{tmp_path / 'retry.db'}")
    database.initialize()
    requests = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        headers = {"Retry-After": "60"} if status == 429 else {}
        return httpx.Response(status, headers=headers, text="private response")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client,
            TranslationCache(tmp_path / "cache.db"),
            enabled=True,
            endpoint="https://example.com/translate",
            target_language="zh-CN",
        )
        with database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id="one",
                    title="Original title",
                    plot="Original plot",
                    family=ContentFamily.JAV,
                ),
                overwrite=True,
            )
            results = await translator.translate_fields(repo, work, fields=("title", "plot"))
            assert [r.status for r in results] == ["failed", "failed"]
            assert [r.detail for r in results] == [f"google:HTTP {status}", second_detail]
            assert (work.title, work.plot) == ("Original title", "Original plot")
    assert requests == expected_requests


async def test_google_limits_inflight_requests() -> None:
    active = peak = 0

    async def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return httpx.Response(200, json=[[["译文"]]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        backend = GoogleTranslateBackend(client, "https://example.com/translate")
        await asyncio.gather(*(backend.translate(str(i), target_language="zh-CN") for i in range(8)))
    assert peak == 2


async def test_translation_preserves_unlocked_manual_edit_with_same_original(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'manual.db'}")
    database.initialize()

    def handle(_request: httpx.Request) -> httpx.Response:
        with database.session() as other:
            editor = Repository(other)
            current = editor.get_work(work_id)
            assert current is not None
            editor.update_work_fields(current, title="人工补录", lock_edited=False)
        return httpx.Response(200, json=[[["迟到的译文"]]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client,
            TranslationCache(tmp_path / "cache.db"),
            enabled=True,
            endpoint="https://example.com/translate",
            target_language="zh-CN",
            translate_plot=False,
        )
        with database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id="one",
                    title="Fixture title",
                    original_title="Fixture title",
                    family=ContentFamily.JAV,
                ),
                overwrite=True,
            )
            work_id = work.id
            assert (await translator.translate_work(repo, work)).status == "skipped"
            assert not translator.work_needs_translation(work)
            assert (await translator.translate_work(repo, work)).status == "skipped"
            assert work.title == "人工补录"


async def test_google_splits_long_encoded_query_at_sentences_and_keeps_paragraphs() -> None:
    chunks: list[str] = []
    sentence = "あ" * 540 + "。"
    source = sentence + "\n" + sentence + sentence + "🌍" * 700

    def handle(request: httpx.Request) -> httpx.Response:
        assert len(request.url.query) < 7000
        chunks.append(request.url.params["q"])
        return httpx.Response(200, json=[[[f"译文{len(chunks)}"]]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        backend = GoogleTranslateBackend(client, "https://example.com/translate")
        translated = await backend.translate(source, target_language="zh-CN")
    assert "".join(chunks) == source.replace("\n", "")
    assert chunks[:2] == [sentence, sentence]
    assert translated.startswith("译文1\n译文2")
    assert translated.endswith(f"译文{len(chunks)}")


async def test_google_failed_chunk_does_not_cache_or_apply_partial_plot(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'long.db'}")
    database.initialize()
    cache = TranslationCache(tmp_path / "cache.db")
    source = "あ" * 2500
    requests = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 2:
            return httpx.Response(400)
        return httpx.Response(200, json=[[["译文"]]])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        translator = GoogleTitleTranslator(
            client, cache, enabled=True, endpoint="https://example.com/translate", target_language="zh-CN"
        )
        with database.session() as session:
            repo = Repository(session)
            work = repo.upsert_provider_record(
                ProviderRecord(
                    provider="fixture",
                    external_id="one",
                    title="标题",
                    plot=source,
                    family=ContentFamily.JAV,
                ),
                overwrite=True,
            )
            result = await translator.translate_work(repo, work)
            assert result.status == "failed" and result.detail == "google:HTTP 400"
            assert work.plot == source
            assert cache.get(source, "zh-CN", "plot") is None
    assert requests == 2
