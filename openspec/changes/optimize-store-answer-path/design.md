## Context

Findings of the acceptance of `optimize-data-latency-observability` (see its `README.md`):

- After raising the pod CPU limit to 1000m, store answers of `prices:history` dropped to p50 81 ms / p95 173 ms in the session of 2026-12-02. Of a store answer, about 60 ms are not attributed to Redis or the DB.
- Local micro-benchmark, 430 daily bars, `ResponseEnvelope[list[PriceBar]]`:

  | step | CPU |
  |---|---:|
  | `json.dumps(jsonable_encoder(envelope))` (FastAPI response path) | 15.1 ms |
  | `MdhJsonCoder.encode(envelope)` (fastapi-cache SET) | 15.1 ms |
  | `envelope.model_dump_json()` | 1.4 ms |

  The outputs differ: `jsonable_encoder` turns `Decimal` into a JSON number, pydantic serialises `Decimal` as a string.
- `volatility:stats`: history store result `tail_sync` on every first request per symbol and day (77/77 on 2026-12-02); LSEG IV history mean 1.29 s. `prices` daily series had no blocking request that day because a load test after the close had synchronised them.
- VisioTrade requests ~80 series per watchlist load with up to 3 concurrent requests.

## Goals / Non-Goals

**Goals:**
- One JSON encoding per answer, ≥ 5× less CPU for large history answers, byte-equivalent semantics for clients.
- No blocking provider call on the first request of a session for daily price and IV series that were used recently.

**Non-Goals:**
- Changing response schemas, cache keys or TTLs.
- Warming intraday series (`1h`, `4h`) or option chains.
- Replacing FastAPI's encoder for routes that are not cached data routes.

## Decisions

### S1 — Encode once, with numbers kept as numbers
- Data routes return the envelope; the `cache` decorator (`app/cache.py`) encodes it once: `body = envelope_type.dump_json(value)` through a module-level `TypeAdapter`, wrapped into a `Response(body, media_type="application/json")`. The same bytes go into Redis (`MdhJsonCoder` already stores `Response` objects as body + headers).
- `Decimal` fields of the price, option and volatility models get a `PlainSerializer(float, when_used="json")` (shared annotated type `JsonNumber`), so pydantic-core emits JSON numbers as `jsonable_encoder` did. `datetime` formatting is checked against today's output (`2026-12-01T14:30:00Z` vs `+00:00`); if it differs, a serializer keeps the current form.
- A contract test compares `json.loads` of the old and the new path for representative answers of every cached data route (history, chain, profile, volatility, earnings). Equality of the parsed JSON is required, not of the bytes (key order and whitespace may differ only if the parsed values are equal).
- Alternative considered: `orjson` with `default=`. Rejected: a new dependency, and pydantic-core already provides a Rust encoder.

### S2 — After-close warm-up of recently used series
- An in-process task, started in the lifespan when `HISTORY_STORE_WARMUP_ENABLED=true`, sleeps until the next `HISTORY_STORE_WARMUP_AT_UTC` (default `22:15`, after the US close and after LSEG has published the IV of the day) on trading days of the market-hours calendar.
- Candidate series: history store series with dataset `prices` interval `1d`/`1w`/`1mo` or dataset `iv` whose `synced_at` (or last request, if a `requested_at` column is added) lies within `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` (default 5).
- Each series runs the existing tail path through `HistorySync` with the series lock, the revalidation semaphore and the provider's request pacer (no new limiter). Failures are logged and counted; the next request falls back to today's blocking behaviour.
- Records `mdh_history_store_reads_total{result="warmup"}` per series, `mdh_history_store_warmup_runs_total{status}` and the run duration.
- Alternative considered: a Kubernetes CronJob calling an admin endpoint. Rejected for now: the job needs the in-process locks and runtime state (`runtime.forming`, `generation`) to stay consistent with requests.
- Alternative considered: treating a missing closed IV point like the forming day (`revalidate` instead of `tail_sync`). Kept as fallback (Open Questions): it answers one closed day late, which changes the IV rank of the session's first requests.

## Risks / Trade-offs

- [Output drift in S1] → contract test per route; Decimal and datetime serializers; release as RC with a VisioTrade smoke test.
- [Cached entries of the old format] → `MdhJsonCoder.decode` already reads both forms (plain JSON and `_mdh_response`); entries expire with their TTL.
- [Warm-up load on providers] → bounded by the lookback, the revalidation semaphore and the pacer; runs once per trading day after the close; Schwab is free, LSEG within the entitlement; no EarningsAPI.
- [Pod restart around the warm-up time] → the job is idempotent; a missed run only restores today's behaviour for the next session.

## Migration Plan

1. Release S1 and S2 as one release candidate; `HISTORY_STORE_WARMUP_ENABLED=true`.
2. Acceptance: one full US session after the first warm-up run; targets in the delta specs.
3. Rollback: `HISTORY_STORE_WARMUP_ENABLED=false`; S1 has no switch, rollback is the previous image.

## Open Questions

- Does LSEG publish the IV of the day reliably by 22:15 UTC? Check `get_implied_volatility_history` for the last point date in the first runs; move the default if not.
- If the warm-up cannot cover IV reliably: should a missing closed IV point be revalidated in the background instead of blocking (see S2 alternative)?
- Is `synced_at` a good enough proxy for "recently requested", or is a `requested_at` column needed (series synchronised only by the warm-up would otherwise stay candidates forever)?
