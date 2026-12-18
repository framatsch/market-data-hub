## 0. Release prerequisites and read-only provider checks

- [ ] 0.1 Complete the **separate** `preserve-schwab-option-roots` change first: verify an anonymized SPX/SPXW same-strike payload live, retain every contract/root in the single-chain parser and cover it with regression tests. Do not fold that fix into this change.
- [ ] 0.2 Schwab live: capture anonymized SPY/SPX expiration-chain hints and roots; verify which series hints unambiguously distinguish standard, weekly/daily, quarterly and month-end; measure 30/60-day native range sizes to select the initial 14-day chunk size.
- [ ] 0.3 IBKR Web live: verify whether `secdef/info` for a sampled strike enumerates *all* month maturities/roots, including daily expiries; if not, design a complete alternative before implementing or shipping a listing. Preserve anonymized fixtures for counterexamples.
- [ ] 0.4 Polygon: probe configured key entitlement to reference contracts and snapshot date/strike filters. If denied, retain mocked capability and 403 tests, and record live Polygon validation as pending without blocking the other providers.

## 1. Models, validation and limits

- [ ] 1.1 Resolve inclusive `from`/`to` and `dte_min`/`dte_max` using today in America/New_York; reject mixed, reversed, negative, past-start, missing-upper-bound and >400-day windows with 422. Test ET midnight transitions. **Do not add an NYSE holiday module in this change**; it has a separate specification.
- [ ] 1.2 Add `ExpirationInfo`, `ExpirationEntry`, `ExpiryChain`, `OptionChainRange` and expiry-scoped success/error results; allow `expiration_type="unknown"` and preserve absent open interest as `null`. Test distinct roots on one date.
- [ ] 1.3 Add and document `OPTION_RANGE_MAX_EXPIRATIONS=40`, `OPTION_RANGE_MAX_DAYS=400`, `OPTION_RANGE_MAX_CONTRACTS=2000` (configurable initial budget), `OPTION_RANGE_CONCURRENCY=4`, `SCHWAB_OPTION_RANGE_CHUNK_DAYS=14` and `CACHE_TTL_OPTION_EXPIRATIONS_SECONDS=3600`. Guard both minimum and maximum strike on `/chains`.
- [ ] 1.4 Implement actual-series classification using only verified provider hints per root; map ambiguous or missing hints to `unknown`. Test SPX/SPXW same date, ambiguous Schwab `W`, and IBKR unknowns. Do not infer series from the weekday, third Friday, NYSE calendar or trading class alone.

## 2. Provider interface and correctness

- [ ] 2.1 Add non-abstract `BaseOptionsProvider.get_option_expirations` (base 501) and bounded generic `get_option_chains` fallback. Permit fallback only when single-chain retrieval preserves all listed roots/contracts; propagate request-level errors, capture expiry-level failures.
- [ ] 2.2 Unit-test complete vs incomplete listing, no matching contracts vs failed snapshots, no expiries, fallback concurrency, deterministic earliest-failure ordering, entitlement propagation and nullable open interest.
- [ ] 2.3 Enforce the 40-entry guard and selected-contract budget of 2,000 across all roots/expiries, before snapshots where possible and otherwise as early as the provider permits; test 422 count/limit rather than silent truncation.

## 3. Provider implementations

- [ ] 3.1 Schwab: expiration listing with verified series hints; native `from_date`/`to_date` range, contract-type and strike filters, root-preserving parser from the prerequisite change, 14-day sequential chunks and one bisection on oversized/5xx responses. Test SPX/SPXW split, missing OI as `null`, genuine empty expiry, failed half and underlying 403.
- [ ] 3.2 Polygon: paginated reference expiration/root listing and paginated snapshot range with date/right/strike filters and OCC-root grouping; fix `next_url` paging for existing single mode without changing its public response. Test multi-page results and 403 with mocked upstream, even if live options entitlement is absent.
- [ ] 3.3 IBKR TWS: complete `reqSecDefOptParams` expiry/root listing and one-connection range path with strike/right filtering before qualification, selected-contract budget and bounded snapshot batches; distinguish no contracts from failed snapshots. Mock all cases and reserve live acceptance for step 7.
- [ ] 3.4 IBKR Web: implement a **verified-complete** month maturity/root listing (do not assume one strike suffices), cache only complete lists, reuse month-level strikes and `secdef/info` rows across expiries through gateway pacer, and respect snapshot budget. Test counterexamples where one sampled strike misses a maturity, dailies, root distinctions, timeouts and 403.
- [ ] 3.5 For all providers: unsupported index namespaces follow existing `option_underlying_sec_types`; futures range and listing return 501 with no upstream call, while single-expiry futures behavior is unchanged.

## 4. Services, HTTP, MCP and CSV

- [ ] 4.1 Add `OptionsService.get_option_chain_range` and `get_option_expirations`: canonical symbol, complete listing, limits, actual series type/unknown, ET DTE, filters, nullable OI and strict differentiation of empty vs missing data.
- [ ] 4.2 Implement `allow_partial=false` by default (any failed expiry fails the request with deterministic earliest expiry/root error), `allow_partial=true` for marked unavailable entries, all-failed as error, and request-level errors always as errors. Test all paths.
- [ ] 4.3 Add `GET /options/{symbol}/chains` (required strikes and window) and `GET /options/{symbol}/expirations` (window, no strike bounds) with distinct OpenAPI response types; leave `/chain` alone. Add JSON/CSV for both; CSV SHALL emit metadata-only rows for empty and unavailable expiry/root entries. Test field and error parity.
- [ ] 4.4 Add MCP `get_option_chains` and `get_option_expirations` using the same service-level validation and data semantics as HTTP, including `allow_partial`, DTE and strike requirements; test MCP/HTTP data parity.
- [ ] 4.5 Add metrics `mdh_option_range_expirations` and `mdh_option_range_expiry_failures_total` and a dashboard panel without symbol/date labels.

## 5. Independent caching

- [ ] 5.1 Add separate `options:chains` and `options:expirations` keys with resolved absolute dates, normalized provider, format, applicable filters and `allow_partial` for range; validate past starts before lookup. Cap both TTLs at next ET midnight, including absolute windows and market-closed extension. Do not touch existing `/chain` cache keys/values.
- [ ] 5.2 Do not read from or write to single-chain keys from a range request, or vice versa. Do not cache failures or `partial=true` results. Test isolation, ET rollover and partial opt-in key partitioning.
- [ ] 5.3 Add runtime `option_expirations_seconds` policy (default 3600, admin API/UI editable, zero disables) with midnight cap.
- [ ] 5.4 Extend admin `options_chain` clear scope to `mdh:options:chain:*`, `mdh:options:chains:*`, and `mdh:options:expirations:*`, across HTTP and MCP with provider filtering; test foreign keys untouched.

## 6. Contract and regression tests

- [ ] 6.1 HTTP: date/DTE validation, required strike bounds, future-only starts, 40 expiry/root and 2,000 selected-contract 422 responses, no expiries, futures 501, index capabilities, fail-closed and opt-in partial, CSV placeholder rows and single-mode compatibility.
- [ ] 6.2 Cross-provider contract fixtures: same complete `(expiry, root)` entries where listed; shared response schema; type may be `unknown` where not verifiable. No provider may drop same-strike distinct contracts or turn missing OI into zero.
- [ ] 6.3 Cache: no cross-population with single-mode keys; range/expiration key isolation, partial not cached, market-closed and ET-midnight TTL, TTL zero, provider-filtered clear scope.
- [ ] 6.4 MCP: same data and error semantics as the new HTTP routes.

## 7. Documentation and live verification

- [ ] 7.1 Regenerate OpenAPI for the two new routes with distinct response models; bump the minor version and add CHANGELOG entry. Update README/API/MCP docs for ET calendar-day DTE, actual-series `unknown`, required strike bounds, contract budget, fail-closed default and opt-in partial.
- [ ] 7.2 Run lint, mypy --strict and full pytest suite; record results.
- [ ] 7.3 Live-check SPY 30–60 DTE with bounded puts on Schwab and **first** on IBKR Web; prove IBKR Web expiry/root enumeration complete, record count, size, latency and expected dates. Do not declare success from a one-strike sample without completeness evidence.
- [ ] 7.4 After IBKR Web live checks, follow **user-supplied operational instructions** to take deployment offline and test the TWS range path against a live socket. Do not substitute mocks for final TWS acceptance or invent shutdown steps.
- [ ] 7.5 If Polygon credentials are unentitled, document 403 and pending Polygon live validation; do not block release of the three live-checked providers. Note that the VisioTrade migration and reusable NYSE-calendar change are separate follow-ups.
