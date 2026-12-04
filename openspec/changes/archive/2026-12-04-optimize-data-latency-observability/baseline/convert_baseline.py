"""One-off conversion of the raw 2026-11-30 collector output into the baseline
format of `data-performance-baseline` (doc/perf/baselines/<ts>-<window>.json).

Usage: convert_baseline.py <raw.json> <out.json> <catalogue_version>

Mapping notes (recorded in the output under `notes`):
- label `exported_endpoint` is stored as `route` (`route_label_source`).
- `history_store_reads` of the raw file lost its `result` label in the collector
  (labels were filtered). They are restored from the sorted result order, which
  matches baseline.md section 5 (sums per result).
- `samples` is derived from the matching count result of the catalogue.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

import yaml

CATALOGUE = "doc/perf/queries.yaml"

# raw collector key -> catalogue id
IDS = {
    "count_total": "data_count_total",
    "count_by_source": "data_count_by_source",
    "redis_hit_ratio": "data_hit_ratio",
    "p50_by_source": "data_p50_by_source",
    "p95_by_source": "data_p95_by_source",
    "p99_by_source": "data_p99_by_source",
    "mean_by_source": "data_mean_by_source",
    "count_by_endpoint_source": "data_count_by_route_source",
    "p95_by_endpoint_source": "data_p95_by_route_source",
    "hit_ratio_by_endpoint": "data_hit_ratio_by_route",
    "provider_calls": "provider_calls",
    "provider_p50": "provider_p50",
    "provider_p95": "provider_p95",
    "provider_p99": "provider_p99",
    "provider_error_ratio_total": "provider_error_ratio_total",
    "provider_error_ratio": "provider_error_ratio",
    "db_count": "db_count",
    "db_p50": "db_p50",
    "db_p95": "db_p95",
    "db_p99": "db_p99",
    "db_error_ratio": "db_error_ratio",
    "redis_count": "redis_count",
    "redis_p95": "redis_p95",
    "redis_p99": "redis_p99",
    "redis_error_ratio": "redis_error_ratio",
    "history_store_reads": "history_store_reads_by_result",
    "upstream_attempts": "provider_upstream_attempts",
    "burst_max_rps_1m": "peak_rps_1m",
    "avg_rps": "avg_rps",
    "active_minutes": "active_minutes",
}
HISTORY_RESULTS = ["backfill", "reload", "stale", "store", "tail_sync"]


def rename(labels: dict[str, str]) -> dict[str, str]:
    return {("route" if k == "exported_endpoint" else k): v for k, v in labels.items()}


def project(rows: list[dict], keys: list[str]) -> dict[tuple, float]:
    out: dict[tuple, float] = defaultdict(float)
    for r in rows:
        out[tuple(r["labels"].get(k) for k in keys)] += r["value"]
    return out


def main() -> None:
    raw_path, out_path, cat_version = sys.argv[1:4]
    raw = json.loads(Path(raw_path).read_text())
    cat = {q["id"]: q for q in yaml.safe_load(Path(CATALOGUE).read_text())["queries"]}

    results: dict[str, dict] = {}
    for key, cid in IDS.items():
        src = raw["results"][key]
        rows = [{"labels": rename(lb), "value": v} for lb, v in src["values"]]
        if cid == "history_store_reads_by_result":
            assert len(rows) == len(HISTORY_RESULTS), rows
            for r, res in zip(rows, HISTORY_RESULTS):
                r["labels"] = {"result": res}
        results[cid] = {"query": src["query"], "values": rows}

    # derived count: successful provider calls by provider
    pc = results["provider_calls"]["values"]
    success = project([r for r in pc if r["labels"]["status"] == "success"], ["provider"])
    total = project(pc, ["provider"])
    results["provider_success_count"] = {
        "query": "derived from provider_calls (status=success)",
        "values": [{"labels": {"provider": p[0]}, "value": v} for p, v in sorted(success.items())],
    }
    results["provider_calls_total"] = {
        "query": "derived from provider_calls",
        "values": [{"labels": {"provider": p[0]}, "value": v} for p, v in sorted(total.items())],
    }
    results["db_count_total"] = {
        "query": "derived from db_count",
        "values": [{"labels": {}, "value": sum(r["value"] for r in results["db_count"]["values"])}],
    }
    results["redis_count_total"] = {
        "query": "derived from redis_count",
        "values": [{"labels": {}, "value": sum(r["value"] for r in results["redis_count"]["values"])}],
    }

    def counts(cid: str, keys: list[str]) -> dict[tuple, float]:
        return project(results[cid]["values"], keys)

    # samples per value
    for cid, entry in results.items():
        q = cat[cid]
        kind = q["kind"]
        count_id = q.get("count")
        if kind == "count":
            for r in entry["values"]:
                r["samples"] = r["value"]
            continue
        keys = q["group_by"]
        if cid in ("data_hit_ratio_by_route",):
            base = counts("data_count_by_route_source", ["route"])
        elif count_id in results:
            base = counts(count_id, keys)
        else:
            base = {}
        for r in entry["values"]:
            r["samples"] = base.get(tuple(r["labels"].get(k) for k in keys))
        if cid == "data_hit_ratio":
            for r in entry["values"]:
                r["samples"] = results["data_count_total"]["values"][0]["value"]
        if cid in ("provider_error_ratio_total",):
            for r in entry["values"]:
                r["samples"] = sum(total.values())
        if cid in ("db_error_ratio", "redis_error_ratio"):
            tot = "db_count_total" if cid == "db_error_ratio" else "redis_count_total"
            for r in entry["values"]:
                r["samples"] = results[tot]["values"][0]["value"]

    # series known to be absent at baseline time (valid "no series")
    for cid in ("provider_rate_limits", "concurrent_misses", "db_pool_wait_count", "db_pool_wait_p95"):
        results[cid] = {"query": cat[cid]["query"], "values": [], "absent": True}
    # Loki count verified manually (baseline.md section 6), not by the collector
    results["loki_request_completed_count"] = {
        "query": None,
        "values": [{"labels": {}, "value": 0.0, "samples": 0.0}],
        "source": "baseline.md section 6 (checked manually via Loki)",
    }

    out = {
        "evaluated_at": "2026-11-30T18:05:44Z",
        "window": raw["window"],
        "effective_window_start": "2026-11-30T08:02:00Z",
        "datasource": {"name": "VictoriaMetrics", "uid": "P4169E866C3094E38"},
        "access_path": "port-forward",
        "app_version": "1.9.0",
        "catalogue_version": cat_version,
        "route_label_source": "exported_endpoint",
        "notes": [
            (
                "Collected via kubectl port-forward; cross-checked through the Grafana "
                "datasource proxy (identical values), see baseline.md."
            ),
            "Label exported_endpoint is stored as route.",
            "history_store_reads_by_result: result labels restored from sorted order (collector dropped them).",
            "rate limits, concurrent misses and DB pool wait had no series at baseline time (absent=true).",
            "Raw collector output: openspec/changes/optimize-data-latency-observability/baseline/.",
        ],
        "results": dict(sorted(results.items())),
    }
    with open(out_path, "w") as fh:
        json.dump(out, fh, indent=1, sort_keys=False)
        fh.write("\n")


if __name__ == "__main__":
    main()
