from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.services.option_windows import resolve_option_window, validate_range_strikes
from app.utils.errors import DataValidationError

BEFORE_MIDNIGHT = datetime(2026, 12, 19, 4, 59, tzinfo=UTC)  # 23:59 ET, Dec 18
AFTER_MIDNIGHT = datetime(2026, 12, 19, 5, 0, tzinfo=UTC)  # 00:00 ET, Dec 19


def test_dte_window_rolls_at_new_york_midnight() -> None:
    before = resolve_option_window(dte_min=30, dte_max=60, now=BEFORE_MIDNIGHT)
    after = resolve_option_window(dte_min=30, dte_max=60, now=AFTER_MIDNIGHT)
    assert before.today == date(2026, 12, 18)
    assert before.start == date(2027, 1, 17)
    assert before.end == date(2027, 2, 16)
    assert after.today == date(2026, 12, 19)
    assert after.start == date(2027, 1, 18)
    assert after.end == date(2027, 2, 17)


def test_date_window_defaults_start_to_today_and_includes_boundaries() -> None:
    window = resolve_option_window(to_date=date(2026, 12, 20), now=BEFORE_MIDNIGHT)
    assert (window.start, window.end) == (date(2026, 12, 18), date(2026, 12, 20))
    assert resolve_option_window(dte_max=0, now=BEFORE_MIDNIGHT).start == window.start


@pytest.mark.parametrize("params", [
    {}, {"from_date": date(2026, 12, 18)}, {"dte_min": 3},
    {"from_date": date(2026, 12, 18), "dte_max": 10},
    {"to_date": date(2026, 12, 20), "dte_min": 0},
    {"dte_min": -1, "dte_max": 10}, {"dte_max": -1},
    {"dte_min": 20, "dte_max": 10},
    {"dte_max": 5_000_000},
    {"dte_min": 5_000_000, "dte_max": 5_000_001},
    {"from_date": date(2026, 12, 17), "to_date": date(2026, 12, 20)},
    {"from_date": date(2026, 12, 20), "to_date": date(2026, 12, 19)},
    {"to_date": date(2028, 1, 23)},  # 401 days after today
])
def test_invalid_windows_raise_validation_error(params: dict) -> None:
    with pytest.raises(DataValidationError) as error:
        resolve_option_window(**params, now=BEFORE_MIDNIGHT)
    assert error.value.code == "DATA_VALIDATION_ERROR"


def test_absolute_start_revalidated_after_midnight() -> None:
    values = {"from_date": date(2026, 12, 18), "to_date": date(2026, 12, 20)}
    assert resolve_option_window(**values, now=BEFORE_MIDNIGHT).start == values["from_date"]
    with pytest.raises(DataValidationError, match="past"):
        resolve_option_window(**values, now=AFTER_MIDNIGHT)


def test_required_strike_bounds() -> None:
    assert validate_range_strikes(Decimal(550), Decimal(600)) == (Decimal(550), Decimal(600))
    for lower, upper in ((None, Decimal(600)), (Decimal(550), None),
                         (Decimal(601), Decimal(600)), (Decimal("NaN"), Decimal(600))):
        with pytest.raises(DataValidationError):
            validate_range_strikes(lower, upper)
