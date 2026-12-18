## Why

Consumers such as VisioTrade scan for credit spreads in a DTE window (for example 30–60 days), but MDH currently offers only `GET /options/{symbol}/chain?expiry=<one date>`. Guessing expiries misses listed dates. A check on 2026-12-17 found a healthy Schwab SPY chain for 2027-01-29 (482 contracts, 403,729 open interest). MDH needs a complete expiration listing and a bounded range query; that date's actual series type must not be inferred from its calendar position.

## What Changes

- Add `GET /options/{symbol}/chains` for inclusive `from`/`to` dates or `dte_min`/`dte_max` calendar days (America/New_York). Both `min_strike` and `max_strike` are required; `right` and the existing option filters apply across the window. Reject past start dates, unbounded or excessive windows, more than 40 listed expiry/root entries, and more than a configurable initial budget of 2,000 selected contracts with 422, never by truncation. `GET /options/{symbol}/chain` keeps its existing single-expiry contract and cache.
- Return `OptionChainRange` with one entry per `(expiry, option_root)`, preserving the existing `OptionQuote` shape. `expiration_type` names the **actual listed series** (`daily | weekly | monthly | quarterly | end_of_month | unknown`), not a calendar guess. Trust only verified provider metadata; return `unknown` when the type cannot be established. Missing open interest remains `null`, whereas a reported zero remains `0`.
- Add `GET /options/{symbol}/expirations` with the same future-only date/DTE window and optional provider, without strikes or quotes. Date and root discovery must be complete: do not answer 200 with a possibly incomplete list. No strike bounds or chain contract/expiry-count budget apply to this listing.
- Implement both operations for `schwab`, `ibkrweb`, `ibkr` (TWS), and `polygon` using a provider interface and specialized native fetch paths where useful. Schwab's separate option-root-preservation fix is a **release prerequisite**; it is not implemented here. IBKR Web's proposed one-strike-per-month maturity probe must be proved complete live or replaced before release.
- When a listed expiry has no matching contracts after filtering, return an `ok` entry with `options: []`; missing contract snapshots or incomplete lookup are failures, not empty chains. By default any failed expiry fails the whole request. An explicit `allow_partial=true` permits 200 with failed entries marked `unavailable` and `partial: true`; whole-request entitlement denials remain 403.
- Provide JSON and CSV for both HTTP endpoints; range CSV includes explicit rows for empty and unavailable expiries. Add matching MCP tools `get_option_chains` and `get_option_expirations`.
- Give range chains and expiration listings their own cache keys and TTLs, capped at the next New York midnight so returned DTE cannot go stale. Do not read from or write to the existing single-chain cache. Do not cache partial range responses. Extend the `options_chain` admin clear scope.
- Keep futures underlyings (`F:<ROOT>`) out of range and listing mode (501). Existing single-expiry futures chains remain unchanged.

## Capabilities

### New Capabilities
- `option-chain-ranges`: separate range-chain and expiration-listing routes, validation, models, actual-series typing, all-provider behavior, error and budget semantics, MCP parity and observability.

### Modified Capabilities
- `response-caching`: independent range and expiration cache keys, midnight expiry and clear scope.
- `schwab-options`: native window fetch and expiration listing; consume the separate Schwab root-preservation fix rather than reimplementing it here.
- `ibkr-web-provider`: complete maturity discovery and shared month-level lookups for range fetches.

## Impact

- **API**: add `/options/{symbol}/chains` and `/options/{symbol}/expirations`; leave `/chain` response, parameters and cache behavior unchanged. Add MCP equivalents and a minor OpenAPI version bump.
- **Code**: models, routes, service, provider base and four adapters, cache and policy, configuration, MCP, metrics and tests. No new holiday-calendar dependency: a reusable NYSE calendar belongs in a separate OpenSpec change and is not evidence of an option's series.
- **Release checks**: verify Schwab and IBKR Web live, then test TWS after taking the deployment offline using operator instructions to be supplied later. Polygon's implementation and mocked contract/403 tests are required, but a key without options entitlement does not block the overall release; mark Polygon live validation pending until an entitled key is available.
- **Consumers**: VisioTrade migration is separate: use `/chains` for bounded DTE scans, handle `unknown` series and optional partial responses, and use `/expirations` for pickers.
