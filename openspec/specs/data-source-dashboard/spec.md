# data-source-dashboard Specification

## Purpose
The "MDH – Data Sources & Latency" Grafana dashboard (uid `mdh-data-sources`), versioned as `doc/observability/mdh-dashboard.json`: request counts, data sources, latency percentiles with sample counts, Redis, PostgreSQL and provider panels, Loki request panels and deploy markers.
## Requirements
### Requirement: Dashboard source of truth
The dashboard "MDH – Data Sources & Latency" (`uid: mdh-data-sources`) SHALL be maintained as `doc/observability/mdh-dashboard.json` in this repository; deployments SHALL overwrite the dashboard in Grafana with this file. The file SHALL be valid dashboard JSON with the datasource variables `DS_PROMETHEUS` and `DS_LOKI`. Its queries SHALL match the core query catalogue `doc/perf/queries.yaml` for every panel that has a catalogue id (variables replaced by `.*`).

#### Scenario: Manual edit in Grafana
- **WHEN** the dashboard is edited in the Grafana UI
- **THEN** the change is overwritten on the next deployment unless it is exported into `doc/observability/mdh-dashboard.json`

#### Scenario: Catalogue drift detected
- **WHEN** a test compares the C4 queries of the JSON with the catalogue entries of the same id
- **THEN** metric, filters and grouping are equal

### Requirement: Route labels
Dashboard queries SHALL group and filter MDH metrics by the label `route`. The dashboard variable `route` SHALL be populated with `label_values(mdh_data_requests_total, route)` and SHALL filter the Loki log field `endpoint` in Row F.

#### Scenario: Route variable
- **WHEN** the dashboard is opened after the release that renames the label
- **THEN** the `route` variable lists route keys such as `options:chain` and `prices:history`, not `http`

### Requirement: Burst-tolerant overview
Row A SHALL show the number of data requests in the selected range (`increase` over `$__range`) instead of an instantaneous rate, and the peak 1-minute rate in the range. All stat titles SHALL be fully readable at 1920 px width (minimum panel width 4 grid units). Row A SHALL contain a stat for provider rate-limit rejections.

#### Scenario: Quiet period after a burst
- **WHEN** 434 requests arrived in a 5-minute burst 30 minutes ago and none since
- **THEN** A1 shows 434 (or more for the range) and the peak stat shows the burst rate, not 0.00 req/s

### Requirement: Percentiles always with sample counts
Every table or stat that shows a latency percentile SHALL show the sample count `n` of the same selection and window. Percentile cells SHALL be visually marked as not valid when `n` is below 50 (p95) or 200 (p99). Latency thresholds SHALL be set per data source through field overrides: `redis` 0.025/0.1 s, `postgres` 0.25/1 s, `provider` and `postgres+provider` 1/5 s.

#### Scenario: C4 with few samples
- **WHEN** `postgres` has 54 samples in the range
- **THEN** C4 shows `n = 54`, a valid p95 and a p99 marked as not valid

### Requirement: No redundant panels
The dashboard SHALL NOT contain both a per-endpoint Redis hit-ratio bar gauge and a per-endpoint source-share table (B4 is removed; B3 keeps the Redis column), and SHALL replace the per-endpoint p95 bar gauge (C5) by a table of p50/p95/p99 and `n` per endpoint × source. Row B SHALL contain a latency heatmap of `mdh_data_request_duration_seconds` filtered by the dashboard variables.

#### Scenario: Heatmap shows distribution
- **WHEN** the range contains the baseline traffic
- **THEN** the heatmap shows the 0.5–1 s band of `postgres+provider` and the sub-10 ms band of Redis hits

### Requirement: Sporadic traffic rendering
Time-series panels of latency quantiles SHALL compute quantiles from `increase` over `$__interval` with a minimum interval of 5 minutes and SHALL draw points (no line interpolation across empty intervals). Count panels SHALL use bars.

#### Scenario: Gap between bursts
- **WHEN** no requests arrive between 10:12 and 14:12 UTC
- **THEN** C1–C3 show no line across that gap

### Requirement: Complete provider panels
Row E SHALL show the statuses `success`, `not_found`, `timeout`, `rate_limited` and `error` with fixed colours, count `error`, `timeout` and `rate_limited` in error ratios, and E6 SHALL show upstream attempts and HTTP 429 counts for every provider that exports them (at least `schwab`, `lseg`, `ibkrweb`, `earningsapi`, `financialdatasets`), with explicit zeros.

#### Scenario: Schwab in E6
- **WHEN** Schwab handled 457 calls in the range
- **THEN** E6 shows a Schwab attempts series and a Schwab 429 series (0 if none)

### Requirement: Working Loki panels
Row F SHALL select MDH application logs with `{namespace="market-data-hub", container="app"}` as default of `$loki_selector`, parse with `| json`, filter `event=~"request_completed|mcp_tool_completed"` and drop parse errors before field filters. Every Row F panel SHALL return data whenever data requests were logged in the range; panels whose fields are not emitted SHALL be removed.

#### Scenario: Slow requests table
- **WHEN** a `prices:history` request took 1,396 ms in the range and `slow_ms` is 500
- **THEN** F5 lists it with `symbol`, `data_source`, `data_provider`, `cache_status` and `total_ms`

### Requirement: Deploy markers from metrics
The dashboard SHALL keep the built-in annotation query and SHALL add an annotation query "MDH deploys" on `${DS_PROMETHEUS}` that marks the first appearance of each `image_spec` of `kube_pod_container_info{namespace="market-data-hub", container="app"}` (`count by (image_spec) (…) unless count by (image_spec) (… offset $__interval)`). Pod restarts with an unchanged image SHALL NOT create a marker. The marker needs no state in the Grafana database, so it survives a Grafana restart; the exact cut-over time for the performance review stays in `deploy_markers` of `doc/perf/queries.yaml`.

#### Scenario: Release candidate deployed
- **WHEN** the image `market-data-hub:1.10.0-rc.1` first appears at 2026-12-01T06:22Z
- **THEN** the dashboard shows one "MDH deploy" marker with text `ghcr.io/framatsch/market-data-hub:1.10.0-rc.1` at the first evaluation step after that time, and no marker for later pod restarts with the same image

