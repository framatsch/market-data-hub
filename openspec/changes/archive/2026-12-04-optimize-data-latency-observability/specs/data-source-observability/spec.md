## MODIFIED Requirements

### Requirement: Data request metrics
The system SHALL record each completed data request with status 2xx or 304 in the counter `mdh_data_requests_total` with labels `channel` (`http`, `mcp`), `route` (route key), `source` (data source), `provider` (data provider: one of the known provider names, `multiple` for composed answers, `none` when unknown) and `cache_status` (`hit`, `miss`, `bypass`), and its total duration in the histogram `mdh_data_request_duration_seconds` with labels `channel`, `route`, `source` and `provider`. Failed data requests SHALL NOT be recorded in these two metrics.

#### Scenario: Redis hit counted
- **WHEN** an HTTP chain request for `schwab` is served from the response cache
- **THEN** `mdh_data_requests_total{channel="http",route="options:chain",source="redis",provider="schwab",cache_status="hit"}` increases by 1

#### Scenario: Store answer counted
- **WHEN** an MCP `get_historical_prices` call is answered from the store
- **THEN** `mdh_data_requests_total{channel="mcp",route="prices:history",source="postgres",cache_status="miss"}` increases by 1

#### Scenario: Failed request not counted
- **WHEN** a data request fails with 503
- **THEN** `mdh_data_requests_total` does not change and `mdh_http_requests_total` records the 5xx

#### Scenario: Route survives scraping
- **WHEN** the metrics are scraped by a target whose port is named `http`
- **THEN** the stored series carry `route="options:chain"` and no `exported_endpoint` label


### Requirement: Layer timing metrics
The system SHALL observe every Redis response-cache operation in `mdh_cache_operation_duration_seconds` (labels `route`, `operation` `read`/`write`, `status` `ok`/`error`), every PostgreSQL store transaction in `mdh_db_operation_duration_seconds` (labels `route`, `operation` `read`/`write`, `status` `ok`/`error`; a transaction that writes is `write`; the duration starts after a pooled connection has been obtained), and every outermost provider interface call in `mdh_provider_request_duration_seconds` (labels `provider`, `operation` = interface method name or `other`, `status` `success`/`not_found`/`timeout`/`rate_limited`/`error`). `rate_limited` SHALL be used for client-side pacer rejections and upstream HTTP 429 responses; `timeout` SHALL be used only for calls that exceeded a time limit while waiting for the upstream. Operations outside a data request SHALL use the route `other`, except background store refreshes, which SHALL use the route key of the request that scheduled them. Cancelled provider calls SHALL NOT be observed. Connection tests and admin calls SHALL NOT be observed as provider requests.

#### Scenario: Provider timeout
- **WHEN** `get_historical_prices` of `schwab` raises a provider timeout after 10 s
- **THEN** `mdh_provider_request_duration_seconds{provider="schwab",operation="get_historical_prices",status="timeout"}` observes about 10 s

#### Scenario: Pacer rejection is not a timeout
- **WHEN** the Schwab pacer rejects a call after waiting 2.0 s
- **THEN** the call is observed with `status="rate_limited"` at about 2.0 s and no `status="timeout"` observation is made

#### Scenario: Data not found
- **WHEN** a provider raises `DATA_NOT_FOUND`
- **THEN** the call is observed with `status="not_found"`

#### Scenario: Store write
- **WHEN** a tail synchronisation writes new bars
- **THEN** `mdh_db_operation_duration_seconds{route="prices:history",operation="write",status="ok"}` observes the transaction

#### Scenario: Background refresh
- **WHEN** a background revalidation scheduled by a `prices:history` request writes bars
- **THEN** the write is observed with `route="prices:history"` and does not change the timing of the scheduling request

#### Scenario: Redis failure
- **WHEN** a Redis read raises a connection error
- **THEN** `mdh_cache_operation_duration_seconds{operation="read",status="error"}` observes it and the request is served live

### Requirement: Histogram buckets of data metrics
`mdh_data_request_duration_seconds`, `mdh_cache_operation_duration_seconds`, `mdh_db_operation_duration_seconds`, `mdh_db_pool_wait_seconds` and `mdh_provider_request_duration_seconds` SHALL use the buckets 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.35, 0.5, 0.75, 1, 1.5, 2, 3, 5, 7.5, 10, 15 and 30 seconds.

#### Scenario: Redis read resolution
- **WHEN** a Redis read takes 0.8 ms
- **THEN** it falls into the 0.001 s bucket and not into the lowest bucket

#### Scenario: Provider range resolution
- **WHEN** a provider call takes 1.2 s
- **THEN** it falls into the 1.5 s bucket

#### Scenario: Slow provider
- **WHEN** a provider call takes 12 s
- **THEN** it falls into the 15 s bucket

### Requirement: Concurrent cache miss counter
The system SHALL increase `mdh_cache_concurrent_miss_total{route}` when a response-cache miss starts for a key while another miss for the same key is still being served on the same instance, for HTTP and MCP keys. It SHALL NOT change how the request is served. The counter SHALL be exported with value 0 for every data route key from process start.

#### Scenario: Two concurrent misses
- **WHEN** two requests for the same expired chain key arrive while the first one is still waiting for the provider
- **THEN** `mdh_cache_concurrent_miss_total{route="options:chain"}` increases by 1 and both requests call the provider as before

#### Scenario: Sequential misses
- **WHEN** the second request arrives after the first one has finished
- **THEN** the counter does not change

#### Scenario: Zero exported
- **WHEN** `/metrics` is scraped right after start
- **THEN** it contains `mdh_cache_concurrent_miss_total{route="options:chain"} 0`

## ADDED Requirements

### Requirement: Store connection pool wait metric
The system SHALL observe the time a store transaction waits to obtain a pooled connection in the histogram `mdh_db_pool_wait_seconds` without labels. The pool size and overflow SHALL be configurable with `STORE_POOL_SIZE` (default 10) and `STORE_POOL_MAX_OVERFLOW` (default 10).

#### Scenario: Pool exhausted
- **WHEN** 25 transactions start at once with pool size 10 and overflow 10
- **THEN** 5 of them observe a non-zero pool wait and their `mdh_db_operation_duration_seconds` excludes that wait

### Requirement: Explicit zero series for counters
Labelled counters whose label values are enumerated SHALL be exported with value 0 for every enumerated value from process start: `mdh_provider_rate_limits_total` and `mdh_provider_upstream_requests_total` for every provider except `none`, `mdh_cache_concurrent_miss_total` for every data route key (label `route`).

#### Scenario: No rate limit yet
- **WHEN** no provider has been rate-limited since start
- **THEN** `/metrics` contains `mdh_provider_rate_limits_total{provider="schwab"} 0`
