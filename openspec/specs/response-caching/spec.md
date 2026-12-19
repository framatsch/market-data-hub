# response-caching Specification

## Purpose
Define shared, fail-open Redis response caching for option chains and historical
prices, with provider-isolated keys, market-aware runtime TTL policies, and
authenticated admin management to reduce repeat broker API calls.
## Requirements
### Requirement: Redis cache configuration
The system SHALL read cache configuration from Pydantic `BaseSettings` (environment / `.env`): `CACHE_ENABLED` (bool, default `true`), `REDIS_URL` (default `redis://localhost:6379/0`), `REDIS_TIMEOUT_SECONDS` (default `1.0`), and the initial cache policy `CACHE_TTL_OPTION_CHAIN_SECONDS` (default `900`), `CACHE_TTL_HISTORICAL_CLOSED_SECONDS` (default `604800`), `CACHE_TTL_HISTORICAL_OPEN_BAR_SECONDS` (default `300`), `CACHE_TTL_HISTORICAL_INTRADAY_SECONDS` (default `300`), `CACHE_TTL_COMPANY_PROFILE_SECONDS` (default `86400`), `CACHE_TTL_COMPANY_SEARCH_SECONDS` (default `3600`), `CACHE_TTL_COMPANY_NEWS_SECONDS` (default `600`), `CACHE_TTL_MARKET_STATUS_SECONDS` (default `60`), `CACHE_TTL_VOLATILITY_SECONDS` (default `900`) and `CACHE_EXTEND_WHEN_MARKET_CLOSED` (default `true`).

#### Scenario: Redis URL from environment
- **WHEN** `.env` contains `REDIS_URL=redis://cache:6379/2`
- **THEN** the cache backend connects to `redis://cache:6379/2`

#### Scenario: Caching disabled
- **WHEN** `CACHE_ENABLED=false`
- **THEN** no Redis connection is opened and every request and MCP tool call is served live from the provider without cache headers

#### Scenario: New TTL from environment
- **WHEN** `.env` contains `CACHE_TTL_COMPANY_PROFILE_SECONDS=3600` and no value is stored in `system_settings`
- **THEN** company profile entries expire after 3600 s

#### Scenario: Volatility TTL from environment
- **WHEN** `.env` contains `CACHE_TTL_VOLATILITY_SECONDS=3600` and no value is stored in `system_settings`
- **THEN** volatility snapshot entries expire after 3600 s

### Requirement: Cache lifecycle bound to application lifespan
The system SHALL initialize the Redis client and the `fastapi-cache2` backend during FastAPI `lifespan` startup and SHALL close the Redis client during shutdown. Before startup (or after shutdown) caching SHALL be disabled rather than raising errors.

#### Scenario: Startup with reachable Redis
- **WHEN** the application starts and Redis answers `PING`
- **THEN** caching is enabled and the startup log reports Redis as connected

#### Scenario: Shutdown
- **WHEN** the application shuts down
- **THEN** the Redis connection pool is closed and caching is disabled

#### Scenario: Endpoint called without lifespan
- **WHEN** a cached endpoint is invoked before the lifespan has run (e.g. `TestClient` without context manager)
- **THEN** the request is served live and does not fail

### Requirement: Fail-open on Redis errors
The system MUST NOT fail a request because Redis is unreachable, slow or returns an error. On any Redis error the data SHALL be fetched live from the provider, a single warning SHALL be logged, and Redis SHALL be skipped for a cooldown period (30 s) before it is retried.

#### Scenario: Redis down at startup
- **WHEN** Redis is unreachable at startup
- **THEN** the application starts, logs a warning, and serves cached endpoints live

#### Scenario: Redis fails at runtime
- **WHEN** a Redis read or write raises a connection or timeout error during a request
- **THEN** the response is returned with live provider data and HTTP 200

#### Scenario: Cooldown avoids per-request timeouts
- **WHEN** a Redis error occurred less than 30 s ago
- **THEN** subsequent requests do not contact Redis and are served live immediately

#### Scenario: Recovery
- **WHEN** the cooldown has elapsed and Redis is reachable again
- **THEN** caching resumes without restarting the application

### Requirement: Transparent cache key naming
Cache keys SHALL follow `mdh:{route_path}:{symbol}:{query_params}` where:
- `route_path` is the route template without path parameters joined by `:`, unless the route declares an explicit route key (`companies:profile` for `GET /companies/{symbol}`).
- `symbol` is the canonical symbol produced by the central symbol parser, percent-encoded so it contains no `:` (`F:ES` becomes `F%3AES`). It is empty when the route has no symbol.
- `query_params` is the URL-encoded, alphabetically sorted list of declared, non-empty query parameters (`-` when none).

`sec_type` SHALL NOT appear in `query_params` unless it is `etf`, because the canonical symbol already encodes the type. `provider` and `format` values SHALL be lower-cased to mirror route normalization. The company search `q` value SHALL be trimmed, whitespace-collapsed and lower-cased. Undeclared query parameters SHALL NOT influence the key.

#### Scenario: Option chain key
- **WHEN** `GET /options/spx/chain?provider=Schwab` is requested
- **THEN** the cache key is `mdh:options:chain:SPX:provider=schwab`

#### Scenario: Explicit route key
- **WHEN** `GET /companies/aapl?provider=finnhub` is requested
- **THEN** the cache key is `mdh:companies:profile:AAPL:provider=finnhub`

#### Scenario: Route without symbol
- **WHEN** `GET /market-status?provider=polygon` is requested
- **THEN** the cache key is `mdh:market-status::provider=polygon`

#### Scenario: Namespaced symbol key
- **WHEN** `GET /volatility/F:ES/stats?provider=lseg` is requested
- **THEN** the cache key is `mdh:volatility:stats:F%3AES:provider=lseg`

#### Scenario: Legacy sec_type shares the entry
- **WHEN** `GET /volatility/ES/stats?sec_type=future&provider=lseg` and `GET /volatility/F:ES/stats?provider=lseg` are requested
- **THEN** both requests use the cache key `mdh:volatility:stats:F%3AES:provider=lseg`

#### Scenario: Alias shares the entry
- **WHEN** `GET /prices/^SPX/history?provider=ibkr` and `GET /prices/I:SPX/history?provider=ibkr` are requested
- **THEN** both requests use the same cache entry

#### Scenario: ETF keeps sec_type
- **WHEN** `GET /volatility/SPY?sec_type=etf&provider=lseg` is requested
- **THEN** the cache key is `mdh:volatility:snapshot:SPY:provider=lseg&sec_type=etf`

#### Scenario: Route key parsing with namespaced symbol
- **WHEN** the cache backend derives the route of the key `mdh:prices:history:I%3ASPX:interval=1d&provider=ibkr` to resolve its TTL
- **THEN** the derived route is `prices:history`

### Requirement: Caching applies to all providers with provider-isolated keys
Caching SHALL apply regardless of the provider serving the request. The key SHALL always contain the effective provider: the explicit `provider` query parameter, or, when absent, the current system default for the endpoint's capability (`default_options_provider` for options, `default_price_provider` for prices and market status, `default_company_provider` for company profile and search, `default_news_provider` for company news, `default_volatility_provider` for volatility snapshot, history and stats).

#### Scenario: Implicit default provider
- **WHEN** the default options provider is `schwab` and `GET /options/SPX/chain` is requested
- **THEN** the cache key is `mdh:options:chain:SPX:provider=schwab`

#### Scenario: Implicit news provider
- **WHEN** the default news provider is `finnhub` and `GET /companies/AAPL/news` is requested
- **THEN** the cache key is `mdh:companies:news:AAPL:provider=finnhub`

#### Scenario: Implicit volatility provider
- **WHEN** the default volatility provider is `lseg` and `GET /volatility/AAPL` is requested
- **THEN** the cache key is `mdh:volatility:snapshot:AAPL:provider=lseg`

#### Scenario: Explicit and implicit provider share an entry
- **WHEN** the default options provider is `schwab` and `GET /options/SPX/chain` and `GET /options/SPX/chain?provider=schwab` are requested
- **THEN** both requests use the same cache entry

#### Scenario: Default provider changed
- **WHEN** the default options provider changes from `schwab` to `ibkr` in the Admin UI
- **THEN** a subsequent `GET /options/SPX/chain` uses the key `mdh:options:chain:SPX:provider=ibkr` and never returns Schwab data

#### Scenario: No provider configured
- **WHEN** no default provider is configured and no `provider` is given
- **THEN** the request fails with `PROVIDER_NOT_AVAILABLE` and nothing is cached

#### Scenario: Parameter order independence
- **WHEN** `GET /prices/AAPL/history?provider=schwab&interval=1d` and `GET /prices/AAPL/history?interval=1d&provider=schwab` are requested
- **THEN** both resolve to `mdh:prices:history:AAPL:interval=1d&provider=schwab`

#### Scenario: No query parameters
- **WHEN** a cached route without a provider capability mapping is requested without query parameters
- **THEN** the query segment of the key is `-`

#### Scenario: Unknown parameters ignored
- **WHEN** `GET /options/SPX/chain?provider=schwab&_ts=123` is requested
- **THEN** the cache key is `mdh:options:chain:SPX:provider=schwab`

### Requirement: US market session model
The cache policy SHALL use a US equity session model in `America/New_York`: regular session Mon–Fri 09:30–16:00, extended session 04:00–20:00 (used when `extended_hours=true`). After the session end a settle grace of 30 min SHALL apply, during which data counts as still changing. The market counts as **settled** from session end + grace until the next session open (weekends included). Exchange holidays are not modeled; they are treated as trading days, which errs on the side of fresher data.

#### Scenario: Weekday evening
- **WHEN** it is Tuesday 18:00 ET
- **THEN** the market is settled and the next open is Wednesday 09:30 ET

#### Scenario: Weekend
- **WHEN** it is Friday 17:00 ET
- **THEN** the next open is Monday 09:30 ET

#### Scenario: Settle grace
- **WHEN** it is 16:10 ET on a weekday
- **THEN** the market is not yet settled

### Requirement: Option chain caching
`GET /options/{symbol}/chain` SHALL be cached for both JSON and CSV formats. During the session (incl. settle grace) the option-chain TTL (default 900 s) SHALL apply. While the market is settled and the market-closed extension is enabled, the TTL SHALL be the time until the next session open, capped at the closed-range TTL.

#### Scenario: Repeated chain request during session
- **WHEN** the same option chain is requested twice within 15 minutes during the session
- **THEN** the provider is called once and the second response carries `X-FastAPI-Cache: HIT` with an identical body

#### Scenario: Chain cached over the weekend
- **WHEN** a chain is requested Saturday 10:00 ET with the extension enabled
- **THEN** it is cached until Monday 09:30 ET

### Requirement: Bar-state-aware historical prices caching
`GET /prices/{symbol}/history` SHALL be cached for both JSON and CSV formats with a TTL that depends on whether the requested range can still change:

1. **Closed range**: an explicit `end` that lies before the start of the current bar period with a safety margin. Intraday: before today 00:00 ET. `1d`: before yesterday 00:00 ET. `1w`/`1wk`: before the Monday 00:00 ET of the current week minus 1 day. `1mo`: before the first day of the current month 00:00 ET minus 1 day. Such a range SHALL use the closed-range TTL (default 604800 s = 7 days) for every interval.
2. **Open range** (no `end`, or `end` not before the current bar period), market settled and extension enabled: TTL = time until the next session open, capped at the closed-range TTL.
3. **Open range during the session**: daily-or-longer intervals (`1d`, `1w`, `1wk`, `1mo`, missing interval = `1d`) SHALL use the open-bar TTL (default 300 s, aligned with the intraday TTL so that daily+ and intraday charts show the same freshness). Intraday intervals (number + `s`/`m`/`min`/`h`) SHALL use the intraday TTL (default 300 s), capped at the bar length (`1m` → 60 s).

Naive `end` datetimes SHALL be interpreted as UTC. `1m` means minute and `1mo` means month.

#### Scenario: Last year's weekly candles
- **WHEN** `interval=1w&start=2025-01-01&end=2025-12-31` is requested in November 2026
- **THEN** the entry is cached for 7 days

#### Scenario: Yesterday's intraday bars
- **WHEN** `interval=5m` with `end` = yesterday 16:00 ET is requested today
- **THEN** the closed-range TTL applies

#### Scenario: Daily chart during session
- **WHEN** `interval=1d` without `end` is requested Wednesday 11:00 ET
- **THEN** the entry is cached for the open-bar TTL (300 s), so the forming daily bar is at most 5 min old

#### Scenario: Daily chart overnight
- **WHEN** `interval=1d` without `end` is requested Wednesday 20:00 ET with the extension enabled
- **THEN** the entry is cached until Thursday 09:30 ET

#### Scenario: Extension disabled
- **WHEN** the market-closed extension is disabled and `interval=1d` without `end` is requested Saturday
- **THEN** the open-bar TTL (300 s) applies

#### Scenario: One-minute bars capped
- **WHEN** `interval=1m` without `end` is requested during the session with intraday TTL 300 s
- **THEN** the entry is cached for 60 s

#### Scenario: Extended hours session
- **WHEN** `interval=5m&extended_hours=true` is requested at 18:00 ET on a weekday
- **THEN** the session TTL applies (extended session runs until 20:00 ET), not the market-closed extension

#### Scenario: Minute is not month
- **WHEN** `interval=1m` is requested
- **THEN** the intraday rules apply, while `interval=1mo` follows the daily-or-longer rules

### Requirement: Runtime-configurable cache policy
The cache policy SHALL be adjustable at runtime via the Admin API/UI without restart and SHALL be persisted in `system_settings`. The stored keys are `cache_ttl_option_chain_seconds`, `cache_ttl_historical_closed_seconds`, `cache_ttl_historical_open_bar_seconds`, `cache_ttl_historical_intraday_seconds`, `cache_ttl_company_profile_seconds`, `cache_ttl_company_search_seconds`, `cache_ttl_company_news_seconds`, `cache_ttl_market_status_seconds`, `cache_ttl_volatility_seconds`, `cache_ttl_earnings_seconds` and `cache_extend_when_market_closed`. Environment values serve as defaults when no stored value exists. TTLs SHALL be integers from 0 to 2592000 (30 days). `0` disables caching for that policy, including its market-closed extension. Changes SHALL apply to entries written after the change; existing entries keep their remaining lifetime. Each replica SHALL pick up stored changes within 30 s. The same policy SHALL govern HTTP and MCP entries.

#### Scenario: Change TTL in Admin UI
- **WHEN** an admin sets the option-chain TTL to 300 s
- **THEN** new option-chain entries written during the session expire after 300 s, without restarting the application

#### Scenario: TTL zero disables a policy
- **WHEN** the intraday TTL is set to 0
- **THEN** open-range intraday history responses are served live and not written to Redis, at any time of day

#### Scenario: News TTL zero
- **WHEN** the company-news TTL is set to 0
- **THEN** HTTP news requests and the MCP `get_company_news` tool are served live and nothing is written to Redis

#### Scenario: Volatility TTL zero
- **WHEN** the implied-volatility TTL is set to 0
- **THEN** volatility snapshots, stats and open-range volatility history are served live, while closed-range volatility history still uses the closed-range TTL

#### Scenario: Invalid TTL
- **WHEN** an admin submits a negative TTL or one above 2592000
- **THEN** the API responds with 422 and stored values are unchanged

#### Scenario: Env default
- **WHEN** no value is stored in `system_settings`
- **THEN** the corresponding `CACHE_*` environment value is used

#### Scenario: Earnings TTL zero
- **WHEN** the earnings TTL is set to 0
- **THEN** earnings calendar, next-earnings and company-earnings responses and the earnings MCP tools are not written to Redis

### Requirement: Accurate Cache-Control header
On a cache MISS the `Cache-Control: max-age` header SHALL equal the effective TTL used for the Redis write (not a static decorator value). On a HIT it SHALL equal the remaining TTL. When the effective TTL is 0, the response SHALL carry `Cache-Control: no-store`.

#### Scenario: Header follows runtime TTL
- **WHEN** the option-chain TTL was changed to 300 s and a chain request misses the cache
- **THEN** the response carries `Cache-Control: max-age=300`

#### Scenario: CSV served from cache
- **WHEN** a `format=csv` history request is repeated
- **THEN** the cached response has the same body, `text/csv` media type and `Content-Disposition` header as the original

### Requirement: Errors are never cached
Provider errors and validation errors SHALL NOT be stored in the cache.

#### Scenario: Provider unavailable
- **WHEN** the provider raises `PROVIDER_NOT_AVAILABLE` for a chain request
- **THEN** the error response is returned and the next identical request calls the provider again

### Requirement: Client-controlled bypass
Clients SHALL be able to bypass the cache: `Cache-Control: no-cache` forces a live fetch and refreshes the entry; `Cache-Control: no-store` forces a live fetch without touching the cache.

#### Scenario: Forced refresh
- **WHEN** a request carries `Cache-Control: no-cache`
- **THEN** the provider is called and the cache entry is overwritten with the fresh result

### Requirement: Admin cache status endpoint
`GET /api/admin/cache` SHALL require admin authentication and return the cache state (`disabled` | `connected` | `unavailable`), the redacted Redis URL (no password), the effective cache policy (with its env defaults), the current market state (`session` | `settle_grace` | `settled`) with the next open timestamp, Redis memory usage (`used_memory`, `maxmemory`), and the number of keys per cached endpoint group (`options_chain`, `historical_prices`, `company_profile`, `company_search`, `company_news`, `market_status`, `volatility`, `earnings`, each including MCP entries) counted via non-blocking `SCAN`.

#### Scenario: Status with Redis connected
- **WHEN** an admin requests `GET /api/admin/cache` and Redis is reachable
- **THEN** the response contains `state: "connected"` and key counts for all eight cached endpoint groups

#### Scenario: Status without Redis
- **WHEN** Redis is unreachable
- **THEN** the response contains `state: "unavailable"` and HTTP 200 with null key counts

#### Scenario: Unauthenticated
- **WHEN** the request has no valid admin token
- **THEN** the API responds with 401

### Requirement: Admin cache clear endpoint
`POST /api/admin/cache/clear` SHALL require admin authentication and a body with `confirm: true`. It SHALL accept an optional `scope` (`all` default, `options_chain`, `historical_prices`, `company_profile`, `company_search`, `company_news`, `market_status`, `volatility` or `earnings`) and an optional `provider` filter. Each scope SHALL match both HTTP and MCP entries of its endpoints. The `options_chain` scope SHALL match `mdh:options:chain:*`, `mdh:options:chains:*` and `mdh:options:expirations:*`. The `volatility` scope SHALL match `mdh:volatility:*`, covering snapshot, history and stats. The `earnings` scope SHALL match `mdh:earnings:*` (including the provider calendar entries) and `mdh:companies:earnings:*`. It SHALL delete only matching `mdh:*` keys using `SCAN` + `UNLINK` (never `KEYS`/`FLUSHDB`), return the number of deleted keys, and write an audit log entry with the admin principal, scope, provider and count.

#### Scenario: Clear everything
- **WHEN** an admin posts `{"confirm": true}`
- **THEN** all `mdh:*` keys are removed and `deleted` reports the count

#### Scenario: Clear one provider's option chains
- **WHEN** an admin posts `{"confirm": true, "scope": "options_chain", "provider": "schwab"}`
- **THEN** only `mdh:options:chain:*`, `mdh:options:chains:*` and `mdh:options:expirations:*` keys whose provider is `schwab` are removed, including MCP entries

#### Scenario: Clear company news
- **WHEN** an admin posts `{"confirm": true, "scope": "company_news"}`
- **THEN** only `mdh:companies:news:*` keys are removed

#### Scenario: Clear implied volatility
- **WHEN** an admin posts `{"confirm": true, "scope": "volatility", "provider": "lseg"}`
- **THEN** only `mdh:volatility:*` keys whose provider is `lseg` are removed, including MCP entries

#### Scenario: Clear earnings
- **WHEN** an admin posts `{"confirm": true, "scope": "earnings"}`
- **THEN** only `mdh:earnings:*` and `mdh:companies:earnings:*` keys are removed, including MCP entries, and company profile entries stay

#### Scenario: Missing confirmation
- **WHEN** the body lacks `confirm: true`
- **THEN** the API responds with 400 and deletes nothing

#### Scenario: Redis unavailable
- **WHEN** Redis is unreachable or caching is disabled
- **THEN** the API responds with 503 and a descriptive message

#### Scenario: Foreign keys untouched
- **WHEN** the Redis database contains keys without the `mdh:` prefix
- **THEN** those keys are not deleted

### Requirement: Admin cache policy update endpoint
`PUT /api/admin/cache/policy` SHALL require admin authentication and accept any subset of `option_chain_seconds`, `historical_closed_seconds`, `historical_open_bar_seconds`, `historical_intraday_seconds`, `company_profile_seconds`, `company_search_seconds`, `company_news_seconds`, `market_status_seconds`, `volatility_seconds` (0–2592000) and `extend_when_market_closed` (bool). It SHALL persist the values in `system_settings`, apply them immediately on the handling replica, write an audit log entry, and return the effective policy. The endpoint SHALL work even when Redis is unavailable.

#### Scenario: Partial update
- **WHEN** an admin sends `{"historical_intraday_seconds": 120}`
- **THEN** only the intraday TTL changes and the response lists the full effective policy

#### Scenario: Update company news policy field
- **WHEN** an admin sends `{"company_news_seconds": 300}`
- **THEN** new news entries expire after 300 s and the response lists all ten policy fields

#### Scenario: Update a new policy field
- **WHEN** an admin sends `{"volatility_seconds": 3600}`
- **THEN** new volatility snapshot entries expire after 3600 s and the response lists all ten policy fields

#### Scenario: Toggle extension
- **WHEN** an admin sends `{"extend_when_market_closed": false}`
- **THEN** subsequent writes outside the session use the session TTLs

### Requirement: Admin UI cache management
The Settings page SHALL show a "Response Cache" card with state, Redis URL, memory usage and key counts for all seven cached endpoint groups. It SHALL show the current market state (session / settle grace / settled until next open). It SHALL include an editable policy form: option chain, closed ranges, open bar (daily+), intraday, company profile, company search, company news, market status and implied volatility, each with human-readable hints (e.g. "= 5 min", "= 7 d"), and a switch "Keep entries until next market open while the market is closed" with a note that the session model is US (09:30–16:00 ET), that it applies only to option chains and historical prices (not to implied volatility), and that it should be disabled for non-US symbols. The form SHALL note that changes apply to new entries only and SHALL have a Save button. The card SHALL also have a danger-zone "Clear cache…" button. The button SHALL open a confirmation dialog containing a warning that all following requests hit the broker APIs live (rate-limit risk), scope selector (all eight scopes) and provider selector, and an acknowledgement checkbox. The destructive "Clear cache" button SHALL stay disabled until the checkbox is ticked.

#### Scenario: Confirm via checkbox
- **WHEN** the admin opens the dialog, ticks the acknowledgement and clicks "Clear cache"
- **THEN** the clear endpoint is called with `confirm: true`, a success message shows the deleted count, and the status card refreshes

#### Scenario: Not acknowledged
- **WHEN** the checkbox is not ticked
- **THEN** the "Clear cache" button is disabled

#### Scenario: Cache not available
- **WHEN** the state is `disabled` or `unavailable`
- **THEN** the "Clear cache…" button is disabled and the card explains why

#### Scenario: Edit news TTL
- **WHEN** the admin sets "Company news" to 300 and clicks Save
- **THEN** the policy endpoint is called with `company_news_seconds: 300` and the hint shows "= 5 min"

#### Scenario: Edit implied volatility TTL
- **WHEN** the admin sets "Implied volatility" to 3600 and clicks Save
- **THEN** the policy endpoint is called with `volatility_seconds: 3600` and the hint shows "= 1 h"

### Requirement: Docker Compose Redis service
`docker-compose.yml` SHALL provide a `redis` service (`redis:7-alpine`) on the internal network without host port exposure. It SHALL persist RDB snapshots (`--save 300 1 --save 60 1000`, `--appendonly no`) to a named volume `redis-data` mounted at `/data`, bound memory (`--maxmemory ${REDIS_MAXMEMORY:-256mb}`, `--maxmemory-policy allkeys-lru`), and include a `redis-cli ping` healthcheck. The MDH service SHALL receive `REDIS_URL` (default `redis://redis:6379/0`) and SHALL start even if Redis is unhealthy.

#### Scenario: Compose up
- **WHEN** `docker compose up` is run
- **THEN** Redis starts, MDH connects via `redis://redis:6379/0`, and the startup banner shows the cache as connected

#### Scenario: Warm cache after restart
- **WHEN** `docker compose down && docker compose up` is run and the cached entries have not expired yet
- **THEN** the entries are loaded from the RDB snapshot and served as HITs without provider calls

#### Scenario: Expired entries not resurrected
- **WHEN** Redis restarts after an entry's TTL has passed
- **THEN** the entry is not served

#### Scenario: Memory bound
- **WHEN** the cache reaches `maxmemory`
- **THEN** Redis evicts least-recently-used entries instead of rejecting writes

#### Scenario: Redis container stopped
- **WHEN** the `redis` container is stopped while MDH runs
- **THEN** MDH keeps serving requests live and resumes caching once Redis is back

### Requirement: Company profile caching
`GET /companies/{symbol}` SHALL be cached with the company-profile TTL (default 86400 s = 24 h). The key route segment SHALL be `companies:profile`. The market-closed extension SHALL NOT apply.

#### Scenario: Repeated profile request
- **WHEN** `GET /companies/AAPL?provider=finnhub` is requested twice within 24 h
- **THEN** the provider is called once, the key is `mdh:companies:profile:AAPL:provider=finnhub`, and the second response carries `X-FastAPI-Cache: HIT`

#### Scenario: Profile key does not collide with sub-resources
- **WHEN** the admin clears scope `company_profile`
- **THEN** cached company search and company news entries are not deleted

### Requirement: Company search caching
`GET /companies/search` SHALL be cached with the company-search TTL (default 3600 s = 1 h). The key route segment SHALL be `companies:search`, the symbol segment SHALL be empty, and the `q` value SHALL be trimmed, whitespace-collapsed and lower-cased in the key. The market-closed extension SHALL NOT apply.

#### Scenario: Case-insensitive search key
- **WHEN** `GET /companies/search?q=Apple&provider=finnhub` and `GET /companies/search?q=%20apple%20&provider=finnhub` are requested
- **THEN** both use the key `mdh:companies:search::provider=finnhub&q=apple` and the provider is called once

#### Scenario: Empty result cached
- **WHEN** a search returns an empty list without error
- **THEN** the empty result is cached like any other successful response

### Requirement: Company news caching
`GET /companies/{symbol}/news` SHALL be cached for both JSON and CSV formats with the company-news TTL (default 600 s = 10 min). The key route segment SHALL be `companies:news`. The CSV variant SHALL be returned as a concrete `Response` (not a `StreamingResponse`) with unchanged body, media type and `Content-Disposition`. The market-closed extension SHALL NOT apply, because news is published outside trading hours.

#### Scenario: Repeated news request
- **WHEN** `GET /companies/AAPL/news?days=7` is requested twice within 10 minutes
- **THEN** the provider is called once and both responses have identical bodies including `meta`

#### Scenario: News CSV served from cache
- **WHEN** a `format=csv` news request is repeated
- **THEN** the cached response has the same body, `text/csv` media type and `Content-Disposition` header as the original

#### Scenario: Pagination isolated
- **WHEN** `offset=0` and `offset=20` are requested for the same symbol
- **THEN** they are stored under different keys

### Requirement: Market status caching
`GET /market-status` SHALL be cached with the market-status TTL (default 60 s). The key route segment SHALL be `market-status` with an empty symbol segment. The effective TTL SHALL be capped at the number of seconds until the next US session transition (weekdays 04:00, 09:30, 16:00 and 20:00 ET), so that a cached status never outlives a state change. The market-closed extension SHALL NOT apply.

#### Scenario: Normal status caching
- **WHEN** `GET /market-status?provider=polygon` is requested twice within 60 s at 11:00 ET on a weekday
- **THEN** the provider is called once and the key is `mdh:market-status::provider=polygon`

#### Scenario: Capped before the open
- **WHEN** the market status is requested at 09:29:30 ET on a weekday
- **THEN** the entry is cached for at most 30 s

### Requirement: Implied volatility caching
The endpoints `GET /volatility/{symbol}`, `GET /volatility/{symbol}/history` and `GET /volatility/{symbol}/stats` SHALL be cached for both JSON and CSV formats. Their key route segments SHALL be `volatility:snapshot`, `volatility:history` and `volatility:stats`.

The TTLs SHALL be:
- **Snapshot and stats**: the implied-volatility TTL (default 900 s).
- **History with a closed range**: an explicit `end` before yesterday 00:00 ET (the same closed-range rule as `1d` historical prices) SHALL use the closed-range TTL (default 604800 s = 7 days).
- **History with any other range**: the implied-volatility TTL.

The market-closed extension SHALL NOT apply to any volatility route, because daily IV values are published after the session close.

#### Scenario: Repeated snapshot request
- **WHEN** `GET /volatility/AAPL?provider=lseg` is requested twice within 15 minutes
- **THEN** the provider is called once, the key is `mdh:volatility:snapshot:AAPL:provider=lseg`, and the second response carries `X-FastAPI-Cache: HIT`

#### Scenario: Closed history range
- **WHEN** `GET /volatility/AAPL/history?start=2025-01-01&end=2025-12-31` is requested in November 2026
- **THEN** the entry is cached for the closed-range TTL (7 days)

#### Scenario: Open history range
- **WHEN** `GET /volatility/AAPL/history` without `end` is requested
- **THEN** the entry is cached for the implied-volatility TTL

#### Scenario: No extension overnight
- **WHEN** a volatility snapshot is requested Wednesday 16:35 ET with the market-closed extension enabled
- **THEN** the entry is cached for the implied-volatility TTL (900 s), not until the next open

#### Scenario: Stats keyed by window
- **WHEN** `GET /volatility/SPY/stats?sec_type=etf&window=252` and `GET /volatility/SPY/stats?sec_type=etf&window=126` are requested
- **THEN** they are stored under different keys

#### Scenario: Instrument override isolated
- **WHEN** `GET /volatility/DAX?ric=GDAXATMIV.EX` and `GET /volatility/DAX` are requested
- **THEN** they are stored under different keys because `ric` is part of the key

### Requirement: MCP tool caching
The MCP tools `get_historical_prices`, `get_option_chain`, `get_company_profile`, `search_companies`, `get_company_news`, `get_market_status`, `get_implied_volatility`, `get_implied_volatility_history` and `get_implied_volatility_stats` SHALL be served through the same fail-open Redis backend and the same runtime TTL policy as their HTTP counterparts. Their keys SHALL use the HTTP route segment of the corresponding endpoint and the HTTP query parameter names, with the additional parameter `channel=mcp`, so that MCP entries are matched by the same clear scopes and provider filters but never shared with HTTP entries (the stored value shapes differ). Each cached tool SHALL accept an optional boolean `refresh` argument; `refresh: true` SHALL fetch live and overwrite the entry. The tools `get_last_price` and `get_option_quote` SHALL NOT be cached. Errors SHALL NOT be cached and caching SHALL be disabled when the HTTP cache is disabled.

#### Scenario: Agent repeats an option chain call
- **WHEN** an MCP client calls `get_option_chain` with `{"symbol": "SPX", "provider": "schwab"}` twice within the option-chain TTL during the session
- **THEN** the provider is called once and the key is `mdh:options:chain:SPX:channel=mcp&provider=schwab`

#### Scenario: Default provider resolved for MCP
- **WHEN** the default options provider is `schwab` and `get_option_chain` is called without `provider`
- **THEN** the key contains `provider=schwab`

#### Scenario: Agent repeats an IV stats call
- **WHEN** an MCP client calls `get_implied_volatility_stats` with `{"symbol": "SPY", "sec_type": "etf"}` twice within the implied-volatility TTL and the default volatility provider is `lseg`
- **THEN** the provider is called once and the key is `mdh:volatility:stats:SPY:channel=mcp&provider=lseg&sec_type=etf`

#### Scenario: MCP forced refresh
- **WHEN** `get_company_profile` is called with `refresh: true`
- **THEN** the provider is called and the cache entry is overwritten

#### Scenario: Redis down during MCP call
- **WHEN** Redis is unreachable and an MCP tool is called
- **THEN** the tool returns live provider data without error

#### Scenario: HTTP client cannot read MCP entries
- **WHEN** `GET /options/SPX/chain?provider=schwab&channel=mcp` is requested via HTTP
- **THEN** `channel` is ignored as an undeclared parameter and the HTTP key `mdh:options:chain:SPX:provider=schwab` is used

### Requirement: Never-cached endpoints
The following SHALL NOT be cached and SHALL NOT carry a cache-derived `Cache-Control` header: `GET /prices/{symbol}/last`, `GET /options/{symbol}/quote/{option_id}`, `GET /health`, `GET /metrics`, `GET /providers`, every `/api/admin/*` route, every WebSocket route and the MCP tools `get_last_price` and `get_option_quote`. Live quotes require current data; health, metrics, provider and admin data reflect local state that must be immediately consistent.

#### Scenario: Last price is live
- **WHEN** `GET /prices/AAPL/last` is requested twice in a row
- **THEN** the provider is called twice and no `X-FastAPI-Cache` header is present

#### Scenario: Providers list reflects admin changes
- **WHEN** the default provider is changed in the Admin UI
- **THEN** the next `GET /providers` immediately shows the new default

### Requirement: Day-granular keys for daily-or-longer history
For `GET /prices/{symbol}/history` with a daily-or-longer interval (`1d`, `1w`, `1wk`, `1mo`, or no interval), the cache key SHALL contain `start` and `end` reduced to their UTC calendar date (`YYYY-MM-DD`); naive values SHALL be interpreted as UTC. Keys of intraday intervals SHALL keep the full values.

#### Scenario: Moving start time
- **WHEN** `GET /prices/AAPL/history?interval=1d&start=2025-03-06T08:55:01.137706+00:00&provider=schwab` and the same request with `start=2025-03-06T12:22:29.566314+00:00` are sent
- **THEN** both resolve to `mdh:prices:history:AAPL:interval=1d&provider=schwab&start=2025-03-06` and the second is a cache hit

#### Scenario: Next day
- **WHEN** the same request is sent with a `start` on 2025-03-07
- **THEN** it resolves to a different key

#### Scenario: Intraday unchanged
- **WHEN** `interval=5m&start=2026-11-16T14:30:00Z` is requested
- **THEN** the key contains the full `start` value

### Requirement: Stale responses are never cached
A response that carries `meta.stale` `true` SHALL NOT be written to the cache and SHALL be sent with `Cache-Control: no-store`.

#### Scenario: Provider recovers
- **WHEN** a daily-history request is answered with stored bars because the provider timed out, and the provider works again for the next identical request
- **THEN** the second request calls the provider and returns a response without `meta.stale`

### Requirement: Normalized interval in price history keys
For `GET /prices/{symbol}/history` and the MCP tool for historical prices, the cache key SHALL contain the interval in its normalized form as defined by `derived-price-intervals` (lower case, `60m` as `1h`, `1wk` as `1w`). The rules that depend on the interval, namely the day-granular `start` and `end` of daily-or-longer history and the bar-state-aware lifetime, SHALL be applied to the normalized interval. An interval that cannot be normalized SHALL keep its given value in the key.

#### Scenario: Alias shares the entry
- **WHEN** `GET /prices/AAPL/history?interval=1wk&start=2025-03-06&provider=ibkr` and the same request with `interval=1w` are sent
- **THEN** both resolve to `mdh:prices:history:AAPL:interval=1w&provider=ibkr&start=2025-03-06` and the second is a cache hit

#### Scenario: Upper-case weekly interval is day-granular
- **WHEN** `interval=1W&start=2025-03-06T08:55:01+00:00` is requested
- **THEN** the key contains `interval=1w` and `start=2025-03-06`

#### Scenario: Derived interval
- **WHEN** `interval=4h` is requested from Schwab and derived from `30m`
- **THEN** the key contains `interval=4h`, not the source interval

### Requirement: Earnings caching
`GET /earnings/calendar`, `GET /earnings/next` and `GET /companies/{symbol}/earnings` SHALL be cached for JSON and CSV with the earnings TTL (default 21600 s = 6 h). Their key route segments SHALL be `earnings:calendar`, `earnings:next` and `companies:earnings`. The `symbols` parameter SHALL be normalised in the key (upper case, de-duplicated, sorted); `from` and `to` SHALL be day-granular. `GET /earnings/next` SHALL return its rows in the request order also on a cache hit. The market-closed extension SHALL NOT apply. Responses with `meta.stale = true` SHALL NOT be cached.

#### Scenario: Symbol order does not split the cache
- **WHEN** `GET /earnings/next?symbols=MSFT,AAPL` and then `GET /earnings/next?symbols=AAPL,MSFT` are requested within 6 h
- **THEN** the second request is a cache hit and its rows are in the order AAPL, MSFT

#### Scenario: Earnings key does not collide with the profile
- **WHEN** the admin clears scope `company_profile`
- **THEN** cached company earnings entries are not deleted

### Requirement: Cached option chains preserve contract identity
A cached single option chain (`mdh:options:chain:*`) SHALL return the same contracts as the provider response it was built from: the same number of contracts, each with its `symbol` and `option_root`, in the same order, for JSON, CSV and MCP alike. The cache key format, TTL policy and `options_chain` clear scope SHALL NOT change. Cache entries written before `option_root` existed SHALL remain readable without error; because HTTP entries store pre-encoded `MDHR1` response bytes (and MCP stores pre-dumped dicts), pre-change entries MAY omit `option_root` until their TTL expires or the `options_chain` scope is cleared.

#### Scenario: Multi-root chain survives a cache hit
- **WHEN** `GET /options/I:SPX/chain?expiry=2027-01-15&provider=schwab` is requested twice and the provider returns `SPX` and `SPXW` contracts for call strike 7215
- **THEN** the provider is called once, and the second (cached) response contains both contracts with `option_root` `SPX` and `SPXW` in the same order as the first

#### Scenario: Pre-change cache entry stays readable
- **WHEN** a pre-change `MDHR1` HTTP cache entry or MCP dict under `mdh:options:chain:I%3ASPX:expiry=2027-01-15&provider=schwab` holds contracts without an `option_root` key
- **THEN** the request is served from the cache without error (and clearing scope `options_chain` forces a fresh provider fetch with `option_root`)

#### Scenario: Cache key unchanged
- **WHEN** `GET /options/I:SPX/chain?expiry=2027-01-15&provider=schwab` is requested
- **THEN** the cache key is `mdh:options:chain:I%3ASPX:expiry=2027-01-15&provider=schwab`, as before this change

### Requirement: Option chain range caching
Complete responses of `GET /options/{symbol}/chains` SHALL be cached for JSON and CSV under `mdh:options:chains:{symbol}:{query_params}` with the option-chain TTL and market-closed extension, **capped at the next America/New_York midnight**. Window validation SHALL run before cache lookup. Resolve `dte_min`/`dte_max` to absolute `from`/`to` dates before key composition. `query_params` SHALL include the resolved dates, required `min_strike`/`max_strike`, optional `right`/`market_data_type`, normalized `provider`, `format` and `allow_partial`; it SHALL NOT include `dte_*`. Explicit and implicit default provider SHALL share an entry. A response with `partial: true` SHALL NOT be cached. Failed responses SHALL NOT be cached.

#### Scenario: Range key from DTE
- **WHEN** `GET /options/SPY/chains?dte_min=30&dte_max=60&min_strike=550&max_strike=600&right=put&provider=Schwab` is requested on 2026-12-17
- **THEN** its key includes `from=2027-01-16`, `to=2027-02-15`, both strike bounds, `right=put`, `provider=schwab` and `allow_partial=false`, and does not include `dte_min`/`dte_max`

#### Scenario: DTE window rolls over at the ET day boundary
- **WHEN** the same DTE request is repeated on 2026-12-18 ET
- **THEN** it resolves to `from=2027-01-17&to=2027-02-16`, which is a different key, and the provider is called again

#### Scenario: Partial result not cached
- **WHEN** a range response has `partial: true`
- **THEN** no range-key entry is written, and the next identical request retries the request

#### Scenario: New York midnight caps cache lifetime
- **WHEN** a range with absolute `from`/`to` or DTE offsets is cached shortly before midnight ET
- **THEN** it expires by that midnight, so a response after midnight recalculates `dte` and revalidates the future-only start

### Requirement: Independent single and range option caches
`GET /options/{symbol}/chain` SHALL use only its `mdh:options:chain:*` keys, `GET /options/{symbol}/chains` SHALL use only `mdh:options:chains:*`, and `GET /options/{symbol}/expirations` SHALL use only `mdh:options:expirations:*`. The same isolation SHALL apply to HTTP JSON, HTTP CSV, and the MCP tools (`get_option_chain`, `get_option_chains`, `get_option_expirations`, whose entries carry `channel=mcp`). No mode SHALL read, derive, write through, extend, or invalidate a quote-bearing response entry of another mode, and MDH SHALL NOT introduce a shared domain-level option-chain cache across these modes. Each mode SHALL retain its own TTL policy (`/chain` keeps the option-chain TTL with market-closed extension and no ET-midnight cap; `/chains` and `/expirations` keep their ET-midnight cap). This isolation is permanent unless lifted by a separate OpenSpec change. Provider-internal non-quote identity caches (such as `mdh:ibkrweb:optmaturities:*`) are outside this requirement.

#### Scenario: Range does not fill single-chain cache
- **WHEN** a range containing 2027-01-29 has been served and `/options/SPY/chain?expiry=2027-01-29` is requested for the first time
- **THEN** the single-chain request is a cache MISS and invokes its normal provider path

#### Scenario: Single chain does not serve a range
- **WHEN** `/options/SPY/chain?expiry=2027-01-29&provider=schwab` has been cached and `/options/SPY/chains?from=2027-01-29&to=2027-01-29&min_strike=550&max_strike=600&provider=schwab` is requested
- **THEN** the range request is a cache MISS, invokes its range provider path, and leaves the single-chain entry value and TTL unchanged

#### Scenario: CSV and MCP option-chain modes stay isolated
- **WHEN** a range is cached via `format=csv` or MCP `get_option_chains`, and the single-expiry route or MCP `get_option_chain` is then requested for an expiry in that window (or in reverse order)
- **THEN** the second request is a cache MISS, invokes its own service path, keeps its own response shape, and reads or writes only its own route prefix

### Requirement: Option expirations caching
`GET /options/{symbol}/expirations` SHALL be cached for JSON and CSV under `mdh:options:expirations:{symbol}:{query_params}`, with `from`/`to` resolved as for range chains. Window validation SHALL run before cache lookup. The TTL SHALL be the runtime policy field `option_expirations_seconds` (default 3600 s, env `CACHE_TTL_OPTION_EXPIRATIONS_SECONDS`) with the market-closed extension, **capped at the next ET midnight**, including for absolute windows. A TTL of zero SHALL disable caching. The policy field SHALL be editable through the admin cache policy endpoint and Admin UI.

#### Scenario: Repeated expirations request
- **WHEN** the same expirations window is requested twice within an hour during the session
- **THEN** the provider is called once

#### Scenario: Expirations TTL zero
- **WHEN** an admin sets `option_expirations_seconds` to 0
- **THEN** every expirations request is served live
