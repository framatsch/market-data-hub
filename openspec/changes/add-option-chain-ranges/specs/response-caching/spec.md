## ADDED Requirements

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
`GET /options/{symbol}/chain` SHALL continue to use its existing `mdh:options:chain:*` keys. The new `/chains` endpoint SHALL neither read those single-chain entries nor write to them; single-chain requests SHALL likewise not read range keys. The two endpoints retain independent cache values and TTLs in this release.

#### Scenario: Range does not fill single-chain cache
- **WHEN** a range containing 2027-01-29 has been served and `/options/SPY/chain?expiry=2027-01-29` is requested for the first time
- **THEN** the single-chain request is a cache MISS and invokes its normal provider path

### Requirement: Option expirations caching
`GET /options/{symbol}/expirations` SHALL be cached for JSON and CSV under `mdh:options:expirations:{symbol}:{query_params}`, with `from`/`to` resolved as for range chains. Window validation SHALL run before cache lookup. The TTL SHALL be the runtime policy field `option_expirations_seconds` (default 3600 s, env `CACHE_TTL_OPTION_EXPIRATIONS_SECONDS`) with the market-closed extension, **capped at the next ET midnight**, including for absolute windows. A TTL of zero SHALL disable caching. The policy field SHALL be editable through the admin cache policy endpoint and Admin UI.

#### Scenario: Repeated expirations request
- **WHEN** the same expirations window is requested twice within an hour during the session
- **THEN** the provider is called once

#### Scenario: Expirations TTL zero
- **WHEN** an admin sets `option_expirations_seconds` to 0
- **THEN** every expirations request is served live

## MODIFIED Requirements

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
