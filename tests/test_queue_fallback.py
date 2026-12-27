from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from shadow_mdc.api import Runtime
from shadow_mdc.services.swipe.catalog import PlayRequest, Quality, Resolved
from shadow_mdc.services.swipe.content import Card, Episode
from shadow_mdc.services.swipe.queue import Group, PlaybackQueue
from shadow_mdc.services.swipe.tube import ExternalPlayback

PREFIX = "/api/media/v1/swipe"
PAGE = "https://example.com/videos/one"
MAIN = Episode(id="main", title="正片")
OFFICIAL = Resolved(chosen=MAIN, episodes=[MAIN], qualities=[], official_page=PAGE, expiresAt=None)
STREAM = Resolved(
    chosen=MAIN,
    episodes=[MAIN],
    expiresAt=None,
    qualities=[Quality(label="HD", url="/stream", mime_type="video/mp4", source_id="one")],
)


def group_with_sources(count: int) -> Group:
    cards = [
        Card(id=str(i), site=f"tube:site{i}", title="Test", ticket=f"t{i}", cover=None) for i in range(count)
    ]
    return Group("work", "Test", [], cards)


@pytest.mark.parametrize("external_error", [True, False])
async def test_auto_continues_after_official_only_but_explicit_selection_stays_locked(
    external_error: bool,
) -> None:
    group = group_with_sources(2)
    queue = PlaybackQueue()
    card = queue.issue(PREFIX, group)
    rt = Mock(spec=Runtime)
    rt.tvbox = Mock()
    rt.swipe = Mock()
    external = ExternalPlayback(PAGE) if external_error else OFFICIAL
    resolve = rt.swipe.resolve = AsyncMock(side_effect=[external, STREAM, external])
    async with httpx.AsyncClient() as client:
        automatic = await queue.resolve(rt, client, PlayRequest(ticket=card.ticket), PREFIX)
        assert automatic.qualities == STREAM.qualities and not automatic.official_page
        assert automatic.chosen == automatic.episodes[1]
        locked = PlayRequest(ticket=card.ticket, selection=automatic.episodes[0], policy="locked")
        result = await queue.resolve(rt, client, locked, PREFIX)
        assert result.official_page == PAGE and not result.qualities
        assert result.chosen == locked.selection
        assert [call.args[2].site for call in resolve.await_args_list] == [
            "tube:site0",
            "tube:site1",
            "tube:site0",
        ]


async def test_official_only_can_be_offered_after_bounded_fallback() -> None:
    group = group_with_sources(4)
    queue = PlaybackQueue()
    card = queue.issue(PREFIX, group)
    rt = Mock(spec=Runtime)
    rt.tvbox = Mock()
    rt.swipe = Mock()
    resolve = rt.swipe.resolve = AsyncMock(side_effect=[OFFICIAL, LookupError(), TimeoutError(), STREAM])
    async with httpx.AsyncClient() as client:
        result = await queue.resolve(rt, client, PlayRequest(ticket=card.ticket), PREFIX)
    assert resolve.await_count == 3
    assert result.official_page == PAGE and result.chosen == result.episodes[0]
    assert len(result.episodes) == 4
