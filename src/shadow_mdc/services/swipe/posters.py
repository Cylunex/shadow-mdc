"""Small, process-local poster cache shared across renewed playback tickets."""

import json
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from hashlib import sha256
from time import monotonic

from ...singleflight import SingleFlight
from ..tvbox_stream import playback_account

type Poster = tuple[bytes, str]


class PosterCache:
    def __init__(self, *, max_bytes: int = 12 * 1024 * 1024) -> None:
        self._flights = SingleFlight[Poster](cancel_when_unused=True)
        self._entries: OrderedDict[bytes, tuple[float, Poster]] = OrderedDict()
        self._size = 0
        self._limit = max_bytes

    async def get(
        self, site: str, revision: str, resource: str, fetch: Callable[[], Awaitable[Poster]]
    ) -> Poster:
        scope = json.dumps([playback_account.get(), site, revision, resource])
        key = sha256(scope.encode()).digest()
        cached = self._entries.get(key)
        if cached:
            if cached[0] > monotonic():
                self._entries.move_to_end(key)
                return cached[1]
            del self._entries[key]
            self._size -= len(cached[1][0])

        async def load() -> Poster:
            result = await fetch()
            size = len(result[0])
            if 0 < size <= min(self._limit, 1024 * 1024):
                self._entries[key] = (monotonic() + 180, result)
                self._size += size
                while self._size > self._limit or len(self._entries) > 192:
                    _, (_, removed) = self._entries.popitem(last=False)
                    self._size -= len(removed[0])
            return result

        return await self._flights.run(key.hex(), load)
