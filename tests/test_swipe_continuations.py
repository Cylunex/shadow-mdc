from pathlib import Path
from typing import cast

import httpx
import pytest

from shadow_mdc.config import Settings
from shadow_mdc.services.swipe.content import Card, Episode, Page
from shadow_mdc.services.swipe.feed import FeedPage, FeedRequest, Lane, Source, Sources, SwipeHub
from shadow_mdc.services.swipe.queue import Group
from shadow_mdc.services.tvbox import TvBoxService
from shadow_mdc.services.tvbox_http import TvBoxError


def card(key: str) -> Card:
    return Card(id=key, title=key, site="hpp:a", cover=None, ticket="test")


def test_real_episode_keys_do_not_follow_default_or_position() -> None:
    group = Group("work", "Test", [], online=[card("movie")])
    default = group.choices()[0].id
    first = Episode(id="one", playlistId="A", title="1")
    second = Episode(id="one", playlistId="B", title="1")
    group.episodes["hpp:a", "movie"] = [first, second]
    before = [e.id for e in group.choices()]
    assert len(set([default, *before])) == 3
    group.episodes["hpp:a", "movie"] = [second, first]
    assert [e.id for e in group.choices()] == before[::-1]


type Results = dict[str | None, tuple[list[str], str | None] | None]


class OfflineHub(SwipeHub):
    def __init__(self, path: Path, **answers: Results) -> None:
        super().__init__(Settings(data_dir=path))
        self.answers = answers
        self.calls: list[tuple[str, str | None]] = []
        self.version = "1"

    async def directory(self, client: httpx.AsyncClient, tvbox: TvBoxService) -> Sources:
        return Sources(
            sites=[
                Source(id="hpp:" + name, name=name, kind="hpp", capabilities=["search"], version=self.version)
                for name in self.answers
            ],
            unavailable=0,
        )

    async def _read(
        self, lane: Lane, query: FeedRequest, client: httpx.AsyncClient, tvbox: TvBoxService, prefix: str
    ) -> Page | None:
        self.calls.append((lane.source.name, lane.cursor))
        row = self.answers[lane.source.name][lane.cursor]
        return Page(items=[card(key) for key in row[0]], nextCursor=row[1]) if row else None

    async def search(
        self,
        cursor: str | None = None,
        query: str = "Q",
        limit: int = 12,
        owner: str = "",
    ) -> FeedPage:
        request = FeedRequest(
            sites=["hpp:" + name for name in self.answers], query=query, cursor=cursor, limit=limit
        )
        return await self.feed(
            cast(httpx.AsyncClient, None), cast(TvBoxService, None), request, "/test", owner=owner
        )


@pytest.mark.parametrize("middle", [[], ["1", "2"]])
async def test_skip_duplicate_or_empty_and_keep_pending(tmp_path: Path, middle: list[str]) -> None:
    hub = OfflineHub(
        tmp_path, a={None: (["1", "2"], "second"), "second": (middle, "third"), "third": (["3"], None)}
    )
    first = await hub.search(limit=1)
    second = await hub.search(first.nextCursor, limit=1)
    last = await hub.search(second.nextCursor)
    assert [c.id for p in (first, second, last) for c in p.items] == ["1", "2", "3"]
    assert not last.hasMore and len(hub.calls) == 3


async def test_empty_cursor_cycle_and_zero_new_budget(tmp_path: Path) -> None:
    endless: Results = {None: ([], "0")}
    for index in range(10):
        endless[str(index)] = ([], str(index + 1))
    fixtures: list[Results] = [
        {None: ([], "A"), "A": ([], "B"), "B": ([], "A")},
        endless,
    ]
    for pages in fixtures:
        hub = OfflineHub(tmp_path, a=pages)
        current = await hub.search()
        while current.hasMore and len(hub.calls) < 10:
            current = await hub.search(current.nextCursor)
        assert len(hub.calls) <= 5 and not current.hasMore
        assert len(set(hub.calls)) == len(hub.calls)
        assert current.stops[0].site == "hpp:a"


async def test_retry_is_bound_to_failed_page_query_and_revision(tmp_path: Path) -> None:
    hub = OfflineHub(
        tmp_path,
        a={None: (["1"], "2"), "2": (["3"], None)},
        b={None: (["1"], "opaque"), "opaque": None},
        c={None: (["1"], None)},
    )
    first = await hub.search()
    page = await hub.search(first.nextCursor)
    assert page.failures == ["b"] and not page.hasMore
    ticket = page.retries[0].cursor
    assert ticket != "opaque"
    with pytest.raises(LookupError):
        await hub.search(ticket, "other")
    with pytest.raises(LookupError):
        await hub.search(ticket, owner="other")
    with pytest.raises(TvBoxError):
        await hub.search(ticket)
    hub.answers["b"]["opaque"] = (["1", "2"], None)
    assert [c.id for c in (await hub.search(ticket)).items] == ["2"]
    assert hub.calls[5:] == [("b", "opaque"), ("b", "opaque")]
    hub.version = "2"
    with pytest.raises(LookupError):
        await hub.search(ticket)


async def test_failed_source_is_not_implicitly_replayed(tmp_path: Path) -> None:
    hub = OfflineHub(tmp_path, a={None: (["1"], None)}, b={None: None}, c={None: (["2"], None)})
    page = await hub.search()
    assert not page.hasMore and [e.id for e in page.items] == ["1", "2"]
    retry = page.retries[0].cursor
    with pytest.raises(TvBoxError):
        await hub.search(retry)
    hub.answers["b"][None] = ([], None)
    empty = await hub.search(retry)
    assert not empty.items and not empty.failures
    assert [hub.calls.count((site, None)) for site in "abc"] == [1, 3, 1]
    broken = OfflineHub(tmp_path, a={None: None}, b={None: None})
    with pytest.raises(TvBoxError):
        await broken.search()
