## ADDED Requirements

### Requirement: After-close warm-up of recently used series
When `HISTORY_STORE_WARMUP_ENABLED` is true (default), the system SHALL, once per weekday at `HISTORY_STORE_WARMUP_AT_UTC` (default `22:15`), synchronise the tail of every history store series of dataset `prices` with interval `1d`, `1w` or `1mo` and of dataset `iv` that was requested within the last `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` days (default 5). The synchronisation SHALL use the same tail logic, series lock and provider request pacer as requests, and SHALL run no more than `HISTORY_STORE_REVALIDATE_CONCURRENCY` series at the same time, shared with background revalidations. A series counts as requested when a request for it was served (time kept in memory and persisted in `history_series.requested_at` with the next write of the series). Series synchronised only by the warm-up SHALL NOT count as requested. US market holidays count as weekdays, as in the session model of `response-caching`.

#### Scenario: First request of the next session
- **WHEN** a daily `SPY` price series and the `SPY` IV series were requested yesterday and the warm-up ran after yesterday's close
- **THEN** the first request of today's session for each series is answered from the store (`revalidate` or `store`) without a blocking provider call

#### Scenario: Series not used recently
- **WHEN** a series was last requested 8 days ago with the default lookback
- **THEN** the warm-up does not call the provider for it

#### Scenario: Weekend
- **WHEN** the scheduled time falls on a Saturday or Sunday
- **THEN** the warm-up does not run

#### Scenario: Series kept warm only by the warm-up
- **WHEN** a series was last requested 6 days ago and was synchronised by the warm-up every day since
- **THEN** it is no longer a candidate with the default lookback

#### Scenario: Provider failure
- **WHEN** the provider fails for one series during the warm-up
- **THEN** the failure is logged and counted, the other series are still synchronised, and the next request for the failed series behaves as without warm-up

### Requirement: Warm-up observability
The system SHALL expose `mdh_history_store_warmup_runs_total{status}` (`ok`, `partial`, `failed`), `mdh_history_store_warmup_series_total{dataset,result}` (`synced`, `failed`, `skipped`) and the run duration `mdh_history_store_warmup_duration_seconds`, with explicit zero series from startup, and SHALL log one summary line per run.

#### Scenario: Run with one failure
- **WHEN** a run synchronises 87 price series and fails for 1
- **THEN** `mdh_history_store_warmup_series_total{dataset="prices",result="synced"}` increases by 87, `result="failed"` by 1, and `mdh_history_store_warmup_runs_total{status="partial"}` by 1
