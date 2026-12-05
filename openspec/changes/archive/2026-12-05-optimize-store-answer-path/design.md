## Context

Findings of the acceptance of `optimize-data-latency-observability` (see its `README.md`):

- After raising the pod CPU limit to 1000m, store answers of `prices:history` dropped to p50 81 ms / p95 173 ms in the session of 2026-12-02. Of a store answer, about 60 ms are not attributed to Redis or the DB.
- Local micro-benchmark, 430 daily bars, `ResponseEnvelope[list[PriceBar]]`:

  | step | CPU |
  |---|---:|
  | `json.dumps(jsonable_encoder(envelope))` (FastAPI response path) | 15.1 ms |
  | `MdhJsonCoder.encode(envelope)` (fastapi-cache SET) | 15.1 ms |
  | `envelope.model_dump_json()` | 1.4 ms |

  Correction (2026-12-04, before implementation): the outputs do **not** differ. With pydantic 2 `jsonable_encoder` calls `model_dump(mode="json")` first, so `Decimal` is already a JSON **string** today (`"close":"716.7"` in the live answer of 1.10.0-rc.2) and datetimes end in `Z`. The 13 ms difference is the pure-Python walk over the dumped dict, not a different format.
- Live store of 2026-12-04: 211 trading dates in 86 Schwab daily series hold **two** bars, one stamped New York midnight (05:00Z, written by a load shortly after the close, lower volume) and one stamped Chicago midnight (06:00Z, the final bar Schwab returns from the next day on). `upsert_bars` resolves conflicts on `(series_id, bar_start)`, so both rows stay; clients receive two candles for the day and derived weekly/monthly bars count the volume twice. Every affected date had a load after the close; an after-close warm-up would add one duplicate per series and day.
- `volatility:stats`: history store result `tail_sync` on every first request per symbol and day (77/77 on 2026-12-02); LSEG IV history mean 1.29 s. `prices` daily series had no blocking request that day because a load test after the close had synchronised them.
- VisioTrade requests ~80 series per watchlist load with up to 3 concurrent requests.

## Goals / Non-Goals

**Goals:**
- One JSON encoding per answer, ≥ 5× less CPU for large history answers, byte-equivalent semantics for clients.
- No blocking provider call on the first request of a session for daily price and IV series that were used recently.
- One stored bar per trading date for daily and weekly series, whatever time of day the provider stamps it with.

**Non-Goals:**
- Changing response schemas, cache keys or TTLs.
- Warming intraday series (`1h`, `4h`) or option chains.
- Replacing FastAPI's encoder for routes that are not cached data routes.

## Decisions

### S1 — Encode once, output unchanged
- The `cache` decorator (`app/cache.py`) wraps the route function: a JSON result (a pydantic model, e.g. the `ResponseEnvelope`) is encoded once with `pydantic_core.to_json` into a `Response(body, media_type="application/json")`. The library stores this `Response` (`MdhJsonCoder` keeps body and headers), so the same bytes go into Redis, and a hit returns the stored bytes without decoding the envelope. `Response` results (CSV) and routes with a `post` hook (they reorder the cached list per request) keep today's path.
- No serializer changes: pydantic's JSON mode is what `jsonable_encoder` already produces (Decimal as string, datetime with `Z`, `EnvelopeMeta` without `None` fields). Only whitespace differs (compact separators).
- A contract test compares `json.loads` of the previous HTTP body and of the new path for a representative answer of **every** route wrapped by `cache` (12 routes). The previous body is produced the way FastAPI did it: `serialize_response` against the route's declared `response_model` (validation and filtering by the declared type), `jsonable_encoder` for routes without one. A guard test fails when a cached route has no contract case (`cache.cached_endpoints`).
- Decided 2026-12-05: returning a `Response` skips FastAPI's `response_model` step. A probe against `serialize_response` showed no difference for any cached route (earnings routes pass extra fields via `EnvelopeMeta(**meta)` with `extra="allow"`, which both paths preserve identically), so the encoder does not need the declared type. Fallback if a future case differs: encode with a per-route `TypeAdapter(response_model)`.
- Alternative considered: a `JsonNumber` serializer for `Decimal`. Rejected: it would change the API (strings become numbers); the earlier assumption that the old encoder emitted numbers was wrong.
- Alternative considered: `orjson` with `default=`. Rejected: a new dependency, and pydantic-core already provides a Rust encoder.

### S2 — After-close warm-up of recently used series
- An in-process task, started in the lifespan when `HISTORY_STORE_WARMUP_ENABLED=true`, sleeps until the next `HISTORY_STORE_WARMUP_AT_ET` (New York time, default `17:15`, after the US close and after LSEG has published the IV of the day) on weekdays. Decided 2026-12-05: New York time instead of the `HISTORY_STORE_WARMUP_AT_UTC` of 1.10.0, so the distance to the close does not move by one hour with daylight saving time (22:15 UTC was 17:15 ET in winter, 18:15 ET in summer). The UTC setting is removed without alias (no deployment sets it). US holidays count as weekdays, as everywhere in `app/market_hours.py`; a run on a holiday finds no new bar and costs one provider call per series.
- "Recently requested" is a new column `history_series.requested_at`. A request sets `runtime.requested_at` in memory (no extra transaction); every write of the series that runs anyway (request tail sync, backfill, background revalidation, reload, warm-up) persists the in-memory value. The warm-up never sets `runtime.requested_at`, so series synchronised only by the warm-up drop out after the lookback. Candidates: series of dataset `prices` with interval `1d`/`1w`/`1mo` and of dataset `iv` whose `requested_at` (stored, or in memory for this process) lies within `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` calendar days (default 10). Decided 2026-12-05: 10 instead of 5; 5 calendar days covered only about three trading days across a weekend, so symbols checked once a week were cold again. Extra cost is one provider call per series and evening. The migration initialises `requested_at` with `synced_at`.
- Each candidate runs through the services' store path (`price_service.warm_series`, `volatility_service.warm_series`) with the range `covered_to … now`, inside the revalidation semaphore, so the series lock, the plan, the tail logic and the provider pacer are the request's. A context flag marks the run as warm-up: the history store records `result="warmup"` instead of the request result when a provider step ran, and a `revalidate` plan is not scheduled (the forming period is not stored anyway).
- A series counts as `synced` only when its coverage reaches the newest closed period after the run (`covered_to >= newest_closed(now)`). A provider step that did not deliver it (typically LSEG has not published the day's IV yet) counts as `incomplete`: the next request would still block. Decided 2026-12-05, so the first runs answer the LSEG open question from the warm-up metrics instead of the next day's `postgres+provider` share. A retry run for incomplete series is deferred until the first runs show whether it is needed.
- Accepted 2026-12-05: at 17:15 ET Schwab returns the daily bar stamped New York midnight (05:00Z), whose volume is lower than the final bar stamped Chicago midnight (06:00Z) from the next day on. Requests before the next session's first revalidation (pre-market, evening) see this bar. The first revalidation in the session, or the next warm-up, rewrites it through the overlap (it is the newest stored bar, so no reload) and S3 removes the 05:00Z row. Without the warm-up the first request would block and load the same bar. The acceptance checks whether only the volume differs or also OHLC; if OHLC differs, the warm-up time moves later.
- Records `mdh_history_store_warmup_runs_total{status}`, `mdh_history_store_warmup_series_total{dataset,result}` (`synced`, `incomplete`, `failed`, `skipped`), `mdh_history_store_warmup_duration_seconds` and one summary log line per run (including the number of incomplete series).
- Alternative considered: a Kubernetes CronJob calling an admin endpoint. Rejected for now: the job needs the in-process locks and runtime state (`runtime.forming`, `generation`) to stay consistent with requests.
- Alternative considered: updating `requested_at` on every store answer. Rejected: a store answer takes one read transaction and no write (D7 of `optimize-data-latency-observability`).
- Alternative considered: treating a missing closed IV point like the forming day (`revalidate` instead of `tail_sync`). Kept as fallback (Open Questions): it answers one closed day late, which changes the IV rank of the session's first requests.

### S3 — One stored bar per trading date
- For `1d` and `1w` series, `upsert_bars` first deletes rows of the same series whose `bar_date` is among the written bars but whose `bar_start` differs, then upserts. Same write transaction, one extra statement, no extra transaction. The provider's latest stamp wins.
- Migration `0005` removes the existing duplicates of `1d`/`1w` series, keeping the row with the latest `bar_start` per `(series_id, bar_date)` (the final bar; the after-close variant is stamped earlier, New York midnight before Chicago midnight), and adds `history_series.requested_at`.
- Not chosen: a unique index on `(series_id, bar_date)`. Hourly series share the table and hold many bars per date; a partial index would need the interval in `price_bars`.

## Risks / Trade-offs

- [Output drift in S1] → contract test per route; release as RC with a VisioTrade smoke test.
- [S3 deletes the wrong variant] → the provider's newest answer always wins in the write path; the migration keeps the later stamp, and the next tail sync rewrites the overlap bars from the provider anyway.
- [Cached entries of the old format] → `MdhJsonCoder.decode` already reads both forms (plain JSON and `_mdh_response`); entries expire with their TTL.
- [Warm-up load on providers] → bounded by the lookback, the revalidation semaphore and the pacer; runs once per trading day after the close; Schwab is free, LSEG within the entitlement; no EarningsAPI.
- [Pod restart around the warm-up time] → the job is idempotent; a missed run only restores today's behaviour for the next session.

## Migration Plan

1. Release S1, S2 and S3 as one release candidate; `HISTORY_STORE_WARMUP_ENABLED=true`. Migration `0005` runs at startup.
   Deviation: S1–S3 went out directly in the stable `1.10.0` (2026-12-04, deployed after 22:15 UTC, so the first warm-up run is Mon 2026-12-07). The decisions of 2026-12-05 (`incomplete`, lookback 10, `…_AT_ET`, contract test over all cached routes) follow as patch release `1.10.1` before that run.
2. Acceptance: one full US session after the first warm-up run; targets in the delta specs.
3. Rollback: `HISTORY_STORE_WARMUP_ENABLED=false`; S1 has no switch, rollback is the previous image.

## Open Questions

- Does LSEG publish the IV of the day reliably by 17:15 ET? Answered by `mdh_history_store_warmup_series_total{dataset="iv",result="incomplete"}` of the first runs; move the default if not.
- If the warm-up cannot cover IV reliably: a retry run for incomplete series, a later warm-up time, or revalidating a missing closed IV point in the background instead of blocking (see S2 alternative)? Decided after the first runs.
- Does the 05:00Z bar differ from the final 06:00Z bar only in volume, or also in OHLC? Checked after the first run (task 5.2).
- Decided: `requested_at` column (S2), not `synced_at`.
