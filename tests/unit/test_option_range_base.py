import asyncio
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.config import settings
from app.models.options import ExpirationInfo, OptionChain, OptionQuote
from app.providers.base import BaseOptionsProvider
from app.utils.errors import (
    CapabilityNotSupportedError,
    DataValidationError,
    ProviderNotEntitledError,
    ProviderTimeoutError,
)


class CompleteProvider(BaseOptionsProvider):
    name = "complete"
    range_fallback_complete = True

    def __init__(self) -> None:
        self.listing: list[ExpirationInfo] = []
        self.chains: dict[date, OptionChain | Exception] = {}
        self.active = 0
        self.peak = 0
        self.calls = 0

    async def get_option_expirations(
        self, symbol: str, start: date, end: date, *, sec_type: str = "stock"
    ) -> list[ExpirationInfo]:
        return self.listing

    async def get_option_chain(
        self, symbol: str, expiry: date, min_strike=None, max_strike=None,
        right=None, market_data_type=None, **kwargs,
    ) -> OptionChain:
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)
            value = self.chains[expiry]
            if isinstance(value, Exception):
                raise value
            return value
        finally:
            self.active -= 1

    async def get_option_quote(self, symbol: str, option_id: str, market_data_type=None):
        raise NotImplementedError

    async def test_connection(self):
        return {"success": True}


def make_chain(expiry: date, count: int, root: str = "SPY") -> OptionChain:
    return OptionChain(
        underlying_symbol="SPY", expiry=expiry, provider="complete",
        options=[OptionQuote(
            symbol=f"{root} {i}", underlying_symbol="SPY", expiry=expiry,
            strike=Decimal(550 + i), type="put", price=Decimal(1),
            provider="complete", option_root=root,
        ) for i in range(count)],
    )


async def test_default_listing_and_incomplete_fallback_fail_closed() -> None:
    class Incomplete(CompleteProvider):
        range_fallback_complete = False

    incomplete = Incomplete()
    with pytest.raises(CapabilityNotSupportedError):
        await BaseOptionsProvider.get_option_expirations(incomplete, "SPY", date.today(), date.today())
    with pytest.raises(CapabilityNotSupportedError):
        await incomplete.get_option_chains("SPY", date.today(), date.today(), Decimal(1), Decimal(2))
    assert incomplete.calls == 0


async def test_empty_listing_does_not_fetch_and_distinct_roots_split() -> None:
    provider = CompleteProvider()
    day = date(2027, 1, 15)
    assert await provider.get_option_chains("SPY", day, day, Decimal(550), Decimal(600)) == []
    assert provider.calls == 0
    provider.listing = [
        ExpirationInfo(expiry=day, option_root=root)
        for root in ("SPX", "SPXW")
    ]
    provider.chains[day] = OptionChain(
        underlying_symbol="SPX", expiry=day, provider="complete",
        options=make_chain(day, 1, "SPX").options + make_chain(day, 1, "SPXW").options,
    )
    results = await provider.get_option_chains("SPX", day, day, Decimal(550), Decimal(600))
    assert [r.info.option_root for r in results] == ["SPX", "SPXW"]
    assert [r.chain.options[0].option_root for r in results] == ["SPX", "SPXW"]
    assert provider.calls == 1
    provider.chains[day] = make_chain(day, 0)
    empty = await provider.get_option_chains("SPX", day, day, Decimal(550), Decimal(600))
    assert [r.chain.options for r in empty] == [[], []]


async def test_expiry_errors_are_captured_in_date_order_and_entitlement_propagates() -> None:
    provider = CompleteProvider()
    start = date(2027, 1, 15)
    days = [start + timedelta(days=i) for i in range(3)]
    provider.listing = [ExpirationInfo(expiry=day, option_root="SPY") for day in reversed(days)]
    provider.chains = {days[0]: ProviderTimeoutError("complete"),
                       days[1]: make_chain(days[1], 1),
                       days[2]: ProviderTimeoutError("complete")}
    results = await provider.get_option_chains("SPY", days[0], days[-1], Decimal(550), Decimal(600))
    assert [r.info.expiry for r in results] == days
    assert [r.error is not None for r in results] == [True, False, True]
    provider.chains[days[0]] = ProviderNotEntitledError("complete")
    with pytest.raises(ProviderNotEntitledError):
        await provider.get_option_chains("SPY", days[0], days[-1], Decimal(550), Decimal(600))


async def test_bounded_fallback_and_entry_contract_budgets(monkeypatch) -> None:
    provider = CompleteProvider()
    start = date(2027, 1, 15)
    days = [start + timedelta(days=i) for i in range(6)]
    provider.listing = [ExpirationInfo(expiry=day, option_root="SPY") for day in days]
    provider.chains = {day: make_chain(day, 1) for day in days}
    monkeypatch.setattr(settings, "OPTION_RANGE_CONCURRENCY", 2)
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_EXPIRATIONS", 5)
    with pytest.raises(DataValidationError) as too_many:
        await provider.get_option_chains("SPY", days[0], days[-1], Decimal(550), Decimal(600))
    assert too_many.value.details == {"expirations": 6, "limit": 5}
    assert provider.calls == 0
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_EXPIRATIONS", 40)
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_CONTRACTS", 5)
    with pytest.raises(DataValidationError) as too_many_contracts:
        await provider.get_option_chains("SPY", days[0], days[-1], Decimal(550), Decimal(600))
    assert too_many_contracts.value.details == {"contracts": 6, "limit": 5}
    assert provider.peak <= 2
