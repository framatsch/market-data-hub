# history-store-warmup Specification

## Purpose
Scheduled after-close synchronisation of recently requested daily, weekly and monthly price series and daily IV series, with Prometheus observability and summary logging.

## Requirements
### Requirement: After-close warm-up of recently used series
When `HISTORY_STORE_WARMUP_ENABLED` is true (default), the system SHALL, once per weekday at `HISTORY_STORE_WARMUP_AT_ET` (New York time, default `17:15`), synchronise the tail of every history store series of dataset `prices` with interval `1d`, `1w` or `1mo` and of dataset `iv` that was requested within the last `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` calendar days (default 10). The synchronisation SHALL use the same tail logic, series lock and provider request pacer as requests, and SHALL run no more than `HISTORY_STORE_REVALIDATE_CONCURRENCY` series at the same time, shared with background revalidations. A series counts as requested when a request for it was served (time kept in memory and persisted in `history_series.requested_at` with the next write of the series). Series synchronised only by the warm-up SHALL NOT count as requested. US market holidays count as weekdays, as in the session model of `response-caching`.

#### Scenario: First request of the next session
- **WHEN** a daily `SPY` price series and the `SPY` IV series were requested yesterday and the warm-up ran after yesterday's close
- **THEN** the first request of today's session for each series is answered from the store (`revalidate` or `store`) without a blocking provider call

#### Scenario: Series not used recently
- **WHEN** a series was last requested 15 days ago with the default lookback
- **THEN** the warm-up does not call the provider for it

#### Scenario: Weekend
- **WHEN** the scheduled time falls on a Saturday or Sunday
- **THEN** the warm-up does not run

#### Scenario: Daylight saving time
- **WHEN** the default `17:15` applies in January and in July
- **THEN** the warm-up runs at 22:15 UTC in January and at 21:15 UTC in July

#### Scenario: Newest closed point not yet published
- **WHEN** the warm-up loads the tail of an IV series and the provider does not return the point of the day that just closed
- **THEN** the series counts as `incomplete`, not as `synced`

#### Scenario: Series kept warm only by the warm-up
- **WHEN** a series was last requested 11 days ago and was synchronised by the warm-up every day since
- **THEN** it is no longer a candidate with the default lookback

#### Scenario: Provider failure
- **WHEN** the provider fails for one series during the warm-up
- **THEN** the failure is logged and counted, the other series are still synchronised, and the next request for the failed series behaves as without warm-up

### Requirement: Warm-up observability
The system SHALL expose `mdh_history_store_warmup_runs_total{status}` (`ok`, `partial`, `failed`), `mdh_history_store_warmup_series_total{dataset,result}` (`synced`, `incomplete`, `failed`, `skipped`) and the run duration `mdh_history_store_warmup_duration_seconds`, with explicit zero series from startup, and SHALL log one summary line per run. A series SHALL count as `synced` only when its stored coverage reaches the newest closed period after the run; a series whose provider step succeeded without that period SHALL count as `incomplete`. `incomplete` series SHALL NOT change the run status.

#### Scenario: Run with one failure
- **WHEN** a run synchronises 87 price series and fails for 1
- **THEN** `mdh_history_store_warmup_series_total{dataset="prices",result="synced"}` increases by 87, `result="failed"` by 1, and `mdh_history_store_warmup_runs_total{status="partial"}` by 1
