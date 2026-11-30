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

"""RequestPacer: per-second and per-minute slots, FIFO, bounded wait (fake time)."""

import asyncio

import pytest

from app.providers.request_budget import PacerExhausted, RequestPacer


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def make(per_sec=5, per_min=0, max_wait=2.0) -> tuple[RequestPacer, FakeTime]:
    fake = FakeTime()
    return RequestPacer(per_sec, per_min, max_wait, clock=fake.clock, sleep=fake.sleep), fake


async def test_burst_within_limit_is_immediate():
    pacer, fake = make(per_sec=5)
    for _ in range(5):
        assert await pacer.acquire() == 0
    assert fake.slept == []


async def test_burst_above_limit_waits_for_next_second_in_order():
    pacer, _ = make(per_sec=5)
    waits = [pacer.reserve() for _ in range(8)]  # 8 callers arriving at once
    assert waits[:5] == [0] * 5
    assert waits[5:] == [pytest.approx(1.0)] * 3  # sent about 1 s later, none fails


async def test_reservations_are_fifo_without_sleeping():
    pacer, _ = make(per_sec=1, max_wait=10)
    assert [pacer.reserve() for _ in range(4)] == [0, 1.0, 2.0, 3.0]


async def test_exhaustion_rejects_without_booking_a_slot():
    pacer, _ = make(per_sec=1, max_wait=1.5)
    assert pacer.reserve() == 0
    assert pacer.reserve() == 1.0
    with pytest.raises(PacerExhausted) as exc:
        pacer.reserve()  # next slot would be 2.0 s away
    assert exc.value.wait_needed == pytest.approx(2.0)
    # the rejection did not consume a slot: after 0.6 s the 3rd call fits again
    pacer._clock = lambda: 1000.6
    assert pacer.reserve() == pytest.approx(1.4)


async def test_max_wait_zero_rejects_immediately():
    pacer, _ = make(per_sec=2, max_wait=0)
    await pacer.acquire()
    await pacer.acquire()
    with pytest.raises(PacerExhausted):
        await pacer.acquire()


async def test_per_minute_limit_applies():
    pacer, fake = make(per_sec=0, per_min=3, max_wait=100)
    for _ in range(3):
        await pacer.acquire()
    assert await pacer.acquire() == pytest.approx(60.0)
    assert fake.now == pytest.approx(1060.0)


async def test_both_limits_combine_and_zero_disables():
    pacer, _ = make(per_sec=2, per_min=3, max_wait=100)
    waits = [pacer.reserve() for _ in range(4)]
    assert waits[:2] == [0, 0]
    assert waits[2] == pytest.approx(1.0)   # per-second constraint
    assert waits[3] == pytest.approx(60.0)  # per-minute constraint dominates
    free, _ = make(per_sec=0, per_min=0, max_wait=0)
    assert [free.reserve() for _ in range(100)] == [0] * 100


async def test_window_expiry_frees_slots():
    pacer, fake = make(per_sec=1, max_wait=0)
    await pacer.acquire()
    fake.now += 1.01
    assert await pacer.acquire() == 0


async def test_concurrent_callers_do_not_exceed_the_limit_or_fail():
    real = RequestPacer(5, 0, 5.0)
    started: list[float] = []
    loop = asyncio.get_running_loop()

    async def call() -> None:
        await real.acquire()
        started.append(loop.time())

    await asyncio.gather(*(call() for _ in range(8)))
    started.sort()
    assert len(started) == 8
    assert started[5] - started[0] >= 0.95  # the 6th starts about 1 s after the 1st
