# Acceptance log: optimize-store-answer-path

## Benchmark before the change (task 1.2)

`scripts/store_bench.py --symbols AMD,NVDA,MSFT,AAPL,ADI,META,AMZN --end 2026-12-03 --days 620 --rounds 4`
against `1.10.0-rc.2` (pod CPU limit 1000m), 2026-12-04 10:47 UTC (pre-market), port-forward.
Store answers only (`X-Data-Source: postgres`), ~98 kB per answer (~430 bars incl. duplicates of S3).

| concurrency | n | client p50 ms | client p95 ms | server total p50 ms | db mean ms | redis-write mean ms | unattributed mean ms |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 28 | 74.3 | 120.6 | 43.6 | 15.2 | 0.5 | 31.6 |
| 10 | 28 | 388.3 | 565.6 | 332.5 | 71.4 | 33.1 | 183.3 |
| 30 | 28 | 424.7 | 662.3 | 291.0 | 95.1 | 46.3 | 181.2 |

"Unattributed" is the server time outside Redis and DB spans, mostly JSON encoding
(twice `jsonable_encoder`) and the event loop. Re-run the same command after the
release (task 5.3, goal: unattributed time at concurrency 1 roughly halved).

## Findings before implementation

- The current API already returns `Decimal` as JSON strings and timestamps with `Z`
  (live check on 1.10.0-rc.2); the planned `JsonNumber` serializer was dropped (design S1).
- Design review 2026-12-05 (grill-me): S1 contract test extended to the previous HTTP body of all 12 cached routes (no difference); warm-up result `incomplete`, lookback 10 days and `HISTORY_STORE_WARMUP_AT_ET` decided for 1.10.1; provisional after-close bar accepted (design S2). 1.10.0 went out as stable without RC; the first warm-up run is Mon 2026-12-07.
- 211 duplicate daily bars in 86 Schwab series (New York vs Chicago midnight stamps),
  fixed by S3 before the warm-up starts writing after the close every day.
