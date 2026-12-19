from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.models.options import (
    ExpirationEntry,
    ExpirationInfo,
    ExpiryChain,
    ExpiryError,
    ExpiryResult,
    OptionChain,
    OptionChainRange,
    OptionQuote,
)
from app.utils.errors import ProviderTimeoutError


def test_same_date_distinct_roots_and_nullable_open_interest() -> None:
    expiry = date(2027, 1, 15)
    entries = [
        ExpiryChain(
            underlying_symbol="I:SPX", expiry=expiry, provider="schwab",
            option_root=root, expiration_type=kind, dte=28,
            options=[OptionQuote(
                symbol=f"{root:<6}270115C07215000", underlying_symbol="I:SPX",
                strike=Decimal(7215), expiry=expiry, type="call", price=Decimal(12),
                provider="schwab", option_root=root,
            )],
        )
        for root, kind in (("SPX", "monthly"), ("SPXW", "unknown"))
    ]
    result = OptionChainRange(
        underlying_symbol="I:SPX", provider="schwab",
        from_date=expiry, to_date=expiry, expirations=entries,
    )
    data = result.model_dump(mode="json", by_alias=True)
    assert data["from"] == data["to"] == "2027-01-15"
    assert [row["option_root"] for row in data["expirations"]] == ["SPX", "SPXW"]
    assert data["expirations"][0]["options"][0]["open_interest"] is None
    assert data["expirations"][1]["expiration_type"] == "unknown"
    assert data["partial"] is False and data["mode"] == "range"
    round_tripped = OptionChainRange.model_validate(data)
    assert round_tripped.from_date == expiry and round_tripped.to_date == expiry
    assert [row.option_root for row in round_tripped.expirations] == ["SPX", "SPXW"]


def test_expiration_entry_and_unavailable_chain() -> None:
    info = ExpirationInfo(expiry=date(2027, 1, 15), option_root="SPXW")
    entry = ExpirationEntry(**info.model_dump(), dte=28)
    assert (entry.expiration_type, entry.option_root) == ("unknown", "SPXW")
    unavailable = ExpiryChain(
        underlying_symbol="I:SPX", expiry=info.expiry, provider="schwab",
        option_root=info.option_root, dte=28, options=[], status="unavailable",
        error=ExpiryError(code="PROVIDER_TIMEOUT", message="Unavailable"),
    )
    assert unavailable.error and unavailable.error.code == "PROVIDER_TIMEOUT"


def test_expiry_result_is_exclusive_and_series_is_constrained() -> None:
    info = ExpirationInfo(expiry=date(2027, 1, 15))
    chain = OptionChain(underlying_symbol="SPY", expiry=info.expiry, options=[], provider="schwab")
    assert ExpiryResult(info, chain=chain).error is None
    assert ExpiryResult(info, error=ProviderTimeoutError("schwab")).chain is None
    with pytest.raises(ValueError):
        ExpiryResult(info)
    with pytest.raises(ValueError):
        ExpiryResult(info, chain=chain, error=ProviderTimeoutError("schwab"))
    with pytest.raises(ValidationError):
        ExpirationInfo(expiry=info.expiry, expiration_type="third_friday")
