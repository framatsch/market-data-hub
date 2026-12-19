"""Future-only, inclusive option-window resolution in New York calendar days."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.config import settings
from app.market_hours import ET
from app.utils.errors import DataValidationError


@dataclass(frozen=True, slots=True)
class OptionWindow:
    start: date
    end: date
    today: date


def validate_range_strikes(
    min_strike: Decimal | None, max_strike: Decimal | None
) -> tuple[Decimal, Decimal]:
    """Both bounds are mandatory for a bounded range request."""
    if min_strike is None or max_strike is None:
        raise DataValidationError("min_strike and max_strike are both required")
    if not min_strike.is_finite() or not max_strike.is_finite() or min_strike > max_strike:
        raise DataValidationError("Invalid option strike bounds")
    return min_strike, max_strike


def resolve_option_window(
    from_date: date | None = None,
    to_date: date | None = None,
    dte_min: int | None = None,
    dte_max: int | None = None,
    *,
    now: datetime | None = None,
) -> OptionWindow:
    """Resolve one date or DTE style; never infer a listed expiry from dates."""
    today = (now or datetime.now(UTC)).astimezone(ET).date()
    date_style = from_date is not None or to_date is not None
    dte_style = dte_min is not None or dte_max is not None
    if date_style and dte_style:
        raise DataValidationError("Date and DTE window parameters cannot be mixed")
    if date_style:
        if to_date is None:
            raise DataValidationError("to is required for a date window")
        start, end = from_date or today, to_date
    else:
        if dte_max is None:
            raise DataValidationError("to or dte_max is required")
        lower = 0 if dte_min is None else dte_min
        if lower < 0 or dte_max < 0:
            raise DataValidationError("DTE bounds must not be negative")
        if dte_max < lower:
            raise DataValidationError("Option window bounds are reversed")
        if dte_max - lower > settings.OPTION_RANGE_MAX_DAYS:
            raise DataValidationError(
                "Option window exceeds the maximum days",
                {"days": dte_max - lower, "limit": settings.OPTION_RANGE_MAX_DAYS},
            )
        try:
            start, end = today + timedelta(days=lower), today + timedelta(days=dte_max)
        except OverflowError as exc:
            raise DataValidationError("Option window date out of range") from exc
    if start < today:
        raise DataValidationError("Option window starts in the past", {"from": start.isoformat()})
    if end < start:
        raise DataValidationError("Option window bounds are reversed")
    if (end - start).days > settings.OPTION_RANGE_MAX_DAYS:
        raise DataValidationError(
            "Option window exceeds the maximum days",
            {"days": (end - start).days, "limit": settings.OPTION_RANGE_MAX_DAYS},
        )
    return OptionWindow(start, end, today)
