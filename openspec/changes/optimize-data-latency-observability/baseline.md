# Baseline — MDH data sources & latency (before optimisation)

| Property | Value |
|---|---|
| Evaluated at | **2026-11-30T18:05:44Z** (instant queries, `time=1796061944`) |
| Requested windows | `24h` and `7d` — **identical results**: scraping of the MDH metrics started 2026-11-30 ~08:02 UTC. Effective window ≈ **10 h** (08:02–18:05 UTC). |
| Datasource | VictoriaMetrics (`victoria-metrics-victoria-metrics-single-server:8428`, the dashboard's `${DS_PROMETHEUS}`; fed by Prometheus `remote_write`). Loki `monitoring/loki:3100`. Grafana datasource UIDs: VictoriaMetrics `P4169E866C3094E38`, Loki `P8E80F9AEF21F6940` (Prometheus `prometheus`, not used). |
| Access path | Collected via `kubectl port-forward` (the Grafana token was invalid at collection time). **Cross-check 2026-11-30 after the token update**: `p95_by_source`, `redis_hit_ratio`, `provider_calls` and `count_by_source`, re-run through the Grafana datasource proxy (`/api/datasources/proxy/uid/P4169E866C3094E38`, same token as Grafana MCP) at `time=1796061944`, match the stored values exactly. |
| Raw data | `baseline/2026-11-30T1805Z-victoriametrics-{24h,7d}.json` (every value with its exact query), collector `baseline/collect_baseline.py <base-url> <window>`. |
| Dashboard snapshot | `baseline/dashboard-mdh-data-sources-before.json` (deployed version as of 2026-11-30; identical to the initial `doc/observability/mdh-dashboard.json`). |
| App version | 1.9.0, pod `market-data-hub-6d6c575476-9qnqg` (uptime 37 h, no restarts). |
| Traffic profile | 833 data requests, **17 active minutes** out of ~600; average 0.0096 req/s, max 1-minute rate **6.18 req/s**. Channel `http` only (VisioTrade bursts at 10:07, 14:12, 14:32, 15:32, 15:52, 15:57, 16:22, 17:47 UTC). |

> **Comparability note**: VictoriaMetrics `increase()` does not extrapolate; Prometheus values for the same queries are 3–5 % different (e.g. `postgres` 34.0 vs 54.0 requests because Prometheus started from the first scraped sample). Always compare against the **same datasource** (VictoriaMetrics).
>
> **Label note**: in all baseline series the route key is in `exported_endpoint`; `endpoint` is the scrape-target port name `http` (see design D1; after the change the route key is in `route`). Queries below therefore group by `exported_endpoint`.

## 1. Data requests by source (`mdh_data_request_duration_seconds`, `mdh_data_requests_total`)

Window `W = 24h` (= 7d). Seconds.

| source | n (count) | p50 | p95 | p99 | mean | quantile validity |
|---|---:|---:|---:|---:|---:|---|
| redis | 317 | 0.0043 | 0.0453 | 0.1906 | 0.0211 | p50/p95 ok, p99 interpolated in 0.1–0.25 bucket |
| postgres | 54 | 0.1143 | 0.600 | 1.720 | 0.3301 | p95 bucket edge (0.5–1.0), **p99 invalid (n < 100)** |
| provider | 260 | 0.5312 | 2.000 | 4.071 | 0.6337 | p95/p99 interpolated in 1–2.5 / 2.5–5 buckets |
| **postgres+provider** | **202** | **0.8321** | **2.4315** | **4.9917** | **1.0568** | p99 interpolated in 2.5–5 bucket |
| **all** | **833** | | | | | |

Cumulative bucket counts `postgres+provider`: ≤0.25: 0 · ≤0.5: 8 · ≤1: 148 · ≤2.5: 194 · ≤5: 200 · ≤10: 201 · ≤30: 202. **73 % of samples are in a single bucket (0.5–1 s)** → p50 is pure linear interpolation.

Queries:
```promql
histogram_quantile(0.5|0.95|0.99, sum by (le, source) (rate(mdh_data_request_duration_seconds_bucket[24h])))
sum by (source) (increase(mdh_data_request_duration_seconds_sum[24h])) / sum by (source) (increase(mdh_data_request_duration_seconds_count[24h]))
sum by (source) (increase(mdh_data_requests_total[24h]))
```

## 2. Cache

| Metric | Value | Query |
|---|---:|---|
| Redis hit ratio (A2) | **0.3806** | `sum(increase(mdh_data_requests_total{source="redis"}[24h])) / sum(increase(mdh_data_requests_total[24h]))` |
| hit ratio `companies:profile` | 0.849 | `sum by (exported_endpoint) (increase(...{source="redis"}[24h])) / sum by (exported_endpoint) (increase(...[24h]))` |
| hit ratio `volatility:stats` | 0.828 | same |
| hit ratio `options:chain` | 0.407 | same |
| hit ratio `earnings:next` | 0.056 | same |
| hit ratio `prices:history` | **0.000** (209 misses, 196 Redis writes) | same |
| Concurrent misses (A7) | *no series* (`mdh_cache_concurrent_miss_total` never incremented → not exported) | `count(mdh_cache_concurrent_miss_total)` |

## 3. Requests and p95 per endpoint × source (sample counts)

| endpoint (`exported_endpoint`) | source | n | p95 (s) | note |
|---|---|---:|---:|---|
| options:chain | provider | 242 | 1.490 | |
| options:chain | redis | 166 | 0.095 | |
| prices:history | postgres+provider | 192 | 2.229 | tail sync per request |
| prices:history | postgres | 17 | 1.225 | n < 50 |
| prices:history | provider | 1 | 4.875 | n < 50 |
| volatility:stats | redis | 77 | 0.064 | |
| volatility:stats | postgres | 12 | 0.350 | n < 50 |
| volatility:stats | postgres+provider | 4 | 4.750 | n < 50 |
| companies:profile | redis | 73 | 0.033 | |
| companies:profile | provider | 13 | 4.594 | n < 50 (LSEG) |
| earnings:next | postgres | 11 | 0.223 | n < 50 |
| earnings:next | provider | 4 | 0.450 | n < 50 |
| earnings:next | postgres+provider | 2 | **28.0** | **artefact**: n = 2 interpolated in 10–30 s bucket |
| earnings:next | redis | 1 | 0.002 | n < 50 |
| volatility:history | postgres | 6 | 0.850 | n < 50 |
| volatility:history | postgres+provider | 2 | 9.5 | artefact (n = 2) |
| companies:earnings | postgres | 6 | 0.205 | n < 50 |
| companies:earnings | postgres+provider | 2 | 4.75 | artefact (n = 2) |

Query: `histogram_quantile(0.95, sum by (le, exported_endpoint, source) (rate(mdh_data_request_duration_seconds_bucket[24h])))`, counts `sum by (exported_endpoint, source) (increase(mdh_data_request_duration_seconds_count[24h])) > 0`.

## 4. Providers (`mdh_provider_request_duration_seconds`, status="success")

| provider | calls (all statuses) | p50 | p95 | p99 | error ratio (error\|timeout) |
|---|---:|---:|---:|---:|---:|
| schwab | 457 (`get_option_chain` 242 ok · `get_historical_prices` 194 ok, 9 not_found, **12 timeout**) | 0.452 | 1.312 | 2.358 | **0.0263** |
| lseg | 18 (`get_company_profile` 10 · `get_implied_volatility_history` 5 ok, 3 not_found) | 2.250 | 6.250 | 9.250 | 0 |
| earningsapi | 12 | 1.682 | 2.418 | 2.484 | 0 |
| financialdatasets | 2 | 2.500 | 4.750 | 4.950 | 0 |
| **total (A6)** | | | | | **0.0245** |

- **All 12 Schwab `timeout` observations are in the `le=0.001` bucket (mean 0.000 s)**: they are rejections of the local sliding-window limiter (`SCHWAB_RATE_LIMIT_PER_SEC=5`) during bursts (max 6.18 req/s), not upstream timeouts (design D4).
- p95 per operation: lseg `get_implied_volatility_history` 8.75 s, lseg `get_company_profile` 4.69 s, earningsapi `get_earnings_for_date` 2.41 s, schwab `get_historical_prices` 1.50 s, schwab `get_option_chain` 1.11 s.
- Upstream attempts (E6): earningsapi 12, financialdatasets 7, ibkrweb 617 (session tickle/keep-alive). **schwab and lseg are not counted** at all.
- HTTP 429 (`mdh_provider_rate_limits_total`): *no series* (only incremented by ibkrweb, never fired).

## 5. Store and Redis operations

| Layer | operation | n | p50 | p95 | p99 | error ratio |
|---|---|---:|---:|---:|---:|---:|
| PostgreSQL | read | 663 | 0.0130 | 0.2084 | 0.4319 | 0 |
| PostgreSQL | write | 460 | 0.0183 | 0.2167 | 0.4000 | 0 |
| Redis | read | 822 | 0.0008\* | 0.0304 | 0.0891 | 0 |
| Redis | write | 479 | 0.0009\* | 0.0720 | 0.1302 | 0 |

\* below the first bucket (1 ms) — interpolated from 0.

History store results (`mdh_history_store_reads_total`): prices `tail_sync` **191**, `stale` 13, `store` 6, `backfill` 2, `reload` 1; iv `store` 18, `tail_sync` 4, `backfill` 2.
→ 1,123 store transactions for 256 store-served requests ≈ **4.4 transactions per request**; the prices:history tail path runs 5 (2 writes: `get_or_create_series`, upsert; 3 reads: `newest_bars`, `get_series`, `read_bars`).

## 6. Loki (Row F)

| Check | Result |
|---|---|
| Stream labels for MDH | `app`, `cluster`, `container`, `instance`, `job`, `namespace`, `node`, `pod`, `service_name`, `stream`. `{app="market-data-hub"}` (dashboard default `$loki_selector`) **matches** (3,611 lines / 24 h). |
| Structured fields | JSON lines via `| json`: `event`, `level`, `logger`, `module`, `function`, `line`, `provider`, `timestamp`, `request_id` (stdlib/uvicorn records). 10 of 3,611 lines are not JSON. |
| `request_completed` events in 24 h | **0 as own lines**, 3 lines that contain them **embedded in LSEG warnings** `"Refinitiv session open output: {...request_completed...}"` |
| Last own `request_completed` line | 2026-11-29 before 09:21:18 UTC (pod log line 118). At 09:21:18 three requests opened LSEG sessions concurrently (`vt-782a…`, `vt-ea18…`, `vt-1147…`). |
| Row F panels F1–F6 | **empty** (no source events) |

## 7. Dashboard state (40 panels)

| Panel | Symptom at baseline |
|---|---|
| A1 Data requests/s | `0.00 req/s` (lastNotNull of `rate` between bursts; 2 decimals) |
| A6 / A7 | width 2 → titles truncated |
| A7 | shows 0 % only through the `or vector(0)` fallback; `mdh_cache_concurrent_miss_total` has no series |
| E6 | 429 query returns no series (counter never initialised); attempts only for 3 providers |
| `$endpoint` variable | single value `http` (target label); all per-endpoint panels (B3, B4, B5, C5, D5) collapse to one row `http` |
| C4 | percentiles without sample counts; p99 for n = 54 shown as fact |
| C5 | redundant with B3 + C4 when endpoint = `http`; 19 bars of mixed validity |
| B4 | redundant with B3 (redis column) |
| E6 | only earningsapi/financialdatasets/ibkrweb series |
| F1–F6 | empty |
| **Summary** | 34 non-row panels; **28 with data**, 6 empty (F1–F6); E6 partially empty |

## 8. Before/after targets derived from this baseline

See `specs/data-performance-baseline/spec.md` ("Acceptance targets") and `tasks.md` §9.
