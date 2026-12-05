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

"""After-close warm-up of recently requested history series (design S2 of change
optimize-store-answer-path).

Once per weekday at `HISTORY_STORE_WARMUP_AT_ET` (New York time) every daily/weekly/monthly price
series and IV series that a request used within `HISTORY_STORE_WARMUP_LOOKBACK_DAYS`
runs the request's store path for `covered_to .. now`. The newest closed bar is then
stored before the next session, so its first request is a store answer.
"""

import asyncio
import logging
import time as clock
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

from app.config import settings
from app.market_hours import ET, as_utc
from app.observability.metrics import record_warmup_run, record_warmup_series
from app.observability.telemetry import RequestTelemetry, request_telemetry
from app.store import engine, repository
from app.store.repository import Series
from app.store.sync import Profile, Served, history_sync
from app.utils.symbols import ParsedSymbol, parse_symbol

logger = logging.getLogger(__name__)
SYNCED_RESULTS = frozenset({"tail_sync", "backfill", "full_load", "reload"})
Warm = Callable[[Series, ParsedSymbol], Awaitable[Served[Any] | None]]


def next_run(now: datetime, at_et: str) -> datetime:
    """Next run time after `now`: `at_et` New York time on a weekday (UTC instant)."""
    hour, minute = (int(part) for part in at_et.split(":"))
    now = as_utc(now)
    day = now.astimezone(ET).date()
    while True:
        candidate = datetime.combine(day, time(hour, minute), ET).astimezone(UTC)
        if candidate > now and day.weekday() < 5:
            return candidate
        day += timedelta(days=1)


def requested_within(series: Series, cutoff: datetime) -> bool:
    """A request was served for the series since `cutoff` (stored or in memory)."""
    times = [
        t
        for t in (series.requested_at, history_sync.requested_at(series.key))
        if t is not None
    ]
    return bool(times) and max(times) >= cutoff


def _symbol(series: Series) -> ParsedSymbol:
    try:
        return parse_symbol(series.key.symbol, series.sec_type)
    except Exception:
        return parse_symbol(series.key.symbol)


def _warmers() -> dict[str, Warm]:
    from app.dependencies import get_price_service, get_volatility_service

    return {
        "prices": get_price_service().warm_series,
        "iv": get_volatility_service().warm_series,
    }


@dataclass
class WarmupReport:
    status: str = "ok"
    candidates: int = 0
    results: Counter[tuple[str, str]] = field(default_factory=Counter)
    seconds: float = 0.0


async def run_once(
    now: datetime | None = None, warmers: dict[str, Warm] | None = None
) -> WarmupReport:
    """One warm-up run: candidates, one bounded store sync per series, metrics, log."""
    started = clock.monotonic()
    now = as_utc(now or datetime.now(UTC))
    report = WarmupReport()
    warmers = warmers or _warmers()
    if engine.store_state() == "unavailable":
        await engine.probe_store()
    if not engine.store_usable():
        report.status = "failed"
    else:
        cutoff = now - timedelta(days=settings.HISTORY_STORE_WARMUP_LOOKBACK_DAYS)

        async def load() -> list[Series] | None:
            async with engine.session_scope(operation="read") as session:
                return await repository.warmup_series(session)

        everything = await engine.guarded(load, None)
        if everything is None:
            report.status = "failed"
        else:
            candidates = [s for s in everything if requested_within(s, cutoff)]
            report.candidates = len(candidates)
            await asyncio.gather(
                *(_warm_one(s, warmers, report, now) for s in candidates)
            )
            failed = sum(
                n for (_, result), n in report.results.items() if result == "failed"
            )
            if failed and failed == report.candidates:
                report.status = "failed"
            elif failed:
                report.status = "partial"
    report.seconds = clock.monotonic() - started
    record_warmup_run(report.status, report.seconds)
    summary = {
        f"{dataset}_{result}": n
        for (dataset, result), n in sorted(report.results.items())
    }
    logger.info(
        "History store warm-up %s: %d candidates in %.1fs %s",
        report.status,
        report.candidates,
        report.seconds,
        summary,
    )
    return report


def _reaches_newest_closed(series: Series | None, now: datetime) -> bool:
    """Stored coverage of the series reaches the newest closed period."""
    if series is None or series.covered_to is None:
        return False
    key = series.key
    try:
        need = Profile(
            "iv" if key.dataset == "iv" else "prices", key.interval, key.extended_hours
        ).newest_closed(now)
    except ValueError:  # interval without a closed-period definition
        return True
    return series.covered_to >= need


async def _warm_one(
    series: Series, warmers: dict[str, Warm], report: WarmupReport, now: datetime
) -> None:
    dataset = series.key.dataset
    route = "prices:history" if dataset == "prices" else "volatility:history"
    served: Served[Any] | None = None
    failure_reason: str | None = None
    async with history_sync.background_slots():
        request_telemetry.set(
            RequestTelemetry("history-warmup", "http", endpoint=route)
        )
        try:
            served = await warmers[dataset](series, _symbol(series))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure_reason = getattr(exc, "code", None) or type(exc).__name__
    if served is None:
        failure_reason = failure_reason or "store unavailable"
        outcome = "failed"
    elif served.result in SYNCED_RESULTS:
        outcome = (
            "synced" if _reaches_newest_closed(served.series, now) else "incomplete"
        )
    elif served.result == "stale":
        failure_reason = served.stale_reason or "stale"
        outcome = "failed"
    else:
        outcome = (
            "skipped" if _reaches_newest_closed(served.series, now) else "incomplete"
        )
    if failure_reason is not None:
        logger.warning(
            "History store warm-up of %s %s %s failed: %s",
            dataset,
            series.key.symbol,
            series.key.interval,
            failure_reason,
        )
    report.results[(dataset, outcome)] += 1
    record_warmup_series(dataset, outcome)


async def warmup_loop() -> None:
    """Sleep until the next run time, run, repeat (cancelled at shutdown)."""
    after: datetime | None = None
    while True:
        now = datetime.now(UTC)
        base = max(now, after) if after is not None else now
        due = next_run(base, settings.HISTORY_STORE_WARMUP_AT_ET)
        logger.info("History store warm-up scheduled for %s", due.isoformat())
        while (remaining := (due - datetime.now(UTC)).total_seconds()) > 0:
            await asyncio.sleep(remaining)
        after = due
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("History store warm-up run failed")
            record_warmup_run("failed", 0.0)


_task: "asyncio.Task[None] | None" = None


def start_warmup() -> bool:
    """Start the warm-up loop when enabled and the store is configured."""
    global _task
    if not settings.HISTORY_STORE_WARMUP_ENABLED or not engine.store_enabled():
        return False
    if _task is None or _task.done():
        _task = asyncio.create_task(warmup_loop(), name="history-store-warmup")
    return True


async def stop_warmup() -> None:
    global _task
    task, _task = _task, None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
