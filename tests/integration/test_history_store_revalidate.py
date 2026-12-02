# market-data-hub - FastAPI data service for market and company data
# Copyright (C) 2026  Market Data Hub Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Stale-while-revalidate and transaction count of the history store (real PostgreSQL)."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.config import settings
from app.models.price import PriceBar
from app.observability.metrics import REGISTRY
from app.store import engine
from app.store.repository import SeriesKey
from app.store.sync import HistorySync, Loaded, Profile, cancel_background_tasks
from app.utils.errors import DataNotFoundError, ProviderTimeoutError

pytestmark = pytest.mark.integration

WED_SESSION = datetime(2026, 11, 11, 16, 0, tzinfo=UTC)  # Wed 11:00 ET
SATURDAY = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
KEY = SeriesKey("prices", "AAPL", "ibkr", "1d")
PROFILE = Profile("prices", "1d")
START = datetime(2026, 10, 1, tzinfo=UTC)


def bar(day: date) -> PriceBar:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    value = Decimal(100)
    return PriceBar(
        symbol="AAPL",
        start=start,
        end=start,
        open=value,
        high=value + 1,
        low=value - 1,
        close=value,
        volume=10,
        provider="ibkr",
        source_instrument="AAPL.US",
    )


class FakeProvider:
    """Daily weekday bars; records every requested range."""

    def __init__(self, first: date, last: date) -> None:
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        self.bars = {d: bar(d) for d in days if d.weekday() < 5}
        self.calls: list[tuple[datetime, datetime]] = []

    async def __call__(self, start: datetime, end: datetime) -> Loaded[PriceBar]:
        self.calls.append((start, end))
        items = [
            b for d, b in sorted(self.bars.items()) if start.date() <= d <= end.date()
        ]
        return Loaded(items=items, source_instrument="AAPL.US")


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "HISTORY_STORE_RESYNC_SECONDS", 300)
    monkeypatch.setattr(settings, "HISTORY_STORE_OVERLAP_BARS", 5)
    monkeypatch.setattr(settings, "HISTORY_STORE_REVALIDATE_IN_BACKGROUND", True)


@pytest.fixture(autouse=True)
async def _no_leftover_tasks():
    yield
    await cancel_background_tasks()


def serve(sync, loader, now, **kw):
    return sync.serve(KEY, PROFILE, START, now, loader, now=now, **kw)


def transactions(operation: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "mdh_db_operation_duration_seconds_count",
            {"route": "other", "operation": operation, "status": "ok"},
        )
        or 0.0
    )


async def settle() -> None:
    """Wait for running background tail loads."""
    from app.store.sync import _background_tasks

    await asyncio.gather(*list(_background_tasks), return_exceptions=True)


async def test_store_hit_uses_one_read_and_no_write_transaction(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, SATURDAY)  # full load
    reads, writes = transactions("read"), transactions("write")

    result = await serve(sync, prov, SATURDAY + timedelta(hours=1))

    assert result.result == "store"
    assert transactions("read") == reads + 1
    assert transactions("write") == writes
    assert len(prov.calls) == 1


async def test_new_series_is_created_by_a_write(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    writes = transactions("write")
    result = await serve(sync, prov, SATURDAY)
    assert result.result == "full_load"
    assert transactions("write") > writes  # series creation and the stored bars


async def test_revalidate_answers_before_the_provider_and_loads_once(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)  # full load: covered through Nov 10
    gate = asyncio.Event()

    async def slow(start, end):
        await gate.wait()
        return await prov(start, end)

    later = WED_SESSION + timedelta(minutes=20)
    results = await asyncio.gather(*(serve(sync, slow, later) for _ in range(10)))

    assert {r.result for r in results} == {"revalidate"}
    assert not any(r.stale for r in results)
    assert len(prov.calls) == 1  # the response did not wait for the provider
    gate.set()
    await settle()
    assert len(prov.calls) == 2  # exactly one tail load for ten requests

    # The background load stored nothing for the forming bar but remembers it
    follow_up = await serve(sync, prov, later + timedelta(seconds=30))
    assert follow_up.result == "store"
    assert follow_up.items[-1].start.date() == date(2026, 11, 11)
    assert len(prov.calls) == 2


async def test_no_cache_request_still_blocks_on_the_provider(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)
    later = WED_SESSION + timedelta(minutes=20)

    result = await serve(sync, prov, later, force=True)

    assert result.result == "tail_sync"
    assert len(prov.calls) == 2


async def test_background_failure_marks_the_next_request_stale(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)

    async def failing(start, end):
        raise ProviderTimeoutError("ibkr")

    later = WED_SESSION + timedelta(minutes=20)
    first = await serve(sync, failing, later)
    assert first.result == "revalidate" and not first.stale
    await settle()

    async with engine.session_scope() as session:
        from app.store import repository

        series = await repository.get_series(session, KEY)
    assert series.sync_failed_at == later  # recorded like a failed tail sync

    again = await serve(sync, failing, later + timedelta(seconds=30))
    assert again.stale and again.stale_reason == "PROVIDER_TIMEOUT"
    assert again.items[-1].start.date() == date(2026, 11, 10)


async def test_unexpected_background_error_is_throttled(db):
    """A non-AppError counts as an attempt: no provider call per request, store stays on."""
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)
    calls: list[datetime] = []

    async def broken(start, end):
        calls.append(start)
        raise KeyError("unexpected payload")

    later = WED_SESSION + timedelta(minutes=20)
    await serve(sync, broken, later)
    await settle()
    for seconds in (10, 20, 30):
        result = await serve(sync, broken, later + timedelta(seconds=seconds))
        await settle()
        assert result.stale and result.stale_reason == "KeyError"

    assert len(calls) == 1
    assert engine.store_enabled()


async def test_non_transient_background_error_throttles_without_stale(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)
    calls: list[datetime] = []

    async def not_found(start, end):
        calls.append(start)
        raise DataNotFoundError("PriceBar", "AAPL")

    later = WED_SESSION + timedelta(minutes=20)
    await serve(sync, not_found, later)
    await settle()
    again = await serve(sync, not_found, later + timedelta(seconds=30))

    assert again.result == "store" and not again.stale
    assert len(calls) == 1


async def test_shutdown_cancels_pending_background_loads(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)
    started = asyncio.Event()

    async def hanging(start, end):
        started.set()
        await asyncio.sleep(3600)

    later = WED_SESSION + timedelta(minutes=20)
    await serve(sync, hanging, later)
    task = sync._runtime[KEY].refreshing
    assert task is not None and not task.done()
    await asyncio.wait_for(started.wait(), 5)

    await cancel_background_tasks()

    assert task.cancelled()
    assert sync._runtime[KEY].refreshing is None


async def test_disabled_flag_restores_blocking_tail_sync(db, monkeypatch):
    monkeypatch.setattr(settings, "HISTORY_STORE_REVALIDATE_IN_BACKGROUND", False)
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)

    result = await serve(sync, prov, WED_SESSION + timedelta(minutes=20))

    assert result.result == "tail_sync"
    assert len(prov.calls) == 2


class GatedProvider:
    """Wraps a provider: every call waits for `gate`; counts calls inside the provider."""

    def __init__(self, inner: FakeProvider) -> None:
        self.inner, self.gate = inner, asyncio.Event()
        self.entered = asyncio.Event()
        self.active = self.peak = 0

    async def __call__(self, start: datetime, end: datetime) -> Loaded[PriceBar]:
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.entered.set()
        try:
            await self.gate.wait()
            return await self.inner(start, end)
        finally:
            self.active -= 1


async def test_request_does_not_wait_for_a_running_revalidation(db):
    """The series lock is not held during the background provider call (D3)."""
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)
    gated = GatedProvider(prov)
    later = WED_SESSION + timedelta(minutes=20)

    await serve(sync, gated, later)
    await asyncio.wait_for(
        gated.entered.wait(), 5
    )  # background load is in the provider

    second = await asyncio.wait_for(
        serve(sync, gated, later + timedelta(seconds=30)), 2
    )

    assert second.result == "revalidate" and not second.stale
    gated.gate.set()
    await settle()
    assert len(prov.calls) == 2  # still a single tail load
    follow_up = await serve(sync, prov, later + timedelta(minutes=1))
    assert follow_up.items[-1].start.date() == date(2026, 11, 11)


async def test_background_revalidations_are_bounded(db, monkeypatch):
    monkeypatch.setattr(settings, "HISTORY_STORE_REVALIDATE_CONCURRENCY", 1)
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    other = SeriesKey("prices", "MSFT", "ibkr", "1d")
    await serve(sync, prov, WED_SESSION)
    await sync.serve(other, PROFILE, START, WED_SESSION, prov, now=WED_SESSION)
    gated = GatedProvider(prov)
    later = WED_SESSION + timedelta(minutes=20)

    await serve(sync, gated, later)
    await sync.serve(other, PROFILE, START, later, gated, now=later)
    await asyncio.wait_for(gated.entered.wait(), 5)
    await asyncio.sleep(0.05)

    assert gated.active == 1  # the second revalidation queues in MDH
    gated.gate.set()
    await settle()
    assert gated.peak == 1
    assert len(prov.calls) == 4  # two full loads, two tail loads


async def test_background_load_is_discarded_after_a_blocking_sync(db):
    sync, prov = HistorySync(), FakeProvider(date(2026, 10, 1), date(2026, 11, 13))
    await serve(sync, prov, WED_SESSION)
    gated = GatedProvider(prov)
    later = WED_SESSION + timedelta(minutes=20)

    await serve(sync, gated, later)
    await asyncio.wait_for(gated.entered.wait(), 5)
    forced = await serve(sync, prov, later + timedelta(seconds=10), force=True)
    assert forced.result == "tail_sync"
    gated.gate.set()
    await settle()

    async with engine.session_scope() as session:
        from app.store import repository

        series = await repository.get_series(session, KEY)
    assert series.synced_at == later + timedelta(
        seconds=10
    )  # not overwritten by the older load
