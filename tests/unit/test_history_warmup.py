"""Schedule and switches of the after-close warm-up (change optimize-store-answer-path)."""

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.models.price import PriceBar
from app.observability.metrics import REGISTRY
from app.store import engine, repository, warmup
from app.store.repository import Series, SeriesKey
from app.store.sync import HistorySync, Profile, Served


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # Thu before the run time -> same day; after it -> Friday (17:15 EST = 22:15Z).
        (datetime(2026, 12, 3, 20, 0, tzinfo=UTC), datetime(2026, 12, 3, 22, 15, tzinfo=UTC)),
        (datetime(2026, 12, 3, 22, 15, tzinfo=UTC), datetime(2026, 12, 4, 22, 15, tzinfo=UTC)),
        # Fri after the run -> Monday (no weekend runs).
        (datetime(2026, 12, 4, 23, 0, tzinfo=UTC), datetime(2026, 12, 7, 22, 15, tzinfo=UTC)),
        (datetime(2026, 12, 5, 9, 0, tzinfo=UTC), datetime(2026, 12, 7, 22, 15, tzinfo=UTC)),
    ],
)
def test_next_run_on_weekdays_only(now, expected):
    assert warmup.next_run(now, "17:15") == expected


def test_run_time_is_new_york_time_across_daylight_saving():
    # Winter: 17:15 EST = 22:15Z; summer: 17:15 EDT = 21:15Z.
    january = warmup.next_run(datetime(2027, 1, 12, 12, 0, tzinfo=UTC), "17:15")
    july = warmup.next_run(datetime(2026, 7, 14, 12, 0, tzinfo=UTC), "17:15")
    assert january == datetime(2027, 1, 12, 22, 15, tzinfo=UTC)
    assert july == datetime(2026, 7, 14, 21, 15, tzinfo=UTC)


def test_friday_evening_run_skips_the_weekend():
    friday = datetime(2026, 7, 10, 22, 0, tzinfo=UTC)  # after 17:15 EDT
    assert warmup.next_run(friday, "17:15") == datetime(2026, 7, 13, 21, 15, tzinfo=UTC)


def test_defaults():
    assert settings.HISTORY_STORE_WARMUP_AT_ET == "17:15"
    assert settings.HISTORY_STORE_WARMUP_LOOKBACK_DAYS == 10


def test_invalid_run_time_is_rejected():
    with pytest.raises(ValueError):
        type(settings)(HISTORY_STORE_WARMUP_AT_ET="25:00")


async def test_not_started_when_disabled_or_without_store(monkeypatch):
    monkeypatch.setattr(settings, "HISTORY_STORE_WARMUP_ENABLED", False)
    assert warmup.start_warmup() is False
    monkeypatch.setattr(settings, "HISTORY_STORE_WARMUP_ENABLED", True)
    monkeypatch.setattr(engine, "store_enabled", lambda: False)
    assert warmup.start_warmup() is False


async def test_store_unavailable_counts_a_failed_run(monkeypatch):
    monkeypatch.setattr(engine, "store_state", lambda: "disabled")
    monkeypatch.setattr(engine, "store_usable", lambda: False)
    report = await warmup.run_once(datetime(2026, 12, 3, 22, 15, tzinfo=UTC), {})
    assert report.status == "failed"
    assert report.candidates == 0


def _series(
    dataset: str = "prices",
    symbol: str = "SPY",
    interval: str = "1d",
    covered_to: datetime | None = None,
    requested_at: datetime | None = None,
) -> Series:
    return Series(
        id=1,
        key=SeriesKey(
            dataset,
            symbol,
            "schwab" if dataset == "prices" else "lseg",
            interval,
        ),
        sec_type="equity",
        source_instrument=None,
        source_interval=None,
        covered_from=datetime(2026, 1, 2, tzinfo=UTC),
        covered_to=covered_to,
        synced_at=requested_at,
        sync_failed_at=None,
        requested_at=requested_at,
    )


def _run_count(status: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "mdh_history_store_warmup_runs_total", {"status": status}
        )
        or 0.0
    )


async def test_candidate_load_db_error_marks_run_failed(monkeypatch):
    monkeypatch.setattr(engine, "store_state", lambda: "connected")
    monkeypatch.setattr(engine, "store_usable", lambda: True)

    @asynccontextmanager
    async def broken_session(*, operation: str = "read"):
        raise RuntimeError("db lost")
        yield

    monkeypatch.setattr(engine, "session_scope", broken_session)
    failed_before, ok_before = _run_count("failed"), _run_count("ok")
    try:
        report = await warmup.run_once(datetime(2026, 12, 3, 22, 15, tzinfo=UTC), {})
    finally:
        engine.recovered()
    assert report.status == "failed"
    assert _run_count("failed") == failed_before + 1
    assert _run_count("ok") == ok_before


async def test_transient_stale_result_logs_warning_and_counts_failed(monkeypatch, caplog):
    now = datetime(2026, 12, 3, 22, 16, tzinfo=UTC)
    series = _series(
        symbol="AAPL",
        covered_to=datetime(2026, 12, 2, tzinfo=UTC),
        requested_at=now - timedelta(hours=1),
    )
    monkeypatch.setattr(engine, "store_state", lambda: "connected")
    monkeypatch.setattr(engine, "store_usable", lambda: True)

    async def fake_guarded(call, default):
        return [series]

    monkeypatch.setattr(engine, "guarded", fake_guarded)

    async def warmer(s, symbol):
        return Served(
            items=[],
            data_as_of=s.synced_at,
            result="stale",
            stale=True,
            stale_reason="PROVIDER_TIMEOUT",
            series=s,
        )

    with caplog.at_level(logging.WARNING, logger="app.store.warmup"):
        report = await warmup.run_once(now, {"prices": warmer})

    assert report.status == "failed"
    assert report.results[("prices", "failed")] == 1
    assert any(
        "AAPL" in record.message and "PROVIDER_TIMEOUT" in record.message
        for record in caplog.records
    )


async def test_store_none_result_logs_warning_and_counts_failed(monkeypatch, caplog):
    now = datetime(2026, 12, 3, 22, 16, tzinfo=UTC)
    series = _series(
        symbol="AAPL",
        covered_to=datetime(2026, 12, 2, tzinfo=UTC),
        requested_at=now - timedelta(hours=1),
    )
    monkeypatch.setattr(engine, "store_state", lambda: "connected")
    monkeypatch.setattr(engine, "store_usable", lambda: True)

    async def fake_guarded(call, default):
        return [series]

    monkeypatch.setattr(engine, "guarded", fake_guarded)

    async def warmer(s, symbol):
        return None

    with caplog.at_level(logging.WARNING, logger="app.store.warmup"):
        report = await warmup.run_once(now, {"prices": warmer})

    assert report.status == "failed"
    assert report.results[("prices", "failed")] == 1
    assert any(
        "AAPL" in record.message and "store unavailable" in record.message
        for record in caplog.records
    )


async def test_store_result_classification_checks_coverage(monkeypatch):
    now = datetime(2026, 12, 3, 22, 16, tzinfo=UTC)
    complete = _series(
        "iv",
        "SPY",
        covered_to=datetime(2026, 12, 3, tzinfo=UTC),
        requested_at=now - timedelta(minutes=2),
    )
    behind = _series(
        "iv",
        "QQQ",
        covered_to=datetime(2026, 12, 2, tzinfo=UTC),
        requested_at=now - timedelta(minutes=2),
    )
    monkeypatch.setattr(engine, "store_state", lambda: "connected")
    monkeypatch.setattr(engine, "store_usable", lambda: True)

    async def fake_guarded(call, default):
        return [complete, behind]

    monkeypatch.setattr(engine, "guarded", fake_guarded)

    async def warmer(s, symbol):
        return Served(items=[], data_as_of=s.synced_at, result="store", series=s)

    report = await warmup.run_once(now, {"iv": warmer})

    assert report.status == "ok"
    assert report.results[("iv", "skipped")] == 1
    assert report.results[("iv", "incomplete")] == 1


async def test_synced_outcome_uses_served_series_without_reloading_db(monkeypatch):
    now = datetime(2026, 12, 3, 22, 16, tzinfo=UTC)
    s_ok = _series(
        "iv",
        "SPY",
        covered_to=datetime(2026, 12, 2, tzinfo=UTC),
        requested_at=now - timedelta(hours=2),
    )
    s_late = _series(
        "iv",
        "IWM",
        covered_to=datetime(2026, 12, 2, tzinfo=UTC),
        requested_at=now - timedelta(hours=2),
    )
    monkeypatch.setattr(engine, "store_state", lambda: "connected")
    monkeypatch.setattr(engine, "store_usable", lambda: True)

    async def fake_guarded(call, default):
        return [s_ok, s_late]

    async def forbid_get_series(*args, **kwargs):
        raise AssertionError("should not query DB")

    monkeypatch.setattr(engine, "guarded", fake_guarded)
    monkeypatch.setattr(repository, "get_series", forbid_get_series)

    async def warmer(s, symbol):
        new_to = (
            datetime(2026, 12, 3, tzinfo=UTC)
            if s.key.symbol == "SPY"
            else datetime(2026, 12, 2, tzinfo=UTC)
        )
        return Served(
            items=[],
            data_as_of=now,
            result="tail_sync",
            series=replace(s, covered_to=new_to),
        )

    report = await warmup.run_once(now, {"iv": warmer})

    assert report.status == "ok"
    assert report.results[("iv", "synced")] == 1
    assert report.results[("iv", "incomplete")] == 1


def test_plan_bypasses_resync_throttle_during_warmup():
    now = datetime(2026, 12, 3, 22, 15, tzinfo=UTC)
    profile = Profile("iv", "1d")
    behind = _series(
        "iv",
        "SPY",
        covered_to=datetime(2026, 12, 2, tzinfo=UTC),
        requested_at=now - timedelta(seconds=60),
    )
    assert behind.covered_to is not None
    assert (
        HistorySync._plan(
            profile, behind.covered_to, now, behind, now, force=False, warm=False
        )
        == []
    )
    steps = HistorySync._plan(
        profile, behind.covered_to, now, behind, now, force=False, warm=True
    )
    assert [step.kind for step in steps] == ["tail_sync"]

    complete = _series(
        "iv",
        "SPY",
        covered_to=datetime(2026, 12, 3, tzinfo=UTC),
        requested_at=now - timedelta(seconds=60),
    )
    assert complete.covered_to is not None
    assert (
        HistorySync._plan(
            profile, complete.covered_to, now, complete, now, force=False, warm=True
        )
        == []
    )


async def test_warmup_loop_does_not_double_fire_on_clock_skew(monkeypatch):
    due_thu = datetime(2026, 12, 3, 22, 15, tzinfo=UTC)
    due_fri = datetime(2026, 12, 4, 22, 15, tzinfo=UTC)
    times = [
        datetime(2026, 12, 3, 22, 0, tzinfo=UTC),  # iteration 1: initial now
        due_thu - timedelta(seconds=1),  # iteration 1: sleep check -> sleep 1s
        due_thu,  # iteration 1: post-wakeup check -> exit sleep loop
        due_thu - timedelta(seconds=1),  # iteration 2: NTP stepped clock back 1s
        due_thu - timedelta(seconds=1),  # iteration 2: sleep check -> sleep until Fri
    ]

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return times.pop(0)

    sleeps: list[float] = []
    runs = 0

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError

    async def fake_run_once() -> warmup.WarmupReport:
        nonlocal runs
        runs += 1
        return warmup.WarmupReport()

    monkeypatch.setattr(warmup, "datetime", FakeDatetime)
    monkeypatch.setattr(warmup.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(warmup, "run_once", fake_run_once)

    with pytest.raises(asyncio.CancelledError):
        await warmup.warmup_loop()

    assert runs == 1
    assert sleeps == [1.0, (due_fri - (due_thu - timedelta(seconds=1))).total_seconds()]


async def test_upsert_bars_deduplicates_same_date_within_batch():
    class FakeSession:
        def __init__(self) -> None:
            self.stmts: list[object] = []

        async def execute(self, stmt: object) -> None:
            self.stmts.append(stmt)

    bar_05z = PriceBar(
        symbol="SPY",
        start=datetime(2026, 11, 12, 5, tzinfo=UTC),
        end=datetime(2026, 11, 12, 5, tzinfo=UTC),
        open=Decimal(100),
        high=Decimal(101),
        low=Decimal(99),
        close=Decimal(100),
        volume=9,
        provider="schwab",
    )
    bar_06z = bar_05z.model_copy(
        update={
            "start": datetime(2026, 11, 12, 6, tzinfo=UTC),
            "end": datetime(2026, 11, 12, 6, tzinfo=UTC),
            "volume": 10,
        }
    )

    for batch in ([bar_06z, bar_05z], [bar_05z, bar_06z]):
        session = FakeSession()
        await repository.upsert_bars(session, 1, batch, one_per_date=True)  # type: ignore[arg-type]
        assert len(session.stmts) == 2
        delete_params = session.stmts[0].compile(dialect=postgresql.dialect()).params  # type: ignore[attr-defined]
        insert_params = session.stmts[1].compile(dialect=postgresql.dialect()).params  # type: ignore[attr-defined]
        assert delete_params["bar_start_1"] == [bar_06z.start]
        assert insert_params["bar_start_m0"] == bar_06z.start
        assert insert_params["volume_m0"] == 10
        assert "bar_start_m1" not in insert_params
