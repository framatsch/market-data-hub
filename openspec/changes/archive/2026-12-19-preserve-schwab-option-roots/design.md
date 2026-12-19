## Context

`SchwabProvider.get_option_chain` calls `client.get_option_chain(native, contract_type, from_date=expiry, to_date=expiry)` and hands the JSON to `_parse_option_chain`. The response looks like this:

```
callExpDateMap / putExpDateMap
  "<YYYY-MM-DD>:<DTE>"            # date key
    "<strike>"                    # strike key, e.g. "7215.0"
      [ {contract}, {contract}, … ]   # list
```

The parser takes only `contracts[0]` from each list (`app/providers/schwab.py`, loop `for contracts in strike_map.values()`). `OptionQuote` has no field for the root. `OptionChain.trading_class` exists, but only at chain level and only for futures (IBKR/IBKR Web).

In addition:
- `SchwabProvider.get_option_quote` (`app/providers/schwab.py:1028–1130`) falls back to `get_option_chain` when `get_quotes([option_id])` returns no Greeks, passing `symbol=parsed_underlying` (which is `"SPXW"` instead of `"SPX"` for `SPXW  270115C07215000`) and returning `matches[0]` matched only on `(type, strike)`.
- `GET /options/{symbol}/chain?format=csv` (`app/api/routes_options.py:119–124`) flattens `chain.options` only for `sec_type == "future"`; for equities/ETFs/indices it passes `chain.model_dump()` to `to_csv`, producing a 1-row CSV whose `options` cell is a stringified Python list of dicts.
- `app/cache.py` wraps `GET /options/{symbol}/chain` with `_encode_once` + `MdhJsonCoder` (`MDHR1` raw bytes), serving cached HTTP bodies directly without re-running Pydantic validation on read, and `extend_when_market_closed` extends `options:chain` TTL until `next_open` (up to ~65 h over a weekend).

### Evidence

An anonymised live response (`tests/fixtures/schwab/option_chain_spx_2027-01-15.json`, captured 2026-12-18 with `scripts/diagnostics/capture_schwab_option_roots.py`: `$SPX`, `contractType=ALL`, `strikeCount=6`, `fromDate=toDate=2027-01-15`) shows the following.

| Check | Result |
|---|---|
| Contracts per strike list | **2** for each of the 6 call and 6 put strikes (7215–7240), 24 contracts in total |
| Roots in one list | `SPX` (first) and `SPXW` (second) in every list |
| Date keys | One key `2027-01-15:28` for both roots. They do **not** use separate keys |
| `optionRoot` per contract | Present (`"SPX"`, `"SPXW"`) |
| OCC symbol | Carries the root, padded to 6 characters: `SPX   270115C07215000`, `SPXW  270115C07215000` |
| Distinguishing fields | `settlementType` `A` (SPX) vs. `P` (SPXW); `lastTradingDay` one day apart; `expirationType` is `S` for both |
| Expiration chain | `2027-01-15`: `optionRoots: "SPX, SPXW"`, `settlementType: "B"`; neighbouring dailies list only `SPXW` |

Consequence today: `contracts[0]` always picks `SPX` in this capture, so the SPX chain for a third Friday contains only AM-settled contracts. All `SPXW` contracts are lost. Schwab does not document the order inside a list, so a different response could just as well drop `SPX`.

## Goals / Non-Goals

**Goals**
- Keep every distinct Schwab contract for an expiry. Do not lose any root.
- Report `option_root` consistently on `OptionQuote` across all four options providers (Schwab, Polygon, IBKR TWS, IBKR Web) for both `get_option_chain` and `get_option_quote`.
- Fix `SchwabProvider.get_option_quote` so multi-root contracts return the exact requested contract in both direct and Greek-fallback paths.
- Detect Schwab duplicates deterministically, without ever merging distinct roots.
- Export non-futures option chains in CSV as one row per contract including `option_root`.
- Keep JSON single-chain responses and existing single-root ordering compatible.

**Non-Goals**
- Range endpoints, `get_option_chains`, `get_option_expirations`, range or expiration caches, single-key write-through.
- An `option_root` filter parameter on the chain route. That would be a new cache-key parameter and is a separate decision.
- Exposing `settlementType` or `lastTradingDay` on `OptionQuote`. `option_root` and `symbol` identify each contract cleanly.
- Changing IBKR TWS or IBKR Web non-futures contract discovery to fetch multiple trading classes per `(strike, right)`. That belongs to `add-option-chain-ranges`; here they only report `option_root` for the contracts they already return.

## Decisions

### D1 Process every contract of a Schwab strike list
The loop in `SchwabProvider._parse_option_chain` iterates `for contract in contracts`, and every contract goes through the existing checks: `strikePrice` present, strike filter, `last or mark` present, IV/greeks mapping. `strikePrice` is read from the contract, not from the strike key, as it is today. A contract that is not a dict is skipped individually and does not discard the rest of the list.

### D2 Determine `option_root` across all four options providers
`OptionQuote.option_root: str | None = None` is an additive optional field serialised as `option_root`.

Shared OCC root helper (used as primary or fallback where appropriate):
- Standard 21-char padded OCC (`^[A-Z0-9 ]{6}\d{6}[CP]\d{8}$`): first 6 characters, trimmed, upper-cased.
- Compact OCC (`^(?:O:)?([A-Z][A-Z0-9]{0,5})\d{6}[CP]\d{8}$`, e.g. Polygon `O:SPXW270115C07215000` or unpadded symbols): root group, upper-cased.
- Non-OCC symbols give `None`.

Per-provider precedence:
1. **Schwab (`app/providers/schwab.py`):**
   - `get_option_chain`: `contract["optionRoot"]` (non-empty string, `strip().upper()`), else OCC root of `contract["symbol"]`, else `None`.
   - `get_option_quote` (direct path): `quote.get("optionRoot")` / `entry.get("reference", {}).get("optionRoot")` if present and non-empty, else OCC root of `option_id`, else `None`.
   - `get_option_quote` (fallback path): returned `OptionQuote` already carries `option_root` from `get_option_chain`.
2. **Polygon (`app/providers/polygon.py`):**
   - `get_option_chain` & `get_option_quote`: OCC root parsed from `ticker` (stripping leading `O:`), else `None`.
3. **IBKR TWS (`app/providers/ibkr.py`):**
   - `get_option_chain` (equity & futures) & `get_option_quote`: `contract.tradingClass` (non-empty string, `strip().upper()`), else OCC root of `contract.localSymbol`, else `None`.
4. **IBKR Web (`app/providers/ibkr_web.py`, `app/providers/ibkr_web_contracts.py`):**
   - Futures chains: `terms.trading_class` (trimmed, upper-cased).
   - Equity/ETF chains: `tradingClass` captured from `iserver/secdef/info` alongside the conid; for already-cached conid-only entries (no `tradingClass` stored yet), fall back to the OCC root of the contract `symbol` / `stock_root(root)` so no extra gateway round-trip is required.
   - `get_option_quote`: `tradingClass` if present on contract info, else OCC root of `option_id`, else `None`.

*Alternative considered:* populating `option_root` only for Schwab and leaving other providers `null`. Rejected so consumers get one consistent field across every options provider immediately, without coupling this change to IBKR multi-root contract discovery.

*Alternative considered:* exposing `settlement_type` (`AM`/`PM`) or reusing `trading_class` per contract. Rejected: `settlement_type` is out of scope for v1, and `trading_class` is an IBKR chain-level parameter already part of the futures cache key.

### D3 Fix `SchwabProvider.get_option_quote` for multi-root contracts
When `get_quotes([option_id])` returns no Greeks and falls back to `get_option_chain`:
1. Call `self.get_option_chain(symbol=symbol or parsed_underlying, expiry=parsed_expiry, min_strike=parsed_strike, max_strike=parsed_strike, right=parsed_right, sec_type=sec_type)` so requesting `GET /options/I:SPX/quote/SPXW  270115C07215000` queries `$SPX`, not `$SPXW`.
2. Match the returned contracts by **normalised OCC symbol** (`_normalise_option_symbol(opt.symbol) == _normalise_option_symbol(option_id)`), never by blind `matches[0]` on `(type, strike)`.
3. If no exact symbol match exists, raise `DataNotFoundError("OptionContract", option_id)` instead of returning a contract from a different root (e.g. `SPX` when `SPXW` was requested).

### D4 Schwab duplicate detection
- **Identity:** normalised OCC symbol = `" ".join(symbol.split()).upper()` when `contract.get("symbol")` (or the fallback symbol string) is non-empty. Otherwise the fallback tuple `(option_root, type, expiry, strike)`.
- The parser keeps a `seen` dict/set across **all** date keys and both maps. The first occurrence wins, which is deterministic because Schwab's order is kept and the result is sorted at the end.
- A repeat is logged as `debug` if its price fields (`price`, `bid`, `ask`) are identical, and as `warning` with `event="schwab_option_duplicate"` (symbol, root, strike) if they differ. No metric: low cardinality is not guaranteed, and a log is enough.
- Distinct roots on the same date and strike are **never** duplicates of each other, because their symbols differ (`SPX   270115C07215000` vs. `SPXW  270115C07215000`). If the symbol is missing, `option_root` in the fallback tuple tells them apart. If both the symbol and the root are missing, two contracts with the same strike and right count as duplicates (conservative: today's behaviour, one contract).

### D5 Order and compatibility
Sort key in `SchwabProvider._parse_option_chain`: `(type, strike, option_root or "", symbol)`. For single-root chains, `option_root` and `symbol` are constant per `(type, strike)`, so the order is the same as today's `(type, strike)`. For multi-root chains, the roots come out alphabetically (`SPX` before `SPXW`), next to each other per strike. The `right` filter and the `min_strike`/`max_strike` filter work as before.

### D6 Non-futures CSV export (`GET /options/{symbol}/chain?format=csv`)
Currently (`app/api/routes_options.py:119–124`), only `symbol.sec_type == "future"` flattens `chain.options` into one CSV row per contract; equities/ETFs/indices pass `chain.model_dump()` to `to_csv`, producing a 1-row CSV with a stringified `options` list.

Update the CSV branch so non-futures chains also flatten `chain.options` into one row per contract (`[option.model_dump() for option in chain.options]`, with empty-chain handling returning empty CSV as `to_csv` does today). Every row therefore includes `option_root` as a dedicated CSV column, and multi-root strikes produce one row per contract. Futures chains keep their existing metadata-enriched per-contract rows (now also carrying `option_root` from `option.model_dump()`).

### D7 Cache behaviour and rollout
Single chains are cached through `@cache` (`_encode_once` + `MdhJsonCoder`, `MDHR1` raw bytes) for HTTP and `cached_call` (plain dicts) for MCP. Key format, TTL policy, and the `options_chain` clear scope stay unchanged.
- Newly written entries serialise `option_root` and all contracts automatically (for JSON, CSV, and MCP).
- Index requests use canonical `I:SPX` (or alias `^SPX`), so their HTTP cache key is `mdh:options:chain:I%3ASPX:expiry=2027-01-15&provider=schwab`.
- **Pre-change entries:** `MDHR1` serves cached HTTP response bytes directly without re-running Pydantic validation, and MCP serves cached dicts directly. Pre-change entries therefore remain readable without error, but may omit the `option_root` key (and contain only a single root) until they expire or are cleared.
- **Rollout note:** because `extend_when_market_closed` extends `options:chain` TTL until `next_open` (up to ~65 h over a weekend), operators should clear the `options_chain` scope once on deploy (documented in CHANGELOG). No cache-key versioning is added for a one-time rollout.

## Risks / Trade-offs

- **Clients assume a unique `(type, strike)`:** on multi-root dates Schwab responses now contain several contracts per `(type, strike)`. Mitigation: additive `option_root`, deterministic root sorting, CHANGELOG behaviour note, and checking TradeSensei/VisioTrade before release (task 4.3).
- **Client check (2026-12-18):** VisioTrade's MDH raw option model ignores the additive `option_root`, its chain normalizer retains every record, but `backend/app/utils/quant/gex_reprice.py` indexes options by strike and side and can overwrite an SPX/SPXW pair. A separate VisioTrade migration must make that calculation root-aware before claiming multi-root correctness; user chose to document this follow-up rather than fold client edits into MDH. A search of TradeSensei's default branch found no direct use of MDH `/options/{symbol}/chain` or its CSV shape; its option references are broker transactions, not this chain consumer. Record these findings in the eventual PR/release notes.
- **Non-futures CSV shape change:** changing from a 1-row nested `options` cell to one row per contract is technically a format change for non-futures CSV callers (the old 1-row output was effectively unusable for tabular parsing). Mitigation: check TradeSensei/VisioTrade and note in CHANGELOG.
- **Larger responses for `$SPX`:** up to twice as many contracts on third Fridays and quarter ends. Acceptable, because the data is real and was previously dropped by mistake.
- **Pre-change cache entries until clear/expiry:** mitigated by documenting a one-time `options_chain` cache clear on deploy.
