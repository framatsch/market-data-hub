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

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.options import ExpirationInfo
from app.models.price import PriceBar
from app.providers.polygon import PolygonProvider
from app.utils.errors import DataNotFoundError


@pytest.fixture
def polygon_provider():
    with patch("app.providers.polygon.httpx.AsyncClient") as mock_client:
        mock_instance = mock_client.return_value
        mock_instance.get = AsyncMock()
        provider = PolygonProvider()
        provider.api_key = "test-polygon-key"
        yield provider

def test_format_ticker(polygon_provider):
    assert polygon_provider._format_ticker("AAPL", "stock") == "AAPL"
    assert polygon_provider._format_ticker("aapl", "stock") == "AAPL"
    assert polygon_provider._format_ticker("AAPL240119C00150000", "option") == "O:AAPL240119C00150000"
    assert polygon_provider._format_ticker("O:AAPL240119C00150000", "option") == "O:AAPL240119C00150000"

@pytest.mark.asyncio
async def test_get_last_price_success(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "results": {"p": 150.00, "b": 149.90, "a": 150.10, "t": 1609459200000000000}
    }
    polygon_provider._client.get.return_value = mock_resp
    
    result = await polygon_provider.get_last_price("AAPL")
    
    assert result.symbol == "AAPL"
    assert result.price == Decimal("150.0")
    assert result.provider == "polygon"


@pytest.mark.asyncio
async def test_test_connection_success(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = "ok"
    polygon_provider._client.get.return_value = mock_resp

    result = await polygon_provider.test_connection()

    assert result["status_code"] == 200
    assert result["success"] is True
    assert result["message"] == "Polygon API key valid"


@pytest.mark.asyncio
async def test_test_connection_auth_failure(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 403
    mock_resp.text = "forbidden"
    polygon_provider._client.get.return_value = mock_resp

    result = await polygon_provider.test_connection()

    assert result["status_code"] == 401
    assert result["success"] is False
    assert result["message"] == "Invalid Polygon API key"


@pytest.mark.asyncio
async def test_test_connection_service_unavailable(polygon_provider):
    polygon_provider._client.get.side_effect = Exception("down")

    result = await polygon_provider.test_connection()

    assert result["status_code"] == 503
    assert result["success"] is False
    assert result["message"] == "Polygon service unavailable"

@pytest.mark.asyncio
async def test_get_last_price_404(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 404
    polygon_provider._client.get.return_value = mock_resp
    
    with pytest.raises(DataNotFoundError):
        await polygon_provider.get_last_price("UNKNOWN")

@pytest.mark.asyncio
async def test_get_last_price_fallback(polygon_provider):
    # Mock 403 then success on fallback
    mock_403 = MagicMock()
    mock_403.status_code = 403
    
    mock_fallback = MagicMock()
    mock_fallback.status_code = 200
    mock_fallback.json.return_value = {
        "results": [{"c": 148.00, "t": 1609459200000}]
    }
    
    polygon_provider._client.get.side_effect = [mock_403, mock_fallback]
    
    result = await polygon_provider.get_last_price("AAPL")
    
    assert result.price == Decimal("148.0")
    assert "delayed/prev" in result.provider



@pytest.mark.asyncio
async def test_get_market_status(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "market": "open",
        "serverTime": "2024-01-01T12:00:00Z"
    }
    polygon_provider._client.get.return_value = mock_resp
    
    status = await polygon_provider.get_market_status()
    assert status.market == "open"
    assert status.provider == "polygon"

@pytest.mark.asyncio
async def test_get_company_profile(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "results": {
            "ticker": "AAPL",
            "name": "Apple Inc.",
            "primary_exchange": "NASDAQ",
            "currency_name": "usd"
        }
    }
    polygon_provider._client.get.return_value = mock_resp
    
    profile = await polygon_provider.get_company_profile("AAPL")
    assert profile.symbol == "AAPL"
    assert profile.name == "Apple Inc."
    assert profile.currency == "USD"

@pytest.mark.asyncio
async def test_search_companies(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "results": [{"ticker": "AAPL", "name": "Apple Inc.", "primary_exchange": "NASDAQ"}]
    }
    polygon_provider._client.get.return_value = mock_resp
    
    results = await polygon_provider.search_companies("Apple")
    assert len(results) == 1
    assert results[0].symbol == "AAPL"

@pytest.mark.asyncio
async def test_get_historical_prices_error(polygon_provider):
    polygon_provider._client.get.side_effect = Exception("Aggs Fail")
    from app.utils.errors import ProviderError
    with pytest.raises(ProviderError):
        await polygon_provider.get_historical_prices("AAPL", "1d", datetime.now(), datetime.now())

@pytest.mark.asyncio
async def test_get_historical_prices(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "results": [{"o": 150, "h": 155, "l": 149, "c": 152, "v": 1000000, "t": 1609459200000}]
    }
    polygon_provider._client.get.return_value = mock_resp
    
    bars = await polygon_provider.get_historical_prices("AAPL", "1d", datetime.now(), datetime.now())
    assert len(bars) == 1
    assert bars[0].close == Decimal("152.0")



@pytest.mark.asyncio
async def test_search_companies_error(polygon_provider):
    polygon_provider._client.get.side_effect = Exception("API Down")
    from app.utils.errors import ProviderError
    with pytest.raises(ProviderError):
        await polygon_provider.search_companies("Apple")

@pytest.mark.asyncio
async def test_get_option_chain(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "results": [{
            "ticker": "O:AAPL240119C00150000",
            "details": {"strike_price": 150, "expiration_date": "2024-01-19", "contract_type": "call"},
            "last_quote": {"bid": 5.0, "ask": 5.1}
        }]
    }
    polygon_provider._client.get.return_value = mock_resp
    
    chain = await polygon_provider.get_option_chain("AAPL", date(2024, 1, 19))
    assert chain.underlying_symbol == "AAPL"
    assert len(chain.options) == 1
    assert chain.options[0].symbol == "O:AAPL240119C00150000"
    assert chain.options[0].option_root == "AAPL"


@pytest.mark.asyncio
async def test_get_option_quote_occ_root(polygon_provider):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "results": {
            "ticker": "O:SPXW270115C07215000",
            "details": {"strike_price": 7215, "expiration_date": "2027-01-15", "contract_type": "call"},
        }
    }
    polygon_provider._client.get.return_value = response
    quote = await polygon_provider.get_option_quote("SPX", "O:SPXW270115C07215000")
    assert quote.option_root == "SPXW"


def _option_page(results, next_url=None, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {"results": results, "next_url": next_url}
    return response


def _contract(root, expiry, right, strike):
    side = "C" if right == "call" else "P"
    return {"ticker": f"O:{root}{expiry[2:4]}{expiry[5:7]}{expiry[8:10]}{side}{int(strike * 1000):08d}",
            "expiration_date": expiry, "contract_type": right, "strike_price": strike}


@pytest.mark.asyncio
async def test_range_reference_and_snapshot_pages_preserve_distinct_roots(polygon_provider):
    reference = [
        _contract("SPX", "2027-01-15", "call", 7215),
        _contract("SPXW", "2027-01-15", "call", 7215),
        _contract("SPXW", "2027-01-22", "put", 7215),
    ]
    ref_next = "https://api.polygon.io/v3/reference/options/contracts?page=2"
    snap_next = "https://api.polygon.io/v3/snapshot/options/I:SPX?page=2"

    def handle(url, params):
        if "reference/options/contracts" in url:
            assert params.get("underlying_ticker", "SPX") == "SPX"
            return _option_page(reference[2:]) if url == ref_next else _option_page(reference[:2], ref_next)
        if "snapshot/options" in url:
            assert "/v3/snapshot/options/I:SPX" in url
            selected = reference[2:] if url == snap_next else reference[:2]
            rows = [{"details": {
                "ticker": item["ticker"],
                "expiration_date": item["expiration_date"],
                "contract_type": item["contract_type"], "strike_price": item["strike_price"],
            }, "day": {"close": 12}, "open_interest": 0 if i == 0 else None}
                    for i, item in enumerate(selected)]
            return _option_page(rows) if url == snap_next else _option_page(rows, snap_next)
        raise AssertionError(url)

    polygon_provider._client.get.side_effect = handle
    start, end = date(2027, 1, 15), date(2027, 1, 22)
    expirations = await polygon_provider.get_option_expirations("SPX", start, end, sec_type="index")
    assert [(entry.expiry, entry.option_root) for entry in expirations] == [
        (start, "SPX"), (start, "SPXW"), (end, "SPXW"),
    ]
    result = await polygon_provider.get_option_chains(
        "SPX", start, end, Decimal(7200), Decimal(7300),
        sec_type="index", expirations=expirations,
    )
    assert [entry.chain.options[0].option_root for entry in result] == ["SPX", "SPXW", "SPXW"]
    assert result[0].chain.options[0].open_interest == 0
    assert result[1].chain.options[0].open_interest is None
    calls = [call.args[0] for call in polygon_provider._client.get.call_args_list]
    assert ref_next in calls and snap_next in calls


@pytest.mark.asyncio
async def test_single_chain_follows_polygon_next_url(polygon_provider):
    first_reference = _contract("AAPL", "2027-01-15", "call", 150)
    second_reference = _contract("AAPL", "2027-01-15", "put", 150)
    first = {"ticker": first_reference["ticker"], "details": first_reference}
    second = {"ticker": second_reference["ticker"], "details": second_reference}
    next_url = "https://api.polygon.io/v3/snapshot/options/AAPL?page=2"
    polygon_provider._client.get.side_effect = lambda url, params: (
        _option_page([second]) if url == next_url else _option_page([first], next_url)
    )
    chain = await polygon_provider.get_option_chain("AAPL", date(2027, 1, 15))
    assert [option.option_root for option in chain.options] == ["AAPL", "AAPL"]
    assert [option.type for option in chain.options] == ["call", "put"]


@pytest.mark.asyncio
async def test_polygon_empty_next_url_and_digit_leading_root(polygon_provider):
    contract = _contract("2SPY", "2027-02-19", "call", 550)
    polygon_provider._client.get.return_value = _option_page([contract], next_url="")
    listing = await polygon_provider.get_option_expirations(
        "SPY", date(2027, 2, 19), date(2027, 2, 19)
    )
    assert [(item.expiry, item.option_root) for item in listing] == [(date(2027, 2, 19), "2SPY")]
    assert polygon_provider._client.get.await_count == 1
    snapshot_row = {
        "details": contract,
        "day": {"close": 9.5},
        "open_interest": None,
    }
    polygon_provider._client.get.side_effect = [
        _option_page([contract], next_url=""),
        _option_page([snapshot_row], next_url=""),
    ]
    results = await polygon_provider.get_option_chains(
        "SPY", date(2027, 2, 19), date(2027, 2, 19), Decimal(540), Decimal(560),
        expirations=listing,
    )
    assert results[0].chain.options[0].option_root == "2SPY"
    assert results[0].chain.options[0].price == Decimal("9.5")


@pytest.mark.asyncio
async def test_polygon_range_reference_and_snapshot_403(polygon_provider):
    from app.utils.errors import ProviderNotEntitledError

    start = end = date(2027, 1, 15)
    polygon_provider._client.get.return_value = _option_page([], status=403)
    with pytest.raises(ProviderNotEntitledError):
        await polygon_provider.get_option_expirations("SPY", start, end)
    reference = _contract("SPY", "2027-01-15", "put", 600)
    polygon_provider._client.get.side_effect = lambda url, params: (
        _option_page([reference]) if "reference" in url else _option_page([], status=403)
    )
    with pytest.raises(ProviderNotEntitledError):
        await polygon_provider.get_option_chains(
            "SPY", start, end, Decimal(550), Decimal(650),
            expirations=[ExpirationInfo(expiry=start, option_root="SPY")],
        )


@pytest.mark.asyncio
async def test_polygon_range_budget_before_snapshot_and_empty_match(polygon_provider, monkeypatch):
    from app.config import settings
    from app.utils.errors import DataValidationError

    expiry = date(2027, 1, 15)
    reference = [_contract("SPY", "2027-01-15", "put", strike) for strike in (600, 605)]
    polygon_provider._client.get.side_effect = lambda url, params: _option_page(reference)
    listing = [ExpirationInfo(expiry=expiry, option_root="SPY")]
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_CONTRACTS", 1)
    with pytest.raises(DataValidationError) as error:
        await polygon_provider.get_option_chains(
            "SPY", expiry, expiry, Decimal(590), Decimal(610), right="put", expirations=listing,
        )
    assert error.value.details == {"contracts": 2, "limit": 1}
    assert all("reference" in call.args[0] for call in polygon_provider._client.get.call_args_list)
    polygon_provider._client.get.reset_mock()
    empty = await polygon_provider.get_option_chains(
        "SPY", expiry, expiry, Decimal(1000), Decimal(1100), right="put", expirations=listing,
    )
    assert empty[0].chain.options == [] and empty[0].error is None
    assert all("reference" in call.args[0] for call in polygon_provider._client.get.call_args_list)


@pytest.mark.asyncio
async def test_polygon_range_missing_snapshot_is_expiry_failure(polygon_provider):
    from app.utils.errors import ProviderTimeoutError

    expiry = date(2027, 1, 15)
    reference = _contract("SPY", "2027-01-15", "put", 600)
    polygon_provider._client.get.side_effect = lambda url, params: (
        _option_page([reference]) if "reference" in url else _option_page([])
    )
    results = await polygon_provider.get_option_chains(
        "SPY", expiry, expiry, Decimal(550), Decimal(650),
        expirations=[ExpirationInfo(expiry=expiry, option_root="SPY")],
    )
    assert isinstance(results[0].error, ProviderTimeoutError)

@pytest.mark.asyncio
async def test_polygon_filter_rth(polygon_provider):
    from zoneinfo import ZoneInfo
    
    tz = ZoneInfo("America/New_York")
    
    # 09:29 ET (Pre-market)
    pre_market = datetime(2024, 1, 10, 9, 29, tzinfo=tz) 
    # 09:30 ET (Open)
    market_open = datetime(2024, 1, 10, 9, 30, tzinfo=tz)
    # 15:59 ET (Just before close)
    market_close = datetime(2024, 1, 10, 15, 59, tzinfo=tz)
    # 16:00 ET (After-hours)
    after_hours = datetime(2024, 1, 10, 16, 0, tzinfo=tz)
    # Saturday (Closed)
    weekend = datetime(2024, 1, 13, 10, 0, tzinfo=tz)

    bars = [
        PriceBar(symbol="AAPL", start=pre_market, end=pre_market, open=Decimal(1), high=Decimal(1), low=Decimal(1), close=Decimal(1), volume=100, provider="polygon"),
        PriceBar(symbol="AAPL", start=market_open, end=market_open, open=Decimal(1), high=Decimal(1), low=Decimal(1), close=Decimal(1), volume=100, provider="polygon"),
        PriceBar(symbol="AAPL", start=market_close, end=market_close, open=Decimal(1), high=Decimal(1), low=Decimal(1), close=Decimal(1), volume=100, provider="polygon"),
        PriceBar(symbol="AAPL", start=after_hours, end=after_hours, open=Decimal(1), high=Decimal(1), low=Decimal(1), close=Decimal(1), volume=100, provider="polygon"),
        PriceBar(symbol="AAPL", start=weekend, end=weekend, open=Decimal(1), high=Decimal(1), low=Decimal(1), close=Decimal(1), volume=100, provider="polygon"),
    ]

    filtered = polygon_provider._filter_rth(bars)
    
    assert len(filtered) == 2
    assert filtered[0].start == market_open
    assert filtered[1].start == market_close

@pytest.mark.asyncio
async def test_get_historical_prices_intraday_filtering(polygon_provider):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    # 09:29 ET
    t_pre = int(datetime(2024, 1, 10, 9, 29, tzinfo=tz).timestamp() * 1000)
    # 09:30 ET
    t_open = int(datetime(2024, 1, 10, 9, 30, tzinfo=tz).timestamp() * 1000)
    
    mock_resp.json.return_value = {
        "results": [
            {"o": 150, "h": 155, "l": 149, "c": 152, "v": 100, "t": t_pre},
            {"o": 150, "h": 155, "l": 149, "c": 152, "v": 100, "t": t_open},
        ]
    }
    polygon_provider._client.get.return_value = mock_resp
    
    # RTH only (default)
    bars_rth = await polygon_provider.get_historical_prices("AAPL", "5m", datetime.now(), datetime.now())
    assert len(bars_rth) == 1
    
    # Extended hours
    bars_ext = await polygon_provider.get_historical_prices("AAPL", "5m", datetime.now(), datetime.now(), extended_hours=True)
    assert len(bars_ext) == 2
