# option-chain-ranges Specification

## Purpose
Separate bounded option-chain range and complete expiration-listing endpoints, validation, actual-series typing, fail-closed error handling, provider range contracts, MCP parity, CSV completeness, and range observability.

## Requirements
### Requirement: Separate option-chain range endpoint
`GET /options/{symbol}/chains` SHALL accept inclusive `from`/`to` ISO dates or inclusive `dte_min`/`dte_max` non-negative calendar-day offsets from today in America/New_York. `from` defaults to today and `dte_min` to zero; `to` or `dte_max` is required. The endpoint SHALL require both `min_strike` and `max_strike` with `min_strike <= max_strike`. It SHALL reject with 422 `DATA_VALIDATION_ERROR` a mixed date/DTE window, inverted bounds, negative DTE, a start earlier than today_ET, or a window wider than `OPTION_RANGE_MAX_DAYS` (default 400). `GET /options/{symbol}/chain` SHALL retain its existing single-expiry parameters, response and default behavior.

#### Scenario: DTE window
- **WHEN** a client calls `GET /options/SPY/chains?dte_min=30&dte_max=60&min_strike=550&max_strike=600&provider=schwab` on 2026-12-17 ET
- **THEN** the response data is an `OptionChainRange` with `mode: "range"`, `from: "2027-01-16"`, `to: "2027-02-15"` and every listed expiry/root in the window

#### Scenario: Date-window boundaries
- **WHEN** a client calls `/options/SPY/chains?from=2027-01-15&to=2027-01-29&min_strike=550&max_strike=600`
- **THEN** both boundary dates are included if listed

#### Scenario: Required strike window
- **WHEN** a client omits either `min_strike` or `max_strike`, or supplies `min_strike > max_strike`
- **THEN** the request fails with 422 before any provider call

#### Scenario: Historical start rejected
- **WHEN** `from` is before today in New York
- **THEN** the range request fails with 422; the existing single-chain endpoint is unaffected

#### Scenario: Single mode unchanged
- **WHEN** a client requests `GET /options/SPY/chain?expiry=2027-01-29`
- **THEN** the response remains the existing `OptionChain` with the existing cache behavior

### Requirement: Range response format and root preservation
`OptionChainRange` SHALL contain `mode`, canonical `underlying_symbol`, `provider`, resolved `from` and `to`, `partial` and `expirations`. Entries SHALL be sorted and keyed by `(expiry, option_root)`. Each `ExpiryChain` SHALL retain the existing `OptionChain` fields and `OptionQuote` contracts and add `dte`, `expiration_type`, `option_root`, `status` (`ok | unavailable`) and optional `error: {code, message}`. `dte` SHALL be the expiry minus today_ET in calendar days. All providers SHALL use the same schema; a provider SHALL NOT silently merge distinct roots or drop alternate contracts with equal date, strike and right. A missing root MAY be `null` only if no distinct roots are silently merged. Schwab root preservation is a prerequisite defined in a separate change.

#### Scenario: Same-date distinct roots
- **WHEN** a provider lists AM-settled SPX and PM-settled SPXW for the same date and strike
- **THEN** each root has a separate entry containing its own contracts, with neither contract lost

#### Scenario: Date with no matching strikes
- **WHEN** a listed expiry/root has no contracts inside the requested strike window
- **THEN** its entry has `status: "ok"` and `options: []`

#### Scenario: Missing snapshots are not empty chains
- **WHEN** a provider identifies matching listed contracts but cannot retrieve their snapshots
- **THEN** that expiry/root fails rather than returning an `ok` entry with `options: []`

### Requirement: Actual option-series classification
`expiration_type` SHALL name the actual listed series and be one of `daily`, `weekly`, `monthly`, `quarterly`, `end_of_month`, `unknown`. MDH SHALL classify only from unambiguous, verified provider series metadata for that **root**. A date-only rule, a third-Friday position, a trading class by itself, or an ambiguous weekly hint SHALL NOT establish the actual series. If the series cannot be established, the value SHALL be `unknown`. Providers MAY differ in how many entries have `unknown`; they SHALL NOT claim false cross-provider equality of inferred types.

#### Scenario: Different series share a date
- **WHEN** SPX and SPXW expire on the same third Friday and their series metadata identifies different types
- **THEN** each entry reports its own actual type rather than classifying both as `monthly` from the date

#### Scenario: Ambiguous provider hint
- **WHEN** the provider reports an ambiguous weekly code for a Monday expiry without a reliable daily/weekly distinction
- **THEN** `expiration_type` is `unknown`, not a calendar-derived guess

#### Scenario: IBKR type not established
- **WHEN** IBKR lists an expiry and root completely but cannot prove its series type
- **THEN** it returns that entry with `expiration_type: "unknown"` and its contracts; a monthly-only consumer must not treat it as monthly

### Requirement: Expirations listing endpoint
`GET /options/{symbol}/expirations` SHALL accept the same inclusive date/DTE window validation (including future-only start and maximum days) plus `provider` and `format`, but no strike bounds. It SHALL return a sorted list of `ExpirationEntry` (`expiry`, `dte`, `expiration_type`, `option_root`) without quotes or strikes. Its date/root enumeration SHALL be complete; if a provider cannot establish completeness it SHALL return an error, not HTTP 200 with a possibly partial list. The chains entry-count and contract budgets SHALL NOT apply to this endpoint.

#### Scenario: Complete listing
- **WHEN** `/options/SPY/expirations?dte_min=30&dte_max=60&provider=ibkrweb` is requested
- **THEN** every listed SPY maturity and root in the window appears, including dailies, without contracts

#### Scenario: Listing cannot be proven complete
- **WHEN** IBKR Web can discover only maturities for one sampled strike but cannot establish whether other maturities or roots exist
- **THEN** the request fails rather than returning that sampled subset as a successful complete listing

#### Scenario: No listed expiration
- **WHEN** a validated window has no listed expiry
- **THEN** `/expirations` returns 200 with `data: []` and `/chains` returns 200 with `expirations: []`, `partial: false`

### Requirement: Per-expiry filters and open-interest fidelity
`right` (`call | put`, otherwise both), `min_strike` and `max_strike` SHALL apply to all expiries/roots before response construction and caching; push down to providers where possible. `OptionQuote.open_interest` SHALL remain `null` if absent upstream and `0` only if zero was explicitly reported. Single-mode semantics SHALL not be altered.

#### Scenario: Put-only strike window
- **WHEN** `/options/SPY/chains?dte_max=60&min_strike=550&max_strike=600&right=put` is requested
- **THEN** every returned contract is a put with strike in [550, 600]

#### Scenario: Missing open interest
- **WHEN** a contract is listed but its provider omits open interest
- **THEN** the contract is returned with `open_interest: null`, not zero

### Requirement: Fail-closed range errors with opt-in partial results
By default (`allow_partial=false`), any failed expiry/root SHALL fail the whole range request with the error of the earliest failed `(expiry, option_root)` in sorted order. With `allow_partial=true`, successful entries SHALL be returned alongside unavailable entries (`status: "unavailable"`, `error: {code, message}`, `options: []`) and `partial: true`. If all nonempty entries fail, the whole request SHALL fail even with opt-in. Request-level entitlement denials (403), unavailable provider/connection, unsupported underlying type (501) and incomplete listing SHALL always fail the whole request, regardless of opt-in.

#### Scenario: One timeout, default
- **WHEN** five expiries are listed and one times out with `allow_partial` omitted
- **THEN** the request fails with `PROVIDER_TIMEOUT`, rather than responding 200 with four chains

#### Scenario: One timeout, opt-in
- **WHEN** the same request has `allow_partial=true`
- **THEN** four entries are `ok`, one is `unavailable` with `error.code: "PROVIDER_TIMEOUT"`, and `partial` is true

#### Scenario: Underlying entitlement denied
- **WHEN** a provider denies access to the underlying's option data
- **THEN** the request returns 403 even with `allow_partial=true`

### Requirement: Range size and work budgets
After listing, `/chains` SHALL reject more than `OPTION_RANGE_MAX_EXPIRATIONS` (default 40) expiry/root entries with 422 and count/limit details. It SHALL also reject more than `OPTION_RANGE_MAX_CONTRACTS` (initial default 2,000) selected contracts across all entries after strike/right filtering with 422 and count/limit details. It SHALL not truncate. Check contract count before snapshot fan-out when possible and as early as the provider permits otherwise.

#### Scenario: Too many expiry/root entries
- **WHEN** a range contains 60 entries with a configured limit of 40
- **THEN** `/chains` returns 422 with `details.expirations = 60` and `details.limit = 40`, without fetching chains

#### Scenario: Excessive contract budget
- **WHEN** the selected strike/right window contains 2,001 contracts with a configured budget of 2,000
- **THEN** `/chains` returns 422 with the count and limit, not a truncated 200 response

### Requirement: Futures excluded from range endpoints
Both new HTTP endpoints and their MCP equivalents SHALL return 501 `CAPABILITY_NOT_SUPPORTED` for `F:<ROOT>` on every provider without calling upstream. Existing futures `/chain` behavior SHALL remain unchanged. Other underlying types SHALL use the provider's declared `option_underlying_sec_types` capability.

#### Scenario: Futures range
- **WHEN** `/options/F:ES/chains?dte_max=30&min_strike=7000&max_strike=7300&provider=ibkrweb` is requested
- **THEN** the response is 501 without a provider call

### Requirement: Provider range interface
`BaseOptionsProvider` SHALL provide `get_option_expirations` and `get_option_chains` with a concurrency-bounded fallback. Every current options provider (`schwab`, `ibkrweb`, `ibkr`, `polygon`) SHALL implement complete expiration enumeration. Providers SHALL override the fallback if single-chain parsing loses distinct roots or if native batching is needed. Per-expiry failures SHALL be captured for the service to apply the selected partial policy; request-level failures SHALL propagate.

#### Scenario: Safe generic fallback
- **WHEN** a provider implements a complete expiration listing and a root-preserving single-expiry chain
- **THEN** generic fan-out returns each expiry/root with at most `OPTION_RANGE_CONCURRENCY` concurrent fetches

### Requirement: IBKR TWS range implementation
`ibkr` SHALL list expiries and trading classes with `reqSecDefOptParams` and implement range fetching with one TWS connection, filtered contract qualification and bounded snapshot batches. A failure to retrieve expected snapshots SHALL be an expiry error. Its final live acceptance SHALL occur after the IBKR Web check and deployment shutdown, following operator instructions supplied separately.

#### Scenario: One connection
- **WHEN** ten expiries are requested in one window
- **THEN** TWS connects once and calls `reqSecDefOptParams` once

### Requirement: Polygon range implementation
`polygon` SHALL page `/v3/reference/options/contracts` for complete expiration/root enumeration and page `/v3/snapshot/options/{underlying}` with date/strike/right filters for range data. It SHALL also follow `next_url` in single mode to remove the existing 250-contract cap without changing its public response contract. Lack of options entitlement SHALL return the existing 403; mocked contract/entitlement verification is required, but a currently unentitled key SHALL NOT block release of the other providers.

#### Scenario: Three snapshot pages
- **WHEN** Polygon returns a range snapshot over three pages
- **THEN** all three are read and all matching contracts appear under their respective expiry/root

### Requirement: MCP parity and CSV completeness
The MCP tools `get_option_chains` and `get_option_expirations` SHALL use the same service validation and data semantics as their HTTP counterparts, including required bounds and `allow_partial`. JSON and CSV SHALL be available for the new HTTP routes. Range CSV SHALL include one metadata-only row per listed expiry/root without matching contracts or marked unavailable, with `expiry`, `dte`, `expiration_type`, `option_root`, `status` and any `error.code`, so CSV does not silently omit entries.

#### Scenario: MCP range call
- **WHEN** an MCP client calls `get_option_chains` with `symbol: "SPY"`, `dte_min: 30`, `dte_max: 60`, `min_strike: 550`, `max_strike: 600`, `right: "put"`
- **THEN** its data equals the JSON `data` of the equivalent `/options/SPY/chains` request

#### Scenario: CSV includes failed and empty expiries
- **WHEN** `/chains?format=csv&allow_partial=true` has one empty `ok` entry, one `unavailable` entry and one entry with contracts
- **THEN** the CSV contains explicit rows for both empty entries as well as contract rows, with their statuses

### Requirement: Range observability
Record `mdh_option_range_expirations` (histogram, provider label) and `mdh_option_range_expiry_failures_total` (counter, provider and code labels). Neither metric SHALL label by symbol or date.

#### Scenario: Failed expiry counted
- **WHEN** an expiry fetch fails with `PROVIDER_TIMEOUT`
- **THEN** the counter for that provider and error code increases even if default fail-closed behavior returns an error
