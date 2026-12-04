# provider-request-pacing Specification

## Purpose
Client-side request pacing for providers with rate limits (Schwab): per-second and per-minute slots with a bounded wait, rejection as `rate_limited`, and the metrics that separate pacer rejections from upstream HTTP 429.
## Requirements
### Requirement: Bounded wait for a rate-limit slot
A provider with a client-side request pacer SHALL, when no slot is free, wait for the next free slot up to a configured maximum wait instead of failing immediately. The Schwab provider SHALL use a pacer with a per-second limit `SCHWAB_RATE_LIMIT_PER_SEC` (default 5), an optional per-minute limit `SCHWAB_RATE_LIMIT_PER_MIN` (default 0 = off; Schwab accepted 174 calls per minute without HTTP 429, while a 110/min window rejected 306 calls of two bursts on 2026-12-01) and a maximum wait `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS` (default 2.0; 0 restores immediate rejection). Waiting callers SHALL be served in arrival order. The wait SHALL be part of the provider call duration.

#### Scenario: Burst above the per-second limit
- **WHEN** 8 Schwab history requests arrive within 100 ms
- **THEN** 5 are sent immediately, 3 are sent about 1 s later, and none fails

#### Scenario: Budget exhausted
- **WHEN** the next free slot is more than 2.0 s away
- **THEN** the call fails with a rate-limited provider error without contacting Schwab

### Requirement: Rate-limited classification
A rejection by the pacer and an upstream HTTP 429 SHALL raise a rate-limited provider error that keeps the client-facing error code of a provider timeout and counts as transient for store fallbacks. Such calls SHALL be observed in `mdh_provider_request_duration_seconds` with `status="rate_limited"` and their real duration, and SHALL increase `mdh_provider_rate_limits_total{provider}` by 1.

#### Scenario: Upstream 429
- **WHEN** Schwab answers a chain request with HTTP 429 after 180 ms
- **THEN** the call is observed with `status="rate_limited"` at about 0.18 s and `mdh_provider_rate_limits_total{provider="schwab"}` increases by 1

#### Scenario: Stored data on rate limit
- **WHEN** a daily-history tail sync is rate-limited and the store covers the request
- **THEN** the stored bars are returned marked stale, as for a timeout

### Requirement: Upstream attempt counting for metered providers
Every HTTP request that a provider sends to its upstream API on behalf of a data request SHALL increase `mdh_provider_upstream_requests_total{provider}`, for at least `schwab`, `lseg`, `ibkr`, `ibkrweb`, `earningsapi`, `financialdatasets` and `alphavantage`. Retries SHALL count as separate attempts; requests rejected by the pacer SHALL NOT count.

#### Scenario: Schwab chain
- **WHEN** one Schwab option-chain call sends one upstream request
- **THEN** `mdh_provider_upstream_requests_total{provider="schwab"}` increases by 1

