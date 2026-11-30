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

"""Release B metrics: rate_limited status, bucket layout and DB pool wait."""

import asyncio
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.observability.metrics import DATA_BUCKETS, REGISTRY, record_operation
from app.store import engine
from app.utils.errors import ProviderRateLimitedError, ProviderTimeoutError

SPEC_BUCKETS = (
    0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.35,
    0.5, 0.75, 1, 1.5, 2, 3, 5, 7.5, 10, 15, 30,
)


def duration_count(provider: str, status: str) -> float:
    return REGISTRY.get_sample_value(
        "mdh_provider_request_duration_seconds_count",
        {"provider": provider, "operation": "get_historical_prices", "status": status},
    ) or 0.0


def duration_sum(provider: str, status: str) -> float:
    return REGISTRY.get_sample_value(
        "mdh_provider_request_duration_seconds_sum",
        {"provider": provider, "operation": "get_historical_prices", "status": status},
    ) or 0.0


def test_bucket_layout_matches_design():
    assert DATA_BUCKETS == SPEC_BUCKETS
    assert len(DATA_BUCKETS) == 23


def test_pacer_rejection_after_waiting_is_rate_limited_with_real_duration():
    count = duration_count("schwab", "rate_limited")
    total = duration_sum("schwab", "rate_limited")
    record_operation(
        "provider", "prices:history", "get_historical_prices", "schwab", 1.8,
        ProviderRateLimitedError("schwab"),
    )
    assert duration_count("schwab", "rate_limited") == count + 1
    assert duration_sum("schwab", "rate_limited") == pytest.approx(total + 1.8)


def test_real_timeouts_stay_timeouts():
    before = duration_count("schwab", "timeout")
    rate_limited = duration_count("schwab", "rate_limited")
    for error in (ProviderTimeoutError("schwab"), TimeoutError(), TimeoutError()):
        record_operation(
            "provider", "prices:history", "get_historical_prices", "schwab", 30.0, error
        )
    assert duration_count("schwab", "timeout") == before + 3
    assert duration_count("schwab", "rate_limited") == rate_limited


async def test_real_wait_for_timeout_is_classified_as_timeout():
    before = duration_count("schwab", "timeout")
    with suppress(TimeoutError):
        try:
            await asyncio.wait_for(asyncio.sleep(1), 0.01)
        except TimeoutError as exc:
            record_operation(
                "provider", "prices:history", "get_historical_prices", "schwab", 0.01, exc
            )
            raise
    assert duration_count("schwab", "timeout") == before + 1


async def test_pool_wait_is_observed_and_excluded_from_db_duration(monkeypatch):
    async def slow_connection() -> None:
        await asyncio.sleep(0.05)  # pool wait

    class FakeSession:
        connection = staticmethod(slow_connection)
        commit = AsyncMock()
        rollback = AsyncMock()

    class Factory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(engine, "_sessions", Factory())
    pool_before = REGISTRY.get_sample_value("mdh_db_pool_wait_seconds_sum") or 0.0
    pool_count = REGISTRY.get_sample_value("mdh_db_pool_wait_seconds_count") or 0.0
    labels = {"route": "other", "operation": "read", "status": "ok"}
    db_before = REGISTRY.get_sample_value("mdh_db_operation_duration_seconds_sum", labels) or 0.0

    async with engine.session_scope():
        pass

    pool_wait = (REGISTRY.get_sample_value("mdh_db_pool_wait_seconds_sum") or 0.0) - pool_before
    db_time = (REGISTRY.get_sample_value("mdh_db_operation_duration_seconds_sum", labels) or 0.0) - db_before
    assert (REGISTRY.get_sample_value("mdh_db_pool_wait_seconds_count") or 0.0) == pool_count + 1
    assert pool_wait >= 0.045
    assert db_time < 0.03  # the 50 ms pool wait is not part of the query time


async def test_commit_and_rollback_semantics(monkeypatch):
    session = SimpleNamespace(connection=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())

    class Factory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(engine, "_sessions", Factory())
    async with engine.session_scope(operation="write"):
        pass
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()

    with pytest.raises(ValueError):
        async with engine.session_scope(operation="write"):
            raise ValueError("boom")
    session.rollback.assert_awaited_once()
