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
