"""Shared helpers of the MDH performance tooling (catalogue, windows, samples).

Used by `scripts/perf_collect.py` and `scripts/perf_compare.py`; the formats are
specified in openspec `data-performance-baseline`.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE_PATH = ROOT / "doc" / "perf" / "queries.yaml"
BASELINE_DIR = ROOT / "doc" / "perf" / "baselines"

# Histogram boundaries (seconds) of the data/provider/DB/Redis histograms: the
# layout before release B and the layout of design D5. A quantile that equals a
# boundary is an interpolation artefact (`bucket_edge`).
OLD_BUCKETS = (
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
)
NEW_BUCKETS = (
    0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.35,
    0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 30.0,
)  # fmt: skip
BUCKET_EDGES = frozenset(OLD_BUCKETS) | frozenset(NEW_BUCKETS)

Labels = dict[str, str]


def load_catalogue(path: Path = CATALOGUE_PATH) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["by_id"] = {q["id"]: q for q in data["queries"]}
    return data


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def format_time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_window(window: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([mhdw])", window)
    if match is None:
        raise ValueError(f"unsupported window {window!r} (use e.g. 30m, 24h, 7d)")
    unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[match.group(2)]
    return timedelta(**{unit: int(match.group(1))})


def render(query: str, window: str, route_label: str = "route") -> str:
    out = query.replace("{{window}}", window)
    if route_label != "route":
        out = re.sub(r"\broute\b", route_label, out)
    return out


def labels_key(labels: Labels) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(labels.items()))


def derive_samples(
    results: dict[str, dict[str, Any]], catalogue: dict[str, Any]
) -> None:
    """Fill `samples` of every value: the count behind a quantile/mean/ratio."""
    for cid, entry in results.items():
        spec = catalogue["by_id"].get(cid)
        if spec is None:
            continue
        values = entry.get("values", [])
        if spec["kind"] == "count":
            for row in values:
                row["samples"] = row["value"]
            continue
        count_entry = results.get(spec.get("count", ""))
        keys = spec["group_by"]
        totals: dict[tuple[str | None, ...], float] = defaultdict(float)
        if count_entry is not None:
            for row in count_entry.get("values", []):
                totals[tuple(row["labels"].get(k) for k in keys)] += row["value"]
        for row in values:
            row["samples"] = totals.get(tuple(row["labels"].get(k) for k in keys))


def load_result(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def current_baseline_path() -> Path:
    name = (BASELINE_DIR / "CURRENT").read_text(encoding="utf-8").strip()
    return BASELINE_DIR / name


def window_start(result: dict[str, Any]) -> datetime:
    """First instant the data of a result can cover."""
    end = parse_time(result["evaluated_at"])
    start = end - parse_window(result["window"])
    effective = result.get("effective_window_start")
    if effective:
        start = max(start, parse_time(effective))
    return start
