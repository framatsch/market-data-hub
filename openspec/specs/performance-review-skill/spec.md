# performance-review-skill Specification

## Purpose
The agent skill `mdh-perf-review` and its scripts (`scripts/perf_collect.py`, `scripts/perf_compare.py`), which collect the catalogue, compare a candidate window with the active baseline and report regressions, provider timeouts and measurement artefacts.
## Requirements
### Requirement: Skill location and discovery
The repository SHALL contain the agent skill `mdh-perf-review` at `.opencode/skills/mdh-perf-review/SKILL.md` with YAML front matter (`name`, `description` naming the triggers "MDH performance review", "latency baseline", "dashboard review", "Vorher-Nachher-Vergleich") and a relative symlink `.claude/skills/mdh-perf-review` pointing to it. The skill SHALL take the parameters `window` (default `24h`, second run `7d`), `baseline` (default: file named in `doc/perf/baselines/CURRENT`) and `promote` (default `false`).

#### Scenario: Discovered by Claude Code and OpenCode
- **WHEN** an agent session starts in the repository
- **THEN** the skill `mdh-perf-review` is listed in both tools with the same SKILL.md content

### Requirement: Collection via Grafana MCP
The skill SHALL resolve the VictoriaMetrics and Loki datasource UIDs with the Grafana MCP `list_datasources` tool and execute every catalogue entry with `query_prometheus` (`queryType: instant`, `endTime: now`) or `query_loki_logs` (metric query, `queryType: instant`), substituting the window. It SHALL write the results as a candidate file in the baseline format to `doc/perf/runs/`. When Grafana MCP fails with an authentication error, it SHALL stop and report the token problem, and MAY offer the documented port-forward fallback (`scripts/perf_collect.py`), stating the access path in the report.

#### Scenario: Default run
- **WHEN** the user invokes the skill without parameters
- **THEN** it collects all catalogue entries for 24 h and 7 d and writes two candidate files

#### Scenario: Token rejected
- **WHEN** `list_datasources` returns 401
- **THEN** the skill reports "Grafana service-account token rejected" and does not produce numbers from an unknown source

#### Scenario: Label cut-over
- **WHEN** a query grouped by `route` returns no series because the window lies before the label rename
- **THEN** the skill re-runs it grouped by `exported_endpoint`, uses that result and notes the fallback

### Requirement: Baseline comparison
The skill SHALL compute, with `scripts/perf_compare.py`, for every catalogue id and label set present in baseline or candidate: absolute and relative delta of p50/p95/p99 and mean, delta of error ratios and hit ratios in percentage points, and the sample counts of both sides. Label sets present on one side only SHALL be listed as `new` or `gone`. The comparison SHALL be deterministic and covered by unit tests.

#### Scenario: Delta table
- **WHEN** baseline `postgres+provider` p95 is 2.43 s and candidate is 1.10 s with valid samples
- **THEN** the report row shows −1.33 s / −54.7 % and both sample counts

### Requirement: Automatic checks
The skill SHALL flag: (1) regression — a valid p95 or p99 increase of more than 20 % and more than 50 ms, an error-ratio increase of more than 1 percentage point, or a hit-ratio decrease of more than 5 points; (2) new outlier — an endpoint × source p95 above three times the median p95 of its source; (3) provider timeouts — any `status="timeout"` or `status="rate_limited"` observation or any `mdh_provider_rate_limits_total` increase; (4) measurement artefacts — `insufficient` or `bucket_edge` quantiles, catalogue queries without series, a Loki `request_completed` count deviating more than 5 % from data requests, and windows that span a `deploy_markers` timestamp. Each flag SHALL name the catalogue id, labels, values and the rule.

#### Scenario: Window spans bucket cut-over
- **WHEN** the 7 d window contains the bucket cut-over marker
- **THEN** all quantiles of that window are flagged as artefacts and excluded from regression checks, while means and ratios are still compared

#### Scenario: Empty Row F
- **WHEN** the Loki count of `request_completed` is 0 while 833 data requests were counted
- **THEN** the report raises an artefact flag "Row F has no source events"

### Requirement: Report and optional promotion
The skill SHALL print a German Markdown report with: window and access path, the acceptance-target table of `data-performance-baseline` with PASS/FAIL/insufficient, the delta table, all flags, and a recommendation. It SHALL promote the candidate to `doc/perf/baselines/` and update `CURRENT` only when `promote` is true **and** the user confirms after seeing the report, and only if the window contains no deploy marker and no regression flag is open.

#### Scenario: Promotion refused with open regression
- **WHEN** the user asks to promote while a regression flag is open
- **THEN** the skill refuses and names the flag

