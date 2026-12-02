## 1. Prerequisites

- [ ] 1.1 Promote the baseline of `optimize-data-latency-observability` (its task 9.3) and use it as the comparison baseline of this change.
- [ ] 1.2 Benchmark script under `scripts/` (from the acceptance diagnosis): store-only `prices:history` at concurrency 1/10/30 with `Cache-Control: no-cache`, layer times from `Server-Timing`. Record the numbers before the change.

## 2. Single encoding (S1)

- [ ] 2.1 Shared annotated type `JsonNumber` (`Decimal` → JSON number via `PlainSerializer(float, when_used="json")`); apply it to the price, option, volatility and earnings models. Check datetime output against today's format.
- [ ] 2.2 Contract test: representative answers of `prices:history`, `options:chain`, `companies:profile`, `volatility:stats`, `volatility:history`, `earnings:next` give equal `json.loads` output with `json.dumps(jsonable_encoder(x))` and the new path.
- [ ] 2.3 `cache` decorator: encode the envelope once (module-level `TypeAdapter`), return a `Response` with the bytes and store the same bytes in Redis; keep reading old entries in `MdhJsonCoder.decode`.
- [ ] 2.4 Tests: one encoding per miss (spy on the encoder), cache hit returns stored bytes without re-encoding, old-format entry still served.
- [ ] 2.5 Micro-benchmark in the test suite or `scripts/`: 430 bars encode in < 3 ms on the reference machine.

## 3. After-close warm-up (S2)

- [ ] 3.1 Settings `HISTORY_STORE_WARMUP_ENABLED`, `HISTORY_STORE_WARMUP_AT_UTC`, `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` (`app/config.py`, `.env.example`, `doc/deployment.md`).
- [ ] 3.2 Decide "recently requested": `requested_at` column on series (updated at most once per day per series, inside an existing write) or another source; migration if a column is added.
- [ ] 3.3 `app/store/warmup.py`: scheduler loop (next trading day at the configured time, market-hours calendar), candidate query, per-series tail sync through `HistorySync` with the series lock and the revalidation semaphore.
- [ ] 3.4 Lifespan start/stop in `app/main.py`; cancellation on shutdown.
- [ ] 3.5 Metrics `mdh_history_store_warmup_*` with explicit zeros, `result="warmup"` in `mdh_history_store_reads_total`, one summary log line per run.
- [ ] 3.6 Tests (fake clock, fake providers): runs only on trading days, respects lookback, one failure → `partial`, first request after a warm-up is not `tail_sync`, warm-up does not mark series as requested.
- [ ] 3.7 Add the warm-up metrics to `doc/observability/mdh-dashboard.json` (row D) and `doc/perf/queries.yaml`.

## 4. Release and acceptance

- [ ] 4.1 Quality gates (`ruff`, `mypy --strict`, `pytest`, `skills/lint_check.py --all`), CHANGELOG, release candidate.
- [ ] 4.2 After the first warm-up run: check the LSEG IV last point date (open question in design) and the warm-up metrics.
- [ ] 4.3 One full US session after the first warm-up: `volatility:stats` `postgres+provider` share on first requests ≈ 0, store answer CPU per request halved (benchmark of 1.2), no regression in the `mdh-perf-review` report.
