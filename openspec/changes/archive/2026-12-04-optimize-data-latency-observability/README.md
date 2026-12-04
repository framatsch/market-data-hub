# optimize-data-latency-observability — acceptance log

Release candidate `1.10.0-rc.1` (releases A+B+C together), deployed via k3s-deploy
commit `4bcf28a` / ArgoCD.

## Deploy marker (task 4.9)

| Event | UTC |
|---|---|
| Pod `market-data-hub-78d885d57f-wxcgc` scheduled | 2026-12-01T06:22:02Z |
| Container `app` started | 2026-12-01T06:22:16Z |
| Last VictoriaMetrics sample with `exported_endpoint` (old process) | 2026-12-01T06:22:42Z |
| Pod ready | 2026-12-01T06:23:03Z |
| First VictoriaMetrics sample with `route` and the D5 buckets | **2026-12-01T06:23:16Z** |

`/health` reports `1.10.0-rc.1`. `doc/perf/queries.yaml` `deploy_markers.labels` and
`deploy_markers.buckets` are set to 2026-12-01T06:23:16Z.
Grafana annotation: id 1 on dashboard `mdh-data-sources` at 2026-12-01T06:23:16Z,
tags `mdh-deploy`, `1.10.0-rc.1` (created after the service account got the Admin
role; with the Viewer role `POST /api/annotations` was denied).
Grafana keeps its SQLite database in an `emptyDir`, so this annotation (and the
service account) is lost on a Grafana restart. Durable replacement: the dashboard
annotation query "MDH deploys" (task 3.10) derives one marker per image from
`kube_pod_container_info`; k3s-deploy gets a PVC for Grafana.

## Access path of this check

Grafana MCP → **401 Unauthorized**. All numbers below come from the port-forward
path (VictoriaMetrics `:8428`, Loki `:3100`), evaluated 2026-12-01 ≈ 19:45 UTC.
Task 0.1 showed that this path and the Grafana datasource proxy return identical
values.

## Dashboard panel check (task 3.9)

The deployed ConfigMap block `mdh-data-sources.json` (namespace `monitoring`) is
byte-identical to `doc/observability/mdh-dashboard.json` (42 panels incl. 6 rows).
Task 8.4: after the token renewal, `GET /api/dashboards/uid/mdh-data-sources`
(same service-account token as Grafana MCP; the running MCP server still held the
old token) shows the provisioned dashboard (`mdh-data-sources.json`, loaded
2026-12-01T16:23:13Z, about 10 h after the app deploy). Its JSON equals the
repository file apart from `id`/`version`: 42 panels, 36 non-row, same variables.

Every non-row panel query of the repository JSON was run for the last 24 h
(variables: saved selections, `channel=http`, All → `.*`, `slow_ms=500`;
macros `$__range=24h`, `$__interval`/`$__rate_interval`=5m). Script:
range queries for time series, instant queries where the target is `instant`.

Result: **36/36 non-row panels return data** (33 with values, 3 with an explicit 0).
Baseline: 28/34.

| id | panel | type | targets | series/rows | result |
|---:|---|---|---:|---:|---|
| 2 | A1 Data requests (range) | stat | 1 | 1 | data |
| 3 | A2 Redis hit ratio | stat | 1 | 1 | data |
| 41 | A1b Peak req/s (1m) | stat | 1 | 1 | data |
| 4 | A3 PostgreSQL share (store only) | stat | 1 | 1 | data |
| 5 | A4 Provider involvement | stat | 1 | 1 | data |
| 6 | A5 p95 total latency | stat | 2 | 2 | data |
| 7 | A6 Provider error ratio (incl. rate-limited) | stat | 1 | 1 | data |
| 8 | A7 Concurrent misses / misses | stat | 1 | 1 | explicit 0 |
| 42 | A8 Provider rate-limit rejections | stat | 1 | 1 | data |
| 10 | B1 Source share over time | timeseries | 1 | 4 | data |
| 11 | B2 Cache status rate | timeseries | 1 | 3 | data |
| 12 | B3 Source share per route | table | 1 | 14 | data |
| 13 | B4 Latency heatmap | heatmap | 1 | 25 | data |
| 14 | B5 Requests by route and source | table | 1 | 18 | data |
| 16 | C1 p50 by source | timeseries | 1 | 4 | data |
| 17 | C2 p95 by source | timeseries | 1 | 4 | data |
| 18 | C3 p99 by source | timeseries | 1 | 4 | data |
| 19 | C4 Percentiles by source | table | 6 | 24 | data |
| 20 | C5 Percentiles by route × source | table | 4 | 56 | data |
| 22 | D1 Redis operation latency | timeseries | 3 | 6 | data |
| 23 | D2 PostgreSQL transaction latency | timeseries | 4 | 7 | data |
| 24 | D3 Redis error ratio | stat | 1 | 1 | explicit 0 |
| 25 | D4 PostgreSQL error ratio | stat | 1 | 1 | explicit 0 |
| 26 | D5 PostgreSQL p95 by route | bargauge | 1 | 10 | data |
| 28 | E1 Provider p95 (successful calls) | timeseries | 1 | 4 | data |
| 29 | E2 Provider error ratio | timeseries | 1 | 4 | data |
| 30 | E3 Provider summary | table | 7 | 25 | data |
| 31 | E4 p95 by provider and operation | bargauge | 1 | 7 | data |
| 32 | E5 Provider calls by status | timeseries | 1 | 9 | data |
| 33 | E6 Upstream attempts and HTTP 429 | timeseries | 2 | 20 | data |
| 35 | F1 Slowest symbols on cache miss (avg total) | table | 1 | 28 | data |
| 36 | F2 Slowest symbols by provider time (p95) | table | 1 | 28 | data |
| 37 | F3 p95 total by data source (logs) | timeseries | 1 | 4 | data |
| 38 | F4 Cache misses per symbol | bargauge | 1 | 48 | data |
| 39 | F5 Slow requests (detail) | table | 1 | 402 | data |
| 40 | F6 Request log | logs | 1 | 897 | data |

## Post-deploy checks (tasks 1.5, 8.1, 8.2, 8.3)

| Check | Result |
|---|---|
| Loki `request_completed` arrives (1.5) | 874 lines vs 601 data requests (ratio 1.45 ≥ 0.95). The surplus is 263 failed data requests (257 × 503, 4 × 404, 2 × 422) and 10 admin requests without `endpoint`, which the metric does not count. |
| Loki vs metric, same population (8.2) | 633 / 633 (0 %) with the corrected catalogue query (`endpoint!=""`, `status_code < 400`, MCP `status="ok"`). |
| F5 rows for `total_ms >= 500` (8.2) | 402 rows |
| `route` label, no new `exported_endpoint` series (8.1) | 7 route keys; last `exported_endpoint` sample 06:22:42Z (old process) |
| D5 buckets (8.1) | 23 boundaries + `+Inf`, as specified |
| `mdh_db_pool_wait_seconds_count` > 0 (8.1) | 1149; p95 0.148 s (bursts) |
| Schwab: no `timeout` from pacer rejections (8.1) | 0 `timeout`; rejections appear as `rate_limited` (306), `mdh_provider_rate_limits_total{provider="schwab"}` = 306 |
| Explicit zero series | `mdh_provider_rate_limits_total` 10, `mdh_provider_upstream_requests_total` 10, `mdh_cache_concurrent_miss_total` 14 series |
| `history_store_reads{result="revalidate"}` > 0 (8.3) | 62 during the session (tail_sync 139, stale 46, backfill 13, store 1), see below |

## Finding: Schwab per-minute pacer rejects bursts

- Two VisioTrade bursts (14:30–14:33 and 18:55–18:59 UTC). Schwab: ~340 success,
  **306 `rate_limited`** (44 + 262), rejected after 2–5 ms without an upstream call.
  Clients get `503 PROVIDER_TIMEOUT`; 257 data requests failed (254 `options:chain`,
  3 `prices:history`), 46 history reads were served `stale`, 3 background
  revalidations failed.
- Cause: `SCHWAB_RATE_LIMIT_PER_MIN=110` (default, no admin override). Once 110 slots
  of the sliding minute are booked the next free slot is up to 60 s away, which is
  more than `max_wait=2 s`, so `RequestPacer.reserve` rejects immediately.
- Evidence that the limit is stricter than Schwab: the old code (per-second limit 5
  only) served up to **174 Schwab calls per minute** in the 3 days before the
  deploy with **0** rate-limit events (no HTTP 429). This answers the design
  open question in part: Schwab did not return 429 at up to 174/min.
- Fast rejection makes VisioTrade fire its next request immediately, which inflates
  the arrival rate (244 rejections within 15 s at 18:56:30).
- **Fix**: Admin-config override `rate_limit_per_min=0` for Schwab via
  `PUT /api/admin/schwab/config` at **2026-12-01T19:49:00Z** (no deploy; provider
  stayed `healthy`, per-second limit 5 and 2 s wait unchanged). The code default
  `SCHWAB_RATE_LIMIT_PER_MIN` is 0 from the next release on.
- Remaining risk: the per-second pacer still rejects callers whose slot is more than
  2 s away (more than ≈ 10 queued calls). Task 9 shows whether VisioTrade bursts
  stay inside that; if not, raise `rate_limit_max_wait_seconds` in the Admin UI.

## Acceptance window (tasks 8.3, 9)

First clean window: the US session of **Wed 2026-12-02, 14:30–21:00 UTC** (after
the pacer override, no deploy marker inside). A deploy of a new candidate before
that session moves the deploy markers and keeps that session as the window.

## Observations for task 9 (not evaluated)

The 2026-12-01 session is not a valid acceptance window: it contains the pacer
rejections above, and a fix changes the behaviour inside the window.
Preliminary values (13 h since deploy, low n):

- `prices:history` share `postgres+provider` 68/164 = 41 % (baseline 91.9 %, goal ≤ 15 %).
- `prices:history` mean ≈ 0.69 s (baseline 1.06 s, goal ≤ 0.35 s).
- `postgres` source: p95 1.40 s, mean 0.59 s (n = 98). Loki breakdown for
  `prices:history`/`postgres`: total 556 ms mean, `db_ms` 157, `redis_ms` 33; the
  remaining ≈ 370 ms are not attributed to a layer and occur only during the bursts
  (pool wait is excluded from `db_ms` by design; p95 pool wait 0.148 s; the rest is
  probably event-loop/serialisation contention). Re-check in the acceptance window.

## Task 8.3 — tail_sync per series and day

Session 2026-12-01 (all data requests fell inside 14:30–21:00 UTC). Loki
`request_completed` of history routes, grouped per series (route × symbol ×
interval) in time order. `postgres+provider` means a blocking provider step
(tail_sync, backfill or full load).

| `prices:history` 1d | `postgres+provider` | `postgres` |
|---|---:|---:|
| first request of the series that day | 58 | 25 |
| repeat requests | 10 | 97 |

All 10 repeats with provider involvement are explained:
- 6 (CRON, INTC, IYR, JD, JPM, LOW): the request asked for a longer range
  (`start` 2023-12-02 instead of 2025-03-21) → backfill, as designed.
- 4 (QQQ, SPY, I:SPX, I:VIX): their first request at 14:31:15–19 hit the pacer
  rejections (11 `stale` reads in that 15 s step) and was served stale from the
  store. The `tail_sync` at 18:55 was the first successful sync of the day.
  Their later requests (19:41, 19:56) were store-only.

`volatility:*`, `companies:earnings` and `earnings:next` had provider involvement
on first requests only, except `earnings:next` without a symbol (2 repeats).
Result: **8.3 passed**.

## Store-only latency diagnosis (2026-12-01, 22:00 UTC, after the close)

Why `postgres` answers had p95 1.0–1.4 s during the session (goal ≤ 0.30 s).

**Load test** (`prices:history` 1d, 88 symbols of the session, `start` 2025-03-21,
`Cache-Control: no-cache`, port-forward, layer times from `Server-Timing`; all
answers `postgres` after one warm-up pass). Pod limits at that time: CPU 300m,
memory 256Mi.

| Phase | total p50 / p95 | db p50 | redis p50 | unattributed p50 |
|---|---:|---:|---:|---:|
| sequential | 154 / 210 ms | 23 ms | 1 ms | 104 ms |
| 10 concurrent | 1,902 / 2,595 ms | 399 ms | 179 ms | 1,164 ms |
| 30 concurrent | 5,007 / 6,470 ms | 1,104 ms | 534 ms | 3,243 ms |

Latency grows linearly with concurrency in every layer, and the container was
CFS-throttled in 28 % / 75 % of the periods of these minutes (session bursts:
30–40 %). Throughput ≈ 6 answers/s at 0.3 cores → about 50 ms CPU per answer.
In the session the unattributed time also grew with concurrency (p50 161 ms at
0–2 concurrent requests, 385 ms at 3–10).

**Causes**
1. CPU limit `300m` (k3s-deploy). Working set 225–241 MiB of the 256 MiB limit is
   an OOM risk as well. Fix: limits 1000m / 512Mi, requests 100m / 300Mi
   (k3s-deploy commit `d0ac79a`, deploy pending).
2. Serialisation in code: every answer goes through FastAPI's pure-Python
   `jsonable_encoder` twice, once for the HTTP response and once more in
   `MdhJsonCoder.encode` for the Redis SET. Local micro-benchmark for 430 bars:
   2 × 15 ms = 30 ms versus 2 × 1.4 ms with pydantic-core `model_dump_json()`
   (the output differs: Decimal becomes a string instead of a number, so a fix
   needs a float serializer for the price fields to keep the API contract).
   Not fixed in this change; candidate for a follow-up release.
3. Latent, not observed on 2026-12-01: `HistorySync._revalidate` holds the
   per-series `runtime.lock` during the provider call of `_tail`, so a request
   for the same series (any `start`) that arrives while a background
   revalidation runs waits for the provider round trip, against D3. No request
   of the session overlapped a running revalidation of its series.

**Effect on the acceptance window**: this synthetic load (22:00–22:03 UTC) lies
inside a `24h` window evaluated after the next session. Task 9.1 therefore uses
a window bounded to the session (e.g. evaluated at 21:00 UTC with `6h30m`).

## Acceptance review: session 2026-12-03 (tasks 9.1, 9.2)

Window: US session **Thu 2026-12-03, 14:30–21:00 UTC**, evaluated at
`2026-12-03T21:00:00Z` with `390m` (`scripts/perf_collect.py --window 390m --at
2026-12-03T21:00:00Z`, port-forward to VictoriaMetrics and Loki). One pod
(`1.10.0-rc.2`, running since 05:42:25Z, no restart), no deploy marker inside the
window. Candidate: `doc/perf/runs/2026-12-03T2100Z-390m.json` (not versioned).
Comparison: `scripts/perf_compare.py doc/perf/baselines/2026-11-30T1805Z-24h.json
<candidate> --targets`.

Traffic: 1228 data requests in 9 active minutes (three VisioTrade bursts around
14:30, 16:10 and 19:44), peak 4.03 req/s.

| Target | Goal | Baseline | 2026-12-03 | Result | Note |
|---|---|---:|---:|---|---|
| `prices:history` share `postgres+provider` | ≤ 15 % | 91.4 % | 35.5 % (93/262) | **FAIL** | first request of a series per day (cause 1) |
| `prices:history` mean | ≤ 0.35 s | 1.06 s | 0.276 s | PASS | |
| `prices:history` p95 (all sources) | ≤ 1.0 s | 2.23 s | 0.809 s | PASS | |
| `postgres+provider` p95 | ≤ 2.0 s | 2.43 s | 2.67 s | **FAIL** | mixed population (cause 1): `prices:history` 1.29 s (n = 93), `volatility:stats` 4.35 s (n = 73, LSEG IV) |
| `postgres+provider` p99 | ≤ 4.0 s | 4.99 s | 7.68 s | insufficient | n = 186 < 200 |
| `postgres` p95 | ≤ 0.30 s | 0.60 s | 0.149 s | PASS | n = 187 |
| store transactions per store answer | ≤ 2.0 | 4.4 | 3.9 | **FAIL** | counts background revalidations (cause 2) |
| Schwab `timeout`/`rate_limited` at peak ≥ 6 req/s | 0 | 12 | 4 at 4.03 req/s | insufficient | peak below 6 req/s; the 4 are upstream HTTP 429 on option chains, 0 pacer rejections; no `stale` store result |
| provider error ratio (A6) | ≤ 1 % | 2.45 % | 0.63 % | PASS | 2 × Schwab HTTP 500 (ROKU option chain) + 4 × 429 |
| non-row panels with data | all | 28/34 | 36/36 | PASS | range queries over the window, all variables `.*` |
| Loki vs `mdh_data_requests_total` | ± 5 % | 0 / 833 | 1228 / 1228 | PASS | |
| Redis / DB / provider error ratio ≤ baseline | | 0 / 0 / 2.45 % | 0 / 0 / 0.63 % | PASS | |
| Redis hit ratio `options:chain` | ≥ 35.7 % | 40.7 % | 36.4 % | PASS | |
| Redis hit ratio `companies:profile` | ≥ 79.9 % | 84.9 % | 1.2 % | **FAIL** | request pattern (cause 3) |
| Redis hit ratio `volatility:stats` | ≥ 77.8 % | 82.8 % | 13.0 % | **FAIL** | request pattern (cause 3) |

Other values: DB read p95 30 ms (baseline 208 ms), write p95 66 ms (217 ms), Redis
p95 9/13 ms, pool wait p95 18 ms, provider p95 Schwab 1.32 s (n = 740), LSEG 2.31 s
(n = 175). No regression flag apart from the hit ratios below.

Causes of the FAIL rows:

1. **First request of a series per day.** 88 `prices` and 77 `iv` history store
   reads were `tail_sync`: the previous day's closed bar (IV point) was not stored
   yet, so the first request of the day blocks on the provider (design D3: only a
   series covered up to the last close is served stale-while-revalidate). With few
   repeats per series per session this keeps the `postgres+provider` share at about
   one third. On 2026-12-02 the share was 0 % only because a diagnosis load after
   the close had synchronised all series. Fix: after-close warm-up, change
   `optimize-store-answer-path` (S2).
2. **Store transactions.** The target divides all history store transactions by
   store-served requests. A store hit takes 1 read transaction in the request (D7
   met); each background revalidation adds 3 (read under the lock, read the newest
   bars, write), a blocking tail sync about 4. `prices:history`: 1034 transactions
   for 262 answers, of which about 169 × 1 + 93 × 4 ≈ 541 in requests (≈ 2.1 per
   answer) and about 490 in about 160 background revalidations. The baseline had
   no background work. With the warm-up the request share drops to ≈ 1 per answer;
   the background share remains and is not request latency.
3. **Hit ratios of `companies:profile` and `volatility:stats`.** No change of
   `app/cache.py`, `routes_companies.py` or `routes_volatility.py` since `v1.9.0`.
   VisioTrade loads each profile once per day (bursts around 19:45 on 12-01, 12-02
   and 12-03), just past the 24 h TTL; `volatility:stats` has a 900 s TTL in the
   session and the bursts are more than 15 minutes apart. The baseline burst
   (Mon 2026-11-30, 14:00–15:00) was served from entries kept over the weekend
   (TTL extension outside the session). The rows measure the request pattern, not
   the change.

Not decided here: promotion of the candidate (task 9.3) needs PASS or an accepted
deviation. Options: accept rows 1–3 with the causes above (and treat the hit-ratio
rows as pattern-dependent), or release the warm-up of `optimize-store-answer-path`
first and evaluate another session.

**Decision (2026-12-04):** the user accepted the FAIL rows with the causes above;
the hit-ratio rows count as pattern-dependent. The candidate is promoted to
`doc/perf/baselines/2026-12-03T2100Z-390m.json` and named in `CURRENT`. The
first-request-of-the-day cost is addressed by `optimize-store-answer-path`.
