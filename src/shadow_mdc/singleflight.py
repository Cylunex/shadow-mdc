"""Share in-flight requests across concurrent callers without caching results."""

import asyncio
from collections.abc import Awaitable, Callable


class SingleFlight[T]:
    """Coalesce concurrent calls per key into one in-flight task.

    Waiters share the task's result or exception. Cancelling one waiter does
    not cancel the call for others. Optionally stop when all waiters leave.
    """

    def __init__(self, *, cancel_when_unused: bool = False) -> None:
        self._tasks: dict[str, asyncio.Task[T]] = {}
        self._cancel_when_unused = cancel_when_unused
        self._waiters: dict[asyncio.Task[T], int] = {}

    def in_flight(self, key: str) -> bool:
        task = self._tasks.get(key)
        return task is not None and not task.done()

    async def run(self, key: str, factory: Callable[[], Awaitable[T]]) -> T:
        task = self._tasks.get(key)
        if task is None or task.done():

            async def runner() -> T:
                return await factory()

            task = asyncio.ensure_future(runner())
            self._tasks[key] = task

            def _forget(done: asyncio.Task[T], key: str = key) -> None:
                if self._tasks.get(key) is done:
                    self._tasks.pop(key, None)
                if not done.cancelled():
                    done.exception()  # mark retrieved; waiters re-raise it

            task.add_done_callback(_forget)
        if not self._cancel_when_unused:
            return await asyncio.shield(task)
        self._waiters[task] = self._waiters.get(task, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            self._waiters[task] -= 1
            if not self._waiters[task]:
                del self._waiters[task]
                if self._tasks.get(key) is task:
                    self._tasks.pop(key)
                if not task.done():
                    task.cancel()
