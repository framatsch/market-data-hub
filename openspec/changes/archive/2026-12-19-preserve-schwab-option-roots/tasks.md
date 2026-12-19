## 0. Evidence

- [x] 0.1 Capture an anonymised live `$SPX` chain for 2027-01-15 (`strikeCount=6`) and the expiration chain with `scripts/diagnostics/capture_schwab_option_roots.py`
- [x] 0.2 Evaluate it: every strike list holds `SPX` and `SPXW` under one date key, so the suspicion is **confirmed** (see design.md "Evidence")
- [x] 0.3 Store the capture as `tests/fixtures/schwab/option_chain_spx_2027-01-15.json`, with whitelisted market-data fields only
- [x] 0.4 Guard test `test_live_fixture_shape` in `tests/unit/test_schwab_provider.py`: load the fixture and assert the observed structure (one date key, 6 call and 6 put strikes, two contracts per list, roots `SPX`/`SPXW`), so that a change in Schwab's format shows up

## 1. Model, helpers, and Schwab parser/quote

- [x] 1.1 `app/models/options.py`: add `OptionQuote.option_root: str | None = None`
- [x] 1.2 Add a shared OCC option-root parser helper (handling padded 21-char OCC symbols and compact `O:`-prefixed OCC tickers) and use it in Schwab, Polygon, IBKR TWS, and IBKR Web (design D2)
- [x] 1.3 `app/providers/schwab.py`: helper `_option_root(contract)` with precedence `optionRoot`, then OCC root of `symbol`, then `None` (design D2)
- [x] 1.4 `app/providers/schwab.py` (`_parse_option_chain`): iterate every contract of each strike list, apply per-contract checks, skip invalid entries individually, set `option_root` (design D1)
- [x] 1.5 `app/providers/schwab.py` (`_parse_option_chain`): duplicate detection with a `seen` map across all date keys and both maps; identity is normalised OCC symbol or `(option_root, type, expiry, strike)` fallback; differing-price duplicates log a warning with `event="schwab_option_duplicate"` (design D4)
- [x] 1.6 `app/providers/schwab.py` (`_parse_option_chain`): sort by `(type, strike, option_root or "", symbol)` (design D5)
- [x] 1.7 `app/providers/schwab.py` (`get_option_quote`): populate `option_root` on direct quotes; in the missing-Greeks fallback path pass the caller's underlying `symbol` (falling back to `parsed_underlying`) and match the requested contract by normalised OCC symbol instead of `matches[0]` (design D3)

## 2. Cross-provider `option_root` and non-futures CSV

- [x] 2.1 `app/providers/polygon.py`: populate `OptionQuote.option_root` from OCC `ticker` in `get_option_chain` and `get_option_quote`
- [x] 2.2 `app/providers/ibkr.py`: populate `OptionQuote.option_root` from `contract.tradingClass` (fallback OCC root of `localSymbol`) in `get_option_chain` (equity & futures) and `get_option_quote`
- [x] 2.3 `app/providers/ibkr_web.py` & `app/providers/ibkr_web_contracts.py`: populate `OptionQuote.option_root` from `tradingClass` (futures `terms.trading_class`, equity `secdef/info` `tradingClass` with safe fallback for conid-only cache entries) in `get_option_chain` and `get_option_quote`
- [x] 2.4 `app/api/routes_options.py`: flatten non-futures `GET /options/{symbol}/chain?format=csv` to one row per contract (including `option_root`), keeping futures CSV metadata rows intact (design D6)

## 3. Fixtures and tests

- [x] 3.1 `tests/fixtures/schwab/option_chain_multi_root.json`: a minimal fixture derived from 0.3 with `$SPX` 2027-01-15: call and put strike `7215.0`, each with `SPX` and `SPXW`, plus a list in reversed order (`SPXW` first), one single-root strike, one exact duplicate, one differing-price duplicate, one contract without `optionRoot` but with an OCC symbol, and one `SPX` contract without `last`/`mark` placed before a valid `SPXW` contract
- [x] 3.2 Schwab provider tests (`tests/unit/test_schwab_provider.py`): live fixture (24 contracts, both roots per strike) + minimal fixture covering every `schwab-options` delta scenario, including `get_option_quote` direct `option_root` and multi-root Greek-fallback matching (`SPXW` returns `SPXW`, missing exact symbol raises `DataNotFoundError`)
- [x] 3.3 Regression: existing AAPL tests (`option_chain_response`) stay green; add `test_single_root_chain_unchanged` comparing old and new output field by field (apart from `option_root`)
- [x] 3.4 Cross-provider unit tests for Polygon, IBKR TWS, and IBKR Web verifying `option_root` on both `get_option_chain` and `get_option_quote`
- [x] 3.5 Route, CSV, and MCP tests: `GET /options/I:SPX/chain?expiry=2027-01-15&provider=schwab` returns both roots with `option_root` in JSON, flattened one-row-per-contract CSV with `option_root` column, and matching MCP `get_option_chain` output; `GET /options/I:SPX/quote/{option_id}` returns `option_root`
- [x] 3.6 Cache tests (`tests/unit/test_cache.py` or route cache tests): repeated multi-root request hits provider once and returns identical roots & order for JSON, CSV, and MCP; pre-change `MDHR1`/dict entry without `option_root` is served without error; cache key for `GET /options/I:SPX/chain?expiry=2027-01-15&provider=schwab` is unchanged (`mdh:options:chain:I%3ASPX:expiry=2027-01-15&provider=schwab`)

## 4. Docs, contract, verification

- [x] 4.1 Regenerate OpenAPI (`OptionQuote.option_root`), bump the minor version, and add a CHANGELOG entry under "Added" with behaviour notes: multi-root dates return several contracts per `(type, strike)`, and non-futures chain CSV outputs one row per contract
- [x] 4.2 README/API docs and MCP tool descriptions (`get_option_chain`, `get_option_quote`): document `option_root` and the `SPX`/`SPXW` example
- [x] 4.3 Check TradeSensei and VisioTrade for `(type, strike)` uniqueness and old non-futures CSV use. Document the VisioTrade GEX repricing collision and separate migration follow-up (user-approved); note the findings in the eventual PR
- [x] 4.4 CHANGELOG deployment note: clear the `options_chain` cache scope on deploy so pre-change entries (which may be cached until next market open via `extend_when_market_closed`) are refreshed immediately
- [x] 4.5 Run `uv run ruff check app/`, `python skills/lint_check.py --all`, and `uv run pytest --maxfail=1 --disable-warnings`
