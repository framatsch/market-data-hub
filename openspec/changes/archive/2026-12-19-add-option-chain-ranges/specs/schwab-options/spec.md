## ADDED Requirements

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
