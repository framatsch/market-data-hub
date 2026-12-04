#!/usr/bin/env python3
"""Port-forward fallback collector of the MDH performance baseline.

Runs every query of `doc/perf/queries.yaml` against VictoriaMetrics (and Loki) and
writes a candidate file in the baseline format. Use it when Grafana MCP is not
available (for example an invalid service-account token):

    kubectl -n monitoring port-forward svc/victoria-metrics-victoria-metrics-single-server 18428:8428 &
    kubectl -n monitoring port-forward svc/loki 13100:3100 &
    python scripts/perf_collect.py --window 24h --metrics-url http://localhost:18428 \\
        --logs-url http://localhost:13100 --app-version 1.9.0

`--at` evaluates the window at a fixed UTC time instead of now, for example a
window bounded by one US session (`--window 390m --at 2026-12-03T21:00:00Z`).

If a query that groups by `route` returns nothing (window before the label rename),
it is re-run with `exported_endpoint` and the fallback is recorded in the output.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import perf_lib as lib

KEEP_LABELS = {
    "route",
    "exported_endpoint",
    "source",
    "provider",
    "operation",
    "status",
    "result",
    "dataset",
    "le",
}


def instant(base: str, path: str, query: str, at: int) -> list[dict[str, Any]]:
    url = f"{base}{path}?" + urllib.parse.urlencode({"query": query, "time": at})
    with urllib.request.urlopen(url, timeout=60) as response:
        payload = json.load(response)
    rows = []
    for item in payload["data"]["result"]:
        labels = {k: v for k, v in item["metric"].items() if k in KEEP_LABELS}
        if "exported_endpoint" in labels:
            labels["route"] = labels.pop("exported_endpoint")
        rows.append({"labels": labels, "value": float(item["value"][1])})
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--window", default="24h")
    parser.add_argument("--metrics-url", default="http://localhost:18428")
    parser.add_argument("--logs-url", default="http://localhost:13100")
    parser.add_argument("--app-version", default="unknown")
    parser.add_argument("--datasource-name", default="VictoriaMetrics")
    parser.add_argument(
        "--at",
        help="evaluation time, RFC 3339 UTC (default: now)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="output file (default doc/perf/runs/<ts>-<window>.json)",
    )
    args = parser.parse_args()

    catalogue = lib.load_catalogue()
    at = (
        int(datetime.fromisoformat(args.at.replace("Z", "+00:00")).timestamp())
        if args.at
        else int(time.time())
    )
    results: dict[str, dict[str, Any]] = {}
    fallback_used = False
    for spec in catalogue["queries"]:
        base, path = (
            (args.metrics_url, "/api/v1/query")
            if spec["datasource"] == "metrics"
            else (args.logs_url, "/loki/api/v1/query")
        )
        query = lib.render(spec["query"], args.window)
        entry: dict[str, Any] = {"query": query}
        try:
            rows = instant(base, path, query, at)
            if not rows and "route" in spec["group_by"]:
                legacy = lib.render(
                    spec["query"], args.window, catalogue["legacy_route_label"]
                )
                rows = instant(base, path, legacy, at)
                if rows:
                    entry["query"], fallback_used = legacy, True
            entry["values"] = rows
        except Exception as exc:
            entry["values"], entry["error"] = [], str(exc)
        results[spec["id"]] = entry
    lib.derive_samples(results, catalogue)

    evaluated = lib.format_time(datetime.fromtimestamp(at, tz=UTC))
    out = {
        "evaluated_at": evaluated,
        "window": args.window,
        "effective_window_start": None,
        "datasource": {"name": args.datasource_name, "url": args.metrics_url},
        "access_path": "port-forward",
        "app_version": args.app_version,
        "catalogue_version": _catalogue_hash(),
        "route_label_source": catalogue["legacy_route_label"]
        if fallback_used
        else "route",
        "notes": [
            "Collected with scripts/perf_collect.py. Set effective_window_start if the series start inside the window."
        ],
        "results": results,
    }
    target = (
        args.out
        or lib.ROOT
        / "doc"
        / "perf"
        / "runs"
        / f"{evaluated.replace(':', '')[:15]}Z-{args.window}.json"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    failed = [cid for cid, e in results.items() if "error" in e]
    print(f"wrote {target} ({len(results)} queries, {len(failed)} failed)")
    for cid in failed:
        print(f"  FAILED {cid}: {results[cid]['error']}", file=sys.stderr)
    return 1 if failed else 0


def _catalogue_hash() -> str:
    import subprocess

    return subprocess.run(
        ["git", "hash-object", str(lib.CATALOGUE_PATH)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


if __name__ == "__main__":
    raise SystemExit(main())
