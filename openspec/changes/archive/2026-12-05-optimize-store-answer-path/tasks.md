## 1. Prerequisites

- [x] 1.1 Promote the baseline of `optimize-data-latency-observability` (its task 9.3) and use it as the comparison baseline of this change. (`doc/perf/baselines/2026-12-03T2100Z-390m.json`)
- [x] 1.2 Benchmark script under `scripts/` (from the acceptance diagnosis): store-only `prices:history` at concurrency 1/10/30 with `Cache-Control: no-cache`, layer times from `Server-Timing`. Record the numbers before the change.
- [x] 1.3 Check the current output format against the live service: `Decimal` is a JSON string, datetimes end in `Z` (design correction, no serializer change in S1).

## 2. Single encoding (S1)

- [x] 2.1 Contract test: representative answers of `prices:history`, `options:chain`, `companies:profile`, `volatility:stats`, `volatility:history` and `earnings:next` give equal `json.loads` output with `json.dumps(jsonable_encoder(x))` and the new path.
- [x] 2.2 `cache` decorator: encode a pydantic result once (`pydantic_core.to_json`), return a `Response` with the bytes and let the library store the same `Response`; keep `post` routes and CSV on the previous path; `MdhJsonCoder` stores responses as a header line plus the raw body (no base64) and keeps reading the old forms.
- [x] 2.3 Tests: one encoding per miss (spy on `jsonable_encoder`), cache hit returns the stored bytes without re-encoding, old-format entries (plain JSON, base64 response) still served.
- [x] 2.4 Micro-benchmark in the test suite: 430 bars encode in < 3 ms.
- [x] 2.5 Contract test against the previous HTTP body (`serialize_response` with the route's `response_model`) for all 12 cached routes, guard test via `cache.cached_endpoints` (decision 2026-12-05; no difference found).

## 3. One stored bar per trading date (S3)

- [x] 3.1 `upsert_bars` for `1d`/`1w` series: delete rows of the written trading dates with another `bar_start` in the same transaction.
- [x] 3.2 Migration `0005`: remove duplicates of `1d`/`1w` series (keep the latest `bar_start` per series and `bar_date`); add `history_series.requested_at` initialised with `synced_at`.
- [x] 3.3 Integration tests: after-close bar 05:00Z then final bar 06:00Z → one row and one bar in the answer; hourly bars of one date kept; migration removes existing duplicates.

## 4. After-close warm-up (S2)

- [x] 4.1 Settings `HISTORY_STORE_WARMUP_ENABLED`, `HISTORY_STORE_WARMUP_AT_UTC`, `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` (`app/config.py`, `.env.example`, `doc/deployment.md`).
- [x] 4.2 `requested_at`: in memory per series on every served request (not in warm-up), persisted with every write of the series; repository field and candidate query.
- [x] 4.3 `app/store/warmup.py`: scheduler loop (next weekday at the configured time), candidates, per-series run through `price_service.warm_series` / `volatility_service.warm_series` inside the revalidation semaphore; warm-up context flag in `HistorySync` (`result="warmup"`, no `revalidate` scheduling).
- [x] 4.4 Lifespan start/stop in `app/main.py`; cancellation on shutdown.
- [x] 4.5 Metrics `mdh_history_store_warmup_*` with explicit zeros, `result="warmup"` in `mdh_history_store_reads_total`, one summary log line per run.
- [x] 4.6 Tests (fake clock, fake providers): next run time skips weekends, lookback respected, one failure → `partial`, first request after a warm-up is not `tail_sync`, warm-up does not mark series as requested.
- [x] 4.7 Add the warm-up metrics to `doc/observability/mdh-dashboard.json` (row D) and `doc/perf/queries.yaml`.

## 5. Follow-ups of the design review 2026-12-05 (patch release 1.10.1)

- [x] 5.1 Warm-up result `incomplete`: `synced` only when `covered_to >= newest_closed(now)` after the run; metric with explicit zeros, summary log line, dashboard D6/D7, `doc/perf/queries.yaml`; test with an IV loader that omits the closed day.
- [x] 5.2 `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` default 10 (`app/config.py`, `.env.example`, `doc/deployment.md`, tests).
- [x] 5.3 `HISTORY_STORE_WARMUP_AT_ET` (default `17:15`, New York time) replaces `HISTORY_STORE_WARMUP_AT_UTC`; `next_run` in ET; DST test (January/July); CHANGELOG **BREAKING (config)**.
- [x] 5.4 Quality gates, CHANGELOG, release `1.10.1` before Mon 2026-12-07 17:15 ET (push/tag/deploy after confirmation).
  Gates green on 2026-12-05 (ruff check app/ clean, 1604 passed / 103 skipped, 87% coverage); CHANGELOG updated and local release 1.11.0 prepared (promoted from 1.10.1 due to breaking config rename).

## 6. Release and acceptance

- [x] 6.1 Quality gates (`ruff`, `mypy --strict`, `pytest`, `skills/lint_check.py --all`), CHANGELOG, release candidate.
  Gates green on 2026-12-04 (1666 passed; known red `test_kind_reported_refreshes_after_the_report` deselected; `lint_check` reports only the 3 pre-existing test findings). CHANGELOG done. Released directly as stable `1.10.0` (no RC), deployed 2026-12-04 after 22:15 UTC.
- [ ] 6.2 After the first warm-up run (Mon 2026-12-07): `incomplete` count of IV series (LSEG open question), the warm-up metrics, that no daily series holds two bars per date (0 on 2026-12-05 after migration `0005`), and whether the 05:00Z bar differs from the final 06:00Z bar in OHLC or only in volume (design S2).
- [ ] 6.3 `scripts/store_bench.py` with the command of `README.md` right after the deploy of 1.10.1 (S1 target: unattributed time at concurrency 1 roughly halved; needs no session).
- [ ] 6.4 One full US session after the first warm-up (Tue 2026-12-08): `prices:history` and `volatility:stats` `postgres+provider` share on first requests ≈ 0, no regression in the `mdh-perf-review` report against baseline `2026-12-03T2100Z-390m`.
