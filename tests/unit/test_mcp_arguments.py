"""MCP: unusable bodies and tool arguments are client errors, never internal ones."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.mcp import (
    _ACTIVE_STREAMS,
    TOOL_HANDLERS,
    _handle_json_rpc,
    mcp_sse,
    router,
)
from app.providers.schwab import SchwabProvider
from app.utils.errors import CapabilityNotSupportedError


async def call(name, arguments):
    return await _handle_json_rpc("tools/call", {"name": name, "arguments": arguments}, 1)


@pytest.mark.parametrize("path", ["/mcp", "/mcp/messages?session_id=x"])
@pytest.mark.parametrize(
    ("body", "code"),
    [(b"{", -32700), (b"\xff\xfe\x00", -32700), (b'[{"id": 1, "method": "ping"}]', -32600), (b"null", -32600)],
)
async def test_unusable_body_is_a_json_rpc_error(path, body, code):
    app = FastAPI()
    app.include_router(router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(path, content=body)
    assert response.status_code == 400
    payload = response.json()
    assert (payload["jsonrpc"], payload["id"], payload["error"]["code"]) == ("2.0", None, code)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("get_last_price", {}),
        ("get_last_price", None),
        ("get_last_price", []),
        ("get_last_price", {"symbol": 5}),
        ("get_last_price", {"symbol": "AAPL", "sec_type": 1}),
        ("get_last_price", {"symbol": "AAPL", "provider": 1}),
        ("get_historical_prices", {"symbol": "AAPL", "start_date": "yesterday"}),
        ("get_historical_prices", {"symbol": "AAPL", "end_date": 20260101}),
        ("get_option_chain", {"symbol": "AAPL", "expiry": "Friday"}),
        ("get_option_quote", {"symbol": "AAPL"}),
        ("search_companies", {}),
        ("get_company_news", {"symbol": "AAPL", "from_date": "x"}),
        ("get_company_news", {"symbol": "AAPL", "limit": "many"}),
        ("get_company_news", {"symbol": "AAPL", "limit": True}),
        ("get_company_news", {"symbol": "AAPL", "limit": 0}),
        ("get_implied_volatility_history", {"symbol": "AAPL", "start_date": 5}),
        ("get_implied_volatility_stats", {"symbol": "AAPL", "window": "long"}),
        ("get_next_earnings", {"symbols": [1]}),
        ("get_earnings_calendar", {"symbols": 5}),
    ],
)
async def test_invalid_arguments_are_invalid_params(name, arguments):
    response = await call(name, arguments)
    assert response["error"]["code"] == -32602
    assert response["error"]["data"]["app_code"] == "DATA_VALIDATION_ERROR"


@pytest.mark.parametrize("params", [[], {"name": 5}, {}])
async def test_invalid_call_parameters_are_invalid_params(params):
    response = await _handle_json_rpc("tools/call", params, 1)
    assert response["error"]["code"] == -32602
    assert response["error"]["data"]["app_code"] == "INVALID_PARAMS"


@pytest.mark.parametrize(
    ("given", "expected"),
    [("SCHWAB", "schwab"), (" Schwab ", "schwab"), ("", None), (None, None)],
)
async def test_provider_name_is_normalized_for_every_tool(given, expected):
    handler = AsyncMock(return_value={"content": []})
    with patch.dict(TOOL_HANDLERS, {"get_last_price": handler}):
        await call("get_last_price", {"symbol": "AAPL", "provider": given})
    assert handler.await_args.args[0].get("provider") == expected


async def test_numeric_text_limit_and_null_dates_stay_accepted():
    service = MagicMock(get_company_news=AsyncMock(return_value=[]))
    with patch("app.api.mcp._news_service", return_value=service):
        response = await call(
            "get_company_news", {"symbol": "AAPL", "limit": "5", "from_date": None}
        )
    assert json.loads(response["result"]["content"][0]["text"]) == []
    assert service.get_company_news.await_args.kwargs["limit"] == 5


async def test_market_status_of_a_provider_without_it_is_not_supported():
    provider = SchwabProvider()
    provider.name = "schwab"  # set by the registry in production
    with pytest.raises(CapabilityNotSupportedError) as error:
        await provider.get_market_status()
    assert error.value.details["provider"] == "schwab"


async def test_sse_session_is_removed_when_the_client_leaves_early():
    before = set(_ACTIVE_STREAMS)
    await mcp_sse(MagicMock())  # never started: nothing registered
    assert set(_ACTIVE_STREAMS) == before

    stream = (await mcp_sse(MagicMock())).body_iterator
    await anext(stream)
    assert len(set(_ACTIVE_STREAMS) - before) == 1
    await stream.aclose()  # right after the endpoint event
    assert set(_ACTIVE_STREAMS) == before
