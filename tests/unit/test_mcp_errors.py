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

from unittest.mock import AsyncMock, patch

import pytest

from app.api.mcp import _dispatch
from app.utils.errors import ProviderError


@pytest.mark.asyncio
async def test_dispatch_tool_error():
    # Patch the dict itself and its get method
    with patch("app.api.mcp.TOOL_HANDLERS") as mock_handlers:
        mock_handler = AsyncMock(side_effect=ProviderError("Test Error"))
        mock_handlers.get.return_value = mock_handler
        
        # Method "tools/call" with param "name" triggers TOOL_HANDLERS
        with pytest.raises(ProviderError):
            await _dispatch("tools/call", {"name": "get_last_price", "arguments": {"symbol": "AAPL"}})

@pytest.mark.asyncio
async def test_mcp_tool_error_carries_not_entitled_code():
    from app.api.mcp import _handle_json_rpc
    from app.utils.errors import ProviderNotEntitledError

    error = ProviderNotEntitledError("polygon", symbol="I:SPX")
    with patch("app.api.mcp._dispatch", AsyncMock(side_effect=error)):
        response = await _handle_json_rpc("tools/call", {}, 1)
    assert response["error"]["code"] == -32000
    assert response["error"]["data"]["app_code"] == "PROVIDER_NOT_ENTITLED"
    assert "subscription" in response["error"]["message"]


@pytest.mark.asyncio
async def test_mcp_unexpected_error_carries_integer_code():
    from app.api.mcp import _handle_json_rpc

    with patch("app.api.mcp._dispatch", AsyncMock(side_effect=RuntimeError("boom"))):
        response = await _handle_json_rpc("tools/call", {}, 1)
    assert response["error"]["code"] == -32603
    assert response["error"]["message"] == "boom"


@pytest.mark.asyncio
async def test_mcp_notification_error_returns_none():
    from app.api.mcp import _handle_json_rpc

    with patch("app.api.mcp._dispatch", AsyncMock(side_effect=RuntimeError("boom"))):
        response = await _handle_json_rpc("notifications/cancelled", {}, None)
    assert response is None


@pytest.mark.asyncio
async def test_dispatch_notifications_cancelled_ignored():
    result = await _dispatch("notifications/cancelled", {"requestId": 1})
    assert result is None


@pytest.mark.asyncio
async def test_dispatch_unknown_method():
    from app.utils.errors import AppError
    with pytest.raises(AppError) as exc:
        await _dispatch("unknown_method", {})
    assert "Unknown method" in exc.value.message

