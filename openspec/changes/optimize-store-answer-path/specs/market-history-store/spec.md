## ADDED Requirements

### Requirement: One stored bar per trading date
For a `1d` or `1w` series the store SHALL hold at most one bar per trading date. When a provider returns a bar for a trading date that is already stored with a different start timestamp, the stored bar SHALL be replaced by the returned one in the same write transaction. Existing duplicates SHALL be removed by a migration that keeps the bar with the latest start per series and trading date.

#### Scenario: After-close bar and final bar
- **WHEN** a daily bar of 3 December stamped 2026-12-03T05:00:00Z was stored after the close and the provider returns the bar of 3 December stamped 2026-12-03T06:00:00Z the next day
- **THEN** the store holds only the bar stamped 06:00Z for 3 December and the response contains one bar for that date

#### Scenario: Hourly series unaffected
- **WHEN** an hourly series stores seven bars of one trading date
- **THEN** all seven bars are kept

## MODIFIED Requirements

### Requirement: History store metric
The system SHALL expose the counter `mdh_history_store_reads_total` with the labels `dataset` (`prices` | `iv`) and `result` (`store`, `revalidate`, `tail_sync`, `backfill`, `full_load`, `reload`, `stale`, `fallback_provider`, `bypass`, `warmup`), incremented once per served request and once per series synchronised by the after-close warm-up. `revalidate` counts responses answered from the store while a background tail load was scheduled or already running. `fallback_provider` counts responses built from another provider's series. `bypass` counts requests answered from the provider because the store was disabled or unavailable. `warmup` counts series synchronised by the warm-up job and is not a served request. The metric SHALL NOT carry a symbol or provider label.

#### Scenario: Request answered from the store
- **WHEN** a daily-history request is answered without a provider call
- **THEN** `mdh_history_store_reads_total{dataset="prices",result="store"}` increases by 1

#### Scenario: Revalidated answer
- **WHEN** a daily-history request is answered from the store and a background tail load is scheduled
- **THEN** the counter with `result="revalidate"` increases by 1

#### Scenario: Split detected
- **WHEN** a tail synchronisation triggers a reload of the series
- **THEN** the counter with `result="reload"` increases by 1

#### Scenario: Warm-up
- **WHEN** the after-close warm-up synchronises one IV series
- **THEN** the counter with `dataset="iv",result="warmup"` increases by 1 and no served-request result changes
