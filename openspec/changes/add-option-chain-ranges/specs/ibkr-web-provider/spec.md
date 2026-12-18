## ADDED Requirements

### Requirement: Complete option expirations over the IBKR Web API
`ibkrweb` SHALL list every maturity and option root in the requested stock/ETF window. It MAY start with `secdef/search` option months and reuse cached `secdef/strikes` and `secdef/info` rows, but a `secdef/info` lookup for **one** sampled strike is NOT by itself proof that every maturity/root in that month was found. Before shipping, a live check SHALL establish a complete listing strategy across daily expiries, roots, strikes and rights; if completeness cannot be assured, the provider SHALL fail the request rather than return 200 with a possibly incomplete list. Cache only verified-complete month results (for example `mdh:ibkrweb:optmaturities:*`, TTL at most 3600 seconds). All gateway calls SHALL use the existing pacer. Unverifiable series types SHALL be `unknown` rather than date-derived.

#### Scenario: One strike misses a daily maturity
- **WHEN** a month contains a maturity not present in the `secdef/info` results for the first sampled strike
- **THEN** the discovery process uses another verified-complete approach or fails; it SHALL NOT return the incomplete sampled list as success

#### Scenario: Verified cached month
- **WHEN** a complete maturity/root list has been cached for a month and its TTL is still valid
- **THEN** the provider MAY reuse it without another gateway maturity lookup

### Requirement: Option-chain ranges over the IBKR Web API
`ibkrweb` SHALL reuse month-level strikes and conid lookup rows across requested expiries and rights, respecting the existing pacer and snapshot stream budget. It SHALL not silently treat an expected but failed lookup/snapshot as an empty chain. Expiry-scoped errors SHALL be returned to the service for its fail-closed/opt-in partial policy; an underlying entitlement denial SHALL fail the entire request with 403.

#### Scenario: Shared month lookups
- **WHEN** four expiries in one month share a filtered strike/right selection
- **THEN** previously fetched `secdef/info` rows are reused where valid, avoiding redundant lookups for the same strike/right/month

#### Scenario: Missing expected snapshot
- **WHEN** one expiry's listed contracts cannot be snapshotted
- **THEN** it is an expiry-level failure, not `status: ok, options: []`
