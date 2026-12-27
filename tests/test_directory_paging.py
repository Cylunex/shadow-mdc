from unittest.mock import AsyncMock, Mock

import pytest

from shadow_mdc.services.openlist import (
    OpenListApiError,
    OpenListConfig,
    OpenListCredentials,
    OpenListEntry,
    OpenListService,
)
from shadow_mdc.services.pan import Pan115Client, ScanPacer
from shadow_mdc.services.pan_common import VideoListing


async def _no_delay(seconds: float) -> None:
    pass


@pytest.mark.parametrize(
    ("second", "total", "complete"),
    [("BC", 4, False), ("CD", 4, True), ("CD", 5, False), ("", 4, False)],
)
async def test_115_walk_checks_unique_entries_and_totals(second: str, total: int, complete: bool) -> None:
    client = Pan115Client(client_id="test")
    info = AsyncMock(return_value={"file_name": "root", "file_category": "0"})
    pages = AsyncMock(
        side_effect=[
            {"total": count, "items": [{"name": f"{key}.mp4", "id": key} for key in keys]}
            for count, keys in ((4, "AB"), (total, second))
        ]
    )
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(client, "get_folder_info", info)
        monkeypatch.setattr(client, "list_directory", pages)
        videos = await client.walk_videos("root", pacer=ScanPacer(sleep=_no_delay))
    assert isinstance(videos, VideoListing) and videos.complete is complete
    assert [v.file_id for v in videos] == list(dict.fromkeys("AB" + second))
    assert pages.call_count == 2


@pytest.mark.parametrize("second", ["BC", "", "CD"])
async def test_openlist_partial_pages_are_not_authoritative(second: str) -> None:
    client = Mock()
    client.list_dir = AsyncMock(
        side_effect=[
            ([OpenListEntry(name=name, path=f"/{name}", is_dir=False) for name in names], 4)
            for names in ("AB", second)
        ]
    )
    credentials = Mock()
    credentials.load.return_value = OpenListCredentials()
    service = OpenListService(
        credentials=credentials, config_loader=lambda: OpenListConfig("https://example.com", "/")
    )
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(service, "client", lambda: client)
        if second == "CD":
            entries = await service.list_all("/", pacer=ScanPacer(sleep=_no_delay))
            assert [item.name for item in entries] == list("ABCD")
        else:
            with pytest.raises(OpenListApiError, match="incomplete"):
                await service.list_all("/", pacer=ScanPacer(sleep=_no_delay))
    assert client.list_dir.call_count == 2
