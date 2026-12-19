from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.market_hours import ET
from app.models.options import ExpirationInfo, ExpiryResult, OptionChain, OptionQuote
from app.observability.metrics import (
    OPTION_RANGE_EXPIRATIONS,
    OPTION_RANGE_EXPIRY_FAILURES,
)
from app.services.options_service import OptionsService
from app.utils.errors import (
    CapabilityNotSupportedError,
    DataValidationError,
    ProviderError,
    ProviderNotEntitledError,
    ProviderTimeoutError,
)
from app.utils.symbols import parse_symbol


@pytest.fixture
def service():
    provider = SimpleNamespace(
        name="schwab", option_underlying_sec_types=frozenset({"stock", "etf", "index"}),
        get_option_expirations=AsyncMock(), get_option_chains=AsyncMock(),
    )

    @asynccontextmanager
    async def use_provider(_name):
        yield provider

    registry = SimpleNamespace(use_options_provider=use_provider)
    return OptionsService(registry), provider


def fixtures(provider):
    today = datetime.now(ET).date()
    expiry = today + timedelta(days=30)
    listing = [
        ExpirationInfo(expiry=expiry, option_root="SPX", expiration_type="unknown"),
        ExpirationInfo(expiry=expiry, option_root="SPXW", expiration_type="unknown"),
    ]
    provider.get_option_expirations.return_value = listing
    chains = [OptionChain(
        underlying_symbol="SPX", expiry=expiry, provider="schwab",
        options=[OptionQuote(
            symbol=f"{root:<6}{expiry:%y%m%d}C07215000", underlying_symbol="SPX",
            expiry=expiry, strike=Decimal(7215), type="call", price=Decimal(10),
            provider="schwab", option_root=root,
        )],
    ) for root in ("SPX", "SPXW")]
    provider.get_option_chains.return_value = [
        ExpiryResult(info, chain=chain) for info, chain in zip(listing, chains, strict=True)
    ]
    return expiry, listing, chains


async def test_range_preserves_roots_filters_and_canonical_symbol(service):
    target, provider = service
    expiry, listing, _ = fixtures(provider)
    result = await target.get_option_chain_range(
        parse_symbol("^spx"), from_date=expiry, to_date=expiry,
        min_strike=Decimal(7200), max_strike=Decimal(7300),
    )
    assert result.underlying_symbol == "I:SPX"
    assert [(row.expiry, row.option_root, row.dte, row.status) for row in result.expirations] == [
        (expiry, "SPX", 30, "ok"), (expiry, "SPXW", 30, "ok"),
    ]
    assert all(row.options[0].underlying_symbol == "I:SPX" for row in result.expirations)
    assert all(row.options[0].open_interest is None for row in result.expirations)
    assert provider.get_option_chains.await_args.kwargs["expirations"] == listing
    result = await target.get_option_chain_range(
        parse_symbol("I:SPX"), from_date=expiry, to_date=expiry,
        min_strike=Decimal(8000), max_strike=Decimal(8100),
    )
    assert [row.options for row in result.expirations] == [[], []]


async def test_expirations_are_sorted_and_not_subject_to_chain_budget(service, monkeypatch):
    target, provider = service
    expiry, listing, _ = fixtures(provider)
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_EXPIRATIONS", 1)
    provider.get_option_expirations.return_value = list(reversed(listing))
    entries = await target.get_option_expirations(parse_symbol("^SPX"), expiry, expiry)
    assert [entry.option_root for entry in entries] == ["SPX", "SPXW"]
    assert all(entry.dte == 30 for entry in entries)
    provider.get_option_chains.assert_not_awaited()
    with pytest.raises(DataValidationError) as error:
        await target.get_option_chain_range(
            parse_symbol("^SPX"), expiry, expiry, min_strike=Decimal(1), max_strike=Decimal(2)
        )
    assert error.value.details == {"expirations": 2, "limit": 1}
    provider.get_option_chains.assert_not_awaited()


async def test_fail_closed_and_partial_paths(service):
    target, provider = service
    expiry, listing, chains = fixtures(provider)
    timeout = ProviderTimeoutError("schwab")
    provider.get_option_chains.return_value = [
        ExpiryResult(listing[1], error=timeout), ExpiryResult(listing[0], chain=chains[0]),
    ]
    before_failures = OPTION_RANGE_EXPIRY_FAILURES.labels("schwab", "PROVIDER_TIMEOUT")._value.get()
    before_ranges = OPTION_RANGE_EXPIRATIONS.labels("schwab")._sum.get()
    kwargs = {"from_date": expiry, "to_date": expiry,
              "min_strike": Decimal(7200), "max_strike": Decimal(7300)}
    with pytest.raises(ProviderTimeoutError):
        await target.get_option_chain_range(parse_symbol("^SPX"), **kwargs)
    assert OPTION_RANGE_EXPIRY_FAILURES.labels("schwab", "PROVIDER_TIMEOUT")._value.get() == before_failures + 1
    assert OPTION_RANGE_EXPIRATIONS.labels("schwab")._sum.get() == before_ranges + 2
    partial = await target.get_option_chain_range(parse_symbol("^SPX"), allow_partial=True, **kwargs)
    assert partial.partial
    assert [(row.option_root, row.status) for row in partial.expirations] == [
        ("SPX", "ok"), ("SPXW", "unavailable"),
    ]
    assert partial.expirations[1].error.code == "PROVIDER_TIMEOUT"
    provider.get_option_chains.return_value = [ExpiryResult(info, error=timeout) for info in listing]
    with pytest.raises(ProviderTimeoutError):
        await target.get_option_chain_range(parse_symbol("^SPX"), allow_partial=True, **kwargs)
    provider.get_option_chains.return_value = [
        ExpiryResult(listing[1], error=ProviderTimeoutError("schwab")),
        ExpiryResult(listing[0], error=ProviderError("first root failed")),
    ]
    with pytest.raises(ProviderError, match="first root failed"):
        await target.get_option_chain_range(parse_symbol("^SPX"), **kwargs)
    provider.get_option_chains.return_value = [
        ExpiryResult(listing[0], chain=chains[0]),
        ExpiryResult(listing[1], error=ProviderNotEntitledError("schwab")),
    ]
    with pytest.raises(ProviderNotEntitledError):
        await target.get_option_chain_range(parse_symbol("^SPX"), allow_partial=True, **kwargs)
    provider.get_option_chains.side_effect = ProviderNotEntitledError("schwab")
    with pytest.raises(ProviderNotEntitledError):
        await target.get_option_chain_range(parse_symbol("^SPX"), allow_partial=True, **kwargs)


async def test_missing_result_duplicate_and_selected_budget_fail(service, monkeypatch):
    target, provider = service
    expiry, listing, chains = fixtures(provider)
    kwargs = {"from_date": expiry, "to_date": expiry,
              "min_strike": Decimal(7200), "max_strike": Decimal(7300)}
    provider.get_option_chains.return_value = [ExpiryResult(listing[0], chain=chains[0])]
    with pytest.raises(ProviderError, match="Incomplete"):
        await target.get_option_chain_range(parse_symbol("^SPX"), **kwargs)
    provider.get_option_expirations.return_value = [listing[0], listing[0]]
    with pytest.raises(ProviderError, match="Duplicate"):
        await target.get_option_chain_range(parse_symbol("^SPX"), **kwargs)
    fixtures(provider)
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_CONTRACTS", 1)
    with pytest.raises(DataValidationError) as error:
        await target.get_option_chain_range(parse_symbol("^SPX"), **kwargs)
    assert error.value.details == {"contracts": 2, "limit": 1}


async def test_empty_listing_futures_and_missing_strike_require_no_upstream(service):
    target, provider = service
    with pytest.raises(CapabilityNotSupportedError):
        await target.get_option_expirations(parse_symbol("F:ES"), dte_max=30)
    with pytest.raises(CapabilityNotSupportedError):
        await target.get_option_chain_range(
            parse_symbol("F:ES"), dte_max=30,
            min_strike=Decimal(7000), max_strike=Decimal(7300),
        )
    with pytest.raises(DataValidationError):
        await target.get_option_chain_range(parse_symbol("SPY"), dte_max=30, min_strike=Decimal(550))
    provider.get_option_expirations.assert_not_awaited()
    provider.get_option_expirations.return_value = []
    empty = await target.get_option_chain_range(
        parse_symbol("SPY"), dte_max=30,
        min_strike=Decimal(550), max_strike=Decimal(600),
    )
    assert empty.expirations == [] and not empty.partial
    provider.get_option_chains.assert_not_awaited()
    provider.option_underlying_sec_types = frozenset({"stock", "etf"})
    with pytest.raises(CapabilityNotSupportedError):
        await target.get_option_expirations(parse_symbol("I:SPX"), dte_max=30)
    provider.get_option_expirations.assert_awaited_once()
