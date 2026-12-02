## Context

The data-source observability change (archived 2026-11-20) introduced the metrics, headers and log fields. Its dashboard was generated and deployed (copy now in `doc/observability/mdh-dashboard.json`), and scraping of the MDH metrics started on 2026-11-30 ~08:02 UTC. `baseline.md` records the first ~10 h of data. This document maps every symptom to its cause in code or configuration, then decides how to fix it.

Evidence was collected on 2026-11-30 from VictoriaMetrics, Prometheus and Loki through `kubectl port-forward`, together with the raw pod log and the source at commit `bcc4238` (v1.9.0). Grafana MCP could not be used during the analysis (`401 Unauthorized`).

### Symptom → cause

| # | Symptom (baseline) | Cause | Location |
|---|---|---|---|
| S1 | Every metric has `endpoint="http"`; the route key sits in `exported_endpoint`. `$endpoint` offers only `http`, so B3/B4/B5/C5/D5 collapse to one row | The application label `endpoint` collides with the scrape-target label `endpoint` (Service port name `http`) that the Prometheus Operator attaches. With the default `honor_labels: false`, the scraped label is renamed to `exported_endpoint` | Label names defined in `app/observability/metrics.py:132-133` (`_DATA_LABELS`, `_LAYER_LABELS`) and `:56-61` (HTTP metrics) |
| S2 | Row F empty; no `request_completed` line in stdout since 2026-11-29 09:21:18 UTC. 3 audit lines appear only inside LSEG warnings | (a) `LSEGProvider._open_session` wraps `session.open()` in `contextlib.redirect_stdout/redirect_stderr`, which replaces the **process-global** `sys.stdout` while a worker thread runs (`app/providers/lseg.py:469-486`). (b) structlog 26.1 `PrintLogger.msg` prints with `file=None` when its file is the original `sys.stdout`, so it resolves `sys.stdout` **at call time** (`app/observability/audit.py:23`). (c) `_get_session`/`_create_session` have no lock (`lseg.py:321-344`, `:396`). At 09:21:18 three requests opened sessions concurrently. The overlapping redirects restored a stale `StringIO` as `sys.stdout`, which has swallowed every structlog event since then (≈30 MB pod working-set growth over 24 h). Stdlib `logging.StreamHandler`s hold their stream object and kept working (uvicorn access logs are present) |
| S3 | 12 Schwab `status="timeout"` observations, all in `le=0.001`, mean 0 s; 13 `stale` history answers | `SchwabProvider._check_rate_limit` raises `ProviderTimeoutError` immediately when 5 requests fall within 1 s (`app/providers/schwab.py:404-426`, `SCHWAB_RATE_LIMIT_PER_SEC=5` in `app/config.py:120`). Bursts reach 6.18 req/s per minute and more within seconds. `record_operation` maps `ProviderTimeoutError` to `timeout` (`app/observability/metrics.py:203-208`). HTTP 429 is also mapped to `ProviderTimeoutError` (`schwab.py:658-659`, `:742-743`) and never counted in `mdh_provider_rate_limits_total` |
| S4 | `postgres+provider` p50 0.83 s / p95 2.43 s for 202 requests. 191 of 209 `prices:history` requests are `tail_sync` | For a daily series during the session, `plan()` marks the tail **due on every request**, because the request range ends today and `first_open` is today (`app/store/sync.py:193-197`). The throttle (`HISTORY_STORE_RESYNC_SECONDS=300`, `config.py:175`) never applies, because VisioTrade bursts for a given symbol are ≥ 20 min apart. The request then waits for Schwab (`schwab get_historical_prices` p50 0.45 s) **and** 5 sequential store transactions (`sync.py:311-313` write `get_or_create_series`, `:556-561` read `newest_bars`, `:586-607` write upsert/update, `:358-359` read `get_series`, `:386-387` read bars) |
| S5 | DB p50 13 ms but p95 ≈ 210 ms (read and write alike) | `create_async_engine(..., pool_size=5)` (`app/store/engine.py:152-153`, default `max_overflow=10`). `session_scope` opens the `span("db")` **before** acquiring the pooled connection (`engine.py:125`), so pool wait under burst load is counted as DB time. No missing index was found: `price_bars` has PK `(series_id, bar_start)` and `ix_price_bars_series_date` (`app/store/models.py:83-90`), `history_series` has a unique identity and `ix_history_series_symbol` |
| S6 | Interpolated percentiles (p50 of `postgres+provider` with 73 % of samples in 0.5–1 s; 28 s from n = 2; Redis p50 below the first bucket) | `DATA_BUCKETS` has 14 boundaries with factor-2.5 gaps in the 0.25–5 s range where provider and store latencies live, and nothing below 1 ms (`app/observability/metrics.py:100-115`). The dashboard shows quantiles without `n` |
| S7 | E6 has no 429 series; A7 only shows 0 through the `or vector(0)` fallback | Labelled counters without series until the first increment: `PROVIDER_RATE_LIMITS` (`metrics.py:80-85`), `CONCURRENT_MISSES` (`metrics.py:175-180`) |
| S8 | E6 lacks Schwab and LSEG | `UPSTREAM_REQUESTS` is only incremented in `app/providers/request_budget.py:182` (earningsapi, financialdatasets) and `app/providers/ibkr_web_session.py:519` |
| S9 | `mdh_http_requests_total{exported_endpoint="other"}` 169 requests | `_classify_endpoint` and `ENDPOINTS` do not know `/volatility`, `/earnings` or `/market-status` (`app/observability/middleware.py:130-151`, `metrics.py:39-51`) |
| S10 | `prices:history` Redis hit ratio 0 % (196 writes, 0 hits) | Structural, not a bug: `CACHE_TTL_HISTORICAL_OPEN_BAR_SECONDS=300` during the session (`config.py:155`) vs ≥ 20 min between repeats of the same key. Addressed by S4, not by longer TTLs |
| S11 | LSEG provider p95 6.25 s / p99 9.25 s (n = 15) | Same root as S2(c): concurrent session creation, plus the sync SDK in worker threads. Too few samples for a target; monitored only |
| S12 | A1 shows `0.00 req/s` | Stat with `rate(...[$__rate_interval])`, `lastNotNull`, 2 decimals, on bursty traffic (17 active minutes in 10 h) |

Checked and **not** found: N+1 provider calls or a missing `asyncio.gather`. Every data request makes at most one provider call. The sequential chain is DB → provider → DB, which D3 removes from the request path rather than parallelising it. No lock contention on `pg_advisory_xact_lock` either, because `lock_series` is used only by replace operations.

## Goals / Non-Goals

**Goals**
- Every dashboard panel shows trustworthy data (or an explicit zero) with traffic present; quantiles always come with their sample count.
- `postgres+provider` leaves the request path for revalidatable series; Schwab rate-limit rejections stop under the observed burst profile.
- A reproducible baseline and a reusable review procedure (skill) make before/after comparisons objective.

**Non-Goals**
- Request coalescing on the Redis layer (A7 will measure it once it reports zero correctly).
- LSEG latency itself (S11), OpenTelemetry tracing, alerting rules, TTL policy changes.
- Prometheus/VictoriaMetrics native histograms (see D5).

## Decisions

### D1 — Rename the application label `endpoint` to `route`
All `mdh_*` metrics that carry the application label `endpoint` use `route` instead, with unchanged values:
- data and layer metrics: `mdh_data_requests_total`, `mdh_data_request_duration_seconds`, `mdh_cache_operation_duration_seconds`, `mdh_db_operation_duration_seconds`, `mdh_cache_concurrent_miss_total` (route keys or `other`);
- HTTP metrics: `mdh_http_requests_total` and `mdh_http_request_duration_seconds` (route groups).

`endpoint` is one of the labels a Prometheus Operator scrape target attaches itself (the Service port name), next to `job`, `instance`, `namespace`, `pod`, `service` and `container`. With the default `honor_labels: false`, every application label with such a name is renamed to `exported_<name>`. A test asserts that `/metrics` uses none of these names (`observability-metrics` requirement).
- *Alternative rejected*: changing the scrape configuration (`honorLabels: true`). It would leave the fix outside this repository and depend on every deployment configuring the scrape correctly. `route` works with any scrape configuration.
- *Alternative rejected*: relabelling `exported_endpoint` → `endpoint` at scrape time, for the same reason.
- The audit log field `endpoint` stays unchanged. Logs have no collision, and the dashboard maps `$route` onto the log field (D9).
- Historical data keeps the route key in `exported_endpoint`. Cross-cut-over queries use `label_replace(..., "route", "$1", "exported_endpoint", "(.+)")` (skill handles this, D10).

### D2 — Audit logs on a stream that nobody can redirect, and one LSEG session at a time
- structlog writes through a dedicated text stream opened on a **duplicate of file descriptor 1** (`os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")`), created once in `setup_structlog()`. It never resolves `sys.stdout`, so `redirect_stdout` anywhere in the process cannot capture it. Tests: an audit event emitted while `redirect_stdout(StringIO())` is active in another thread reaches fd 1.
- `LSEGProvider` gets a `threading.Lock` around the check-and-create in `_get_session` (double-checked: re-evaluate `needs_refresh` after acquiring), so concurrent callers share one session.
- `_open_session` keeps capturing SDK output (needed for `_raise_if_auth_error`), but only while holding the session lock. Captured output is logged with the auth-error check as today. Because of the dedicated stream, a concurrent audit event can no longer end up inside it.
- *Alternative rejected*: route structlog through stdlib `logging`. It is a larger change to processors and formats, and every handler would have to be bound to a stream object, which is the same guarantee as the fd duplicate.

### D3 — Stale-while-revalidate for closed-bar-complete series
A new planner outcome `revalidate` applies when all of these hold:
- dataset is `prices` with interval `1d`, `1w` or `1mo`, or dataset `iv`;
- `coverage.covered_to >= profile.newest_closed(now)` (all closed bars are stored);
- the only reason the tail is due is the forming period (`re >= first_open`);
- no `backfill` step is needed;
- `force` is false.

Then:
1. The request is answered from the store plus the last known forming item of the series (`runtime.forming`, if any). `telemetry.store_outcome = "hit"` (`X-Data-Source: postgres`), and history result `revalidate` (new value of `mdh_history_store_reads_total{result}`).
2. If the throttle allows (last attempt older than `HISTORY_STORE_RESYNC_SECONDS`) and no refresh is running for the series, a background task runs the existing `_tail` under the series lock (single flight per series via `runtime.refreshing: asyncio.Task | None`). The task runs with `request_telemetry` reset to `None` and structlog contextvars cleared; its provider and DB operations are recorded with the route key passed explicitly as `route` (so per-endpoint panels stay meaningful) and the existing `read`/`write` operations.
3. Background failures set `sync_failed_at` / `runtime.last_error` as today, and the next request is marked stale per the existing stale rules.
4. Open tasks are tracked in a set and cancelled at lifespan shutdown.

Effect: the first request of a trading day for a series still blocks, because a closed bar is missing. Later requests are store answers (`postgres`, baseline p50 0.11 s, after D7 lower). Intraday series (`1h`, `4h`) keep today's blocking behaviour, because their closed bars advance during the session.
- Freshness contract: the forming bar lags by ≤ `HISTORY_STORE_RESYNC_SECONDS` (300 s) plus one provider round trip. This equals the Redis TTL for open bars (`CACHE_TTL_HISTORICAL_OPEN_BAR_SECONDS=300`). `X-MDH-Data-As-Of` keeps reporting `synced_at`.
- Feature flag `HISTORY_STORE_REVALIDATE_IN_BACKGROUND` (default `true`) enables rollback without a release.
- **Amendment after the acceptance of 1.10.0-rc.1 (release `1.10.0-rc.2`)**:
  - *Bounded background loads.* On 2026-12-02 VisioTrade loaded ~80 daily series in a few seconds (MDH saw at most 3 concurrent requests, VisioTrade's own limit). Every store answer scheduled a background load, so ~10 background Schwab calls per second filled the 5/s pacer queue beyond its 2 s maximum wait, and 74 foreground option-chain calls were rejected (`503`). Background loads now pass a per-process semaphore (`HISTORY_STORE_REVALIDATE_CONCURRENCY`, default 2) before they touch the provider. They queue in MDH, and at most two background calls are ever booked in the pacer ahead of a foreground call, which gives foreground calls priority without a priority queue in the pacer.
  - *No lock during the provider call.* `_revalidate` held the series lock for the whole `_tail`, so a request for the same series (any `start`) waited for the background provider round trip, against point 1. `_tail` is split into `_tail_load` (newest stored items + provider call) and `_tail_apply` (revision check, write). The background task takes the lock for the throttle check and again for `_tail_apply`, not during `_tail_load`. A per-series counter `runtime.generation` is bumped by every blocking provider step of a request; when it changed during the unlocked load, the background result is discarded (no extra DB read, so store transactions per answer stay unchanged). The blocking request path keeps holding the lock across `_tail`, as before (single flight for missing closed bars).

### D4 — Schwab pacing: wait for a slot, classify honestly
- Two token buckets: `SCHWAB_RATE_LIMIT_PER_SEC` (default 5) and new `SCHWAB_RATE_LIMIT_PER_MIN`. Planned default 110 (under Schwab's documented 120/min for market data); **changed to 0 (off) after the acceptance of 1.10.0-rc.1**: the 110/min window rejected 306 calls in two VisioTrade bursts (2026-12-01) without waiting, because the next slot was up to 60 s away, while the old code had served up to 174 calls/min with no HTTP 429. The window stays available in the Admin UI if Schwab starts to answer 429.
- New `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS` (default 2.0): a caller waits up to this long for a slot. The wait is counted inside the provider span, so it appears in `provider_ms`.
- When the budget is exhausted, or Schwab answers 429, the provider raises `ProviderRateLimitedError`, a new subclass of `ProviderTimeoutError`. The client-facing error code and `is_transient` behaviour stay unchanged.
- `record_operation` maps `ProviderRateLimitedError` to `status="rate_limited"` (checked before the timeout branch). Every rejection and every upstream 429 increments `mdh_provider_rate_limits_total{provider}`. `rate_limited` is excluded from the "timeout" view but included in the error ratio.
- The pacing logic lives in a small reusable `RequestPacer` (in `app/providers/request_budget.py`), so `request_budget.py`'s existing metered providers can adopt it later. Only Schwab is switched in this change.

### D5 — Classic buckets, 23 boundaries, shared by the four data histograms
`0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.35, 0.5, 0.75, 1, 1.5, 2, 3, 5, 7.5, 10, 15, 30`.
- The 0.5–5 s range gets 7 boundaries instead of 4 (where `provider` and `postgres+provider` live). Sub-millisecond Redis reads become visible.
- Native histograms are rejected: `prometheus_client` for Python does not expose them in the text format scraped here, and the remote-write target VictoriaMetrics single-node does not store Prometheus native histograms (verify in task 5.1; if either has changed, record it and keep classic buckets for this change).
- Cardinality: active label combinations at baseline are data 25, provider 12, DB 10, Redis 14 → 61 × 24 series ≈ 1,460 bucket series (was 61 × 15 ≈ 915). The worst case of D9 of the archived change scales by 24/15 and stays below the 5,000 series budget together with the other metrics (task 5.2 recomputes and records it).
- **Recomputed (task 4.8, release B)**: 23 boundaries + `+Inf` = 24 bucket series per label set, plus `_sum` and `_count`. Active label sets at baseline: data 25, provider 12, DB 10, Redis 14 = 61 → 61 × 24 = **1,464 bucket series** (1,586 including `_sum`/`_count`); `mdh_db_pool_wait_seconds` has no labels (26 series). Pre-initialised zero series add 34 counters (10 providers × 2 + 14 routes). The same archived-D9 worst case scaled by 24/15 stays below the 5,000-series budget together with the other metrics. Label sets that are not active at baseline (e.g. `mcp` channel, further providers) grow linearly: each new label set costs 26 series.
- `mdh_http_request_duration_seconds` keeps its buckets (spec `observability-metrics` unchanged there).

### D6 — Explicit zeros
At import, `metrics.py` creates the child series:
- `PROVIDER_RATE_LIMITS.labels(p)` for every provider in `PROVIDERS - {"none"}`;
- `CONCURRENT_MISSES.labels(e)` for every data route key;
- `UPSTREAM_REQUESTS.labels(p)` for every provider that counts upstream attempts.

Panels can then show `0` instead of "No data", and `increase()` works from the first increment.

### D7 — Store path: one read transaction when nothing is loaded; pool wait measured separately
- `_serve_locked` first reads the series (`get_series`) in a **read** transaction and calls `get_or_create_series` (write) only when it is missing. If the plan is empty or `revalidate`, the bars are read **in the same read transaction**: 1 transaction instead of 2–5.
- After a provider step, the updated coverage is taken from the values just written instead of re-reading `get_series`. The tail sync writes and reads in one write transaction where possible.
- `STORE_POOL_SIZE` (default 10) and `STORE_POOL_MAX_OVERFLOW` (default 10) become settings.
- New histogram `mdh_db_pool_wait_seconds` (no labels, D5 buckets) observes the time to obtain a connection. `mdh_db_operation_duration_seconds` starts after the connection is acquired. The sum of both equals today's measurement, so the change is visible in the dashboard (D9, panel D2).

### D8 — HTTP endpoint groups
`ENDPOINTS` gains `volatility`, `earnings`, `market-status`, and `_classify_endpoint` maps `/volatility*`, `/earnings*`, `/market-status`. The `other` bucket then only holds unknown paths.

### D9 — Dashboard changes (`doc/observability/mdh-dashboard.json`)
The JSON in this repository is the source of truth; it is changed here and reviewed with the code. Deploying it to Grafana means overwriting the deployed dashboard with this file. That step is not part of this change. All Prometheus queries use the label `route`, and the variable `endpoint` becomes `route` (`label_values(mdh_data_requests_total, route)`). Panels changed:

| Panel | Change |
|---|---|
| A1 | "Data requests (range)" = `sum(increase(mdh_data_requests_total{…}[$__range]))`, unit `short`, plus a sparkline query `sum(increase(…[$__interval]))`. A second stat "Peak req/s (1m)" = `max_over_time(sum(rate(mdh_data_requests_total{…}[1m]))[$__range:1m])` |
| A6 / A7 | width 4 each (Row A becomes 2 lines: A1–A5 top, A6–A8 below); titles "A6 Provider error ratio (incl. rate-limited)" and "A7 Concurrent misses / misses". New A8 "Provider rate-limit rejections" = `sum(increase(mdh_provider_rate_limits_total[$__range]))` |
| A5 | adds `n` as a second value (`sum(increase(…_count[$__range]))`) via stat "values" mode |
| B4 | **removed**; replaced by "B4 Latency heatmap" (`sum by (le) (increase(mdh_data_request_duration_seconds_bucket{…}[$__interval]))`, format heatmap, Y buckets from `le`) |
| B3 / B5 | grouped by `route` instead of `endpoint` (real route keys) |
| C1–C3 | `drawStyle: points` + `spanNulls: false` + `min interval 5m` so bursts are not drawn as interpolated lines; `$__rate_interval` → `[$__interval]` with `increase`-based quantile (`histogram_quantile(q, sum by (le, source) (increase(…[$__interval])))`) |
| C4 | adds query D `sum by (source) (increase(…_count[$__range]))` as column `n` and a "valid" column via field override: `p95` cell greyed (`color: text`, `noValue`) when `n < 50`, `p99` when `n < 200`. Thresholds per source as field overrides keyed by the row (`redis` 25/100 ms, `postgres` 250 ms/1 s, `provider` and `postgres+provider` 1/5 s) |
| C5 | **removed** (covered by C4 + new C5 table) → "C5 Percentiles by endpoint × source" table with p50/p95/p99 + `n`, sorted by p95, `n < 50` rows dimmed |
| D2 | adds `mdh_db_pool_wait_seconds` p95 series |
| E2/E5 | statuses `success`, `not_found`, `timeout`, `rate_limited`, `error` with fixed colours; E2 error ratio counts `error|timeout|rate_limited` |
| E3 | adds `rate_limited` column and `n` |
| E6 | 429 query unchanged, but now has series for every provider (D6). Attempts cover schwab/lseg/ibkr/ibkrweb (D-tasks in package 1). Legend `{{provider}}` for all, `drawStyle: bars` |
| F1–F6 | `$loki_selector` default `{namespace="market-data-hub", container="app"}`; pipeline `| json | event=~"request_completed|mcp_tool_completed"`, before field filters `| __error__=""`. Variable filters use `=~` with `allValue: ".*"` and the log field filter `endpoint=~"$route"`. The `route` values from Prometheus are identical to the log field `endpoint`. F3 uses `[$__auto]` with `min interval 5m` |
| Variables | `endpoint` → `route` (`label_values(mdh_data_requests_total, route)`, `allValue: ".*"`); datasource variables unchanged |
| Annotations | One annotation query per deploy marker of `doc/perf/queries.yaml` is out of scope; deploys are marked manually via Grafana annotations (tag `mdh-deploy`) so cut-overs are visible |

### D10 — Performance review skill
- Location: `.opencode/skills/mdh-perf-review/SKILL.md` (repository convention for agent skills), with a relative symlink `.claude/skills/mdh-perf-review → ../../.opencode/skills/mdh-perf-review` so Claude Code finds it too.
- Assets:
  - `doc/perf/queries.yaml`, the core-query catalogue. Each entry has `id`, PromQL/LogQL with a `{{window}}` placeholder, `group_by`, `kind` (`quantile|ratio|count`), `quantile` and `min_samples`, and references the `count` query that provides `n`.
  - `doc/perf/baselines/<UTC timestamp>-<window>.json`, the baseline files.
  - `scripts/perf_compare.py`, a pure function comparing two baseline JSON files.
- Flow:
  1. Resolve datasource UIDs via `list_datasources` (VictoriaMetrics, Loki).
  2. For each catalogue entry, run `query_prometheus` (`queryType: instant`, `endTime: now`) or `query_loki_logs` (`count_over_time`).
  3. Write a candidate JSON in the baseline format to `doc/perf/runs/`.
  4. Run `scripts/perf_compare.py <baseline> <candidate>`.
  5. Apply the checks.
  6. Report.
  7. Only if the user confirms, copy the candidate to `doc/perf/baselines/` and update `doc/perf/baselines/CURRENT`.
- Label compatibility: if a catalogue query grouped by `route` returns no series (window before release A), the skill retries with `exported_endpoint` and reports the fallback.
- Fallback without Grafana MCP: `scripts/perf_collect.py` (evolved from `baseline/collect_baseline.py`) against a port-forwarded VictoriaMetrics/Loki. The report states which path was used.
- Checks:
  - **regression**: p95/p99 up by more than 20 % **and** more than 50 ms with valid `n`; error ratio up by more than 1 percentage point; hit ratio down by more than 5 points.
  - **new outlier**: an endpoint × source with p95 more than 3× its source median.
  - **provider timeouts**: any `status="timeout"` > 0, or `rate_limited` > 0.
  - **artefacts**: `n` below `min_samples` (quantile reported as "insufficient"), quantile equal to a bucket boundary, a panel query returning no series, Loki `request_completed` count deviating more than 5 % from `mdh_data_requests_total`.
  - **window sanity**: the window overlaps a bucket-layout or label cut-over (`deploy_markers` in `queries.yaml`).

### D11 — Acceptance methodology
- Compare like with like: a window of ≥ 1 full US trading session (14:30–21:00 UTC) on a weekday after the last deploy, VictoriaMetrics, same queries. If traffic is lower than at baseline, extend the window until every target key reaches its `min_samples`.
- Minimum samples: p50 ≥ 20, p95 ≥ 50, p99 ≥ 200; otherwise report "insufficient", never pass/fail.
- Because the bucket layout changes (D5), baseline percentiles carry the old interpolation error. Targets are therefore set with a margin, and the mean (`_sum/_count`, layout-independent) is a second, bucket-independent acceptance figure.

## Risks / Trade-offs

- **[Stale forming bar]** → bounded by 300 s plus the provider round trip, identical to today's Redis TTL contract, and switchable with the feature flag. The first request after a closed bar appears still blocks, which keeps closed bars exact.
- **[Background tasks outliving requests]** → single flight per series, tracked set, cancelled on shutdown, exceptions logged and recorded. They never raise into a request.
- **[Waiting in the limiter increases latency of single requests]** → capped at 2 s and visible in `provider_ms`. The alternative today is a stale or failed answer.
- **[Label rename changes series identity]** → new series carry `route`, and old series keep `exported_endpoint`. The skill handles both during the transition. No alerts depend on these metrics; the only known consumer is the dashboard, which is updated in the same change.
- **[Bucket change breaks quantiles across the cut-over]** → the skill refuses windows that span the deploy marker. The baseline mean values remain comparable.
- **[fd duplicate]** → the stream must be line-buffered and flushed. Tests cover output under concurrent redirect. In local `--reload` dev the duplicate is recreated per process start.

## Migration Plan

The three releases below are developed and tested separately, but shipped together as one release candidate (see `tasks.md`, *Gates*): one deploy gives one clean measurement window and one deploy marker. They can still be rolled out separately if a candidate has to be split.

1. Release A (app): D1 (label `route`), D2 (log delivery), D6 (zeros), D8 (HTTP groups), together with the dashboard changes D9 in `doc/observability/mdh-dashboard.json`. Row F starts receiving data immediately. Roll out the dashboard JSON together with the release (outside this change), and record the release time as `deploy_markers.labels` in `doc/perf/queries.yaml`.
2. Release B (app): D4 (pacing, `rate_limited`), D5 (buckets), D7 (pool wait metric, settings); record `deploy_markers.buckets`.
3. Release C (app): D3 (revalidate) and D7 (transaction consolidation).
4. After ≥ 1 trading session past release C: run the skill, evaluate the acceptance targets, promote the new baseline on success.
- Rollback: `HISTORY_STORE_REVALIDATE_IN_BACKGROUND=false`; `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS=0` restores immediate rejection (now labelled `rate_limited`); the dashboard is rolled back by deploying the previous JSON from git.

## Open Questions

- Does Schwab return 429 for bursts below 120/min (per-second limits are undocumented)? Validate after release B via `mdh_provider_rate_limits_total{provider="schwab"}` and the upstream counter.
- Should `iv` series (LSEG) use D3 as well, given that IV points publish after the close? Proposed yes (same rule: only the forming day is missing). Re-evaluate if `volatility:*` freshness complaints arise.
- **Native histograms (task 5.1)**: checked on `prometheus_client` 0.25.0 (`uv.lock`). The package has the `NativeHistogram` sample type for parsing/data-model purposes, but `Histogram` only produces classic buckets and the text exposition format served on `/metrics` has no native form. The client side of the D5 premise therefore holds. The VictoriaMetrics-single side (whether native histograms would be stored) is **not verified** in this change. It does not matter for the decision, because classic buckets stay either way.
