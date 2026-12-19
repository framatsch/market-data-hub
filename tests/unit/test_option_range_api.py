import csv
import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api import mcp
from app.dependencies import get_options_service
from app.main import app
from app.market_hours import ET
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
from app.services.options_service import OptionsService
from app.utils.errors import DataValidationError, ProviderTimeoutError


@pytest.fixture
def client():
    service = MagicMock()
    app.dependency_overrides[get_options_service] = lambda: service
    try:
        yield TestClient(app), service
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def live_service_client():
    provider = MagicMock()
    provider.name = "schwab"
    provider.option_underlying_sec_types = frozenset({"stock", "etf", "index"})
    provider.get_option_expirations = AsyncMock(return_value=[])
    provider.get_option_chains = AsyncMock(return_value=[])

    @asynccontextmanager
    async def use_provider(_name):
        yield provider

    service = OptionsService(MagicMock(use_options_provider=use_provider))
    app.dependency_overrides[get_options_service] = lambda: service
    try:
        yield TestClient(app), provider
    finally:
        app.dependency_overrides.clear()


def test_distinct_routes_have_distinct_openapi_responses() -> None:
    spec = app.openapi()
    refs = [spec["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
            for path in ("/options/{symbol}/chain", "/options/{symbol}/chains", "/options/{symbol}/expirations")]
    assert len(set(refs)) == 3


def test_chain_range_json_csv_metadata_and_required_bounds(client) -> None:
    http, service = client
    expiry = date(2027, 1, 15)
    option = OptionQuote(
        symbol="SPX   270115C07215000", underlying_symbol="I:SPX", expiry=expiry,
        strike=Decimal(7215), type="call", price=Decimal(12), provider="schwab", option_root="SPX",
    )
    base = {"underlying_symbol": "I:SPX", "expiry": expiry, "provider": "schwab", "dte": 28}
    service.get_option_chain_range = AsyncMock(return_value=OptionChainRange(
        underlying_symbol="I:SPX", provider="schwab", from_date=expiry, to_date=expiry,
        partial=True, expirations=[
            ExpiryChain(**base, option_root="SPX", options=[option]),
            ExpiryChain(**base, option_root="SPXW", options=[]),
            ExpiryChain(**base, option_root="SPXQ", options=[], status="unavailable",
                        error=ExpiryError(code="PROVIDER_TIMEOUT", message="Unavailable")),
        ],
    ))
    url = "/options/I:SPX/chains?from=2027-01-15&to=2027-01-15&min_strike=7200&max_strike=7300&allow_partial=true&provider=Schwab"
    json_result = http.get(url)
    assert json_result.status_code == 200
    assert json_result.json()["data"]["from"] == "2027-01-15"
    assert [entry["option_root"] for entry in json_result.json()["data"]["expirations"]] == ["SPX", "SPXW", "SPXQ"]
    csv_result = http.get(f"{url}&format=csv")
    assert csv_result.status_code == 200
    rows = list(csv.DictReader(csv_result.text.splitlines()))
    assert [(row["option_root"], row["status"], row["error.code"]) for row in rows] == [
        ("SPX", "ok", ""), ("SPXW", "ok", ""), ("SPXQ", "unavailable", "PROVIDER_TIMEOUT"),
    ]
    assert rows[1]["symbol"] == rows[2]["symbol"] == ""
    assert service.get_option_chain_range.await_args.args[-1] is True
    assert service.get_option_chain_range.await_args.args[-2] == "schwab"
    assert http.get("/options/SPY/chains?dte_max=30&max_strike=600").status_code == 422
    assert http.get("/options/SPY/chains?dte_max=30&min_strike=550").status_code == 422


def test_expirations_json_csv_without_strikes(client) -> None:
    http, service = client
    service.get_option_expirations = AsyncMock(return_value=[
        ExpirationEntry(expiry=date(2027, 1, 15), dte=28, option_root="SPXW"),
    ])
    url = "/options/I:SPX/expirations?dte_min=20&dte_max=40&provider=schwab"
    assert http.get(url).json()["data"][0]["option_root"] == "SPXW"
    rows = list(csv.DictReader(http.get(f"{url}&format=csv").text.splitlines()))
    assert rows[0]["expiration_type"] == "unknown"
    assert service.get_option_expirations.await_args.args[-1] == "schwab"


def test_range_errors_use_the_same_error_envelope_for_json_and_csv(client) -> None:
    http, service = client
    url = "/options/SPY/chains?dte_max=30&min_strike=550&max_strike=600"
    service.get_option_chain_range = AsyncMock(side_effect=DataValidationError(
        "too many entries", {"expirations": 41, "limit": 40},
    ))
    for suffix in ("", "&format=csv"):
        result = http.get(f"{url}{suffix}")
        assert result.status_code == 422
        assert result.json()["error"]["code"] == "DATA_VALIDATION_ERROR"
        assert result.json()["error"]["details"] == {"expirations": 41, "limit": 40}
    service.get_option_expirations = AsyncMock(side_effect=ProviderTimeoutError("schwab"))
    for suffix in ("", "&format=csv"):
        result = http.get(f"/options/SPY/expirations?dte_max=30{suffix}")
        assert result.status_code == 503
        assert result.json()["error"]["code"] == "PROVIDER_TIMEOUT"


@pytest.mark.asyncio
async def test_mcp_http_range_data_parity_and_validation(client) -> None:
    http, service = client
    expiry = date(2027, 1, 15)
    option = OptionQuote(
        symbol="SPXW  270115P07215000", underlying_symbol="I:SPX", expiry=expiry,
        strike=Decimal(7215), type="put", price=Decimal(12), provider="schwab", option_root="SPXW",
    )
    service.get_option_chain_range = AsyncMock(return_value=OptionChainRange(
        underlying_symbol="I:SPX", provider="schwab", from_date=expiry, to_date=expiry,
        expirations=[ExpiryChain(
            underlying_symbol="I:SPX", expiry=expiry, provider="schwab", dte=28,
            option_root="SPXW", options=[option],
        )],
    ))
    service.get_option_expirations = AsyncMock(return_value=[
        ExpirationEntry(expiry=expiry, dte=28, option_root="SPXW"),
    ])
    with patch("app.api.mcp._options_service", return_value=service):
        args = {"symbol": "I:SPX", "from": "2027-01-15", "to": "2027-01-15",
                "min_strike": 7200, "max_strike": 7300, "right": "put", "provider": "schwab"}
        mcp_chain = await mcp._tool_get_option_chains(args)
        mcp_expirations = await mcp._tool_get_option_expirations(args)
        with pytest.raises(DataValidationError):
            await mcp._tool_get_option_chains({"symbol": "SPY", "dte_max": 60,
                                               "min_strike": 550})
    url = "/options/I:SPX/chains?from=2027-01-15&to=2027-01-15&min_strike=7200&max_strike=7300&right=put&provider=schwab"
    assert json.loads(mcp_chain["content"][0]["text"]) == http.get(url).json()["data"]
    assert json.loads(mcp_expirations["content"][0]["text"]) == http.get(
        "/options/I:SPX/expirations?from=2027-01-15&to=2027-01-15&provider=schwab"
    ).json()["data"]
    assert {"get_option_chains", "get_option_expirations"} <= set(mcp.TOOL_HANDLERS)


@pytest.mark.asyncio
async def test_mcp_http_range_error_code_parity(client) -> None:
    http, service = client
    error = ProviderTimeoutError("schwab")
    service.get_option_chain_range = AsyncMock(side_effect=error)
    url = "/options/SPY/chains?dte_max=30&min_strike=550&max_strike=600"
    response = http.get(url)
    assert response.status_code == 503
    with patch("app.api.mcp._options_service", return_value=service):
        with pytest.raises(ProviderTimeoutError) as raised:
            await mcp._tool_get_option_chains({
                "symbol": "SPY", "dte_max": 30, "min_strike": 550, "max_strike": 600,
            })
    assert raised.value.code == response.json()["error"]["code"]


def test_http_window_validation_no_expiries_futures_and_index_capability(live_service_client) -> None:
    http, provider = live_service_client
    today = datetime.now(ET).date()
    tomorrow = today + timedelta(days=1)
    base = "/options/SPY/chains?min_strike=550&max_strike=600"
    for query in (
        "", "&dte_min=-1&dte_max=30", "&dte_max=401",
        f"&from={tomorrow}&to={today}", f"&from={today - timedelta(days=1)}&to={tomorrow}",
        f"&from={today}&dte_max=30", "&dte_min=1",
    ):
        assert http.get(f"{base}{query}").status_code == 422
    assert provider.get_option_expirations.await_count == 0
    assert http.get(f"{base}&dte_max=0").json()["data"]["expirations"] == []
    assert http.get("/options/SPY/expirations?dte_max=0").json()["data"] == []
    assert http.get("/options/F:ES/expirations?dte_max=30").status_code == 501
    assert http.get("/options/F:ES/chains?dte_max=30&min_strike=7000&max_strike=7300").status_code == 501
    provider.option_underlying_sec_types = frozenset({"stock", "etf"})
    assert http.get("/options/I:SPX/expirations?dte_max=30").status_code == 501


def test_http_expiry_and_contract_budgets_are_422(live_service_client) -> None:
    http, provider = live_service_client
    today = datetime.now(ET).date()
    expiry = today + timedelta(days=1)
    provider.get_option_expirations.return_value = [
        ExpirationInfo(expiry=today + timedelta(days=i), option_root="SPY")
        for i in range(41)
    ]
    url = "/options/SPY/chains?dte_max=60&min_strike=550&max_strike=600"
    response = http.get(url)
    assert response.status_code == 422
    assert response.json()["error"]["details"] == {"expirations": 41, "limit": 40}
    provider.get_option_chains.assert_not_awaited()
    info = ExpirationInfo(expiry=expiry, option_root="SPY")
    provider.get_option_expirations.return_value = [info]
    quote = OptionQuote(
        symbol="SPY 270115C00550000", underlying_symbol="SPY", expiry=expiry,
        strike=Decimal(550), type="call", price=Decimal(1), provider="schwab", option_root="SPY",
    )
    provider.get_option_chains.return_value = [ExpiryResult(info, chain=OptionChain(
        underlying_symbol="SPY", expiry=expiry, provider="schwab", options=[quote] * 2001,
    ))]
    response = http.get(url)
    assert response.status_code == 422
    assert response.json()["error"]["details"] == {"contracts": 2001, "limit": 2000}


def test_http_range_telemetry_headers_and_huge_dte_422(live_service_client) -> None:
    http, _provider = live_service_client
    chains = http.get("/options/SPY/chains?dte_max=30&min_strike=550&max_strike=600")
    assert chains.status_code == 200
    assert "server-timing" in chains.headers
    assert chains.headers.get("x-data-source") == "provider"
    assert chains.headers.get("x-data-provider") == "schwab"
    expirations = http.get("/options/SPY/expirations?dte_max=30")
    assert expirations.status_code == 200
    assert "server-timing" in expirations.headers
    assert expirations.headers.get("x-data-source") == "provider"
    assert expirations.headers.get("x-data-provider") == "schwab"
    overflow = http.get("/options/SPY/chains?dte_max=5000000&min_strike=550&max_strike=600")
    assert overflow.status_code == 422
    assert overflow.json()["error"]["code"] == "DATA_VALIDATION_ERROR"
    overflow_exp = http.get("/options/SPY/expirations?dte_max=5000000")
    assert overflow_exp.status_code == 422
