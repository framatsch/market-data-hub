from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ib_async import Ticker

from app.config import settings
from app.providers.ibkr import IBKRProvider
from app.services.options_service import OptionsService
from app.utils.errors import DataValidationError, ProviderNotEntitledError
from app.utils.symbols import parse_symbol


@pytest.fixture
def provider():
    ib = MagicMock()
    ib.reqSecDefOptParamsAsync = AsyncMock(return_value=[
        SimpleNamespace(tradingClass=root, expirations={"20270115", "20270122"},
                        strikes={600.0})
        for root in ("SPY", "SPY1")
    ])
    serial = 100

    async def qualify(*contracts):
        nonlocal serial
        for contract in contracts:
            serial += 1
            contract.conId = serial
            if contract.secType == "OPT":
                contract.localSymbol = f"{contract.tradingClass} {contract.lastTradeDateOrContractMonth} {contract.right}{contract.strike}"
        return list(contracts)

    ib.qualifyContractsAsync = AsyncMock(side_effect=qualify)
    with patch("app.providers.ibkr.IB", return_value=ib):
        instance = IBKRProvider()
    instance._ensure_connection = AsyncMock()
    instance._disconnect = AsyncMock()
    instance._set_market_data_type = AsyncMock()

    async def snapshots(contracts, skip_on_error=False, min_option_fraction=0.5):
        assert min_option_fraction == 1.0
        result = []
        for contract in contracts:
            ticker = Ticker(contract=contract)
            ticker.last, ticker.bid, ticker.ask = 10, 9, 11
            result.append(ticker)
        return result

    instance._get_tickers_snapshot = AsyncMock(side_effect=snapshots)
    return instance


async def test_tws_listing_keeps_expiries_and_classes(provider):
    listing = await provider.get_option_expirations(
        "SPY", date(2027, 1, 15), date(2027, 1, 22)
    )
    assert [(entry.expiry, entry.option_root, entry.expiration_type) for entry in listing] == [
        (date(2027, 1, 15), "SPY", "unknown"),
        (date(2027, 1, 15), "SPY1", "unknown"),
        (date(2027, 1, 22), "SPY", "unknown"),
        (date(2027, 1, 22), "SPY1", "unknown"),
    ]
    provider.ib.reqSecDefOptParamsAsync.assert_awaited_once()
    provider._disconnect.assert_awaited_once()


async def test_tws_service_range_uses_one_connection_and_definition_call(provider):
    @asynccontextmanager
    async def use_provider(_name):
        yield provider

    service = OptionsService(SimpleNamespace(use_options_provider=use_provider))
    result = await service.get_option_chain_range(
        parse_symbol("SPY"), date(2027, 1, 15), date(2027, 1, 22),
        min_strike=Decimal(600), max_strike=Decimal(600), right="put",
    )
    assert len(result.expirations) == 4
    assert [row.option_root for row in result.expirations] == ["SPY", "SPY1", "SPY", "SPY1"]
    assert [len(row.options) for row in result.expirations] == [1, 1, 1, 1]
    provider._ensure_connection.assert_awaited_once()
    provider.ib.reqSecDefOptParamsAsync.assert_awaited_once()
    provider._disconnect.assert_awaited_once()


async def test_tws_selected_contract_budget_before_snapshots(provider, monkeypatch):
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_CONTRACTS", 2)
    with pytest.raises(DataValidationError) as error:
        await provider.get_option_chains(
            "SPY", date(2027, 1, 15), date(2027, 1, 22),
            Decimal(600), Decimal(600), right="put",
        )
    assert error.value.details == {"contracts": 4, "limit": 2}
    provider._get_tickers_snapshot.assert_not_awaited()


async def test_tws_missing_snapshot_is_expiry_failure(provider):
    provider._get_tickers_snapshot.return_value = []
    provider._get_tickers_snapshot.side_effect = None
    results = await provider.get_option_chains(
        "SPY", date(2027, 1, 15), date(2027, 1, 15),
        Decimal(600), Decimal(600), right="put",
    )
    assert [result.error.code for result in results] == ["PROVIDER_TIMEOUT", "PROVIDER_TIMEOUT"]


async def test_tws_no_matching_strike_is_genuine_empty(provider):
    results = await provider.get_option_chains(
        "SPY", date(2027, 1, 15), date(2027, 1, 15),
        Decimal(700), Decimal(710), right="put",
    )
    assert [result.chain.options for result in results] == [[], []]
    provider._get_tickers_snapshot.assert_not_awaited()


async def test_tws_entry_budget_precedes_qualification_and_snapshots(provider, monkeypatch):
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_EXPIRATIONS", 2)
    with pytest.raises(DataValidationError) as error:
        await provider.get_option_chains(
            "SPY", date(2027, 1, 15), date(2027, 1, 22),
            Decimal(600), Decimal(600), right="put",
        )
    assert error.value.details == {"expirations": 4, "limit": 2}
    assert provider.ib.qualifyContractsAsync.await_count == 1  # underlying only
    provider._get_tickers_snapshot.assert_not_awaited()


async def test_tws_entitlement_is_request_error(provider):
    provider._get_tickers_snapshot.side_effect = ProviderNotEntitledError("ibkr")
    with pytest.raises(ProviderNotEntitledError):
        await provider.get_option_chains(
            "SPY", date(2027, 1, 15), date(2027, 1, 15),
            Decimal(600), Decimal(600), right="put",
        )
    provider._disconnect.assert_awaited_once()


async def test_tws_option_wait_can_require_every_contract(monkeypatch):
    """Live 2026-12-18: the 50% early exit left half a range expiry without prices."""
    ib = MagicMock()
    with patch("app.providers.ibkr.IB", return_value=ib):
        provider = IBKRProvider()
    contracts = [
        SimpleNamespace(secType="OPT", conId=index, symbol="SPY", strike=550 + index)
        for index in range(2)
    ]
    tickers = [Ticker(contract=contract) for contract in contracts]
    ib.reqMktData = MagicMock(side_effect=tickers)
    polls = 0

    async def arrive(_seconds):
        nonlocal polls
        polls += 1
        tickers[min(polls, 2) - 1].bid = 1.0

    monkeypatch.setattr("app.providers.ibkr.asyncio.sleep", arrive)
    tickers[0].bid = 1.0
    result = await provider._get_tickers_snapshot(
        contracts, skip_on_error=False, min_option_fraction=1.0
    )
    assert result == tickers
    assert polls >= 1
    assert all(ticker.bid == 1.0 for ticker in tickers)


async def test_tws_wait_ignores_minus_one_and_cancels_on_error(monkeypatch):
    ib = MagicMock()
    with patch("app.providers.ibkr.IB", return_value=ib):
        provider = IBKRProvider()
    contracts = [
        SimpleNamespace(secType="OPT", conId=index, symbol="SPY", strike=550 + index)
        for index in range(2)
    ]
    tickers = [Ticker(contract=contract) for contract in contracts]
    ib.reqMktData = MagicMock(side_effect=tickers)
    tickers[0].last = -1
    tickers[1].close = -1
    polls = 0

    async def arrive(_seconds):
        nonlocal polls
        polls += 1
        if polls == 2:
            tickers[0].bid = 1.0
            tickers[1].bid = 2.0

    monkeypatch.setattr("app.providers.ibkr.asyncio.sleep", arrive)
    result = await provider._get_tickers_snapshot(
        contracts, skip_on_error=False, min_option_fraction=1.0
    )
    assert result == tickers and polls >= 2
    assert ib.cancelMktData.call_count == 2

    ib.cancelMktData.reset_mock()
    ib.reqMktData = MagicMock(side_effect=[tickers[0], RuntimeError("boom")])
    with pytest.raises(RuntimeError, match="boom"):
        await provider._get_tickers_snapshot(contracts, skip_on_error=False)
    ib.cancelMktData.assert_called_once_with(contracts[0])


async def test_tws_connection_error_and_secdef_error_propagate(provider):
    from app.utils.errors import ProviderConnectionError, ProviderError

    provider._get_tickers_snapshot.side_effect = ConnectionError("socket dropped")
    with pytest.raises(ProviderConnectionError):
        await provider.get_option_chains(
            "SPY", date(2027, 1, 15), date(2027, 1, 15),
            Decimal(600), Decimal(600), right="put",
        )
    provider._disconnect.assert_awaited()

    class _Event:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

        def __isub__(self, fn):
            self.handlers.remove(fn)
            return self

        def emit(self, *args):
            for fn in list(self.handlers):
                fn(*args)

    event = _Event()
    provider.ib.errorEvent = event

    async def failing_params(*_args):
        event.emit(1, 200, "No security definition has been found", None)
        return []

    provider.ib.reqSecDefOptParamsAsync = AsyncMock(side_effect=failing_params)
    with pytest.raises(ProviderError, match="error 200"):
        await provider.get_option_expirations("SPY", date(2027, 1, 15), date(2027, 1, 15))
    assert not event.handlers
