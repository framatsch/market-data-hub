## Gates

The change has two gates. A release does not wait for the acceptance gate: the acceptance needs real traffic and the real scrape/Loki/Grafana setup, which exist only after a deploy.

- **Release gate** — tasks 0–7 (code, tests, dashboard JSON, changelog, quality gates). Everything is checked before the release candidate is tagged. The rollback switches stay available: `HISTORY_STORE_REVALIDATE_IN_BACKGROUND=false`, `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS=0`, and the previous dashboard JSON from git.
- **Acceptance gate** — tasks marked *(acceptance)* (1.5, 3.9, 4.9) and sections 8 and 9. They run against the deployed release candidate. The change is archived (`/opsx-archive`) only after task 9.3, which is when the delta specs are merged into `openspec/specs/`.

Release plan: releases A, B and C ship together as one release candidate (for example `1.10.0-rc.1`, tagged and built by CI), deployed **before the US session** so that the first full session after the deploy is the measurement window of task 9. One deploy means one deploy marker: set `deploy_markers.labels` and `deploy_markers.buckets` to its time. If the candidate fails the acceptance, fix forward in a new candidate (a new marker restarts the 9.1 window), or use the rollback switches.

## 0. Prerequisites

- [x] 0.1 Datasource UIDs resolved (VictoriaMetrics `P4169E866C3094E38`, Loki `P8E80F9AEF21F6940`; transfer them to `doc/perf/queries.yaml` in 0.2). Four baseline queries re-run through Grafana (datasource proxy, same token as Grafana MCP) at `time=2026-11-30T18:05:44Z` match `baseline/2026-11-30T1805Z-victoriametrics-24h.json` exactly, so the Grafana path and the port-forward path read the same data.
- [x] 0.2 Create `doc/perf/queries.yaml` from `baseline/collect_baseline.py` (ids as in `baseline.md`, plus `count` partners, `min_samples` and `deploy_markers`). Convert the 2026-11-30 baseline into `doc/perf/baselines/2026-11-30T1805Z-24h.json` and `…-7d.json`, and write `CURRENT`.

## 1. Release A — audit log delivery (S2)

- [x] 1.1 `app/observability/audit.py`: bind structlog to a line-buffered stream on `os.dup(1)`, created once in `setup_structlog()` and kept module-global. Do not use `PrintLoggerFactory(file=sys.stdout)`.
- [x] 1.2 Test: emit `audit_log.info("request_completed", …)` while another thread holds `redirect_stdout(StringIO())`. Assert that the line reaches fd 1 (`capfd`) and is absent from the StringIO. Also assert delivery after `sys.stdout` was replaced permanently.
- [x] 1.3 `app/providers/lseg.py`: add a `threading.Lock` with double-checked `needs_refresh` around session creation in `_get_session` (`:321-344`). Hold the lock during `_open_session` (`:469-486`).
- [x] 1.4 Test: three threads call `_get_session` concurrently with a fake `rd.session`. Exactly one `_create_session` runs, and all three get the same session object.
- [x] 1.5 *(acceptance)* Deploy, then check Loki: `sum(count_over_time({namespace="market-data-hub",container="app"} | json | event="request_completed" [1h]))` > 0 after the next VisioTrade burst. The ratio to `sum(increase(mdh_data_requests_total[1h]))` should be ≥ 0.95. (2026-12-01: 874 lines vs 601 data requests; same-population ratio 633/633, see README.)

## 2. Release A — route label, explicit zeros and HTTP groups (S1, S7, S9)

- [x] 2.0 `app/observability/metrics.py`: rename the label `endpoint` → `route` in `_DATA_LABELS`, `_LAYER_LABELS`, `CONCURRENT_MISSES`, `REQUEST_COUNT` and `REQUEST_DURATION` (values unchanged). Update all tests and fixtures that assert `endpoint=`. The log field `endpoint` stays.

- [x] 2.1 `app/observability/metrics.py`: pre-initialise `PROVIDER_RATE_LIMITS`, `UPSTREAM_REQUESTS` (all providers except `none`) and `CONCURRENT_MISSES` (all data route keys).
- [x] 2.2 Extend `ENDPOINTS` with `volatility`, `earnings`, `market-status`, and `ObservabilityMiddleware._classify_endpoint` with `/volatility`, `/earnings`, `/market-status`.
- [x] 2.3 Tests: `/metrics` right after app creation contains the zero series. `GET /volatility/AAPL/stats` and `GET /earnings/next` are counted under their groups. No exported sample has a label `endpoint|job|instance|namespace|pod|service|container`.

## 3. Dashboard `doc/observability/mdh-dashboard.json` (S1, S12, D9)

Ships with release A. Rolling it out to Grafana (overwriting the deployed dashboard with this file) is a deployment step outside this change.

- [x] 3.1 Replace `endpoint` with `route` in every Prometheus query and grouping. Rename the variable `endpoint` → `route` (`label_values(mdh_data_requests_total, route)`, `allValue: ".*"`). In Row F, filter the log field with `endpoint=~"$route"`.
- [x] 3.2 Row A: replace A1 by a range count, add a peak-1m stat and an A8 rate-limit stat, widen A6/A7 to width 4 with full titles, and add `n` to A5.
- [x] 3.3 Row B: remove B4 and add a latency heatmap (`increase` per `$__interval` by `le`). B3/B5 stay as they are.
- [x] 3.4 Row C:
  - C1–C3: quantiles from `increase(…[$__interval])`, min interval 5m, points style.
  - C4: add an `n` column, validity overrides (p95 n<50, p99 n<200) and per-source thresholds as field overrides.
  - C5: replace with the route × source percentile table including `n`.
- [x] 3.5 Row D: D2 adds `mdh_db_pool_wait_seconds` p95 (shows "No data" until release B, which is acceptable for that series only).
- [x] 3.6 Row E:
  - Status colours for `success`, `not_found`, `timeout`, `rate_limited`, `error`.
  - E2/A6/E3 error ratio uses `status=~"error|timeout|rate_limited"`.
  - E3 gets `rate_limited` and `n` columns.
  - E6 uses bars and shows all providers.
- [x] 3.7 Row F:
  - Set the `$loki_selector` default to `{namespace="market-data-hub", container="app"}`.
  - Insert `| __error__=""` after `| json`.
  - Check each of F1–F6 against live data. Remove any panel whose fields are not emitted. (Fields checked against the emitting code: all emitted, no panel removed; the live check is part of 3.9.)
- [x] 3.8 Add a test (`tests/test_dashboard_json.py`):
  - The file is valid JSON with uid `mdh-data-sources` and the variables `DS_PROMETHEUS`, `DS_LOKI`, `route`.
  - No Prometheus query references the label `endpoint` or `exported_endpoint`.
  - Every panel with a catalogue id uses the catalogue query (variables replaced by `.*`).
  - Panel ids and grid positions are unique and do not overlap.
- [x] 3.9 *(acceptance)* After the dashboard has been rolled out, run every panel query for the last 24 h via Grafana MCP `get_dashboard_panel_queries` and `query_prometheus`/`query_loki_logs`, run every panel query for the last 24 h. Every non-row panel must return ≥ 1 series or an explicit 0. Record the result in the change README. (36/36 non-row panels with data or explicit 0, via port-forward because the Grafana MCP token returned 401; deployed ConfigMap is byte-identical to the repository JSON. See README.)
- [x] 3.10 Deploy markers from metrics (added during acceptance): annotation query "MDH deploys" on `kube_pod_container_info` (first appearance per `image_spec`), because Grafana stores annotations in an `emptyDir` SQLite database and loses them on restart. Test in `tests/test_dashboard_json.py`.

## 4. Release B — pacing, status semantics, buckets, pool (S3, S5, S6, S8)

- [x] 4.1 `app/providers/request_budget.py`: add a `RequestPacer` (per-second and per-minute token buckets, FIFO waiters, `max_wait`) with unit tests. Use fake time, and cover burst, exhaustion and `max_wait=0`.
- [x] 4.2 `app/utils/errors.py`: add `ProviderRateLimitedError(ProviderTimeoutError)` with an unchanged error code. `app/providers/schwab.py`: replace `_check_rate_limit` (`:404-426`) with the pacer, and raise `ProviderRateLimitedError` on pacer exhaustion and on HTTP 429 (`:658-659`, `:742-743`). Increment `PROVIDER_RATE_LIMITS` in both cases.
- [x] 4.3 `app/config.py`: add `SCHWAB_RATE_LIMIT_PER_MIN=110` and `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS=2.0`, `STORE_POOL_SIZE=10` and `STORE_POOL_MAX_OVERFLOW=10`. Document them in `.env.example`. Add the new Schwab settings to the provider admin config if `rate_limit_per_sec` is surfaced there.
- [x] 4.4 `app/observability/metrics.py`: map `ProviderRateLimitedError` to `rate_limited` before the timeout branch (`:203-208`). Replace `DATA_BUCKETS` with the 23 boundaries of design D5. Add `mdh_db_pool_wait_seconds`.
- [x] 4.5 `app/store/engine.py`: build the engine with the pool settings (`:152-153`). Split `session_scope` (`:119-126`): observe `mdh_db_pool_wait_seconds` until the connection is acquired (`await session.connection()`), then start `span("db", operation)`.
- [x] 4.6 Count upstream attempts in Schwab (one per HTTP call in the client wrapper), LSEG (one per SDK data request) and IBKR (one per request in the `ib_async` wrapper). Tests per provider with mocks.
- [x] 4.7 Tests:
  - A pacer rejection after waiting is observed as `rate_limited` with its real duration.
  - A 429 increments `mdh_provider_rate_limits_total{provider="schwab"}`.
  - A real `asyncio.wait_for` timeout is still `timeout`.
  - The bucket list equals the spec.
  - Pool wait is excluded from the DB duration.
- [x] 4.8 Recompute the cardinality budget with the new bucket count (D5, archived D9 method) and record it in `design.md`. It must stay below 5,000 series in total.
- [x] 4.9 *(acceptance)* After deploy, add `deploy_markers.buckets` and create a Grafana annotation tagged `mdh-deploy`. (Markers set to 2026-12-01T06:23:16Z. Annotation id 1 on dashboard `mdh-data-sources`, tags `mdh-deploy`, `1.10.0-rc.1`, created after the service account got the Admin role.)

## 5. Release C — revalidate and store round trips (S4, D3, D7)

- [x] 5.1 Verify the D5 premise: check whether `prometheus_client` (version in `uv.lock`) can expose native histograms to this scrape setup and whether VictoriaMetrics single stores them. Record the answer in design Open Questions. Classic buckets stay either way.
- [x] 5.2 `app/store/sync.py` `plan()`: return a `revalidate` marker under the D3 conditions. Add pure unit tests for these cases:
  - daily series in session with complete closed bars → revalidate;
  - missing closed bar → `tail_sync`;
  - `1h` series → `tail_sync`;
  - `force` → `tail_sync`;
  - backfill needed → backfill + `tail_sync`;
  - `iv` → revalidate.
- [x] 5.3 `HistorySync._serve_locked`:
  - Answer from the store plus `runtime.forming` for the revalidate outcome.
  - Schedule `_tail` as a background task when the throttle allows and `runtime.refreshing` is idle.
  - Reset the request telemetry and structlog contextvars in the task, and pass the route key for metrics.
  - Record result `revalidate`.
  - Set `store_outcome="hit"`.
- [x] 5.4 Background task lifecycle: keep a module-level task set, log and record exceptions (`sync_failed_at`, `runtime.last_error`), and cancel the tasks in the lifespan shutdown (`app/main.py`). Add the `HISTORY_STORE_REVALIDATE_IN_BACKGROUND` setting (default `true`).
- [x] 5.5 Transaction consolidation:
  - Read the series and its bars in one read transaction when no provider step is due.
  - Call `get_or_create_series` (write) only when `get_series` returns `None`.
  - After `_run_step`/`_tail`, build the updated `Series` from the written fields instead of re-reading (`sync.py:358-359`).
  - Write and read the tail sync in one write transaction where possible. (Not done: `_tail` reads the newest stored bars before the provider call and writes after it. Merging them would hold a transaction open across the provider round trip. The blocking tail path now takes read + write + final read; the revalidate path is the 1-transaction case.)
- [x] 5.6 Tests:
  - Store hit → exactly 1 read transaction and 0 writes.
  - Revalidate → response before the provider mock resolves, and exactly one provider call for ten concurrent requests.
  - A background failure marks the next request stale.
  - Shutdown cancels pending tasks.
  - The existing `market-history-store` scenarios stay green.
- [x] 5.7 Update `HISTORY_STORE_RESYNC_SECONDS` documentation (`.env.example`, README) with the revalidate semantics and the freshness contract (≤ 300 s plus one provider round trip).

## 6. Package 3 — performance review skill

- [x] 6.1 `scripts/perf_collect.py`: port-forward fallback collector, derived from `baseline/collect_baseline.py`. It reads `doc/perf/queries.yaml` and writes the baseline format (including `samples`, `effective_window_start`, `access_path`).
- [x] 6.2 `scripts/perf_compare.py <baseline.json> <candidate.json> [--targets]`:
  - Compute deltas, validity (`min_samples`, `bucket_edge`) and `new`/`gone`.
  - Implement the four check classes of D10 and the acceptance-target table of `data-performance-baseline`.
  - Output JSON and German Markdown.
  - Unit tests with the 2026-11-30 baseline as fixture: n=2 → insufficient, deploy-marker window → artefact, a 20 %/50 ms regression → flagged.
- [x] 6.3 `.opencode/skills/mdh-perf-review/SKILL.md`:
  - Front matter.
  - Parameters (`window`, `baseline`, `promote`).
  - The step list: resolve datasources, then collect via Grafana MCP (24 h and 7 d), write `doc/perf/runs/`, compare, run the checks, report, and promote only with confirmation.
  - The 401 handling and the port-forward fallback.
  - The `exported_endpoint` fallback rule.
  - A worked example from this baseline.
- [x] 6.4 Create the symlink `.claude/skills/mdh-perf-review → ../../.opencode/skills/mdh-perf-review`. Check that both Claude Code and OpenCode list the skill. (Symlink resolves to the same SKILL.md; listing in a fresh session of each tool is checked after the next start.)
- [x] 6.5 Dry run: execute the skill against the current baseline with `window=24h`. Expected flags: Row F artefact (until release A), Schwab timeouts, `insufficient` quantiles for n<50 rows. Check the report against `baseline.md`.

## 7. Quality gates per release

- [x] 7.1 `uv run ruff check app/`, `python skills/lint_check.py --all`, `uv run mypy --strict app/`, `uv run pytest --maxfail=1 --disable-warnings`. Everything must be green before each release.
- [x] 7.2 Update the CHANGELOG (done, under `[Unreleased]`). The version bump per release (`skills/bump_version.py` commits, tags and pushes) is left to the release step. Mark the label rename `endpoint` → `route`, `status="timeout"` → `rate_limited` and the bucket change as BREAKING (metrics).
- [x] 7.3 Note on the VisioTrade side (memory: it reads `X-FastAPI-Cache`/`Server-Timing`): `X-Data-Source` shifts from `postgres+provider` to `postgres` for revalidated series. No client change is needed.

## 8. Post-deploy verification (via Grafana MCP) — acceptance gate

- [x] 8.1 Metrics:
  - `count by (route) (mdh_data_requests_total)` → route keys, and no new series with `exported_endpoint`.
  - `sum by (status) (increase(mdh_provider_request_duration_seconds_count{provider="schwab"}[24h]))` contains no `timeout` from pacer rejections.
  - `histogram_quantile` results are no longer equal to old bucket edges.
  - `mdh_db_pool_wait_seconds_count` > 0.
- [x] 8.2 Logs:
  - `sum(count_over_time({namespace="market-data-hub",container="app"} | json | event="request_completed" [24h]))` within ±5 % of data requests plus failures.
  - F5 query returns rows for `total_ms >= 500`.
- [x] 8.3 `history_store_reads{result="revalidate"}` > 0 during the session, and `tail_sync` mostly from the first request per series and day. (Session 2026-12-01: revalidate 62. `prices:history` 1d: provider involvement on 58 of 83 first requests per series, but on only 10 of 107 repeats. Those 10 are explained: 6 backfills with a longer `start`, and 4 first successful syncs after a pacer-induced `stale` at 14:31. See README.)
- [x] 8.4 Grafana MCP `get_dashboard_summary` (uid `mdh-data-sources`) shows the panel set of `doc/observability/mdh-dashboard.json`, so the rolled-out dashboard matches the repository version. (2026-12-01 via Grafana API with the MCP service-account token, because the running MCP server still held the revoked token: provisioned dashboard, loaded 16:23:13Z, JSON identical to the repository apart from id/version.)

## 10. Release candidate 1.10.0-rc.2 — fixes from the acceptance of rc.1

- [x] 10.1 Bound background revalidations: `HISTORY_STORE_REVALIDATE_CONCURRENCY` (default 2, `.env.example`), per-process semaphore in `HistorySync`, acquired before any provider call of `_revalidate` (design D3 amendment).
- [x] 10.2 Do not hold the series lock during the background provider call: split `_tail` into `_tail_load`/`_tail_apply`; discard the background result when `runtime.generation` changed (a blocking request step ran meanwhile).
- [x] 10.3 Integration tests: a request during a running background load answers without waiting; two background loads with concurrency 1 never overlap; a background result is discarded after a forced tail sync. All three fail on the rc.1 code (the last one deadlocks there).
- [x] 10.4 Release `1.10.0-rc.2` (`skills/bump_version.py`), deploy via k3s-deploy before a US session; the session after the deploy is the window of task 9.1.

## 9. Before/after acceptance — acceptance gate

- [x] 9.1 After ≥ 1 full US trading session past release C (no deploy markers inside the window; since task 10: past `1.10.0-rc.2`, window bounded to the session 14:30–21:00 UTC), run `mdh-perf-review` with `window=24h` (and `7d` once 7 clean days exist).
- [x] 9.2 Evaluate the acceptance targets of `specs/data-performance-baseline/spec.md` (summary):

  | Target | Baseline | Goal |
  |---|---:|---:|
  | `prices:history` share `postgres+provider` | 91.9 % | ≤ 15 % |
  | `prices:history` mean | (pp 1.06 s) | ≤ 0.35 s |
  | `postgres+provider` p95 / p99 | 2.43 / 4.99 s | ≤ 2.0 / 4.0 s |
  | `postgres` p95 | 0.60 s | ≤ 0.30 s |
  | store transactions per store answer | 4.4 | ≤ 2.0 |
  | Schwab `timeout`+`rate_limited` at ≥ 6 req/s peak | 12 | 0 |
  | provider error ratio (A6) | 2.45 % | ≤ 1 % |
  | non-row panels with data | 28/34 (F1–F6 empty, E6 429 missing) | 34/34 |
  | Loki `request_completed` / data requests | 0 / 833 | ±5 % |

  Evaluated for the session 2026-12-03 (README, "Acceptance review"): FAIL for the `postgres+provider` share and p95, store transactions per answer and the hit ratios of `companies:profile`/`volatility:stats`; causes documented, decision open.

- [x] 9.3 Promote the candidate baseline only after PASS (or documented, accepted `insufficient` rows) and with user confirmation. Archive the change with `/opsx-archive`.
  Decision 2026-12-04: the FAIL rows of the 2026-12-03 session are accepted with the documented causes (README, "Acceptance review"); the warm-up follows in `optimize-store-answer-path`. Promoted `doc/perf/baselines/2026-12-03T2100Z-390m.json` (`CURRENT`). Archived with the `openspec` CLI (`/opsx-archive` is not installed in this repository).
