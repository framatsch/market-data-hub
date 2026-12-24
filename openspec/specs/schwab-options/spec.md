# schwab-options Specification

## Purpose
Define option chains, single option quotes and expiration listings from the `schwab` provider, including contract identity and ordering.
## Requirements
### Requirement: Schwab Options Chain
`SchwabProvider` SHALL implement `BaseOptionsProvider` and return a populated `OptionChain` for a given symbol and expiry date.

#### Scenario: get_option_chain returns all contracts for expiry
- **WHEN** `get_option_chain(symbol="AAPL", expiry=date(2024,4,5))` is called
- **THEN** the result SHALL be an `OptionChain` with `provider="schwab"`, `underlying_symbol="AAPL"`, and `options` containing both call and put `OptionQuote` objects for that expiry

#### Scenario: Registry accepts Schwab as options provider
- **WHEN** `registry.get_options_provider("schwab")` is called and Schwab is enabled
- **THEN** the `SchwabProvider` instance SHALL be returned without `InvalidProviderError`

#### Scenario: Strike range filter applied
- **WHEN** `get_option_chain(..., min_strike=Decimal("187"), max_strike=Decimal("195"))` is called
- **THEN** only contracts with `strike` in `[187, 195]` SHALL be returned

#### Scenario: Right filter (call/put)
- **WHEN** `get_option_chain(..., right="call")` is called
- **THEN** only call contracts SHALL be in the result

### Requirement: Schwab Option Quote
`SchwabProvider` SHALL return a single `OptionQuote` for a given OCC option symbol.

#### Scenario: get_option_quote by OCC symbol
- **WHEN** `get_option_quote(symbol="AAPL", option_id="AAPL  240405C00185000")` is called
- **THEN** the result SHALL be an `OptionQuote` with correct strike, expiry, type, price, and greeks

#### Scenario: Invalid OCC symbol
- **WHEN** `get_option_quote` is called with a malformed `option_id`
- **THEN** `AppError(400)` SHALL be raised

### Requirement: Schwab chain keeps every distinct contract
`SchwabProvider` SHALL parse every contract in each strike list of `callExpDateMap` and `putExpDateMap`, not only the first. Each contract SHALL pass the existing per-contract checks on its own: `strikePrice` present, `min_strike`/`max_strike`, a `last` or `mark` price, and IV/greek mapping. A contract that fails a check, or is not an object, SHALL be skipped individually without discarding the other contracts in the same list. Contracts with the same expiry, strike and right but different option roots SHALL all be returned.

#### Scenario: Two roots on the same date and strike
- **WHEN** the Schwab response for `$SPX`, expiry 2027-01-15, has a call strike list `"7215.0"` with two contracts under the single date key `2027-01-15:28`, `SPX   270115C07215000` (`optionRoot: "SPX"`) and `SPXW  270115C07215000` (`optionRoot: "SPXW"`)
- **THEN** `get_option_chain("SPX", date(2027,1,15), sec_type="index")` returns both contracts as separate `OptionQuote` entries with `type="call"` and `strike=7215`

#### Scenario: Later contract survives an invalid first contract
- **WHEN** the first contract in a strike list has no `last` and no `mark`, and the second has a valid price
- **THEN** the second contract is returned and the first is skipped

#### Scenario: Strike filter applies per contract
- **WHEN** `min_strike=7220` and the strike list `"7215.0"` holds an `SPX` and an `SPXW` contract
- **THEN** none of those contracts are returned, and both roots are returned for every strike from 7220 upwards

#### Scenario: Single-root chain unchanged
- **WHEN** every strike list holds exactly one contract (for example AAPL)
- **THEN** the returned contracts, their field values and their order are the same as before this change, apart from the additional `option_root` field

### Requirement: Schwab contract option root
Every `OptionQuote` returned by `SchwabProvider` (`get_option_chain` and `get_option_quote`) SHALL carry `option_root`. In chain responses, the value SHALL be taken from the contract's `optionRoot` (trimmed and upper-cased, used only if non-empty), otherwise derived from the root of a 21-character OCC `symbol` (first six characters, trimmed and upper-cased), otherwise `null`. In direct `get_option_quote` responses, the value SHALL be taken from `optionRoot` if present and non-empty, otherwise derived from the OCC `option_id`, otherwise `null`.

#### Scenario: Root from optionRoot
- **WHEN** a contract has `optionRoot: "SPXW"`
- **THEN** the `OptionQuote` has `option_root="SPXW"`

#### Scenario: Root from the OCC symbol
- **WHEN** a contract has no `optionRoot` and `symbol: "SPX   270115P07220000"`
- **THEN** the `OptionQuote` has `option_root="SPX"`

#### Scenario: Root unknown
- **WHEN** a contract has no `optionRoot` and a symbol that is not an OCC symbol
- **THEN** the `OptionQuote` has `option_root=null` and is still returned

#### Scenario: Direct quote carries option_root
- **WHEN** `get_option_quote(symbol="SPX", option_id="SPXW  270115C07215000", sec_type="index")` receives Greeks directly from `get_quotes`
- **THEN** the returned `OptionQuote` has `option_root="SPXW"`

### Requirement: Schwab option quote fallback preserves root identity
When `SchwabProvider.get_option_quote` falls back to `get_option_chain` because `get_quotes` returned no Greeks, it SHALL request the chain using the caller's underlying `symbol` (falling back to the OCC root only if `symbol` is empty) and SHALL select the contract whose whitespace-normalised, upper-cased OCC `symbol` matches `option_id`. It SHALL NOT select an arbitrary first contract matching only `(type, strike)`. If no exact symbol match exists in the chain, it SHALL raise `DataNotFoundError`.

#### Scenario: Fallback selects SPXW instead of SPX on the same strike
- **WHEN** `get_option_quote(symbol="SPX", option_id="SPXW  270115C07215000", sec_type="index")` receives no Greeks from `get_quotes` and the `$SPX` chain for 2027-01-15 contains both `SPX   270115C07215000` and `SPXW  270115C07215000`
- **THEN** `get_option_chain` is called with `symbol="SPX"` and `sec_type="index"`, and `get_option_quote` returns `SPXW  270115C07215000` with `option_root="SPXW"`

#### Scenario: Fallback does not substitute another root when requested symbol is missing
- **WHEN** `get_option_quote(symbol="SPX", option_id="SPXW  270115C07215000", sec_type="index")` falls back to `get_option_chain` and the chain contains only `SPX   270115C07215000`
- **THEN** `DataNotFoundError` is raised

### Requirement: Schwab chain duplicate detection
`SchwabProvider` SHALL return each contract at most once per chain. A contract's identity SHALL be its OCC symbol, whitespace-normalised and upper-cased, or `(option_root, type, expiry, strike)` when the symbol is empty. Identity SHALL be tracked across all date keys and both maps of a response. The first occurrence SHALL be kept. A repeat with different price fields (`price`, `bid`, `ask`) SHALL be logged as a warning with `event="schwab_option_duplicate"`. Contracts that differ only in option root SHALL NOT be treated as duplicates.

#### Scenario: Same contract listed twice
- **WHEN** a strike list contains `SPXW  270115C07215000` twice
- **THEN** the chain contains that contract once, with the values of the first occurrence

#### Scenario: Same contract under two date keys
- **WHEN** the same OCC symbol appears under `2027-01-15:28` and another date key that also resolves to 2027-01-15
- **THEN** the chain contains that contract once

#### Scenario: Distinct roots are not duplicates
- **WHEN** `SPX   270115C07215000` and `SPXW  270115C07215000` are both present
- **THEN** both are returned

### Requirement: Schwab chain ordering
`SchwabProvider` SHALL sort chain contracts by `(type, strike, option_root or "", symbol)`, so that contracts of different roots on the same strike sit next to each other in a fixed order, and single-root chains keep their current `(type, strike)` order.

#### Scenario: Roots ordered within a strike
- **WHEN** a response lists `SPXW` before `SPX` for call strike 7215
- **THEN** the returned calls at strike 7215 are ordered `SPX`, then `SPXW`

### Requirement: Schwab native option-chain range fetch
`SchwabProvider.get_option_chains` SHALL request windows natively using `get_option_chain(native, contract_type, from_date=start, to_date=end)`. It SHALL select `contract_type` from `right`, group every listed contract by `(expiry, optionRoot)` and apply the required strike bounds without discarding alternate roots at the same strike/right. The root-preserving parser and its single-chain regression tests are a **prerequisite separate change**, not work to duplicate in this change. Windows wider than `SCHWAB_OPTION_RANGE_CHUNK_DAYS` (default 14) SHALL be split into sequential non-overlapping chunks; an oversized or 5xx chunk SHALL be bisected once. A persistently failed half SHALL report expiry-level failures; the service applies the default fail-closed or explicit `allow_partial=true` policy. Missing `openInterest` SHALL remain `null`, whereas a reported zero remains zero.

#### Scenario: Short window
- **WHEN** a bounded put-only window shorter than 14 days is requested
- **THEN** Schwab is called once with both dates and `contract_type=PUT`, and returns all listed expiry/root entries

#### Scenario: Oversized chunk
- **WHEN** a 14-day chunk returns a response-size 502 and its two 7-day halves succeed
- **THEN** both halves' contracts are returned without marking any expiry unavailable

#### Scenario: Same-strike roots
- **WHEN** Schwab lists SPX and SPXW for the same expiry, strike and right
- **THEN** both contracts are retained and appear under different `option_root` entries

### Requirement: Schwab expiration listing and actual-series hints
`SchwabProvider.get_option_expirations` SHALL use `get_option_expiration_chain(native)`, keep dates within the requested future-only window and preserve all listed option roots. Its `expirationType` hints MAY establish an actual series only after their meaning is verified against live fixtures; `W` SHALL NOT be classified as weekly merely from the code or expiry weekday. If a type is ambiguous, `expiration_type` SHALL be `unknown`. A date's position in the calendar SHALL NOT override a root's actual series.

#### Scenario: Ambiguous weekly hint
- **WHEN** Schwab returns `expirationType: "W"` for a Monday expiry without reliable series evidence
- **THEN** the normalized series type is `unknown`, not calendar-derived `daily`
