import asyncio
from dataclasses import dataclass

import httpx
import pytest

from shadow_mdc.domain import IdentityHints, ProviderDescriptor, ProviderRecord
from shadow_mdc.enums import ContentFamily, QueryMode
from shadow_mdc.providers.base import HttpProvider, ProviderError, ProviderRegistry


@dataclass(frozen=True)
class FixtureProvider:
    provider_id: str
    result: ProviderRecord | None = None
    failure: ProviderError | None = None

    @property
    def descriptor(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name=self.provider_id,
            query_modes=frozenset({QueryMode.CODE}),
            families=frozenset({ContentFamily.JAV}),
        )

    async def search(self, hints: IdentityHints) -> list[ProviderRecord]:
        if self.failure is not None:
            raise self.failure
        return [self.result] if self.result is not None else []


@dataclass
class CallCounter:
    active: int = 0
    maximum: int = 0


@pytest.mark.asyncio
async def test_pool_timeout_is_not_retried_or_attributed_to_upstream() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.PoolTimeout("pool exhausted", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ProviderError) as failure:
            await HttpProvider(client, retries=3)._get_text("source", "https://example.test")
    assert calls == 1 and failure.value.reason == "pool_timeout"


@pytest.mark.asyncio
async def test_access_denial_immediately_cools_down_source() -> None:
    registry = ProviderRegistry(
        [
            FixtureProvider("blocked", failure=ProviderError("blocked", "blocked", "status=403")),
        ]
    )
    hints = IdentityHints(term="TEST-123", mode=QueryMode.CODE, code="TEST-123")
    assert (await registry.search(hints)).failures[0].reason == "blocked"
    assert (await registry.search(hints)).failures[0].reason == "cooldown"


@pytest.mark.parametrize("late_response", ["success", "shorter_limit"])
async def test_inflight_response_cannot_shorten_provider_backoff(late_response: str) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    class ConcurrentProvider(FixtureProvider):
        async def search(self, hints: IdentityHints) -> list[ProviderRecord]:
            calls.append(hints.term)
            if hints.term == "TEST-001":
                entered.set()
                await release.wait()
                if late_response == "success":
                    return []
                raise ProviderError("fixture", "rate_limited", "busy", retry_after_seconds=1)
            raise ProviderError("fixture", "rate_limited", "busy", retry_after_seconds=120)

    registry = ProviderRegistry([ConcurrentProvider("fixture")])
    first = IdentityHints(term="TEST-001", mode=QueryMode.CODE, code="TEST-001")
    second = IdentityHints(term="TEST-002", mode=QueryMode.CODE, code="TEST-002")
    pending = asyncio.create_task(registry.search(first))
    await asyncio.wait_for(entered.wait(), timeout=2)
    try:
        assert (await registry.search(second)).failures[0].reason == "rate_limited"
    finally:
        release.set()
        await pending
    retry_in = registry.health_snapshot()[0]["retry_in_seconds"]
    assert isinstance(retry_in, int) and retry_in > 60
    assert (await registry.search(second)).failures[0].reason == "cooldown"
    assert calls == ["TEST-001", "TEST-002"]


@dataclass(frozen=True)
class LimitedProvider:
    provider_id: str
    counter: CallCounter

    @property
    def descriptor(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name=self.provider_id,
            query_modes=frozenset({QueryMode.CODE}),
            families=frozenset({ContentFamily.JAV}),
        )

    async def search(self, hints: IdentityHints) -> list[ProviderRecord]:
        self.counter.active += 1
        self.counter.maximum = max(self.counter.maximum, self.counter.active)
        await asyncio.sleep(0.01)
        self.counter.active -= 1
        return []


@pytest.mark.asyncio
async def test_one_source_cannot_exhaust_its_pool_or_global_slots() -> None:
    counter = CallCounter()
    other = CallCounter()
    registry = ProviderRegistry(
        [
            LimitedProvider("busy", counter),
            LimitedProvider("other", other),
        ],
        max_concurrent_calls=8,
        max_concurrent_per_provider=2,
    )
    hints = IdentityHints(term="TEST-123", mode=QueryMode.CODE, code="TEST-123")
    await asyncio.gather(
        *(registry.search(hints, provider_ids=("busy",)) for _ in range(8)),
        registry.search(hints, provider_ids=("other",)),
    )
    assert counter.maximum == 2 and other.maximum == 1


async def test_same_query_shares_only_inflight_work_and_survives_one_cancel() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    class TrackingProvider:
        descriptor = ProviderDescriptor(
            id="fixture",
            name="fixture",
            query_modes=frozenset({QueryMode.CODE}),
            families=frozenset(),
        )

        async def search(self, hints: IdentityHints) -> list[ProviderRecord]:
            calls.append(hints.term)
            entered.set()
            await release.wait()
            return []

    registry = ProviderRegistry([TrackingProvider()])
    hints = IdentityHints(term="ABC-123", mode=QueryMode.CODE, code="ABC-123")
    first = asyncio.create_task(registry.search(hints))
    await entered.wait()
    other = asyncio.create_task(registry.search(hints))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert not (await other).failures
    assert calls == ["ABC-123"]
    await registry.search(hints)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_source_queue_wait_is_bounded_without_blaming_upstream() -> None:
    registry = ProviderRegistry(
        [LimitedProvider("busy", CallCounter())], max_concurrent_per_provider=1, call_timeout_seconds=0.001
    )
    hints = IdentityHints(term="TEST-123", mode=QueryMode.CODE, code="TEST-123")
    # Hold all global capacity to distinguish queue pressure from an upstream timeout.
    for _ in range(16):
        await registry._call_slots.acquire()
    try:
        results = await asyncio.gather(*(registry.search(hints) for _ in range(5)))
    finally:
        for _ in range(16):
            registry._call_slots.release()
    reasons = [result.failures[0].reason for result in results]
    assert reasons == ["capacity_timeout"] * 5
    assert registry.health_snapshot()[0]["failures"] == 0


@pytest.mark.asyncio
async def test_provider_failure_does_not_hide_other_results() -> None:
    record = ProviderRecord(
        provider="healthy",
        external_id="1",
        code="SSIS-123",
        title="Fixture",
        family=ContentFamily.JAV,
    )
    registry = ProviderRegistry(
        [
            FixtureProvider("healthy", result=record),
            FixtureProvider("blocked", failure=ProviderError("blocked", "blocked", "challenge")),
        ]
    )

    batch = await registry.search(
        IdentityHints(term="SSIS-123", mode=QueryMode.CODE, family=ContentFamily.JAV, code="SSIS-123")
    )

    assert batch.records == (record,)
    assert batch.failures[0].provider == "blocked"
    assert batch.failures[0].reason == "blocked"


@pytest.mark.asyncio
async def test_ineligible_provider_is_not_called() -> None:
    registry = ProviderRegistry([FixtureProvider("jav")])
    batch = await registry.search(IdentityHints(term="free title", mode=QueryMode.TEXT))

    assert batch.records == ()
    assert batch.failures == ()


@pytest.mark.asyncio
async def test_repeated_network_failure_enters_temporary_cooldown() -> None:
    registry = ProviderRegistry(
        [FixtureProvider("offline", failure=ProviderError("offline", "network", "down"))],
        failure_threshold=1,
        cooldown_seconds=60,
    )
    hints = IdentityHints(
        term="SSIS-123",
        mode=QueryMode.CODE,
        family=ContentFamily.JAV,
        code="SSIS-123",
    )

    first = await registry.search(hints)
    second = await registry.search(hints)

    assert first.failures[0].reason == "network"
    assert second.failures[0].reason == "cooldown"


@pytest.mark.asyncio
async def test_provider_calls_are_globally_limited() -> None:
    counter = CallCounter()
    registry = ProviderRegistry(
        [LimitedProvider(f"source-{index}", counter) for index in range(6)],
        max_concurrent_calls=2,
    )

    await registry.search(
        IdentityHints(
            term="SSIS-123",
            mode=QueryMode.CODE,
            family=ContentFamily.JAV,
            code="SSIS-123",
        )
    )

    assert counter.maximum == 2


@pytest.mark.asyncio
async def test_http_provider_retries_transient_status() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503 if attempts < 3 else 200, text="ready", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HttpProvider(client, retries=2)
        assert await provider._get_text("fixture", "https://example.test") == "ready"

    assert attempts == 3


@pytest.mark.asyncio
async def test_http_provider_reports_connect_timeout_without_empty_detail() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HttpProvider(client, retries=0)
        with pytest.raises(ProviderError) as captured:
            await provider._get_text("fixture", "https://example.test")

    assert captured.value.reason == "connect_timeout"
    assert "ConnectTimeout" in captured.value.detail


@pytest.mark.asyncio
async def test_fc2_code_routes_to_fc2_specialist_providers() -> None:
    called: list[str] = []

    @dataclass(frozen=True)
    class TrackingProvider:
        provider_id: str
        modes: frozenset[QueryMode] = frozenset({QueryMode.CODE})
        families: frozenset[ContentFamily] = frozenset({ContentFamily.JAV})
        skip_fc2: bool = False

        @property
        def descriptor(self) -> ProviderDescriptor:
            return ProviderDescriptor(
                id=self.provider_id,
                name=self.provider_id,
                query_modes=self.modes,
                families=self.families,
            )

        async def search(self, hints: IdentityHints) -> list[ProviderRecord]:
            called.append(self.provider_id)
            if self.skip_fc2 and (hints.code or "").startswith("FC2-"):
                return []
            return []

    registry = ProviderRegistry(
        [
            TrackingProvider("r18dev", skip_fc2=True),
            TrackingProvider("fc2club"),
            TrackingProvider("fc2hub"),
            TrackingProvider("fc2contents"),
            TrackingProvider("paipancon"),
            TrackingProvider("javdb"),
        ]
    )
    await registry.search(
        IdentityHints(
            term="FC2-3131319",
            mode=QueryMode.CODE,
            family=ContentFamily.JAV,
            code="FC2-3131319",
        )
    )
    assert set(called) == {"fc2club", "fc2hub", "fc2contents", "paipancon", "javdb", "r18dev"}
