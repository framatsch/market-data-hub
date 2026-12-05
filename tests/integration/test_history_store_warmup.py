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

"""One bar per trading date and the after-close warm-up (real PostgreSQL)."""

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from sqlalchemy import func, select, text

from app.config import settings
from app.models.price import PriceBar
from app.models.volatility import VolatilityPoint
from app.observability.metrics import REGISTRY
from app.store import engine, repository
from app.store.migrate import _config
from app.store.models import PriceBarRow
from app.store.repository import Series, SeriesKey
from app.store.sync import (
    Loaded,
    Profile,
    Served,
    cancel_background_tasks,
    history_sync,
    warming,
)
from app.store.warmup import run_once
from app.utils.errors import ProviderTimeoutError
from app.utils.symbols import ParsedSymbol

pytestmark = pytest.mark.integration

PROFILE = Profile("prices", "1d")
START = datetime(2026, 10, 1, tzinfo=UTC)
THU_SESSION = datetime(2026, 11, 12, 16, 0, tzinfo=UTC)  # Thu 11:00 ET
THU_EVENING = datetime(2026, 11, 12, 23, 0, tzinfo=UTC)  # after close + grace
THU_WARMUP = datetime(2026, 11, 12, 22, 15, tzinfo=UTC)
FRI_SESSION = datetime(2026, 11, 13, 16, 0, tzinfo=UTC)
SATURDAY = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


def bar(symbol: str, day: date, hour: int = 6, volume: int = 10) -> PriceBar:
    start = datetime(day.year, day.month, day.day, hour, tzinfo=UTC)
    value = Decimal(100)
    return PriceBar(
        symbol=symbol, start=start, end=start, open=value, high=value + 1,
        low=value - 1, close=value, volume=volume, provider="schwab",
    )


class Provider:
    """Weekday bars stamped Chicago midnight (06:00Z); `fresh` days New York midnight."""

    def __init__(self, symbol: str, last: date, fresh: set[date] | None = None) -> None:
        self.symbol, self.last, self.fresh = symbol, last, fresh or set()
        self.calls: list[tuple[datetime, datetime]] = []
        self.fail = False

    async def __call__(self, start: datetime, end: datetime) -> Loaded[PriceBar]:
        self.calls.append((start, end))
        if self.fail:
            raise ProviderTimeoutError("schwab timed out")
        days = (start.date() + timedelta(days=n) for n in range((end.date() - start.date()).days + 1))
        return Loaded(items=[
            bar(self.symbol, d, 5 if d in self.fresh else 6, 9 if d in self.fresh else 10)
            for d in days if d.weekday() < 5 and d <= min(self.last, end.date())
        ])


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "HISTORY_STORE_RESYNC_SECONDS", 300)
    monkeypatch.setattr(settings, "HISTORY_STORE_OVERLAP_BARS", 5)
    monkeypatch.setattr(settings, "HISTORY_STORE_REVALIDATE_IN_BACKGROUND", True)
    monkeypatch.setattr(settings, "HISTORY_STORE_WARMUP_LOOKBACK_DAYS", 10)


@pytest.fixture(autouse=True)
async def _no_leftover_tasks():
    yield
    await cancel_background_tasks()


def key(symbol: str) -> SeriesKey:
    return SeriesKey("prices", symbol, "schwab", "1d")


async def rows_per_date(symbol: str) -> dict[date, int]:
    async with engine.session_scope() as session:
        series = await repository.get_series(session, key(symbol))
        assert series is not None
        result = await session.execute(
            select(PriceBarRow.bar_date, func.count())
            .where(PriceBarRow.series_id == series.id)
            .group_by(PriceBarRow.bar_date)
        )
        return dict(result.all())


async def stored(symbol: str) -> Series:
    async with engine.session_scope() as session:
        series = await repository.get_series(session, key(symbol))
    assert series is not None
    return series


def reads(result: str) -> float:
    return REGISTRY.get_sample_value(
        "mdh_history_store_reads_total", {"dataset": "prices", "result": result}
    ) or 0.0


def warmup_series(result: str) -> float:
    return REGISTRY.get_sample_value(
        "mdh_history_store_warmup_series_total", {"dataset": "prices", "result": result}
    ) or 0.0


# ------------------------------------------------------------- one bar per date


async def test_final_stamp_replaces_the_after_close_bar(db):
    thursday = date(2026, 11, 12)
    after_close = Provider("DUP1", thursday, fresh={thursday})
    served = await history_sync.serve(key("DUP1"), PROFILE, START, THU_EVENING, after_close, now=THU_EVENING)
    assert served is not None and served.result == "full_load"
    assert (await rows_per_date("DUP1"))[thursday] == 1

    final = Provider("DUP1", date(2026, 11, 13))
    served = await history_sync.serve(key("DUP1"), PROFILE, START, SATURDAY, final, now=SATURDAY)

    assert served is not None and served.result == "tail_sync"
    assert set((await rows_per_date("DUP1")).values()) == {1}
    [thursday_bar] = [b for b in served.items if b.start.date() == thursday]
    assert (thursday_bar.start.hour, thursday_bar.volume) == (6, 10)


async def test_hourly_bars_of_one_date_are_kept(db):
    async with engine.session_scope(operation="write") as session:
        series = await repository.get_or_create_series(session, SeriesKey("prices", "HRS", "schwab", "1h"))
        hourly = [
            bar("HRS", date(2026, 11, 12)).model_copy(
                update={"start": datetime(2026, 11, 12, 14 + h, 30, tzinfo=UTC)}
            )
            for h in range(7)
        ]
        await repository.upsert_bars(session, series.id, hourly)
        await repository.upsert_bars(session, series.id, hourly[:2])
    async with engine.session_scope() as session:
        count = await session.scalar(
            select(func.count()).select_from(PriceBarRow).where(PriceBarRow.series_id == series.id)
        )
    assert count == 7


async def test_migration_removes_duplicates_and_keeps_the_latest_stamp(db):
    async with engine.session_scope(operation="write") as session:
        daily = await repository.get_or_create_series(session, key("MIG"))
        hourly = await repository.get_or_create_series(session, SeriesKey("prices", "MIG", "schwab", "1h"))
        await repository.update_series(session, daily.id, synced_at=THU_EVENING)
        day = date(2026, 11, 12)
        await repository.upsert_bars(session, daily.id, [bar("MIG", day, 5, 9), bar("MIG", day, 6, 10)])
        await repository.upsert_bars(session, hourly.id, [bar("MIG", day, 15), bar("MIG", day, 16)])
    async with db.connect() as conn:
        await conn.run_sync(lambda c: command.downgrade(_config(c), "0004"))
        await conn.commit()
        await conn.run_sync(lambda c: command.upgrade(_config(c), "head"))
        await conn.commit()
        result = await conn.execute(text(
            "SELECT s.interval, extract(hour from b.bar_start)::int, b.volume FROM price_bars b "
            "JOIN history_series s ON s.id = b.series_id WHERE s.symbol = 'MIG' ORDER BY 1, 2"
        ))
        rows = [tuple(r) for r in result.all()]
        requested = await conn.scalar(text(
            "SELECT requested_at FROM history_series WHERE symbol = 'MIG' AND interval = '1d'"
        ))
    assert rows == [("1d", 6, 10), ("1h", 15, 10), ("1h", 16, 10)]
    assert requested == THU_EVENING


# ------------------------------------------------------------------- warm-up


def warmer(provider: Provider, now: datetime):
    async def warm(series: Series, symbol: ParsedSymbol) -> Served[Any] | None:
        with warming():
            return await history_sync.serve(
                series.key, PROFILE, series.covered_to or now, now, provider, now=now
            )

    return warm


async def test_warmup_syncs_the_closed_day_and_the_next_request_needs_no_provider(db):
    prov = Provider("WRM", date(2026, 11, 13))
    await history_sync.serve(key("WRM"), PROFILE, START, THU_SESSION, prov, now=THU_SESSION)
    before = await stored("WRM")
    assert before.requested_at == THU_SESSION
    warmups, synced = reads("warmup"), warmup_series("synced")

    report = await run_once(THU_WARMUP + timedelta(minutes=1), {"prices": warmer(prov, THU_EVENING)})

    assert report.status == "ok" and report.results[("prices", "synced")] >= 1
    assert reads("warmup") >= warmups + 1
    assert warmup_series("synced") >= synced + 1
    after = await stored("WRM")
    assert after.covered_to == datetime(2026, 11, 12, tzinfo=UTC)
    assert after.requested_at == THU_SESSION  # the warm-up is not a request
    assert history_sync.requested_at(key("WRM")) == THU_SESSION
    calls = len(prov.calls)

    served = await history_sync.serve(key("WRM"), PROFILE, START, FRI_SESSION, prov, now=FRI_SESSION)

    assert served is not None and served.result == "revalidate"
    assert len(prov.calls) == calls  # answered before the background load


async def test_warmup_skips_series_outside_the_lookback(db):
    prov = Provider("OLD", date(2026, 11, 13))
    await history_sync.serve(key("OLD"), PROFILE, START, THU_SESSION, prov, now=THU_SESSION)
    async with engine.session_scope(operation="write") as session:
        await repository.update_series(
            session, (await stored("OLD")).id, requested_at=THU_SESSION - timedelta(days=11)
        )
    history_sync._state(key("OLD")).requested_at = None  # not requested in this process
    calls = len(prov.calls)

    await run_once(THU_WARMUP, {"prices": warmer(prov, THU_EVENING)})

    assert len(prov.calls) == calls


async def test_one_failure_makes_the_run_partial(db, caplog):
    good, bad = Provider("OK1", date(2026, 11, 13)), Provider("BAD", date(2026, 11, 13))
    for symbol, prov in (("OK1", good), ("BAD", bad)):
        await history_sync.serve(key(symbol), PROFILE, START, THU_SESSION, prov, now=THU_SESSION)
    bad.fail = True
    providers = {"OK1": good, "BAD": bad}

    async def warm(series: Series, symbol: ParsedSymbol) -> Served[Any] | None:
        return await warmer(providers[series.key.symbol], THU_EVENING)(series, symbol)

    failed = warmup_series("failed")
    with caplog.at_level(logging.WARNING, logger="app.store.warmup"):
        report = await run_once(THU_WARMUP, {"prices": warm})

    assert report.status == "partial"
    assert report.results[("prices", "failed")] == 1
    assert warmup_series("failed") == failed + 1
    assert any("BAD" in r.message and "PROVIDER_TIMEOUT" in r.message for r in caplog.records)
    assert (await stored("BAD")).covered_to < (await stored("OK1")).covered_to


def iv_key(symbol: str) -> SeriesKey:
    return SeriesKey("iv", symbol, "lseg", "1d", instrument=f"{symbol}ATMIV.U", tenor_days=30)


def iv_provider(last: date):
    async def load(start: datetime, end: datetime) -> Loaded[VolatilityPoint]:
        days = (start.date() + timedelta(days=n) for n in range((end.date() - start.date()).days + 1))
        return Loaded(items=[
            VolatilityPoint(date=d, iv=Decimal("0.14"), iv_call=None)
            for d in days if d.weekday() < 5 and d <= last
        ])

    return load


def iv_warmer(last: date):
    async def warm(series: Series, symbol: ParsedSymbol) -> Served[Any] | None:
        with warming():
            return await history_sync.serve(
                series.key, Profile("iv", "1d"), series.covered_to or THU_EVENING,
                THU_EVENING, iv_provider(last), now=THU_EVENING,
            )

    return warm


def iv_result(result: str) -> float:
    return REGISTRY.get_sample_value(
        "mdh_history_store_warmup_series_total", {"dataset": "iv", "result": result}
    ) or 0.0


async def test_iv_series_without_the_closed_day_is_incomplete_not_synced(db):
    wednesday, thursday = date(2026, 11, 11), date(2026, 11, 12)
    for name in ("IVLATE", "IVOK"):
        await history_sync.serve(
            iv_key(name), Profile("iv", "1d"), START, THU_SESSION, iv_provider(wednesday),
            now=THU_SESSION, sec_type="etf",
        )

    class Warm:  # IV loader of the day: LSEG has not published Thursday for IVLATE
        async def __call__(self, series: Series, symbol: ParsedSymbol) -> Served[Any] | None:
            last = thursday if series.key.symbol == "IVOK" else wednesday
            return await iv_warmer(last)(series, symbol)

    incomplete, synced = iv_result("incomplete"), iv_result("synced")
    report = await run_once(THU_WARMUP + timedelta(minutes=1), {"iv": Warm()})

    assert report.status == "ok"  # incomplete does not change the run status
    assert iv_result("incomplete") == incomplete + 1
    assert iv_result("synced") == synced + 1
    assert report.results[("iv", "incomplete")] == 1
