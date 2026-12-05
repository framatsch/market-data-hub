## Why

The acceptance of `optimize-data-latency-observability` (1.10.0-rc.1, 2026-12-01/02) left two costs on the hot path that the CPU-limit fix did not remove:

1. **Serialisation.** Every JSON answer of a cached data route is encoded twice with FastAPI's pure-Python `jsonable_encoder`: once for the HTTP response and once more in `MdhJsonCoder.encode` for the Redis SET. For one `prices:history` answer with 430 daily bars this is 2 × 15 ms CPU (local benchmark) against 2 × 1.4 ms with pydantic-core. At a 1-core limit this is about half the CPU of a store answer and caps throughput in VisioTrade bursts.
2. **First request of the day.** `volatility:stats` blocked on LSEG in 77 of 77 first requests of 2026-12-02 (history store result `tail_sync`, LSEG `get_implied_volatility_history` mean 1.29 s, request p95 4.4 s), because yesterday's closed IV point was not yet stored. Daily price series did not block that day only because a diagnosis load after the close (22:00 UTC) had synchronised all 88 series by chance.

## What Changes

- Encode each JSON data answer once with pydantic-core and reuse the bytes for the HTTP body and the Redis entry. The parsed JSON stays equal: `Decimal` values remain JSON strings, timestamps keep `Z`, field names and `meta` unchanged; only whitespace is more compact.
- Add an after-close warm-up job: after the US close (configurable New York time, after LSEG publishes the day's IV), synchronise the tail of every daily price series and IV series that was requested within the last `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` days (default 10), through the request pacer, bounded like background revalidations. The first request of the next session then finds every closed bar and is a store answer (`revalidate`).
- New metrics for the job (series warmed, incomplete, failures, duration) and a `result="warmup"` value in the history store reads.

## Capabilities

### New Capabilities
- `response-serialization`: single encoding of JSON data answers shared by the HTTP response and the response cache, with an output contract (parsed JSON equal to the previous HTTP body of every cached route).
- `history-store-warmup`: scheduled after-close synchronisation of recently requested daily price and IV series.

### Modified Capabilities
- `market-history-store`: the history store metric gains the result `warmup`; recently requested series are kept complete up to the last close by the warm-up job.

## Impact

- Code: `app/cache.py` (`MdhJsonCoder`, `cache` decorator), `app/response_meta.py` (`envelope`), data routes returning envelopes, `app/store/sync.py` and a new `app/store/warmup.py`, lifespan in `app/main.py`, `app/config.py`, `app/observability/metrics.py`.
- Settings: `HISTORY_STORE_WARMUP_ENABLED`, `HISTORY_STORE_WARMUP_AT_ET` (replaces `HISTORY_STORE_WARMUP_AT_UTC` of 1.10.0), `HISTORY_STORE_WARMUP_LOOKBACK_DAYS`.
- Providers: extra Schwab and LSEG calls once per day per recently used series, after the close (free for Schwab; LSEG within the existing entitlement). No EarningsAPI calls.
- Clients: no API change (VisioTrade, TradeSensei). Cached entries written before the release stay readable.
- Acceptance: measured with the `mdh-perf-review` skill against the baseline promoted by `optimize-data-latency-observability`.
