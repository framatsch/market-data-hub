"""Schedule and switches of the after-close warm-up (change optimize-store-answer-path)."""

from datetime import UTC, datetime

import pytest

from app.config import settings
from app.store import engine, warmup


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # Thu before the run time -> same day; after it -> Friday.
        (datetime(2026, 12, 3, 20, 0, tzinfo=UTC), datetime(2026, 12, 3, 22, 15, tzinfo=UTC)),
        (datetime(2026, 12, 3, 22, 15, tzinfo=UTC), datetime(2026, 12, 4, 22, 15, tzinfo=UTC)),
        # Fri after the run -> Monday (no weekend runs).
        (datetime(2026, 12, 4, 23, 0, tzinfo=UTC), datetime(2026, 12, 7, 22, 15, tzinfo=UTC)),
        (datetime(2026, 12, 5, 9, 0, tzinfo=UTC), datetime(2026, 12, 7, 22, 15, tzinfo=UTC)),
    ],
)
def test_next_run_on_weekdays_only(now, expected):
    assert warmup.next_run(now, "22:15") == expected


def test_run_time_after_midnight_utc_follows_the_new_york_date():
    # 02:00 UTC Saturday is Friday evening in New York: a weekday run.
    friday = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    assert warmup.next_run(friday, "02:00") == datetime(2026, 12, 5, 2, 0, tzinfo=UTC)
    # 02:00 UTC Sunday is Saturday evening: skipped until Tuesday 02:00 (Monday evening).
    saturday = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
    assert warmup.next_run(saturday, "02:00") == datetime(2026, 12, 8, 2, 0, tzinfo=UTC)


def test_invalid_run_time_is_rejected():
    with pytest.raises(ValueError):
        type(settings)(HISTORY_STORE_WARMUP_AT_UTC="25:00")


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
