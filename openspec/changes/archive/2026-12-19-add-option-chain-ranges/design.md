## Context

`GET /options/{symbol}/chain` serves one expiry through `OptionsService`, the provider registry and `BaseOptionsProvider.get_option_chain`. Its response and cache keys must remain unchanged. Schwab supports upstream date windows; Polygon supports snapshot date filters and paging; TWS exposes expiries through `reqSecDefOptParams`; IBKR Web exposes months through `secdef/search` and contract maturities through strike-scoped `secdef/info`. The separate `preserve-schwab-option-roots` change must first establish that same-strike alternate roots are not lost: the current Schwab single-chain parser reads only `contracts[0]`.

## Goals / Non-Goals

**Goals:** complete, bounded current option-chain ranges and expiration listings for Schwab, IBKR Web, TWS and Polygon; actual series labels when verifiable; fail-closed data quality; independent cache and MCP parity.

**Non-goals:** futures options in range/listing mode; historical chains; strike windows relative to spot; date-based guesses about an option's actual series; changing the single-chain API or cross-populating its cache; building a general NYSE holiday calendar (separate change).

## Decisions

### D1 Separate routes and response models

`GET /options/{symbol}/chains` always returns `ResponseEnvelope[OptionChainRange]`; `/chain` remains single-expiry `ResponseEnvelope[OptionChain]` with its existing defaults and cache. `GET /options/{symbol}/expirations` returns `ResponseEnvelope[list[ExpirationEntry]]`. This avoids a union response for generated clients. JSON and CSV are available for both new routes; `/chains` CSV has one row per contract, plus a metadata-only row when an entry has no contracts, including `status` and `error.code` for an opted-in failed entry. Existing `/chain` CSV is unchanged.

### D2 Future-only window resolution

- Inclusive `from`/`to` ISO dates or inclusive non-negative `dte_min`/`dte_max` calendar-day offsets from **today in America/New_York**. Styles cannot be mixed. `from` defaults to today, `dte_min` to zero; `to` or `dte_max` is required. `dte` in each entry is `(expiry - today_ET).days`.
- Reject with 422: a start before today_ET, inverted dates/DTE, negative DTE or a window wider than `OPTION_RANGE_MAX_DAYS` (default 400). Both routes use the same validation, before cache lookup. Resolve DTE offsets to absolute dates before forming cache keys.
- `/chains` additionally requires both `min_strike` and `max_strike` with `min_strike <= max_strike`. `/expirations` has no strike filters. The old `/chain` accepts the same calls it did before this change.

### D3 Provider interface and completeness

`BaseOptionsProvider` adds non-abstract `get_option_expirations(symbol, start, end, *, sec_type)` and `get_option_chains(symbol, start, end, min_strike, max_strike, right, market_data_type, *, sec_type)`. The default expiration method raises `CapabilityNotSupportedError`; each of the four existing options providers overrides it. The default chains method lists expiries and calls single-expiry chains with a semaphore (`OPTION_RANGE_CONCURRENCY`, default 4), but **may only be used when the underlying single-chain method preserves every listed option root and contract**. Otherwise the provider must override it; no lossy fallback is acceptable. Provider results retain either an `OptionChain` plus listing info or an expiry-scoped `AppError`; request-level errors propagate.

An incomplete listing is an error, never an empty success. The service distinguishes no listed expiry, listed expiry with no contracts *matching the filters*, and a provider failure to resolve or snapshot contracts that should be available. The first two are successful; the third is not. Lack of open-interest data remains `null`, including in range mode. A provider-reported zero stays zero.

Provider-specific strategies:

| Provider | Expiration source | Range-chain strategy |
|---|---|---|
| Schwab | `get_option_expiration_chain`, filtered by dates and roots | Native `from_date`/`to_date` in sequential chunks (default 14 days), bisect an oversized/5xx chunk once. Use the root-preserving parser from the **separate prerequisite change**; do not silently discard same-strike contracts. |
| Polygon | Paged `/v3/reference/options/contracts`, deduplicate `(date, OCC root)` | Paged `/v3/snapshot/options/{u}` with date, right and strike filters; fix single-chain `next_url` paging without changing its public contract. |
| IBKR TWS | `reqSecDefOptParams` for all dates and trading classes on one connection | Qualify and snapshot filtered contracts in bounded batches on that same connection, once per range. |
| IBKR Web | `secdef/search` months, verified complete maturity and root enumeration from `secdef/info` | Reuse strikes and contract lookups per month under the gateway pacer and snapshot budget; failure for one expiry is not a successful empty chain. |

For IBKR Web, **one strike per month is a hypothesis, not a completeness guarantee**: `secdef/info` is strike-scoped and one strike might not occur in every maturity or root. Validate against representative live month-wide contracts (including daily maturities) before choosing an algorithm. If complete enumeration cannot be verified or implemented, return an upstream/capability error rather than 200 with a partial list. Cache only verified-complete maturity lists.

**Live counterexample (2026-12-18):** `tests/fixtures/ibkrweb/option_maturity_strike_counterexample.json` records read-only SPY gateway results without credentials or account data. January's `secdef/strikes` lists 383 call and 383 put strikes: `secdef/info` at strike 50 reports only Jan 15, whereas 550/600/625 report Jan 8/15/22/29. December's strike 150 reports only Dec 18, while strike 600 reports ten dates including daily Dec 21–24 and Dec 28–31. One strike is decisively incomplete. **Complete alternative:** for each month, request `secdef/strikes`, take the union of every call and put strike, request `secdef/info` for every strike through the gateway pacer (both rights, every trading class), validate each response, and union `(maturityDate, tradingClass)` with contract identities. Fail the entire listing if any strike lookup fails or its coverage cannot be validated; only then cache the completed month result for at most 3600 seconds. A full strike sweep is expensive (~383 lookups for the sampled month), so share it between listing and range calls and pace it; do not silently cap the listing or use a sampled subset.

### D4 Group by expiry and actual option root

Entries are keyed and sorted by `(expiry, option_root)`. For example, SPX and SPXW on the same date are two entries even when strikes coincide. Use Schwab's contract `optionRoot`, IBKR's verified `tradingClass` and Polygon's OCC root where available. `option_root = null` is permitted when a provider genuinely lacks root metadata **and** the result is known not to merge distinct roots. If that cannot be established, fail rather than merge unknowingly. The separate Schwab prerequisite verifies the actual upstream payload and root-preserving behavior before the range release.

### D5 Actual-series classification

`expiration_type` is `daily | weekly | monthly | quarterly | end_of_month | unknown` and refers to the **listed series**, not the position of its expiration date. Map only unambiguous, validated provider metadata (for example a verified Schwab standard/quarterly/end-of-month code). A generic Schwab `W`, an IBKR trading class or a third-Friday date **alone** may not suffice to distinguish series; use `unknown` when ambiguous. Never classify an SPXW contract as monthly merely because it shares a third Friday with SPX. Reconcile metadata per root, not just per date. Different providers share the same response schema; they may report `unknown` at different rates. IBKR ranges may ship with many `unknown` values if dates, roots and contracts are complete. No new holiday module is needed for calendar-day DTE.

### D6 Filters and budgets

`right` (`call | put`, default both), `min_strike` and `max_strike` apply to every expiry and root, pushed upstream when possible and enforced again before output/cache. A listed expiry with zero *matching* contracts remains `status: ok, options: []`. Guard the window at `OPTION_RANGE_MAX_EXPIRATIONS` (default 40) **expiry/root entries**, returning 422 with count and limit. Also guard selected contracts across all entries after right/strike selection at a configurable `OPTION_RANGE_MAX_CONTRACTS` (initial default 2,000). Reject with 422 and count/limit rather than truncating; check before snapshots wherever possible, or as early as the provider permits. `/expirations` has neither entry-count nor contract budget, but retains the 400-day window guard.

### D7 Error and partial-result policy

The default `allow_partial=false` is **fail closed**: if any expiry fails, fail the whole range request with a deterministic error from the earliest failed `(expiry, option_root)`. `allow_partial=true` returns successful entries alongside `status: unavailable`, `error: {code, message}`, `options: []` for failed entries and `partial: true`. If all entries fail, return an error even with opt-in. Entitlement denial for the underlying (403), unavailable connection, no configured provider (503), unsupported instrument (501), or incomplete expiration enumeration is a **request-level** error, never a partial 200. No listed expiries is 200 with `expirations: []`. Futures `F:<ROOT>` return 501 in the new routes for every provider while single-expiry futures calls remain unchanged.

### D8 Independent caching

- Range key `mdh:options:chains:{SYMBOL}:{params}` and expiration key `mdh:options:expirations:{SYMBOL}:{params}` use resolved absolute `from`/`to`, normalized provider, applicable filters, `format` and **`allow_partial` for range keys**. `dte_*` values are not in keys. Use existing option-chain TTL for range results; `option_expirations_seconds` (default 3600, runtime/admin configurable, zero disables) for lists. Both retain market-closed TTL behavior but **cap TTL at the next America/New_York midnight**, even for absolute windows, so cached `dte` cannot become stale. Window validation precedes cache lookup.
- Cross-mode isolation is **permanent** across HTTP JSON, HTTP CSV, and MCP (`channel=mcp`): do not read from, write through to, or derive across `mdh:options:chain:*`, `mdh:options:chains:*`, and `mdh:options:expirations:*`, and do not add a shared domain-level option-chain cache. Do not cache `partial=true` responses; default failures are not cached either. Healthy complete responses are cached only under their own keys. Admin `options_chain` clear scope includes all three prefixes, for HTTP and MCP. Provider-internal non-quote identity caches (such as `mdh:ibkrweb:optmaturities:*`, keyed by `conid` with `trading_class`) are outside response-cache isolation.
- **Why no cross-mode reuse:** Schwab already fetches 14-day windows natively with ample upstream headroom, while partial single→range assembly would cost *more* upstream calls than native chunks and lacks listing completeness / ET-midnight TTL semantics. In the reverse direction (range→`/chain`), HTTP entries are pre-encoded `MDHR1` bytes (`_encode_once`), strike/right windows rarely align across consumer patterns, and reusing range entries would change `/chain` hit-vs-miss behavior on providers whose single-chain semantics differ. Cross-mode reuse should only be reconsidered in a separate OpenSpec change if all three triggers hold: (1) options upstream calls become a real bottleneck, (2) production telemetry shows meaningful cross-mode key/window overlap, and (3) single-chain and range semantics are aligned for the target provider first.
- **Existing `/chain` caveats deliberately left unchanged** (to preserve backwards compatibility for existing consumers): `/chain` without `expiry` uses server-local `date.today()` with an expiry-less cache key; Polygon `/chain` still maps missing `open_interest` to `0`; IBKR Web `/chain` can return/cache HTTP 200 with partially denied empty rows; IBKR TWS/Web `/chain` resolves one trading class per strike.

### D9 Models, observability and release checks

`ExpirationEntry` contains `expiry`, `dte`, `expiration_type`, `option_root`. `ExpiryChain` carries all `OptionChain` fields plus those fields, `status` and optional `{code, message}` error. `OptionChainRange` carries `mode: "range"`, canonical `underlying_symbol`, `provider`, resolved `from`/`to`, `partial` and `expirations`. Counters/histograms `mdh_option_range_expirations` and `mdh_option_range_expiry_failures_total` have provider and error-code labels only, not symbol/date. HTTP and MCP use the same service validation and result data.

Before release, verify Schwab root preservation and range calls live, prove IBKR Web expiration-list completeness and range calls live, then take the deployment offline and test TWS following **operator-provided instructions**. TWS mock tests alone are insufficient for final live acceptance. Implement Polygon with paginated mocked contract/entitlement tests; if the configured key lacks option access, return 403 and record live Polygon validation as pending without blocking the other providers' release. Deploy MDH before the separate VisioTrade client migration.

## Remaining external checks

1. Capture anonymized Schwab SPY/SPX payloads to verify type hints, same-strike roots and response size. The separate root-preservation fix must precede range release.
2. Verify whether IBKR Web maturity enumeration can prove completeness across roots, strikes, rights and daily expiries; replace the single-strike probe if needed.
3. Obtain operator instructions for taking deployment offline and live-testing TWS after IBKR Web checks.
4. Obtain an entitled Polygon key later for live validation; missing entitlement does not block the rest of the release.

**Polygon read-only check (2026-12-18):** the configured key on the existing MDH deployment returned HTTP 403 `PROVIDER_NOT_ENTITLED` for a bounded SPY single-chain snapshot (`tests/fixtures/polygon/option_range_entitlement_probe.json`). Direct live reference pagination and range filter verification remain pending an entitled key; mocked reference/snapshot paging, selected-contract budget and 403 tests cover the adapter now. This does not block the other providers.
