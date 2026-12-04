# data-performance-baseline Specification

## Purpose
Reproducible latency measurement of Market Data Hub: the core query catalogue `doc/perf/queries.yaml`, the baseline file format under `doc/perf/baselines/` with `CURRENT`, the sample validity rules and the acceptance targets of the latency optimisation.
## Requirements
### Requirement: Core query catalogue
The repository SHALL contain `doc/perf/queries.yaml`, the single source of truth for the performance core queries of the "MDH – Data Sources & Latency" dashboard. Each entry SHALL define `id`, `datasource` (`metrics` | `logs`), the query with a `{{window}}` placeholder, `kind` (`quantile`, `ratio`, `count`, `mean`), the grouping labels, for quantiles the quantile and the `id` of the count query that provides the sample count, and `min_samples`. The catalogue SHALL cover at least: p50/p95/p99 and mean by `source`; p95 and count by `route` × `source`; Redis hit ratio overall and by `route`; provider p50/p95/p99 by `provider` (status `success`); provider calls by `provider`, `operation`, `status`; provider error ratio overall and by provider; DB and Redis p50/p95/p99 and error ratio by `operation`; DB pool wait p95; history store reads by `dataset` and `result`; upstream attempts and rate-limit rejections by `provider`; peak 1-minute request rate; number of active minutes; and the Loki count of `request_completed` events. The catalogue SHALL list `deploy_markers` (UTC timestamps of label and bucket cut-overs).

#### Scenario: Quantile linked to its sample count
- **WHEN** the entry `data_p95_by_source` is read
- **THEN** it names `data_count_by_source` as its count query and `min_samples: 50`

#### Scenario: Dashboard and catalogue agree
- **WHEN** a dashboard query for C4 is compared with the catalogue entry of the same id
- **THEN** both use the same metric, filters and grouping (variables replaced by `.*`)

### Requirement: Baseline file format
A baseline SHALL be stored as JSON at `doc/perf/baselines/<YYYY-MM-DDTHHMMZ>-<window>.json` with `evaluated_at` (UTC, RFC 3339), `window`, `effective_window_start` (first sample inside the window), `datasource` (name and UID or URL), `access_path` (`grafana-mcp` | `port-forward`), `app_version`, `catalogue_version` (git blob hash of `queries.yaml`) and, per catalogue id, the exact query string and a list of `{labels, value, samples}`. `doc/perf/baselines/CURRENT` SHALL contain the file name of the active baseline. The pre-optimisation baseline of 2026-11-30T18:05Z SHALL be converted into this format as the first entry.

#### Scenario: Reproducible value
- **WHEN** a reviewer re-runs the stored query of `data_p95_by_source` against VictoriaMetrics with `time = evaluated_at`
- **THEN** the result equals the stored value while the raw data is retained

#### Scenario: Initial baseline
- **WHEN** the change is implemented
- **THEN** `doc/perf/baselines/` contains the converted 2026-11-30T18:05Z baseline with `effective_window_start` 2026-11-30T08:02Z, and `CURRENT` points to it until the first promotion

### Requirement: Sample validity rules
A quantile SHALL be reported as valid only when its sample count in the window is at least 20 for p50, 50 for p95 and 200 for p99; otherwise it SHALL be reported as `insufficient` and excluded from pass/fail decisions. A quantile value equal to a histogram bucket boundary or lying in the `+Inf` bucket SHALL be flagged `bucket_edge`.

#### Scenario: Too few samples
- **WHEN** `earnings:next` × `postgres+provider` has 2 samples and an interpolated p95 of 28 s
- **THEN** the comparison reports the p95 as `insufficient` and raises no regression

### Requirement: Acceptance targets
After all three application releases and the updated dashboard are deployed, a comparison window of at least one full US trading session on a weekday, evaluated against VictoriaMetrics with valid sample counts, SHALL meet:
- share of `prices:history` requests with `source="postgres+provider"` ≤ 15 % (baseline 91.9 %, 192 of 209);
- `prices:history` mean duration ≤ 0.35 s (baseline mean of `postgres+provider` 1.06 s) and p95 over all sources ≤ 1.0 s (baseline 2.23 s for its dominant source);
- `postgres+provider` p95 ≤ 2.0 s and p99 ≤ 4.0 s where valid (baseline 2.43 s / 4.99 s);
- `postgres` p95 ≤ 0.30 s (baseline 0.60 s);
- store transactions per store-served request ≤ 2.0 (baseline 4.4);
- `mdh_provider_request_duration_seconds{provider="schwab",status=~"timeout|rate_limited"}` = 0 at a peak 1-minute rate of at least 6 req/s (baseline 12 timeouts at 6.18 req/s), and `prices` `stale` results caused by rate limiting = 0;
- provider error ratio (A6) ≤ 1 % (baseline 2.45 %);
- every non-row panel of the dashboard returns at least one series or an explicit 0 in the window;
- Loki count of successful data-request events (catalogue `loki_request_completed_count`: `request_completed` with `status_code < 400` or `mcp_tool_completed` with `status="ok"`, data routes only) within ±5 % of `sum(increase(mdh_data_requests_total[window]))`, which counts the same population (baseline 0 vs 833). Failed data requests are logged but not counted by the metric and are therefore excluded on both sides;
- Redis, DB and provider error ratios not higher than baseline (0 / 0 / 2.45 %), Redis hit ratio of `options:chain`, `companies:profile` and `volatility:stats` not lower than baseline minus 5 points.

#### Scenario: Target met
- **WHEN** the skill compares the post-change window with the baseline and all target rows are valid and within limit
- **THEN** the acceptance report states PASS per row and the user may promote the new baseline

#### Scenario: Insufficient traffic
- **WHEN** `postgres+provider` has fewer than 200 samples in the post-change window
- **THEN** its p99 target is reported as `insufficient` and the window is extended before a decision

