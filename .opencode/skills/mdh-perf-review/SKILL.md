---
name: mdh-perf-review
description: MDH performance review. Collects the core latency queries (Grafana MCP, 24 h and 7 d), compares them with the stored baseline and reports regressions, outliers, provider timeouts and measurement artefacts. Use for "MDH performance review", "latency baseline", "dashboard review" or "Vorher-Nachher-Vergleich" (before/after comparison).
license: MIT
compatibility: opencode
metadata:
  toolchain: grafana-mcp, python
  runner: python scripts/perf_compare.py
---

## What I do

Measure the data-source latency of Market Data Hub reproducibly and compare it with a stored baseline.

- Catalogue of core queries: `doc/perf/queries.yaml` (single source of truth, also used by the dashboard).
- Baselines: `doc/perf/baselines/<UTC timestamp>-<window>.json`, active one named in `doc/perf/baselines/CURRENT`.
- Candidate runs: `doc/perf/runs/` (not versioned unless promoted).
- Comparison and checks: `scripts/perf_compare.py` (pure, unit tested).
- Fallback collector without Grafana MCP: `scripts/perf_collect.py`.

## Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `window` | `24h`, then `7d` | Evaluation window (`30m`, `24h`, `7d`, ...). The default run collects both windows. |
| `baseline` | file named in `doc/perf/baselines/CURRENT` | Baseline file to compare with. |
| `promote` | `false` | Promote the candidate to a baseline after the report, only with the user's confirmation. |

## Steps

1. **Resolve datasources.** Call Grafana MCP `list_datasources` and take the VictoriaMetrics UID (type prometheus, the dashboard's `${DS_PROMETHEUS}`) and the Loki UID. If the call returns **401**, stop and report "Grafana service-account token rejected". Do not produce numbers from an unknown source. Offer the port-forward fallback (below) instead.
2. **Collect.** For every entry of `doc/perf/queries.yaml`, replace `{{window}}` by the window and run:
   - `datasource: metrics` → `query_prometheus` with `queryType: instant`, `endTime: now`;
   - `datasource: logs` → `query_loki_logs` with a metric query, `queryType: instant`.

   Run VictoriaMetrics, not the Prometheus datasource: Prometheus values differ by 3–5 % because `increase()` starts at the first scraped sample. Always compare against the same datasource as the baseline.
3. **Label cut-over.** If a query grouped by `route` returns no series (window before release A), re-run it with `exported_endpoint` instead of `route` (replace the word in the query), use that result, store `route_label_source: exported_endpoint` in the candidate file and mention the fallback in the report. Store the labels as `route` in the file.
4. **Write the candidate** to `doc/perf/runs/<UTC timestamp>-<window>.json` in the baseline format:
   `evaluated_at`, `window`, `effective_window_start` (first sample inside the window, from `query_prometheus` `min_over_time(timestamp(mdh_data_requests_total)[<window>:])` or the first scrape time you know), `datasource` (name, UID), `access_path: grafana-mcp`, `app_version` (from `/health`), `catalogue_version` (`git hash-object doc/perf/queries.yaml`), `route_label_source`, and per catalogue id `query` and `values: [{labels, value, samples}]`.
   `samples` is the count behind a value: for `kind: count` the value itself; for quantiles, means and ratios the result of the `count` query of the same label set (summed over labels that are not in `group_by`). `scripts/perf_lib.py::derive_samples` does this: call it on the collected results.
5. **Compare.**
   ```bash
   python scripts/perf_compare.py doc/perf/baselines/<CURRENT> doc/perf/runs/<candidate>.json --targets
   ```
   Add `--format json` for machine-readable output. The report is German Markdown.
6. **Checks.** The comparison applies these rules (see design D10):
   - *Regression*: valid p95/p99 up by more than 20 % **and** 50 ms; error ratio up by more than 1 point; hit ratio down by more than 5 points.
   - *New outlier*: a route × source p95 above 3× the median p95 of its source.
   - *Provider timeouts*: any `status="timeout"` or `rate_limited`, any `mdh_provider_rate_limits_total` increase.
   - *Artefacts*: quantile with too few samples (`insufficient`: p50 ≥ 20, p95 ≥ 50, p99 ≥ 200) or equal to a bucket boundary (`bucket_edge`), a query without series, Loki `request_completed` count more than 5 % off the data requests (0 → "Row F has no source events"), and a window that spans a `deploy_markers` timestamp of `queries.yaml`.
7. **Report.** Show window and access path, the acceptance-target table (PASS / FAIL / insufficient / manual), the delta table, every flag with id, labels, values and rule, and a recommendation. If a window is too short for a target, say which key needs more samples and recommend a longer window instead of deciding.
8. **Promote** only if `promote=true`, the user confirms after seeing the report, the window contains no deploy marker and no regression flag is open. Copy the candidate to `doc/perf/baselines/<timestamp>-<window>.json` and write its file name to `doc/perf/baselines/CURRENT`. If a regression flag is open, refuse and name the flag.

## Deploy markers

`doc/perf/queries.yaml` lists `deploy_markers.labels` (release A: label `endpoint` → `route`) and `deploy_markers.buckets` (release B: histogram layout). Add the UTC time of each release right after deploying. A window that spans a bucket marker makes all quantiles of that window artefacts (excluded from regression checks); means and ratios are still compared.

## Fallback without Grafana MCP

```bash
kubectl -n monitoring port-forward svc/victoria-metrics-victoria-metrics-single-server 18428:8428 &
kubectl -n monitoring port-forward svc/loki 13100:3100 &
python scripts/perf_collect.py --window 24h --app-version <version>
python scripts/perf_collect.py --window 7d  --app-version <version>
```

The collector writes the candidate file itself (`access_path: port-forward`, and the `exported_endpoint` fallback of step 3). Edit `effective_window_start` if the series start inside the window. State the access path in the report.

## Worked example (baseline of 2026-11-30)

`doc/perf/baselines/2026-11-30T1805Z-24h.json` holds 833 data requests from a 10 h window (scraping started 08:02 UTC; `24h` and `7d` are identical).

- `data_p95_by_route_source` for `earnings:next` × `postgres+provider` is 28 s with `samples = 2` → flagged `insufficient`, never a regression.
- `data_p95_by_source` for `provider` is exactly 2.0 s → `bucket_edge`.
- `provider_calls` contains 12 Schwab `timeout` observations → `provider-timeouts` flag (these were local rate-limit rejections, see change `optimize-data-latency-observability`).
- `loki_request_completed_count` is 0 against 833 data requests → artefact "Row F has no source events" (until release A).
- Acceptance table: `postgres+provider` p95 2.43 s against a goal of 2.0 s is FAIL, the p99 with n = 202 is valid at 4.99 s (goal 4.0 s) and FAIL as well.
