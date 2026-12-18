## Why

`SchwabProvider._parse_option_chain` (`app/providers/schwab.py`) reads only `contracts[0]` from each strike list in `callExpDateMap`/`putExpDateMap`. An anonymised live Schwab response (`tests/fixtures/schwab/option_chain_spx_2027-01-15.json`, captured 2026-12-18) shows that this drops real contracts. For `$SPX` with expiry 2027-01-15, every call and put strike list under the single date key `2027-01-15:28` holds **two** contracts: `SPX   270115C07215000` (`optionRoot: "SPX"`, `settlementType: "A"`) and `SPXW  270115C07215000` (`optionRoot: "SPXW"`, `settlementType: "P"`). The expiration chain lists that date with `optionRoots: "SPX, SPXW"`. In the capture the AM-settled `SPX` contract comes first in every list, so `/options/I:SPX/chain` for this third Friday returns only `SPX` contracts and silently drops every PM-settled `SPXW` contract.

Furthermore, `SchwabProvider.get_option_quote` has the same blind-first-match bug on multi-root strikes when falling back to `get_option_chain` (matching only `(type, strike)` and passing the OCC root instead of the underlying), `OptionQuote` has no `option_root` field across any options provider, and `GET /options/{symbol}/chain?format=csv` for non-futures currently writes a single-row CSV with a stringified `options` list rather than one row per contract.

This change is separate from `add-option-chain-ranges` and serves as its prerequisite. It fixes single-expiry chains, single option quotes, cross-provider `option_root` reporting, and non-futures chain CSV export so that the range work can build on a complete, consistent contract model.

## What Changes

- **Model (`OptionQuote.option_root`):** `OptionQuote` gains an additive optional field `option_root: str | None = None`.
- **All four options providers populate `option_root` on both `get_option_chain` and `get_option_quote`:**
  - **Schwab:** from `contract["optionRoot"]` (trimmed, upper-cased), falling back to the 21-character OCC root of `symbol`, else `None`.
  - **Polygon:** parsed from the OCC option ticker (stripping any `O:` prefix), else `None`.
  - **IBKR (TWS):** from `contract.tradingClass` (trimmed, upper-cased), falling back to the OCC root of `localSymbol`, else `None`.
  - **IBKR Web (`ibkrweb`):** from `tradingClass` (futures `terms.trading_class`, equity `secdef/info` `tradingClass`, falling back to the OCC root of `local_symbol`/canonical stock root when served from a conid-only cache entry), else `None`.
  - Multi-root contract discovery changes stay scoped to **Schwab**; IBKR/IBKR Web keep their existing single-class-per-strike discovery here (multi-root IBKR discovery belongs to `add-option-chain-ranges`).
- **Schwab multi-root chain parser (`_parse_option_chain`):**
  - Processes **every** contract in a strike list, not only `contracts[0]`.
  - Deduplicates deterministically by whitespace-normalised, upper-cased OCC `symbol` (or `(option_root, type, expiry, strike)` when `symbol` is empty) across all date keys and both maps; first wins; differing-price duplicates log a warning with `event="schwab_option_duplicate"`. Distinct roots are never merged.
  - Sorts contracts by `(type, strike, option_root or "", symbol)`. For single-root chains this matches today's `(type, strike)` order.
- **Schwab single quote (`get_option_quote`):**
  - Populates `option_root` on direct quote responses.
  - In the missing-Greeks fallback path to `get_option_chain`, passes the caller's underlying `symbol` (not the OCC root like `SPXW`) and matches the requested contract by normalised OCC symbol rather than taking `matches[0]` by `(type, strike)`.
- **Non-futures chain CSV (`GET /options/{symbol}/chain?format=csv`):**
  - Flattens `chain.options` into one row per contract (including the `option_root` column), aligning non-futures CSV export with the existing futures chain CSV shape instead of emitting a single-row CSV with a stringified `options` column.
- **Single-chain cache (`mdh:options:chain:*`):**
  - Key format, TTL policy, and `options_chain` clear scope do not change.
  - Newly cached chains preserve all contracts, `option_root`, and ordering across JSON, CSV, and MCP.
  - Pre-existing `MDHR1` raw-byte HTTP entries (and pre-existing MCP dicts) written before this deploy remain readable without error; because `MDHR1` serves stored response bytes directly without re-running Pydantic, they may omit `option_root` (and hold single-root data) until TTL expiry or an `options_chain` cache clear on deploy.
- **Fixtures:** the anonymised live `$SPX` capture, plus a minimal multi-root fixture derived from it for edge cases.

**Out of scope:** range endpoints, `get_option_chains`, `get_option_expirations`, range or expiration cache keys, single-key write-through or read-through for ranges, expiration-type classification, an `option_root` query filter on the chain route, exposing `settlementType`/`lastTradingDay`, and changing IBKR/IBKR Web multi-root contract discovery.

## Capabilities

### New Capabilities

- `option-roots`: cross-provider `OptionQuote.option_root` contract across Schwab, Polygon, IBKR TWS, and IBKR Web (chain and quote), plus per-contract flattened CSV export on `GET /options/{symbol}/chain?format=csv`.

### Modified Capabilities

- `schwab-options`: the Schwab chain parser keeps every distinct contract per strike, reports `option_root`, deduplicates and sorts deterministically, and `get_option_quote` preserves root/symbol identity in both direct and fallback paths.
- `response-caching`: a cached single option chain keeps all contracts and their `option_root` unchanged across JSON, CSV, and MCP; pre-change cached entries stay readable without error until TTL expiry or `options_chain` clear.

## Impact

- **Code:** `app/models/options.py` (`OptionQuote.option_root`), `app/providers/schwab.py` (`_parse_option_chain`, `get_option_quote`, root helper), `app/providers/polygon.py`, `app/providers/ibkr.py`, `app/providers/ibkr_web.py` & `app/providers/ibkr_web_contracts.py`, `app/api/routes_options.py` (non-futures CSV flattening).
- **API:** `GET /options/{symbol}/chain` (JSON and CSV), `GET /options/{symbol}/quote/{option_id}`, and MCP `get_option_chain` / `get_option_quote` gain `option_root` per contract. Non-futures chain CSV changes from a 1-row nested `options` cell to one row per contract. **Behaviour change, not a JSON schema break:** on multi-root dates the Schwab chain contains several contracts per `(type, strike)`. OpenAPI is updated, the minor version is bumped, and a CHANGELOG entry is added.
- **Clients:** TradeSensei and VisioTrade are the only consumers. Check that they do not assume a unique `(type, strike)` or rely on the old 1-row non-futures CSV format (task 4.3).
- **Cache:** no key or TTL change. Because `extend_when_market_closed` can keep `options:chain` entries cached until the next market open (up to ~65 h over a weekend), clear the `options_chain` scope once on deploy (documented in CHANGELOG).
- **Tests and fixtures:** `tests/fixtures/schwab/`, `tests/unit/test_schwab_provider.py`, provider tests for Polygon/IBKR/IBKR Web, and route/CSV/MCP/cache tests for single chains.
- **Diagnostics:** `scripts/diagnostics/capture_schwab_option_roots.py` (read-only capture with field whitelist, used for the fixture).
