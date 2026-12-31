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

import asyncio
import json
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.admin.runtime import set_admin_runtime
from app.config import settings
from app.providers.base import BaseOptionsProvider
from app.providers.schwab import SchwabProvider
from app.utils.errors import (
    AppError,
    DataNotFoundError,
    DataValidationError,
    ProviderConnectionError,
    ProviderRateLimitedError,
    ProviderTimeoutError,
)


class _Response:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def test_live_fixture_shape() -> None:
    fixture = Path(__file__).parents[1] / "fixtures/schwab/option_chain_spx_2027-01-15.json"
    data = json.loads(fixture.read_text())
    chain = data["chain"]
    for map_name in ("callExpDateMap", "putExpDateMap"):
        date_map = chain[map_name]
        assert len(date_map) == 1
        strike_map = next(iter(date_map.values()))
        assert len(strike_map) == 6
        for contracts in strike_map.values():
            assert len(contracts) == 2
            assert {contract["optionRoot"] for contract in contracts} == {"SPX", "SPXW"}


def test_live_fixture_preserves_all_roots(provider: SchwabProvider) -> None:
    fixture = Path(__file__).parents[1] / "fixtures/schwab/option_chain_spx_2027-01-15.json"
    data = json.loads(fixture.read_text())
    options = provider._parse_option_chain("SPX", data["chain"], date(2027, 1, 15), None, None)
    assert len(options) == 24
    assert {option.option_root for option in options} == {"SPX", "SPXW"}
    for side in ("call", "put"):
        assert all(
            {option.option_root for option in options if option.strike == strike and option.type == side}
            == {"SPX", "SPXW"}
            for strike in {option.strike for option in options}
        )


def test_multi_root_parser_deduplicates_and_skips_invalid(
    provider: SchwabProvider, caplog: pytest.LogCaptureFixture
) -> None:
    fixture = Path(__file__).parents[1] / "fixtures/schwab/option_chain_multi_root.json"
    data = json.loads(fixture.read_text())
    options = provider._parse_option_chain("SPX", data, date(2027, 1, 15), None, None)
    assert [(opt.type, opt.strike, opt.option_root) for opt in options] == [
        ("call", Decimal(7215), "SPX"),
        ("call", Decimal(7215), "SPXW"),
        ("call", Decimal(7220), "SPX"),
        ("call", Decimal(7225), "SPXW"),
        ("put", Decimal(7215), "SPX"),
        ("put", Decimal(7215), "SPXW"),
    ]
    assert options[0].price == Decimal(12)
    assert options[0].open_interest is None
    assert any(record.__dict__.get("event") == "schwab_option_duplicate" for record in caplog.records)
    filtered = provider._parse_option_chain("SPX", data, date(2027, 1, 15), Decimal(7220), None)
    assert all(opt.strike >= 7220 for opt in filtered)
    data["callExpDateMap"]["2027-01-15:28"]["7215.0"].insert(0, None)
    assert len(provider._parse_option_chain("SPX", data, date(2027, 1, 15), None, None)) == 6


@pytest.mark.parametrize("missing", [False, True])
async def test_multi_root_quote_fallback(provider: SchwabProvider, missing: bool) -> None:
    option_id = "SPXW  270115C07215000"
    fixture = Path(__file__).parents[1] / "fixtures/schwab/option_chain_multi_root.json"
    data = json.loads(fixture.read_text())
    if missing:
        data["callExpDateMap"]["2027-01-15:28"]["7215.0"] = [
            data["callExpDateMap"]["2027-01-15:28"]["7215.0"][1]
        ]
        data["callExpDateMap"].pop("2027-01-15:29")
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(200, {option_id: {"quote": {}}}))
    client.get_option_chain = AsyncMock(return_value=_Response(200, data))
    provider._get_client = AsyncMock(return_value=client)
    if missing:
        with pytest.raises(DataNotFoundError):
            await provider.get_option_quote("SPX", option_id, sec_type="index")
    else:
        quote = await provider.get_option_quote("SPX", option_id, sec_type="index")
        assert quote.option_root == "SPXW"
        assert quote.symbol == option_id
    assert client.get_option_chain.call_args.args[0] == "$SPX"


class FakeKeyRepository:
    def __init__(self, values: dict[tuple[str, str], str | None]) -> None:
        self.values = values

    async def get(self, provider_name: str, credential_name: str) -> str | None:
        return self.values.get((provider_name, credential_name))


@pytest.fixture(autouse=True)
def reset_runtime():
    set_admin_runtime()
    yield
    set_admin_runtime()


@pytest.fixture
def provider(monkeypatch) -> SchwabProvider:
    monkeypatch.setattr(settings, "SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")
    monkeypatch.setattr(settings, "SCHWAB_ASYNCIO", True)
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 50)
    monkeypatch.setattr(settings, "SCHWAB_TIMEOUT_SECONDS", 10)

    return SchwabProvider()


@pytest.fixture
def option_chain_response() -> dict:
    return {
        "callExpDateMap": {
            "2024-04-05:7": {
                "185.0": [
                    {
                        "symbol": "AAPL  240405C00185000",
                        "strikePrice": 185.0,
                        "bid": 4.1,
                        "ask": 4.3,
                        "last": 4.2,
                        "mark": 4.2,
                        "totalVolume": 120,
                        "openInterest": 800,
                        "volatility": 22.3,
                        "delta": 0.56,
                        "gamma": 0.08,
                        "theta": -0.05,
                        "vega": 0.11,
                    }
                ],
                "190.0": [
                    {
                        "symbol": "AAPL  240405C00190000",
                        "strikePrice": 190.0,
                        "bid": 2.1,
                        "ask": 2.3,
                        "last": 2.2,
                        "mark": 2.2,
                        "totalVolume": 80,
                        "openInterest": 600,
                        "volatility": 20.1,
                        "delta": 0.42,
                        "gamma": 0.07,
                        "theta": -0.04,
                        "vega": 0.10,
                    }
                ],
            }
        },
        "putExpDateMap": {
            "2024-04-05:7": {
                "185.0": [
                    {
                        "symbol": "AAPL  240405P00185000",
                        "strikePrice": 185.0,
                        "bid": 3.8,
                        "ask": 4.0,
                        "last": 3.9,
                        "mark": 3.9,
                        "totalVolume": 110,
                        "openInterest": 700,
                        "volatility": 23.0,
                        "delta": -0.44,
                        "gamma": 0.09,
                        "theta": -0.06,
                        "vega": 0.12,
                    }
                ],
                "190.0": [
                    {
                        "symbol": "AAPL  240405P00190000",
                        "strikePrice": 190.0,
                        "bid": 5.5,
                        "ask": 5.8,
                        "last": 5.7,
                        "mark": 5.7,
                        "totalVolume": 65,
                        "openInterest": 500,
                        "volatility": 24.1,
                        "delta": -0.58,
                        "gamma": 0.10,
                        "theta": -0.07,
                        "vega": 0.14,
                    }
                ],
            }
        },
    }


# ---------------------------------------------------------------------------
# Happy path — historical prices
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_historical_prices_daily_success(provider: SchwabProvider):
    client = Mock()
    client.get_price_history_every_day = AsyncMock(
        return_value=_Response(
            200,
            {
                "candles": [
                    {
                        "datetime": 1715731200000,
                        "open": 182.1,
                        "high": 183.2,
                        "low": 181.8,
                        "close": 182.63,
                        "volume": 1000,
                    }
                ]
            },
        )
    )

    provider._get_client = AsyncMock(return_value=client)

    start = datetime(2024, 5, 10, tzinfo=UTC)
    end = datetime(2024, 5, 20, tzinfo=UTC)
    bars = await provider.get_historical_prices("AAPL", "1d", start, end)

    assert len(bars) == 1
    assert bars[0].provider == "schwab"
    assert isinstance(bars[0].close, Decimal)
    assert bars[0].close == Decimal("182.63")


@pytest.mark.asyncio
async def test_get_historical_prices_intraday_success(provider: SchwabProvider):
    client = Mock()
    client.get_price_history_every_minute = AsyncMock(
        return_value=_Response(
            200,
            {
                "candles": [
                    {
                        "datetime": 1715731200000,
                        "open": 182.0,
                        "high": 182.3,
                        "low": 181.9,
                        "close": 182.1,
                        "volume": 150,
                    }
                ]
            },
        )
    )

    provider._get_client = AsyncMock(return_value=client)
    await provider.get_historical_prices(
        "AAPL",
        "1m",
        datetime(2024, 5, 15, tzinfo=UTC),
        datetime(2024, 5, 16, tzinfo=UTC),
    )

    client.get_price_history_every_minute.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_historical_prices_unsupported_interval(provider: SchwabProvider):
    provider._get_client = AsyncMock(return_value=Mock())
    with pytest.raises(DataValidationError):
        await provider.get_historical_prices(
            "AAPL",
            "2h",
            datetime(2024, 5, 15, tzinfo=UTC),
            datetime(2024, 5, 16, tzinfo=UTC),
        )


# ---------------------------------------------------------------------------
# Happy path — last price
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_last_price_success(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(
        return_value=_Response(
            200,
            {
                "AAPL": {
                    "quote": {
                        "lastPrice": 182.63,
                        "bidPrice": 182.6,
                        "askPrice": 182.7,
                        "totalVolume": 12345,
                    }
                }
            },
        )
    )
    provider._get_client = AsyncMock(return_value=client)

    quote = await provider.get_last_price("AAPL")

    assert quote.provider == "schwab"
    assert quote.price == Decimal("182.63")
    assert quote.bid == Decimal("182.6")
    assert quote.ask == Decimal("182.7")
    assert quote.volume == 12345


@pytest.mark.parametrize(
    "times, expected",
    [
        # Values of a real AAPL response: the trade is not the time of bid/ask.
        (
            {"quoteTime": 1793912035740, "tradeTime": 1793912035911},
            datetime(2026, 11, 5, 20, 53, 55, 911000, tzinfo=UTC),
        ),
        # An old trade stays old although bid/ask were just updated.
        (
            {"quoteTime": 1793912035740, "tradeTime": 1793908435740},
            datetime(2026, 11, 5, 19, 53, 55, 740000, tzinfo=UTC),
        ),
        ({"quoteTime": 1793912035740}, None),
        ({"tradeTime": None}, None),
        ({"tradeTime": 0}, None),
        ({"tradeTime": "n/a"}, None),
        ({"tradeTime": 10**20}, None),
        ({}, None),
    ],
)
def test_quote_time_is_the_time_of_the_last_trade(
    provider: SchwabProvider, times, expected
):
    data = {"AAPL": {"quote": {"lastPrice": 346.465, **times}}}

    assert provider._parse_quote("AAPL", data).timestamp == expected


@pytest.mark.asyncio
async def test_get_last_price_unknown_symbol(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(200, {"MSFT": {"quote": {"lastPrice": 11.0}}}))
    provider._get_client = AsyncMock(return_value=client)

    with pytest.raises(DataNotFoundError):
        await provider.get_last_price("AAPL")


# ---------------------------------------------------------------------------
# Connection / auth errors
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_provider_disabled_when_no_api_key():
    set_admin_runtime(key_repository=cast(Any, FakeKeyRepository({})))
    provider = SchwabProvider()

    with pytest.raises(ProviderConnectionError):
        await provider.get_last_price("AAPL")


@pytest.mark.asyncio
async def test_missing_token_json_raises_connection_error(monkeypatch):
    set_admin_runtime(
        key_repository=cast(
            Any,
            FakeKeyRepository({("schwab", "api_key"): "test-key", ("schwab", "app_secret"): "test-secret"}),
        )
    )
    monkeypatch.setattr(settings, "SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")

    provider = SchwabProvider()

    with pytest.raises(ProviderConnectionError) as exc:
        await provider._get_client()

    assert "hint" in exc.value.details


@pytest.mark.asyncio
async def test_missing_token_file_from_easy_client_raises_connection_error(
    monkeypatch,
):
    set_admin_runtime(
        key_repository=cast(
            Any,
            FakeKeyRepository(
                {
                    ("schwab", "api_key"): "test-key",
                    ("schwab", "app_secret"): "test-secret",
                    ("schwab", "token_json"): '{}',
                }
            ),
        )
    )
    monkeypatch.setattr(settings, "SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")

    provider = SchwabProvider()

    with patch("app.providers.schwab.easy_client", side_effect=FileNotFoundError("missing token")):
        with pytest.raises(ProviderConnectionError):
            await provider._get_client()


@pytest.mark.asyncio
async def test_expired_token_raises_connection_error(monkeypatch):
    """Generic exception from easy_client (e.g. expired token) → ProviderConnectionError with hint."""
    set_admin_runtime(
        key_repository=cast(
            Any,
            FakeKeyRepository(
                {
                    ("schwab", "api_key"): "test-key",
                    ("schwab", "app_secret"): "test-secret",
                    ("schwab", "token_json"): '{}',
                }
            ),
        )
    )
    monkeypatch.setattr(settings, "SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")

    provider = SchwabProvider()

    with patch("app.providers.schwab.easy_client", side_effect=Exception("token_expired")):
        with pytest.raises(ProviderConnectionError) as exc:
            await provider._get_client()

    assert "Re-authorize through the admin UI" in exc.value.message


# ---------------------------------------------------------------------------
# HTTP error codes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_last_price_429_raises_timeout(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(429, {}))
    provider._get_client = AsyncMock(return_value=client)
    before = _rate_limit_count()

    with pytest.raises(ProviderRateLimitedError):
        await provider.get_last_price("AAPL")
    assert _rate_limit_count() == before + 1


@pytest.mark.asyncio
async def test_get_historical_prices_429_raises_timeout(provider: SchwabProvider):
    client = Mock()
    client.get_price_history_every_day = AsyncMock(return_value=_Response(429, {}))
    provider._get_client = AsyncMock(return_value=client)

    with pytest.raises(ProviderRateLimitedError):
        await provider.get_historical_prices(
            "AAPL", "1d",
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 1, 31, tzinfo=UTC),
        )


@pytest.mark.asyncio
async def test_get_last_price_401_clears_client_and_raises_connection_error(provider: SchwabProvider):
    """401 from Schwab API → clears cached client + raises ProviderConnectionError."""
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(401, {}))
    provider._get_client = AsyncMock(return_value=client)
    provider._client = client  # simulate cached client

    with pytest.raises(ProviderConnectionError) as exc:
        await provider.get_last_price("AAPL")

    assert "expired" in exc.value.message.lower() or "invalid" in exc.value.message.lower()
    assert provider._client is None  # must be cleared so next call re-authenticates
    assert provider._paused is True


@pytest.mark.asyncio
async def test_get_last_price_403_clears_client_and_raises_connection_error(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(403, {}))
    provider._get_client = AsyncMock(return_value=client)
    provider._client = client

    with pytest.raises(ProviderConnectionError):
        await provider.get_last_price("AAPL")

    assert provider._client is None
    assert provider._paused is True


@pytest.mark.asyncio
async def test_test_connection_success(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(200, {}))
    provider._get_client = AsyncMock(return_value=client)

    result = await provider.test_connection()

    assert result["status_code"] == 200
    assert result["success"] is True
    assert result["message"] == "Schwab OAuth token valid"
    client.get_quotes.assert_awaited_once()
    assert not client.get_accounts.called  # Market Data product only


@pytest.mark.asyncio
async def test_test_connection_auth_failure(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(401, {}))
    provider._get_client = AsyncMock(return_value=client)

    result = await provider.test_connection()

    assert result["status_code"] == 401
    assert result["success"] is False
    assert result["message"] == "Schwab OAuth token expired or invalid"


@pytest.mark.asyncio
async def test_test_connection_timeout(provider: SchwabProvider):
    async def _slow(*args, **kwargs):
        await asyncio.sleep(1)

    provider.timeout_seconds = 0.01
    client = Mock()
    client.get_quotes = _slow
    provider._get_client = AsyncMock(return_value=client)

    result = await provider.test_connection()

    assert result["status_code"] == 503
    assert result["success"] is False
    assert result["message"] == "Schwab service unavailable"
    assert result["details"]["reason"] == "timeout"


@pytest.mark.asyncio
async def test_test_connection_service_unavailable(provider: SchwabProvider):
    provider._get_client = AsyncMock(side_effect=Exception("down"))

    result = await provider.test_connection()

    assert result["status_code"] == 503
    assert result["success"] is False
    assert result["message"] == "Schwab service unavailable"


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rate_limit_exhausted_raises_rate_limited(monkeypatch):
    """No slot within the max wait: rate-limited error (a timeout subclass), counted."""
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 3)
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS", 0.0)
    before = _rate_limit_count()

    provider = SchwabProvider()
    for _ in range(3):
        await provider._check_rate_limit()

    with pytest.raises(ProviderRateLimitedError) as exc:
        await provider._check_rate_limit()

    assert isinstance(exc.value, ProviderTimeoutError)
    assert exc.value.code == "PROVIDER_TIMEOUT"
    assert exc.value.details["reason"] == "rate limit exceeded"
    assert _rate_limit_count() == before + 1


@pytest.mark.asyncio
async def test_rate_limit_waits_for_slot_within_budget(monkeypatch):
    """A burst above the per-second limit is delayed, not rejected."""
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 2)
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS", 2.0)
    provider = SchwabProvider()
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    provider._pacer._sleep = fake_sleep  # type: ignore[assignment]
    for _ in range(3):
        await provider._check_rate_limit()

    assert len(slept) == 1 and 0 < slept[0] <= 1.0


@pytest.mark.asyncio
async def test_rate_limit_window_expires_allows_new_requests(monkeypatch):
    """After the 1-second window expires, requests are allowed again without waiting."""
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 2)
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS", 0.0)
    provider = SchwabProvider()
    now = [100.0]
    provider._pacer._clock = lambda: now[0]
    await provider._check_rate_limit()
    await provider._check_rate_limit()
    now[0] += 1.5

    await provider._check_rate_limit()  # does not raise


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["chain", "option_quote"])
async def test_option_calls_go_through_the_pacer(monkeypatch, call: str):
    """Chains and option quotes share the pacer: exhaustion rejects before contacting Schwab."""
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 1)
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS", 0.0)
    provider = SchwabProvider()
    client = Mock()
    client.get_option_chain = AsyncMock()
    client.get_quotes = AsyncMock()
    provider._get_client = AsyncMock(return_value=client)  # type: ignore[method-assign]
    await provider._check_rate_limit()  # uses the only slot of this second

    with pytest.raises(ProviderRateLimitedError):
        if call == "chain":
            await provider.get_option_chain("AAPL", date(2024, 4, 5))
        else:
            await provider.get_option_quote("AAPL", "AAPL  240405C00185000")

    client.get_option_chain.assert_not_awaited()
    client.get_quotes.assert_not_awaited()


def _runtime_config(**overrides: Any) -> Any:
    from app.admin.provider_config_repository import ProviderRuntimeConfig

    values: dict[str, Any] = {
        "provider_name": "schwab",
        "enabled": True,
        "timeout_seconds": 10.0,
        "retry_count": 0,
        "retry_backoff_seconds": 0.5,
        "rate_limit_per_sec": 5.0,
        "circuit_breaker_enabled": False,
        "circuit_breaker_failure_threshold": 5,
        "circuit_breaker_reset_seconds": 60.0,
        "connection_config": {},
    }
    return ProviderRuntimeConfig(**{**values, **overrides})


def test_configure_applies_admin_pacing_and_keeps_booked_slots():
    provider = SchwabProvider()
    pacer = provider._pacer
    pacer._clock = lambda: 100.0
    pacer.reserve()
    config = _runtime_config(
        rate_limit_per_sec=4,
        connection_config={"rate_limit_per_min": 60, "rate_limit_max_wait_seconds": 0.5},
    )

    provider.configure(config)

    assert provider._pacer is pacer and len(pacer._slots) == 1
    assert (pacer.per_second, pacer.per_minute, pacer.max_wait) == (4, 60, 0.5)


def test_configure_without_pacing_fields_uses_settings(monkeypatch):
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_MIN", 100)
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS", 1.0)
    provider = SchwabProvider()
    provider.configure(_runtime_config(rate_limit_per_sec=5, connection_config={}))
    assert (provider._pacer.per_minute, provider._pacer.max_wait) == (100, 1.0)


def _rate_limit_count() -> float:
    from app.observability.metrics import PROVIDER_RATE_LIMITS

    return PROVIDER_RATE_LIMITS.labels("schwab")._value.get()


# ---------------------------------------------------------------------------
# close() lifecycle
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_close_sets_client_to_none(provider: SchwabProvider):
    mock_client = Mock()
    mock_client.close = AsyncMock()
    provider._client = mock_client

    await provider.close()

    assert provider._client is None
    mock_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_noop_when_no_client(provider: SchwabProvider):
    provider._client = None
    await provider.close()  # must not raise
    assert provider._client is None


@pytest.mark.asyncio
async def test_close_sync_close_method(provider: SchwabProvider):
    """close() handles sync (non-coroutine) close method gracefully."""
    mock_client = Mock()
    mock_client.close = Mock(return_value=None)  # sync, not coroutine
    provider._client = mock_client

    await provider.close()

    assert provider._client is None


@pytest.mark.asyncio
async def test_close_removes_temp_token_file(provider: SchwabProvider, tmp_path: Path):
    temp_token = tmp_path / "repo-token.json"
    temp_token.write_text('{"access_token": "token"}', encoding="utf-8")
    provider._temp_token_path = str(temp_token)
    provider._client = None

    await provider.close()

    assert provider._temp_token_path is None
    assert not temp_token.exists()


@pytest.mark.asyncio
async def test_persist_token_if_changed_saves_updated_token(provider: SchwabProvider, tmp_path: Path):
    temp_token = tmp_path / "schwab-token.json"
    temp_token.write_text('{"access_token":"new"}', encoding="utf-8")
    provider._temp_token_path = str(temp_token)
    provider._last_token_mtime = 0

    saved = {}

    class FakeRepo:
        async def save(self, provider_name: str, credential_name: str, value: str):
            saved["provider"] = provider_name
            saved["credential"] = credential_name
            saved["value"] = value

    set_admin_runtime(key_repository=cast(Any, FakeRepo()))
    os.utime(temp_token, None)

    await provider._persist_token_if_changed()

    assert saved == {
        "provider": "schwab",
        "credential": "token_json",
        "value": '{"access_token":"new"}',
    }


# ---------------------------------------------------------------------------
# Decimal conversion
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["open", "high", "low", "close"])
def test_decimal_conversion_uses_str_path(provider: SchwabProvider, field: str):
    """All OHLCV fields use Decimal(str(value)), not Decimal(float) — precision preserved."""
    candle_values = {"open": 182.6, "high": 183.2, "low": 181.8, "close": 182.63}
    bars = provider._parse_ohlcv(
        {
            "candles": [
                {
                    "datetime": 1715731200000,
                    **candle_values,
                    "volume": 100,
                }
            ]
        },
        "AAPL",
    )

    result = getattr(bars[0], field)
    expected = Decimal(str(candle_values[field]))
    float_result = Decimal(candle_values[field])  # the buggy form

    assert result == expected
    # Prove the two forms differ for floats that lose precision
    if expected != float_result:
        assert result != float_result, f"{field}: should use str-path, not direct float Decimal"


# ---------------------------------------------------------------------------
# Options support
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_option_chain_success(provider: SchwabProvider, option_chain_response: dict):
    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(200, option_chain_response))
    provider._get_client = AsyncMock(return_value=client)

    chain = await provider.get_option_chain("AAPL", date(2024, 4, 5))

    assert chain.provider == "schwab"
    assert len(chain.options) == 4
    assert chain.options[0].strike == Decimal("185.0")


@pytest.mark.asyncio
async def test_get_option_chain_min_strike_filter(provider: SchwabProvider, option_chain_response: dict):
    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(200, option_chain_response))
    provider._get_client = AsyncMock(return_value=client)

    chain = await provider.get_option_chain("AAPL", date(2024, 4, 5), min_strike=Decimal("187.0"))

    assert len(chain.options) == 2
    assert {option.strike for option in chain.options} == {Decimal("190.0")}


@pytest.mark.asyncio
async def test_get_option_chain_right_filter_call(provider: SchwabProvider, option_chain_response: dict):
    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(200, option_chain_response))
    provider._get_client = AsyncMock(return_value=client)

    chain = await provider.get_option_chain("AAPL", date(2024, 4, 5), right="call")

    assert len(chain.options) == 2
    assert all(option.type == "call" for option in chain.options)


@pytest.mark.asyncio
async def test_get_option_chain_uses_volatility_for_iv(provider: SchwabProvider, option_chain_response: dict):
    option_chain_response["callExpDateMap"]["2024-04-05:7"]["185.0"][0]["volatility"] = 22.345
    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(200, option_chain_response))
    provider._get_client = AsyncMock(return_value=client)

    chain = await provider.get_option_chain("AAPL", date(2024, 4, 5), right="call")

    assert chain.options[0].implied_volatility == 0.22345


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), -999, -1])
async def test_option_chain_iv_sentinels(provider, option_chain_response, value):
    option_chain_response["callExpDateMap"]["2024-04-05:7"]["185.0"][0]["volatility"] = value
    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(200, option_chain_response))
    provider._get_client = AsyncMock(return_value=client)
    chain = await provider.get_option_chain("AAPL", date(2024, 4, 5), right="call")
    assert chain.options[0].implied_volatility is None


@pytest.mark.parametrize("value,expected", [(22.345, 0.22345), (None, None), (float("nan"), None), (-999, None)])
async def test_option_quote_iv_fraction_and_sentinels(provider, value, expected):
    option_id = "AAPL  240405C00185000"
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(200, {
        option_id: {"quote": {"lastPrice": 4.2, "delta": 0.56, "volatility": value}}
    }))
    provider._get_client = AsyncMock(return_value=client)
    quote = await provider.get_option_quote("AAPL", option_id)
    assert quote.implied_volatility == expected


async def test_option_iv_fraction_consistent_across_providers(provider, option_chain_response):
    from app.providers.ibkr import IBKRProvider
    from app.providers.polygon import PolygonProvider

    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(200, option_chain_response))
    provider._get_client = AsyncMock(return_value=client)
    chain = await provider.get_option_chain("AAPL", date(2024, 4, 5), right="call")
    schwab_iv = chain.options[0].implied_volatility
    with patch("app.providers.ibkr.IB"):
        ibkr_iv = IBKRProvider()._extract_greeks(SimpleNamespace(modelGreeks=SimpleNamespace(
            impliedVol=0.223, delta=0.56, gamma=0.08, theta=-0.05, vega=0.11,
        )))["implied_volatility"]
    with patch("app.providers.polygon.httpx.AsyncClient") as mock_client:
        polygon = PolygonProvider()
        polygon.api_key = "test-only-key"
        response = Mock()
        response.json.return_value = {"results": {
            "details": {"strike_price": 185, "expiration_date": "2024-04-05", "contract_type": "call"},
            "implied_volatility": 0.223,
        }}
        mock_client.return_value.get = AsyncMock(return_value=response)
        polygon_iv = (await polygon.get_option_quote("AAPL", "AAPL240405C00185000")).implied_volatility
    for iv in (schwab_iv, ibkr_iv, polygon_iv):
        assert 0 < iv < 5
        assert float(iv) == pytest.approx(0.223)


@pytest.mark.asyncio
async def test_get_option_chain_last_zero_falls_back_to_mark(provider: SchwabProvider, option_chain_response: dict):
    option_chain_response["callExpDateMap"]["2024-04-05:7"]["185.0"][0]["last"] = 0
    option_chain_response["callExpDateMap"]["2024-04-05:7"]["185.0"][0]["mark"] = 4.45
    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(200, option_chain_response))
    provider._get_client = AsyncMock(return_value=client)

    chain = await provider.get_option_chain("AAPL", date(2024, 4, 5), right="call")

    assert chain.options[0].price == Decimal("4.45")


@pytest.mark.asyncio
async def test_get_option_chain_429_raises_timeout(provider: SchwabProvider):
    client = Mock()
    client.get_option_chain = AsyncMock(return_value=_Response(429, {}))
    provider._get_client = AsyncMock(return_value=client)

    with pytest.raises(ProviderTimeoutError) as exc:
        await provider.get_option_chain("AAPL", date(2024, 4, 5))

    assert exc.value.details["status_code"] == 429


@pytest.mark.asyncio
async def test_get_option_quote_success(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(
        return_value=_Response(
            200,
            {
                "AAPL  240405C00185000": {
                    "quote": {
                        "strikePrice": 185.0,
                        "bidPrice": 4.1,
                        "askPrice": 4.3,
                        "lastPrice": 4.2,
                        "totalVolume": 120,
                        "openInterest": 800,
                        "volatility": 22.3,
                        "delta": 0.56,
                        "gamma": 0.08,
                        "theta": -0.05,
                        "vega": 0.11,
                    }
                }
            },
        )
    )
    provider._get_client = AsyncMock(return_value=client)

    quote = await provider.get_option_quote("AAPL", "AAPL  240405C00185000")

    assert quote.provider == "schwab"
    assert quote.symbol == "AAPL  240405C00185000"
    assert quote.type == "call"
    assert quote.strike == Decimal("185.0")
    assert quote.implied_volatility == 0.223
    assert quote.option_root == "AAPL"


def test_single_root_chain_unchanged(
    provider: SchwabProvider, option_chain_response: dict
) -> None:
    options = provider._parse_option_chain(
        "AAPL", option_chain_response, date(2024, 4, 5), None, None
    )
    assert len(options) == 4
    assert [option.symbol for option in options] == [
        "AAPL  240405C00185000", "AAPL  240405C00190000",
        "AAPL  240405P00185000", "AAPL  240405P00190000",
    ]
    assert [option.option_root for option in options] == ["AAPL"] * 4
    assert [option.price for option in options] == list(map(Decimal, ["4.2", "2.2", "3.9", "5.7"]))
    assert [option.open_interest for option in options] == [800, 600, 700, 500]
    first = options[0]
    assert (first.bid, first.ask, first.volume, first.implied_volatility) == (
        Decimal("4.1"), Decimal("4.3"), 120, 0.223,
    )
    assert (first.delta, first.gamma, first.theta, first.vega) == (
        0.56, 0.08, -0.05, 0.11,
    )
    assert first.model_dump(exclude={"option_root"}) == {
        "symbol": "AAPL  240405C00185000",
        "underlying_symbol": "AAPL",
        "strike": Decimal(185),
        "expiry": date(2024, 4, 5),
        "type": "call",
        "price": Decimal("4.2"),
        "bid": Decimal("4.1"),
        "ask": Decimal("4.3"),
        "volume": 120,
        "open_interest": 800,
        "implied_volatility": 0.223,
        "delta": 0.56,
        "gamma": 0.08,
        "theta": -0.05,
        "vega": 0.11,
        "provider": "schwab",
    }


@pytest.mark.asyncio
async def test_get_option_quote_invalid_occ_symbol(provider: SchwabProvider):
    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(200, {"bad-occ": {"quote": {}}}))
    provider._get_client = AsyncMock(return_value=client)

    with pytest.raises(AppError) as exc:
        await provider.get_option_quote("AAPL", "bad-occ")

    assert exc.value.code == "INVALID_PROVIDER"
    assert exc.value.details.get("status_code") == 400


def test_schwab_provider_is_options_provider(provider: SchwabProvider):
    assert isinstance(provider, BaseOptionsProvider)


@pytest.mark.asyncio
async def test_schwab_whitespace_symbol_and_non_dict_reference(provider: SchwabProvider):
    payload = {
        "callExpDateMap": {
            "2027-01-15:28": {
                "7200.0": [
                    {"symbol": "   ", "optionRoot": "SPX", "strikePrice": 7200, "mark": 10},
                    {"symbol": "   ", "optionRoot": "SPXW", "strikePrice": 7200, "mark": 11},
                ]
            }
        },
        "putExpDateMap": {},
    }
    parsed = provider._parse_option_chain("SPX", payload, date(2027, 1, 15), None, None)
    assert [item.option_root for item in parsed] == ["SPX", "SPXW"]

    client = Mock()
    client.get_quotes = AsyncMock(return_value=_Response(200, {
        "SPXW  270115C07215000": {
            "quote": {"delta": 0.5, "lastPrice": 12.0, "optionRoot": "   "},
            "reference": "not-a-dict",
        }
    }))
    provider._get_client = AsyncMock(return_value=client)
    quote = await provider.get_option_quote("SPX", "SPXW  270115C07215000", sec_type="index")
    assert quote.option_root == "SPXW"
