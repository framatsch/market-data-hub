"""Schedule and switches of the after-close warm-up (change optimize-store-answer-path)."""

from datetime import UTC, datetime

import pytest

from app.config import settings
from app.store import engine, warmup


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
