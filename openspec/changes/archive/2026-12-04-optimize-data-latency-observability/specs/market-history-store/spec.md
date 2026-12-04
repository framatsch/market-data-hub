## MODIFIED Requirements

### Requirement: Throttled tail synchronisation
The tail of a series is due when `covered_to` lies before the newest closed bar period of its interval, or when the request includes a period that is not closed. A due tail SHALL be loaded from the provider only when the last attempt for the series, successful or failed, is older than `HISTORY_STORE_RESYNC_SECONDS`; otherwise the request SHALL be answered from the store. A request carrying `Cache-Control: no-cache` SHALL ignore this interval. Concurrent requests for the same series SHALL share one provider call.

When `HISTORY_STORE_REVALIDATE_IN_BACKGROUND` is true (default) and the tail is due **only** because the request includes the not-yet-closed period of a `prices` series with interval `1d`, `1w` or `1mo` or of an `iv` series — that is, `covered_to` is not before the newest closed period, no backfill is needed and the request does not carry `Cache-Control: no-cache` — the request SHALL be answered immediately from the store together with the last known forming item of the series, and the tail SHALL be loaded in a background task if the resync interval allows and no background load for the series is running. Such a response SHALL report the data source `postgres` and the history store result `revalidate`. A failure of the background load SHALL be recorded like a failed tail synchronisation and SHALL NOT affect the response that scheduled it. The background load SHALL NOT hold the series lock while it waits for the provider, so other requests for the series keep being answered from the store; its result SHALL be discarded when a request synchronised the series in the meantime. At most `HISTORY_STORE_REVALIDATE_CONCURRENCY` (default 2) background loads SHALL run at the same time per process; further loads SHALL wait in MDH, not in a provider's request pacer.

#### Scenario: Two requests within the interval
- **WHEN** two requests for the same daily series with different `start` dates arrive 60 seconds apart during the session with the default interval of 300 seconds
- **THEN** the provider is called once

#### Scenario: Forced refresh
- **WHEN** a request carries `Cache-Control: no-cache` 60 seconds after a synchronisation
- **THEN** the tail is loaded from the provider again before the response

#### Scenario: Parallel requests
- **WHEN** ten requests for the same series arrive at the same time and the tail is due because a closed bar is missing
- **THEN** the provider is called once and all ten receive the same bars

#### Scenario: Revalidate during the session
- **WHEN** a daily `SPY` series is covered up to yesterday's close and a request at 15:00 UTC includes today, 20 minutes after the last synchronisation
- **THEN** the response is built from the store plus the last known forming bar without waiting for the provider, carries `X-Data-Source: postgres`, and one background tail load starts

#### Scenario: Missing closed bar still blocks
- **WHEN** the first request of a trading day arrives for a daily series covered only up to the day before yesterday
- **THEN** the tail is loaded before the response as before

#### Scenario: Intraday series unchanged
- **WHEN** a `1h` series request includes the forming hour and the tail is due
- **THEN** the tail is loaded before the response

#### Scenario: Request during a running background load
- **WHEN** a background tail load of a daily series waits for the provider and another request for the series arrives
- **THEN** that request is answered from the store without waiting for the provider

#### Scenario: Burst of revalidations
- **WHEN** 80 daily series are requested within a few seconds during the session and each schedules a background load
- **THEN** at most 2 of these loads call the provider at the same time, and foreground provider calls (for example option chains) are not rejected by the request pacer because of them

#### Scenario: Background failure
- **WHEN** the background tail load fails with a provider timeout
- **THEN** `sync_failed_at` is set and the next request inside the resync interval is answered from the store marked stale

### Requirement: History store metric
The system SHALL expose the counter `mdh_history_store_reads_total` with the labels `dataset` (`prices` | `iv`) and `result` (`store`, `revalidate`, `tail_sync`, `backfill`, `full_load`, `reload`, `stale`, `fallback_provider`, `bypass`), incremented once per served request. `revalidate` counts responses answered from the store while a background tail load was scheduled or already running. `fallback_provider` counts responses built from another provider's series. `bypass` counts requests answered from the provider because the store was disabled or unavailable. The metric SHALL NOT carry a symbol or provider label.

#### Scenario: Request answered from the store
- **WHEN** a daily-history request is answered without a provider call
- **THEN** `mdh_history_store_reads_total{dataset="prices",result="store"}` increases by 1

#### Scenario: Revalidated answer
- **WHEN** a daily-history request is answered from the store and a background tail load is scheduled
- **THEN** the counter with `result="revalidate"` increases by 1

#### Scenario: Split detected
- **WHEN** a tail synchronisation triggers a reload of the series
- **THEN** the counter with `result="reload"` increases by 1

## ADDED Requirements

### Requirement: Store transactions per request
A history request whose plan needs no provider step (store answer or revalidate) SHALL use exactly one read transaction and no write transaction when its series exists. A series SHALL be created (write) only when it does not exist yet. After a provider step, the coverage of the series SHALL be taken from the values written in that step instead of being re-read in a separate transaction.

#### Scenario: Store hit
- **WHEN** a daily-history request is answered from an existing series
- **THEN** `mdh_db_operation_duration_seconds_count` increases by 1 with `operation="read"` and not at all with `operation="write"`

#### Scenario: New series
- **WHEN** the first request for a symbol arrives
- **THEN** one write transaction creates the series and stores the full load
