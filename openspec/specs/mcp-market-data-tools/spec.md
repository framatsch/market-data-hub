# mcp-market-data-tools Specification

## Purpose
Define the common contract of the MCP tools and the tools for prices, single option chains and quotes, companies, news and market status. The option range and expiration tools are specified in `option-chain-ranges`, the volatility tools in `underlying-implied-volatility`, the earnings tools in `earnings-calendar`, and tool caching in `response-caching`.

## Requirements

### Requirement: Common tool contract
A successful tool call SHALL return `content` with one block of type `text` whose text is the JSON-serialized result. Every tool SHALL use the same services as the REST API and SHALL accept an optional `provider`, whose name SHALL be case-insensitive; without it the default provider of the respective capability SHALL be used, and the call SHALL fail with `PROVIDER_NOT_AVAILABLE` when none is configured. Index profiles are the exception: they come from the curated reference table without any provider. Symbols SHALL be resolved by the central parser of capability `symbol-namespaces`. No tool SHALL expose credentials or token-service settings.

#### Scenario: Default provider
- **WHEN** `get_last_price` is called with `{"symbol": "AAPL"}`
- **THEN** the price SHALL come from the default price provider

#### Scenario: Provider override
- **WHEN** `get_last_price` is called with `{"symbol": "AAPL", "provider": "schwab"}` and `schwab` is enabled
- **THEN** the price SHALL come from `schwab`

#### Scenario: Provider name in upper case
- **WHEN** `get_last_price` is called with `{"symbol": "AAPL", "provider": "SCHWAB"}` and `schwab` is enabled
- **THEN** the price SHALL come from `schwab`

#### Scenario: Missing or invalid argument
- **WHEN** a required argument is missing, or a text, date or integer argument has an invalid value
- **THEN** the call SHALL fail with `DATA_VALIDATION_ERROR` without calling a provider

#### Scenario: Unknown tool
- **WHEN** `tools/call` names a tool that does not exist
- **THEN** the call SHALL fail with `UNKNOWN_TOOL`

#### Scenario: Invalid symbol
- **WHEN** a tool is called with a symbol the central parser rejects or whose type is outside the types the tool accepts
- **THEN** the call SHALL fail with `DATA_VALIDATION_ERROR` without calling a provider

#### Scenario: Instrument type not supported by the provider
- **WHEN** a tool accepts the symbol type but the selected provider does not support it, or `get_option_chains` or `get_option_expirations` is called for a future
- **THEN** the call SHALL fail with `CAPABILITY_NOT_SUPPORTED`

### Requirement: Get last price tool
The system SHALL expose the MCP tool `get_last_price`, which returns the latest quote of `symbol`.

#### Scenario: Valid symbol
- **WHEN** `get_last_price` is called with `{"symbol": "AAPL"}`
- **THEN** the result SHALL contain the serialized price quote

#### Scenario: No price available
- **WHEN** the provider reports `DATA_NOT_FOUND` for the symbol
- **THEN** the call SHALL fail with `DATA_NOT_FOUND`

### Requirement: Get historical prices tool
The system SHALL expose the MCP tool `get_historical_prices`, which returns OHLCV bars of `symbol`. `interval` SHALL default to `1d`, `end_date` to now and `start_date` to 30 days before the end.

#### Scenario: Valid symbol and date range
- **WHEN** `get_historical_prices` is called with `{"symbol": "AAPL", "start_date": "2026-01-01", "end_date": "2026-01-31"}`
- **THEN** the result SHALL contain a JSON list of daily OHLCV bars for that range

#### Scenario: No bars available
- **WHEN** the provider returns an empty list of bars for the range
- **THEN** the result SHALL be the JSON string `"No historical data found for <canonical symbol>"`; a provider that reports `DATA_NOT_FOUND` instead SHALL make the call fail with that code

### Requirement: Get option chain tool
The system SHALL expose the MCP tool `get_option_chain`, which returns the option chain of `symbol` for one `expiry`. The input schema SHALL list `symbol` and `expiry` as required. If a client omits `expiry` anyway, it SHALL default to today for stocks, ETFs and indices, and the call SHALL fail for futures. For futures `trading_class` MAY select the option class.

#### Scenario: Chain for one expiry
- **WHEN** `get_option_chain` is called with `{"symbol": "AAPL", "expiry": "2027-01-15"}`
- **THEN** the result SHALL contain the serialized option chain for that expiry

#### Scenario: Futures chain without expiry
- **WHEN** `get_option_chain` is called with `{"symbol": "F:ES"}`
- **THEN** the call SHALL fail with `DATA_VALIDATION_ERROR`

### Requirement: Get option quote tool
The system SHALL expose the MCP tool `get_option_quote`, which returns the quote of one option contract identified by the underlying `symbol` and `option_id`.

#### Scenario: Valid option ID
- **WHEN** `get_option_quote` is called with `{"symbol": "AAPL", "option_id": "AAPL270115C00150000"}`
- **THEN** the result SHALL contain the serialized option quote

### Requirement: Get company profile tool
The system SHALL expose the MCP tool `get_company_profile`, which returns the profile of a stock, ETF or index. Indices SHALL be answered from the curated reference table; an index missing there SHALL fail with `DATA_NOT_FOUND`.

#### Scenario: Valid ticker
- **WHEN** `get_company_profile` is called with `{"symbol": "AAPL"}`
- **THEN** the result SHALL contain the serialized company profile

### Requirement: Search companies tool
The system SHALL expose the MCP tool `search_companies`, which returns the companies matching `query`.

#### Scenario: Text query
- **WHEN** `search_companies` is called with `{"query": "Apple"}`
- **THEN** the result SHALL contain a JSON list of matching companies

### Requirement: Get company news tool
The system SHALL expose the MCP tool `get_company_news`, which returns news articles about `symbol`. `to_date` SHALL default to today, `from_date` to 7 days before today and `limit` to 20.

#### Scenario: Valid symbol
- **WHEN** `get_company_news` is called with `{"symbol": "AAPL"}`
- **THEN** the result SHALL contain a JSON list of at most 20 articles from the last 7 days

### Requirement: Get market status tool
The system SHALL expose the MCP tool `get_market_status`, which returns the current market status of the selected price provider and needs no symbol. Only `polygon` implements the market status; with any other price provider the call SHALL fail with `CAPABILITY_NOT_SUPPORTED`, as `GET /market-status` does (HTTP 501).

#### Scenario: Market status requested
- **WHEN** `get_market_status` is called without arguments and the default price provider is `polygon`
- **THEN** the result SHALL contain the serialized market status from `polygon`
