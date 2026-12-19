# Model Context Protocol (MCP) Guide

The Market Data Hub (MDH) features an integrated **Model Context Protocol (MCP)** server. This allows AI assistants and agents (like Claude Desktop, Cursor, or other MCP-compatible clients) to securely interact with the financial data provided by the hub, such as querying live stock prices, options chains, and company news.

## Enabling the MCP Server

The MCP server runs within the same FastAPI process as the standard REST API and WebSocket services. It is disabled by default.

To enable the MCP server, set the `MCP_ENABLED` environment variable to `true` when starting the application:

```bash
# Using standard Python
MCP_ENABLED=true python -m app.main

# Using Docker
docker run -p 8000:8000 \
  -e MCP_ENABLED=true \
  -e IBKR_HOST=... \
  market-data-hub
```

When enabled, the MCP server is exposed on the identical port (default `8000`) at the following endpoints:

- `GET /mcp/sse` — Establishes the Server-Sent Events (SSE) stream for the session.
- `POST /mcp/messages?session_id=<id>` — Endpoint for JSON-RPC 2.0 tool calls.

## Available MCP Tools

The MCP server currently exposes the following tools to clients:

- `get_last_price`: Retrieve the latest price for a given ticker symbol.
- `get_historical_prices`: Fetch historical price data (candles). Intervals: `1m`, `5m`, `15m`, `1h`, `4h`, `1d`, `1w` at every provider; missing intervals are derived from smaller bars (`source_interval` marks them; `4h` buckets are clock-aligned in New York, weeks are ISO weeks, provider lookback and bar limits apply to the source bars).
- `get_option_chain`: Retrieve all option contracts for a single expiry. Contracts include `option_root` when known: a Schwab `I:SPX` chain can contain both `SPX` and `SPXW` at the same strike and right, so do not key by `(type, strike)` alone.
- `get_option_quote`: Get a real-time quote for a specific option contract, including its `option_root` when known. A quote for `SPXW  270115C07215000` retains `SPXW`, not the same-strike `SPX` contract.
- `get_option_chains` / `get_option_expirations`: every expiry/root in a bounded ET calendar-day window (`from`/`to` or `dte_min`/`dte_max`). Chain ranges require both strike bounds and are limited to 40 entries and 2,000 selected contracts (an error rather than a truncated result). `expiration_type` is `unknown` unless a provider hint verifies the series. One failed expiry fails the request unless `allow_partial=true`. Futures range/listing returns 501. Same data and validation as the HTTP routes; `get_option_chain`, `get_option_chains`, and `get_option_expirations` keep permanently isolated cache entries (`channel=mcp`) with no cross-mode reuse.
- `get_company_profile`: Fetch fundamental profile information for a company.
- `search_companies`: Search for companies by name or ticker.
- `get_company_news`: Retrieve the latest news articles related to a company.
- `get_next_earnings`: Next announced earnings event per symbol (`symbols` array, optional `provider`), in request order with `days_until`, `last_reported` and a per-symbol `status`. See [Earnings Calendar](earnings.md).
- `get_earnings_calendar`: Past and upcoming earnings events of up to 50 stocks in a date range (`symbols`, optional `from_date`, `to_date`, `provider`); `meta.symbols` states per symbol whether history is `pending` because the provider budget ran out.

### Symbol notation

All symbol arguments use the same notation as the REST API: a bare ticker is a stock or ETF (`AAPL`, `SPY`), `I:SPX` or `^SPX` is an index, `F:ES` or `/ES` is the front-month future, and `O:<OCC symbol>` may be used for option ids. A bare `SPX` is a stock, not the index. The optional `sec_type` argument (`stock`, `etf`, `index`, `future`, `option`) must agree with the prefix.

```json
{"symbol": "/ES"}
{"symbol": "I:SPX", "provider": "ibkr"}
```

Provider-native forms (`.SPX`, `$SPX`) are rejected with `DATA_VALIDATION_ERROR`. Results carry the canonical symbol (`I:SPX`, `F:ES`). A tool error with code `CAPABILITY_NOT_SUPPORTED` means the hub has no mapping for that instrument type at the provider; `PROVIDER_NOT_ENTITLED` means the provider subscription does not cover it. See the README section "Symbol notation" for the per-provider translation table.

## Connecting an MCP Client

### Connecting from Claude Desktop

You can configure Claude Desktop to connect to the MDH MCP server using the `sse` transport mechanism if your client supports configuring generic SSE MCP servers.

> **Note:** Claude Desktop configuration for SSE servers requires an intermediary tool or script that bridges the standard stdio transport to SSE, as Claude Desktop natively expects `stdio` connections.
> If your client supports direct SSE connections, configure the connection URL as: `http://localhost:8000/mcp/sse`.

### Example Client Usage (Python)

If you are writing a custom MCP client using the official MCP Python SDK, you can connect to the MDH like this:

```python
from mcp import ClientSession
from mcp.client.sse import sse_client

async def main():
    async with sse_client("http://localhost:8000/mcp/sse") as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            
            # List available tools
            tools = await session.list_tools()
            print("Available tools:", [tool.name for tool in tools.tools])
            
            # Call a tool
            result = await session.call_tool("get_last_price", arguments={"symbol": "AAPL"})
            print(result)

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
```

## Architecture Details

The MCP integration is built directly into the FastAPI application, eliminating the need for a separate process. This design ensures that the MCP tools use the exact same internal services, database sessions, and configuration as the REST and WebSocket APIs.

For an in-depth view of the original implementation design, see the [MCP Implementation Proposal](mcp-implementation-proposal.md).
