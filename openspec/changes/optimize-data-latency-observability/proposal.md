## Why

The dashboard "MDH – Data Sources & Latency" (`uid: mdh-data-sources`) went live on 2026-11-30 and its first ~10 h of data (baseline in `baseline.md`) show three problems. Answers that combine the store and a provider (`postgres+provider`) are the slowest path (p50 0.83 s, p95 2.43 s, p99 4.99 s, n = 202). Schwab "timeouts" (12 of 471 calls) are local rate-limiter rejections that take 0 ms. A large part of the dashboard cannot be trusted: every `endpoint` label reads `http` (the application label collides with the scrape-target label of the same name), Row F (Loki) is empty because audit logs have not reached stdout since 2026-11-29 09:21 UTC, and coarse buckets produce interpolated percentiles (for example 28 s from n = 2). The first optimisation round needs a reliable, reproducible before/after measurement.

## What Changes

**Package 1 – MDH application (this repository)**
- **Audit log delivery fix**: structlog writes to a stdout stream that LSEG's process-global `redirect_stdout` cannot capture. Creating an LSEG session is serialised, so concurrent requests no longer open several sessions at once.
- **Stale-while-revalidate tail sync**: during the session, a daily or longer price/IV series whose store coverage reaches the newest closed bar is answered from the store at once. The forming-bar tail is then refreshed in the background (single flight per series). Today `postgres+provider` blocks on Schwab for 191 of 209 `prices:history` requests.
- **Fewer store round trips**: the store path takes one read transaction when nothing has to be loaded (today 4.4 transactions per request on average and 5 on the tail-sync path, including `get_or_create_series` as a write on every request). The pool size is configurable and pool wait is measured separately from query time.
- **Schwab request pacing**: the limiter waits up to a bounded budget for a free slot (per-second and per-minute token buckets) and stops rejecting immediately. Rejections and 429s are recorded as `status="rate_limited"` with their real duration and counted in `mdh_provider_rate_limits_total`.
- **Route label rename**: the application label `endpoint` of all `mdh_*` metrics becomes `route`. `endpoint` is a label that the scrape target attaches itself (Service port name, here `http`), so the application value is displaced into `exported_endpoint`. With `route` the fix lives entirely in the application and works with any scrape configuration.
- **Instrumentation**: finer histogram buckets (classic, 23 boundaries), all counters pre-initialised (no "No data" for zero), upstream-attempt counting for all metered providers (Schwab, LSEG, IBKR in addition to today's three), and HTTP endpoint groups extended by `volatility`, `earnings` and `market-status`.
- **BREAKING (metrics)**: label `endpoint` → `route` on all `mdh_*` metrics. `status="timeout"` of `mdh_provider_request_duration_seconds` keeps only real timeouts; rate-limit rejections move to `status="rate_limited"`. The histogram bucket boundaries change, so percentiles across the cut-over are not comparable within one query window.

**Package 2 – Dashboard (`doc/observability/mdh-dashboard.json`)**
- The dashboard JSON in this repository becomes the source of truth (copy of the deployed version of 2026-11-30). It is versioned with the code that emits the metrics. Deploying it to Grafana is a separate step outside this change: the deployment overwrites the dashboard with this file.
- Changes:
  - All queries and the `$route` variable use the label `route`.
  - Row A shows burst-tolerant request counts. A6 and A7 get full titles.
  - B4 and C5 are replaced by a latency heatmap and a percentile table with sample counts.
  - C4 gets `n` and quantile-validity columns, and source thresholds move to field overrides.
  - E6 covers all providers.
  - Row F uses LogQL selectors that tolerate missing fields.
  - The low-traffic panels are switched to bar or point styles and `$__range`-based aggregations.

**Package 3 – Reusable performance review skill**
- `mdh-perf-review` skill (`.opencode/skills/mdh-perf-review/SKILL.md`, linked into `.claude/skills/`). It reads the core queries via Grafana MCP for a configurable window (default 24 h and 7 d), compares them with a stored baseline (delta of p50/p95/p99, error ratios, cache hit ratio, sample counts) and flags regressions, outliers, provider timeouts and measurement artefacts. It can promote a new baseline on request.
- Versioned query catalogue and baselines under `doc/perf/`.

## Capabilities

### New Capabilities
- `data-performance-baseline`: versioned core-query catalogue, baseline file format, minimum sample rules and the before/after acceptance procedure.
- `performance-review-skill`: the agent skill that collects, compares, checks and optionally promotes baselines.
- `data-source-dashboard`: required panels, queries, units, thresholds and label conventions of the "MDH – Data Sources & Latency" dashboard (source of truth `doc/observability/mdh-dashboard.json`).
- `provider-request-pacing`: bounded waiting for a provider rate-limit slot instead of immediate rejection, and its metrics.

### Modified Capabilities
- `data-source-observability`: changes to layer timing metric statuses (`rate_limited`), histogram buckets, pre-initialised counters, upstream-attempt coverage and guaranteed delivery of the `request_completed` log fields.
- `market-history-store`: throttled tail synchronisation becomes stale-while-revalidate for closed-bar-covered series. The store path uses a single read transaction when no provider step is due.
- `observability-metrics`: the label `endpoint` of the HTTP metrics becomes `route`, its group set is extended (`volatility`, `earnings`, `market-status`), and label names attached by scrape targets are forbidden for application metrics.
- `audit-logging`: audit events reach stdout regardless of SDK output capture.

## Impact

- **Code**: `app/observability/{audit,metrics,telemetry,middleware}.py`, `app/providers/{lseg,schwab,base,request_budget}.py`, `app/store/{sync,repository,engine}.py`, `app/services/{price_service,volatility_service}.py`, `app/config.py`.
- **Dashboard**: `doc/observability/mdh-dashboard.json`. Rolling it out to Grafana is not part of this change.
- **Metrics**: about 2× histogram series for the four data histograms (budget in `design.md`). New series carry `route`. Data before the release keeps the route key in `exported_endpoint`, and queries across the cut-over need `label_replace` (the skill handles both).
- **API**: no change to bodies or headers. `X-Data-Source` shifts from `postgres+provider` to `postgres` for revalidated series (intended).
- **Clients**: VisioTrade and TradeSensei get faster `prices:history` answers during the session. The forming daily bar can lag by at most one revalidation cycle (`HISTORY_STORE_RESYNC_SECONDS`, default 300 s), which is the same freshness contract as the Redis TTL.
- **Baseline access**: the baseline was collected directly from VictoriaMetrics/Loki via `kubectl port-forward`, because the Grafana token was invalid during the analysis; after the token update, the values were confirmed through Grafana (identical). The skill supports both paths.
