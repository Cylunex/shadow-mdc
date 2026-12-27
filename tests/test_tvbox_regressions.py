import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from shadow_mdc.db.models import Base, TvBoxPack, TvBoxPackSnapshot
from shadow_mdc.db.repository import Database
from shadow_mdc.services import tvbox
from shadow_mdc.services.tvbox_http import Download, TvBoxError
from shadow_mdc.services.tvbox_publish import BindingInput, TvBoxPublishing

ROOT = "https://example.com/root"


def site(name: str, *, searchable: int = 1) -> dict[str, object]:
    return {"name": name, "type": 1, "api": f"https://example.com/{name}", "searchable": searchable}


class Catalog:
    def __init__(self) -> None:
        self.files: dict[str, object] = {
            "/root": {"urls": [{"url": "left"}, {"url": "right"}]},
            "/left": {"sites": [site("A")]},
            "/right": {"sites": [site("B")]},
        }
        self.calls: list[httpx.URL] = []
        self.tracks = "S02E05$/bad$$$第2季第5集$/good"
        self.pages: dict[str, list[int]] = {}
        self.probes: list[str] = []

    async def fetch(self, url: str, **kwargs: object) -> Download:
        address = httpx.URL(url)
        self.calls.append(address)
        await asyncio.sleep(0)
        if address.path in self.files:
            data = self.files[address.path]
            if data is None:
                raise TvBoxError("子仓暂时不可用")
        else:
            categories = [{"type_id": 1, "type_name": "电影"}]
            if address.path == "/list-only" and not address.params:
                categories = []
            ids = self.pages.get(address.params.get("pg", "1"), [1])
            data = {
                "class": categories,
                "list": [
                    {
                        "type_id": 1 if i > 0 else 2,
                        "vod_id": i,
                        "vod_name": str(i),
                        "vod_play_from": "A$$$B",
                        "vod_play_url": self.tracks,
                    }
                    for i in ids
                ],
            }
        return Download(url, "application/json", json.dumps(data).encode())

    async def probe(self, url: str, **kwargs: object) -> str:
        path = httpx.URL(url).path
        self.probes.append(path)
        if path == "/bad":
            raise TvBoxError("线路无效")
        return "video/mp4"


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> Catalog:
    fixture = Catalog()
    monkeypatch.setattr(tvbox, "download", fixture.fetch)
    monkeypatch.setattr(tvbox, "playback_mime", fixture.probe)
    return fixture


@pytest.fixture
async def service(catalog: Catalog) -> AsyncIterator[tvbox.TvBoxService]:
    database = Database("sqlite:///:memory:")
    Base.metadata.create_all(database.engine)
    service = tvbox.TvBoxService(database)
    try:
        yield service
    finally:
        await service.close()
        database.engine.dispose()


@pytest.mark.parametrize("malformed", [None, {}, {"sites": {}}, {"sites": [{"type": 3}]}])
async def test_partial_pack_keeps_previous_members(
    service: tvbox.TvBoxService,
    catalog: Catalog,
    malformed: object,
) -> None:
    await service.import_config(ROOT, None, False)
    catalog.files["/right"] = malformed
    result = await service.import_config(ROOT, None, False)
    assert result.warnings
    assert service.packs()[0].site_count == 2
    assert {site.name for site in service.sites()} == {"A", "B"}
    assert service.packs()[0].status == "partial"
    catalog.files["/root"] = {}
    broken = await service.import_config(ROOT, None, False)
    assert broken.status == "invalid" and service.packs()[0].site_count == 2


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("empty_child", [False, True])
async def test_withdrawal_updates_search_and_published_revisions(
    service: tvbox.TvBoxService,
    catalog: Catalog,
    shared: bool,
    empty_child: bool,
) -> None:
    await service.import_config(ROOT, None, False)
    if shared:
        await service.import_config(None, json.dumps({"sites": [site("B")]}), False)
    publisher = TvBoxPublishing(service.database)
    token = publisher.issue(BindingInput(name="离线测试")).path.split("/")[-2]
    original, _ = publisher.publication(token)
    if empty_child:
        catalog.files["/right"] = {"sites": []}
    else:
        catalog.files["/root"] = {"urls": [{"url": "left"}]}
    await service.import_config(ROOT, None, False)
    assert next(pack for pack in service.packs() if pack.remote).site_count == 1
    expected = {"A", "B"} if shared else {"A"}
    assert {s.name for s in service.sites()} == expected
    catalog.calls.clear()
    await service.search("电影", 1)
    assert {u.path[1:] for u in catalog.calls} == expected
    assert {s.name for s in publisher.publication(token)[1][0].sites} == expected
    if not shared:
        with pytest.raises(LookupError):
            publisher.publication(token, original)
    catalog.files["/root"] = {"sites": []}
    assert (await service.import_config(ROOT, None, False)).status == "empty"
    assert {s.name for s in service.sites()} == ({"B"} if shared else set())
    catalog.files["/root"] = {"sites": [site("A"), site("B")]}
    await service.import_config(ROOT, None, False)
    assert {s.name for s in service.sites()} == {"A", "B"}


async def test_manifest_alias_budget_and_query_scope(service: tvbox.TvBoxService, catalog: Catalog) -> None:
    catalog.files["/root"] = {
        "storeHouse": [{"sourceUrl": "left"}],
        "sites": [
            site("list-only"),
            site("A?ac=detail"),
            site("B", searchable=0),
        ],
    }
    await service.import_config(ROOT, None, False)
    assert len(service.sites()) == 4
    assert sum(u.params.get("ac") == "list" for u in catalog.calls) == 1
    catalog.calls.clear()
    assert len((await service.search("电影", 1)).items) == 2
    assert sorted(u.path for u in catalog.calls) == ["/A", "/list-only"]
    catalog.files["/left"] = {"sites": [site(str(i)) for i in range(101)]}
    catalog.files["/root"] = {"urls": [{"url": "left"}, {"url": "right"}]}
    sites, report = await tvbox._discover(ROOT, None, False)
    assert report.warnings and report.skipped == 2
    assert len(sites) == 100 and "B" in {s.name for s in sites}


async def test_cursorless_paging_and_request_sharing(service: tvbox.TvBoxService, catalog: Catalog) -> None:
    await service.import_config(ROOT, None, False)
    key = service.sites()[0].id
    catalog.calls.clear()
    catalog.pages = {"1": [1, 2], "2": [2, 3], "3": [2, 3]}
    first, _ = await asyncio.gather(*(service.page(key, "1", "", 1) for _ in range(2)))
    assert len(catalog.calls) == 1 and first.next_page == 2
    second = await service.page(key, "1", "", 2)
    assert [card.title for card in second.items] == ["3"] and second.next_page == 3
    third = await service.page(key, "1", "", 3)
    assert third.items == [] and third.next_page is None
    assert len((await service.page(key, "1", "新查询", 2)).items) == 2
    catalog.pages = {"1": [-1], "2": [2], "3": []}
    assert (await service.page(key, "1", "", 1)).next_page == 2
    assert (await service.page(key, "1", "", 3)).next_page is None
    catalog.calls.clear()
    catalog.pages.clear()
    await asyncio.gather(*(service.detail(key, first.items[0].id) for _ in range(2)))
    assert len(catalog.calls) == 1
    catalog.files["/A"] = {
        "list": [{"type_id": 1, "vod_id": "first", "vod_name": "重复页"}],
        "pagecount": 3,
    }
    assert (await service.page(key, "1", "", 1)).next_page == 2
    duplicate = await service.page(key, "1", "", 2)
    assert not duplicate.items and duplicate.next_page == 3
    catalog.files["/A"] = {
        "list": [{"type_id": 1, "vod_id": "last", "vod_name": "第三页"}],
        "pagecount": 3,
    }
    last = await service.page(key, "1", "", 3)
    assert last.items[0].title == "第三页" and last.next_page is None


async def test_auto_fallback_reports_actual_track_and_locked_does_not_switch(
    service: tvbox.TvBoxService,
    catalog: Catalog,
) -> None:
    await service.import_config(ROOT, None, False)
    key = service.sites()[0].id
    selected, other = (await service.detail(key, "MQ")).episodes
    stream = await service.watch(key, "MQ", selected.id, stream_prefix="/stream")
    assert stream.chosen == other and stream.actual_source_id == other.id
    assert stream.fallback_reason and stream.requested_episode_id == selected.id
    assert stream.url.startswith("/stream/") and stream.headers == {}
    assert (other.season, other.number) == (2, 5)
    catalog.probes.clear()
    with pytest.raises(TvBoxError):
        await service.resolve(key, "MQ", selected.id, policy="locked")
    assert catalog.probes == ["/bad"]
    for title in ("S01E05", "S00E05", "第5集", "S02E05上", "S02E05特辑", "S02E05$/b#第2季第5集"):
        catalog.tracks = f"S02E05$/bad$$${title}$/good"
        with pytest.raises(TvBoxError):
            await service.resolve(key, "MQ", selected.id)


async def test_refresh_does_not_restore_pack_deleted_during_probe(
    service: tvbox.TvBoxService,
    catalog: Catalog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await service.import_config(ROOT, None, False)
    pack_id = service.packs()[0].id
    catalog.files["/root"] = {"sites": [site("C")]}

    async def delete_during_probe(url: str, **kwargs: object) -> Download:
        if url == ROOT:
            with service.database.session() as session:
                session.delete(session.get_one(TvBoxPackSnapshot, pack_id))
                session.flush()
                session.delete(session.get_one(TvBoxPack, pack_id))
        return await catalog.fetch(url, **kwargs)

    monkeypatch.setattr(tvbox, "download", delete_during_probe)
    refreshed = await service.import_config(ROOT, None, False)
    assert refreshed.warnings and not service.packs()
    assert "C" not in {row.name for row in service.sites(all_sites=True)}


@pytest.mark.parametrize(
    "response",
    [
        {"code": 403, "class": []},
        {"class": [{"type_id": 1, "type_name": "儿童"}]},
        {"class": "invalid"},
    ],
)
async def test_category_fallback_never_loosens_filter_or_retries_denial(
    service: tvbox.TvBoxService,
    catalog: Catalog,
    response: object,
) -> None:
    catalog.files["/A"] = response
    result = await service.import_config(None, json.dumps({"sites": [site("A")]}), False)
    assert result.sites[0].failure and len(catalog.calls) == 1


async def test_retry_only_replays_failed_search_in_original_scope(
    service: tvbox.TvBoxService,
    catalog: Catalog,
) -> None:
    await service.import_config(ROOT, None, False)
    catalog.calls.clear()
    catalog.files["/B"] = None
    page = await service.search("原查询", 2, scope="mobile")
    assert page.failures == ["B"] and len(page.items) == 1
    retry = page.retries[0]
    with pytest.raises(LookupError):
        await service.retry_search(retry.token, scope="web")
    again = await service.retry_search(retry.token, scope="mobile")
    del catalog.files["/B"]
    recovered = await service.retry_search(again.retries[0].token, scope="mobile")
    assert not recovered.failures and recovered.items[0].site_id == retry.site_id
    assert [url.path for url in catalog.calls] == ["/A", "/B", "/B", "/B"]
    assert all(url.params["wd"] == "原查询" and url.params["pg"] == "2" for url in catalog.calls)
    with pytest.raises(LookupError):
        await service.retry_search(again.retries[0].token, scope="mobile")


async def test_shared_fetch_survives_one_reader_cancelling(
    service: tvbox.TvBoxService,
    catalog: Catalog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await service.import_config(ROOT, None, False)
    key = service.sites()[0].id
    started = asyncio.Event()
    release = asyncio.Event()
    catalog.calls.clear()

    async def delayed(url: str, **kwargs: object) -> Download:
        started.set()
        await release.wait()
        return await catalog.fetch(url, **kwargs)

    monkeypatch.setattr(tvbox, "download", delayed)
    first = asyncio.create_task(service.page(key, None, "", 1))
    other = asyncio.create_task(service.page(key, None, "", 1))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert len((await other).items) == len(catalog.calls) == 1


@pytest.mark.parametrize("wrapper", [{"list": []}, {"class": []}])
async def test_unverified_direct_cms_cannot_replace_manifest_members(
    service: tvbox.TvBoxService,
    catalog: Catalog,
    wrapper: object,
) -> None:
    await service.import_config(ROOT, None, False)
    for path, expected_status in (("/right", "partial"), ("/root", "failed")):
        catalog.files[path] = wrapper
        result = await service.import_config(ROOT, None, False)
        assert result.status == expected_status and result.warnings
        assert service.packs()[0].site_count == 2
        assert {row.name for row in service.sites()} == {"A", "B"}
    # A successfully verified direct catalog is allowed to replace the old manifest.
    del catalog.files["/root"]
    result = await service.import_config(ROOT, None, False)
    assert result.status == "complete"
    assert [row.name for row in service.sites()] == ["example.com"]


@pytest.mark.parametrize(
    "lines",
    [
        "第一季$$$第二季",
        "S01$$$S02",
        "Season 1$$$Season 2",
        "正片$$$加长版",
        "上篇$$$下篇",
    ],
)
async def test_same_title_does_not_bridge_seasons_or_editions(
    service: tvbox.TvBoxService,
    catalog: Catalog,
    lines: str,
) -> None:
    await service.import_config(ROOT, None, False)
    key = service.sites()[0].id
    catalog.files["/A"] = {
        "list": [
            {
                "type_id": 1,
                "vod_id": "1",
                "vod_name": "示例",
                "vod_play_from": lines,
                "vod_play_url": "第1集$/bad$$$第1集$/good",
            }
        ]
    }
    first, second = (await service.detail(key, "MQ")).episodes
    catalog.probes.clear()
    with pytest.raises(TvBoxError):
        await service.resolve(key, "MQ", first.id)
    assert catalog.probes == ["/bad"]
    assert (await service.resolve(key, "MQ", second.id, policy="locked")).chosen == second
