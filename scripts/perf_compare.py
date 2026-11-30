#!/usr/bin/env python3
"""Compare two MDH performance baseline files (design D10, D11).

    python scripts/perf_compare.py <baseline.json> <candidate.json> [--targets] [--format json|md]

Pure and deterministic: no network access. The functions `compare` and `targets`
are imported by the unit tests.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import perf_lib as lib

REGRESSION_REL = 0.20
REGRESSION_ABS_S = 0.050
ERROR_RATIO_POINTS = 0.01
HIT_RATIO_POINTS = 0.05
OUTLIER_FACTOR = 3.0
LOKI_TOLERANCE = 0.05
EPS = 1e-9


# ------------------------------------------------------------------- rows


def _index(
    result: dict[str, Any], cid: str
) -> dict[tuple[tuple[str, str], ...], dict[str, Any]]:
    entry = result["results"].get(cid, {})
    return {lib.labels_key(row["labels"]): row for row in entry.get("values", [])}


def _validity(spec: dict[str, Any], row: dict[str, Any] | None) -> str | None:
    """valid | insufficient | bucket_edge for quantile rows, None otherwise."""
    if row is None or spec["kind"] != "quantile":
        return None
    samples = row.get("samples")
    if samples is None or samples < spec.get("min_samples", 0):
        return "insufficient"
    if any(abs(row["value"] - edge) < EPS for edge in lib.BUCKET_EDGES):
        return "bucket_edge"
    return "valid"


def _spans_marker(result: dict[str, Any], markers: list[str]) -> list[str]:
    start, end = lib.window_start(result), lib.parse_time(result["evaluated_at"])
    return [m for m in markers if start < lib.parse_time(m) <= end]


def compare(
    baseline: dict[str, Any], candidate: dict[str, Any], catalogue: dict[str, Any]
) -> dict[str, Any]:
    markers = catalogue.get("deploy_markers", {}) or {}
    bucket_marks = {
        side: _spans_marker(result, markers.get("buckets", []))
        for side, result in (("baseline", baseline), ("candidate", candidate))
    }
    label_marks = {
        side: _spans_marker(result, markers.get("labels", []))
        for side, result in (("baseline", baseline), ("candidate", candidate))
    }
    rows: list[dict[str, Any]] = []
    for spec in catalogue["queries"]:
        cid = spec["id"]
        old, new = _index(baseline, cid), _index(candidate, cid)
        for key in sorted(old.keys() | new.keys()):
            before, after = old.get(key), new.get(key)
            row: dict[str, Any] = {
                "id": cid,
                "kind": spec["kind"],
                "labels": dict(key),
                "baseline": before["value"] if before else None,
                "candidate": after["value"] if after else None,
                "baseline_samples": before.get("samples") if before else None,
                "candidate_samples": after.get("samples") if after else None,
                "status": "new"
                if before is None
                else "gone"
                if after is None
                else "both",
                "baseline_validity": _validity(spec, before),
                "candidate_validity": _validity(spec, after),
            }
            if before is not None and after is not None:
                row["delta"] = after["value"] - before["value"]
                row["delta_rel"] = (
                    (row["delta"] / before["value"]) if before["value"] else None
                )
            rows.append(row)
    flags = _flags(baseline, candidate, catalogue, rows, bucket_marks, label_marks)
    return {
        "baseline": {
            k: baseline.get(k)
            for k in ("evaluated_at", "window", "access_path", "app_version")
        },
        "candidate": {
            k: candidate.get(k)
            for k in ("evaluated_at", "window", "access_path", "app_version")
        },
        "rows": rows,
        "flags": flags,
    }


# ------------------------------------------------------------------ flags


def _flag(
    rule: str, kind: str, cid: str, labels: dict[str, str], message: str, **values: Any
) -> dict[str, Any]:
    return {
        "class": kind,
        "rule": rule,
        "id": cid,
        "labels": labels,
        "message": message,
        "values": values,
    }


def _flags(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    catalogue: dict[str, Any],
    rows: list[dict[str, Any]],
    bucket_marks: dict[str, list[str]],
    label_marks: dict[str, list[str]],
) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    bucket_window = bool(bucket_marks["baseline"] or bucket_marks["candidate"])

    # window sanity
    for side, marks in (*bucket_marks.items(), *label_marks.items()):
        for mark in marks:
            flags.append(
                _flag(
                    "window-spans-deploy-marker",
                    "artefact",
                    "-",
                    {},
                    f"{side} window spans the cut-over at {mark}",
                    side=side,
                    marker=mark,
                )
            )

    for row in rows:
        spec, cid = catalogue["by_id"][row["id"]], row["id"]
        labels = row["labels"]
        # quantile artefacts (one flag when both sides have the same problem)
        sides = {
            side: row[f"{side}_validity"]
            for side in ("baseline", "candidate")
            if row[f"{side}_validity"] in ("insufficient", "bucket_edge")
        }
        for validity in sorted(set(sides.values())):
            names = [side for side, v in sides.items() if v == validity]
            shown = "candidate" if "candidate" in names else names[0]
            flags.append(
                _flag(
                    "quantile-" + validity,
                    "artefact",
                    cid,
                    labels,
                    f"{' and '.join(names)}: {spec.get('quantile')} quantile is {validity} "
                    f"(value {row[shown]:.4g}, n={_n(row[shown + '_samples'])}, min {spec.get('min_samples')})",
                    sides=names,
                )
            )
        if bucket_window and spec["kind"] == "quantile":
            flags.append(
                _flag(
                    "bucket-cutover",
                    "artefact",
                    cid,
                    labels,
                    "quantile spans the histogram layout cut-over: excluded from regression checks",
                )
            )
            continue
        if row["status"] != "both":
            continue
        # regression
        if spec["kind"] == "quantile" and spec.get("quantile", 0) >= 0.95:
            valid = (
                row["baseline_validity"] == "valid"
                and row["candidate_validity"] == "valid"
            )
            if (
                valid
                and row["delta"] > REGRESSION_ABS_S
                and (row["delta_rel"] or 0) > REGRESSION_REL
            ):
                flags.append(
                    _flag(
                        "quantile-regression",
                        "regression",
                        cid,
                        labels,
                        f"p{int(spec['quantile'] * 100)} {row['baseline']:.3f}s -> {row['candidate']:.3f}s "
                        f"(+{row['delta_rel']:.0%}, +{row['delta'] * 1000:.0f} ms)",
                        baseline=row["baseline"],
                        candidate=row["candidate"],
                    )
                )
        if (
            spec["kind"] == "ratio"
            and "error_ratio" in cid
            and row["delta"] > ERROR_RATIO_POINTS
        ):
            flags.append(
                _flag(
                    "error-ratio-regression",
                    "regression",
                    cid,
                    labels,
                    f"error ratio {row['baseline']:.2%} -> {row['candidate']:.2%}",
                    baseline=row["baseline"],
                    candidate=row["candidate"],
                )
            )
        if (
            spec["kind"] == "ratio"
            and "hit_ratio" in cid
            and -row["delta"] > HIT_RATIO_POINTS
        ):
            flags.append(
                _flag(
                    "hit-ratio-regression",
                    "regression",
                    cid,
                    labels,
                    f"hit ratio {row['baseline']:.1%} -> {row['candidate']:.1%}",
                    baseline=row["baseline"],
                    candidate=row["candidate"],
                )
            )

    flags += _outliers(rows, catalogue)
    flags += _provider_timeouts(candidate)
    flags += _missing_series(candidate, catalogue)
    flags += _loki_check(candidate)
    return flags


def _outliers(
    rows: list[dict[str, Any]], catalogue: dict[str, Any]
) -> list[dict[str, Any]]:
    """Route x source p95 above three times the median p95 of its source (candidate)."""
    spec = catalogue["by_id"]["data_p95_by_route_source"]
    valid = [
        r
        for r in rows
        if r["id"] == "data_p95_by_route_source" and r["candidate_validity"] == "valid"
    ]
    by_source: dict[str, list[dict[str, Any]]] = {}
    for row in valid:
        by_source.setdefault(row["labels"].get("source", ""), []).append(row)
    flags = []
    for source, group in by_source.items():
        if len(group) < 3:
            continue
        median = statistics.median(r["candidate"] for r in group)
        for row in group:
            if median > 0 and row["candidate"] > OUTLIER_FACTOR * median:
                flags.append(
                    _flag(
                        "new-outlier",
                        "outlier",
                        spec["id"],
                        row["labels"],
                        f"p95 {row['candidate']:.3f}s is {row['candidate'] / median:.1f}x the median "
                        f"{median:.3f}s of source {source}",
                    )
                )
    return flags


def _provider_timeouts(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    flags = []
    for key, row in _index(candidate, "provider_calls").items():
        labels = dict(key)
        if labels.get("status") in ("timeout", "rate_limited") and row["value"] > 0:
            flags.append(
                _flag(
                    "provider-" + labels["status"],
                    "provider-timeouts",
                    "provider_calls",
                    labels,
                    f"{row['value']:.0f} {labels['status']} observations",
                    count=row["value"],
                )
            )
    for key, row in _index(candidate, "provider_rate_limits").items():
        if row["value"] > 0:
            flags.append(
                _flag(
                    "upstream-429",
                    "provider-timeouts",
                    "provider_rate_limits",
                    dict(key),
                    f"{row['value']:.0f} HTTP 429 responses",
                    count=row["value"],
                )
            )
    return flags


def _missing_series(
    candidate: dict[str, Any], catalogue: dict[str, Any]
) -> list[dict[str, Any]]:
    flags = []
    for spec in catalogue["queries"]:
        entry = candidate["results"].get(spec["id"])
        if entry is None or entry.get("values"):
            continue
        # Windows before release B legitimately lack the pool-wait histogram.
        if spec["id"] in ("db_pool_wait_count", "db_pool_wait_p95") and not entry.get(
            "error"
        ):
            continue
        flags.append(
            _flag(
                "no-series",
                "artefact",
                spec["id"],
                {},
                entry.get("error") or "query returned no series",
            )
        )
    return flags


def _loki_check(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    loki = _index(candidate, "loki_request_completed_count").get(())
    data = _index(candidate, "data_count_total").get(())
    if loki is None or data is None or not data["value"]:
        return []
    if loki["value"] == 0:
        return [
            _flag(
                "row-f-empty",
                "artefact",
                "loki_request_completed_count",
                {},
                f"Row F has no source events (0 request_completed, {data['value']:.0f} data requests)",
            )
        ]
    deviation = abs(loki["value"] - data["value"]) / data["value"]
    if deviation > LOKI_TOLERANCE:
        return [
            _flag(
                "loki-deviation",
                "artefact",
                "loki_request_completed_count",
                {},
                f"Loki count {loki['value']:.0f} deviates {deviation:.1%} from {data['value']:.0f} data requests",
            )
        ]
    return []


# --------------------------------------------------------------- targets

PASS, FAIL, INSUFFICIENT, MANUAL = "PASS", "FAIL", "insufficient", "manual"


def _value(result: dict[str, Any], cid: str, **labels: str) -> dict[str, Any] | None:
    for row in result["results"].get(cid, {}).get("values", []):
        if all(row["labels"].get(k) == v for k, v in labels.items()):
            return row
    return None


def _target(name: str, goal: str, base: str, cand: str, status: str) -> dict[str, str]:
    return {
        "target": name,
        "goal": goal,
        "baseline": base,
        "candidate": cand,
        "status": status,
    }


def _num(value: float | None, unit: str = "", digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}{unit}"


def targets(
    baseline: dict[str, Any], candidate: dict[str, Any], catalogue: dict[str, Any]
) -> list[dict[str, str]]:
    """Acceptance targets of `data-performance-baseline` (candidate window)."""
    out: list[dict[str, str]] = []
    by_spec = catalogue["by_id"]

    def quantile_valid(cid: str, **labels: str) -> tuple[float | None, bool]:
        row = _value(candidate, cid, **labels)
        return (
            (row["value"], _validity(by_spec[cid], row) == "valid")
            if row
            else (None, False)
        )

    def share(result: dict[str, Any]) -> tuple[float | None, float]:
        rows = [
            r
            for r in result["results"]
            .get("data_count_by_route_source", {})
            .get("values", [])
            if r["labels"].get("route") == "prices:history"
        ]
        total = sum(r["value"] for r in rows)
        part = sum(
            r["value"] for r in rows if r["labels"].get("source") == "postgres+provider"
        )
        return (part / total if total else None), total

    base_share, _ = share(baseline)
    cand_share, total = share(candidate)
    out.append(
        _target(
            "prices:history share postgres+provider",
            "<= 15 %",
            _num(base_share and base_share * 100, " %", 1),
            _num(cand_share and cand_share * 100, " %", 1),
            INSUFFICIENT if total < 50 else PASS if cand_share <= 0.15 else FAIL,
        )
    )  # type: ignore[operator]

    def history_mean(result: dict[str, Any]) -> tuple[float | None, float]:
        rows = [
            r
            for r in result["results"]
            .get("data_mean_by_route_source", {})
            .get("values", [])
            if r["labels"].get("route") == "prices:history"
        ]
        n = sum(r.get("samples") or 0 for r in rows)
        return (
            sum(r["value"] * (r.get("samples") or 0) for r in rows) / n if n else None
        ), n

    base_mean, _ = history_mean(baseline)
    cand_mean, n_mean = history_mean(candidate)
    out.append(
        _target(
            "prices:history mean",
            "<= 0.35 s",
            _num(base_mean, " s"),
            _num(cand_mean, " s"),
            INSUFFICIENT
            if n_mean < 20 or cand_mean is None
            else PASS
            if cand_mean <= 0.35
            else FAIL,
        )
    )
    p95, ok = quantile_valid("data_p95_by_route", route="prices:history")
    base_p95 = _value(
        baseline,
        "data_p95_by_route_source",
        route="prices:history",
        source="postgres+provider",
    )
    out.append(
        _target(
            "prices:history p95 (all sources)",
            "<= 1.0 s",
            _num(base_p95["value"] if base_p95 else None, " s"),
            _num(p95, " s"),
            INSUFFICIENT if not ok else PASS if p95 <= 1.0 else FAIL,
        )
    )  # type: ignore[operator]
    for q, cid, limit in (
        (0.95, "data_p95_by_source", 2.0),
        (0.99, "data_p99_by_source", 4.0),
    ):
        value, ok = quantile_valid(cid, source="postgres+provider")
        before = _value(baseline, cid, source="postgres+provider")
        out.append(
            _target(
                f"postgres+provider p{int(q * 100)}",
                f"<= {limit} s",
                _num(before["value"] if before else None, " s"),
                _num(value, " s"),
                INSUFFICIENT if not ok else PASS if value <= limit else FAIL,
            )
        )  # type: ignore[operator]
    value, ok = quantile_valid("data_p95_by_source", source="postgres")
    before = _value(baseline, "data_p95_by_source", source="postgres")
    out.append(
        _target(
            "postgres p95",
            "<= 0.30 s",
            _num(before["value"] if before else None, " s"),
            _num(value, " s"),
            INSUFFICIENT if not ok else PASS if value <= 0.30 else FAIL,
        )
    )  # type: ignore[operator]

    def tx_per_store_answer(result: dict[str, Any]) -> float | None:
        db = _value(result, "db_count_total")
        served = sum(
            (_value(result, "data_count_by_source", source=s) or {"value": 0})["value"]
            for s in ("postgres", "postgres+provider")
        )
        return db["value"] / served if db and served else None

    base_tx, cand_tx = tx_per_store_answer(baseline), tx_per_store_answer(candidate)
    out.append(
        _target(
            "store transactions per store answer",
            "<= 2.0",
            _num(base_tx, "", 1),
            _num(cand_tx, "", 1),
            INSUFFICIENT if cand_tx is None else PASS if cand_tx <= 2.0 else FAIL,
        )
    )

    peak = _value(candidate, "peak_rps_1m")
    limited = sum(
        r["value"]
        for r in candidate["results"].get("provider_calls", {}).get("values", [])
        if r["labels"].get("provider") == "schwab"
        and r["labels"].get("status") in ("timeout", "rate_limited")
    )
    base_limited = sum(
        r["value"]
        for r in baseline["results"].get("provider_calls", {}).get("values", [])
        if r["labels"].get("provider") == "schwab"
        and r["labels"].get("status") in ("timeout", "rate_limited")
    )
    out.append(
        _target(
            "Schwab timeout + rate_limited at peak >= 6 req/s",
            "0",
            _num(base_limited, "", 0),
            f"{limited:.0f} (peak {_num(peak['value'] if peak else None, ' req/s', 2)})",
            INSUFFICIENT
            if peak is None or peak["value"] < 6
            else PASS
            if limited == 0
            else FAIL,
        )
    )

    err, base_err = (
        _value(candidate, "provider_error_ratio_total"),
        _value(baseline, "provider_error_ratio_total"),
    )
    out.append(
        _target(
            "provider error ratio (A6)",
            "<= 1 %",
            _num(base_err and base_err["value"] * 100, " %", 2),
            _num(err and err["value"] * 100, " %", 2),
            INSUFFICIENT
            if err is None or (err.get("samples") or 0) < 50
            else PASS
            if err["value"] <= 0.01
            else FAIL,
        )
    )
    out.append(
        _target(
            "non-row panels with data",
            "34/34",
            "28/34",
            "check dashboard (task 3.9)",
            MANUAL,
        )
    )

    loki, data = (
        _value(candidate, "loki_request_completed_count"),
        _value(candidate, "data_count_total"),
    )
    if loki is None or data is None or not data["value"]:
        out.append(
            _target(
                "Loki request_completed vs data requests",
                "within +-5 %",
                "0 / 833",
                "n/a",
                INSUFFICIENT,
            )
        )
    else:
        deviation = abs(loki["value"] - data["value"]) / data["value"]
        out.append(
            _target(
                "Loki request_completed vs data requests",
                "within +-5 %",
                "0 / 833",
                f"{loki['value']:.0f} / {data['value']:.0f}",
                PASS if deviation <= LOKI_TOLERANCE else FAIL,
            )
        )

    for cid, label in (
        ("redis_error_ratio", "Redis"),
        ("db_error_ratio", "PostgreSQL"),
        ("provider_error_ratio_total", "provider"),
    ):
        before, after = _value(baseline, cid), _value(candidate, cid)
        if after is None:
            out.append(
                _target(
                    f"{label} error ratio not above baseline",
                    "<= baseline",
                    "n/a",
                    "n/a",
                    INSUFFICIENT,
                )
            )
            continue
        limit = (before["value"] if before else 0.0) + EPS
        out.append(
            _target(
                f"{label} error ratio not above baseline",
                "<= baseline",
                _num(before and before["value"] * 100, " %", 2),
                _num(after["value"] * 100, " %", 2),
                PASS if after["value"] <= limit else FAIL,
            )
        )
    for route in ("options:chain", "companies:profile", "volatility:stats"):
        before, after = (
            _value(baseline, "data_hit_ratio_by_route", route=route),
            _value(candidate, "data_hit_ratio_by_route", route=route),
        )
        if before is None or after is None:
            out.append(
                _target(
                    f"Redis hit ratio {route}",
                    ">= baseline - 5 pts",
                    "n/a",
                    "n/a",
                    INSUFFICIENT,
                )
            )
            continue
        out.append(
            _target(
                f"Redis hit ratio {route}",
                ">= baseline - 5 pts",
                _num(before["value"] * 100, " %", 1),
                _num(after["value"] * 100, " %", 1),
                PASS if after["value"] >= before["value"] - HIT_RATIO_POINTS else FAIL,
            )
        )
    return out


# ---------------------------------------------------------------- markdown


def to_markdown(
    report: dict[str, Any], target_rows: list[dict[str, str]] | None
) -> str:
    b, c = report["baseline"], report["candidate"]
    lines = [
        "# Performance-Vergleich",
        "",
        f"- Baseline: `{b['evaluated_at']}` ({b['window']}, Zugriff: {b['access_path']}, App {b['app_version']})",
        f"- Kandidat: `{c['evaluated_at']}` ({c['window']}, Zugriff: {c['access_path']}, App {c['app_version']})",
        "",
    ]
    if target_rows is not None:
        lines += [
            "## Abnahmeziele",
            "",
            "| Ziel | Soll | Baseline | Kandidat | Ergebnis |",
            "|---|---|---:|---:|---|",
        ]
        lines += [
            f"| {t['target']} | {t['goal']} | {t['baseline']} | {t['candidate']} | **{t['status']}** |"
            for t in target_rows
        ]
        lines.append("")
    both = [
        r
        for r in report["rows"]
        if r["status"] == "both" and r.get("delta") is not None
    ]
    interesting = [r for r in both if r["kind"] in ("quantile", "mean", "ratio")]
    lines += [
        "## Deltas",
        "",
        "| Abfrage | Labels | Baseline | Kandidat | Delta | n (Basis/Kand.) | Gültigkeit |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for r in interesting:
        rel = f" ({r['delta_rel']:+.1%})" if r.get("delta_rel") is not None else ""
        lines.append(
            f"| {r['id']} | {_labels(r['labels'])} | {r['baseline']:.4g} | {r['candidate']:.4g} | {r['delta']:+.4g}{rel} "
            f"| {_n(r['baseline_samples'])}/{_n(r['candidate_samples'])} | {r['baseline_validity'] or '-'}/{r['candidate_validity'] or '-'} |"
        )
    new = [r for r in report["rows"] if r["status"] == "new"]
    gone = [r for r in report["rows"] if r["status"] == "gone"]
    if new or gone:
        lines += ["", f"Neu: {len(new)} Label-Sets, entfallen: {len(gone)} Label-Sets."]
    lines += ["", "## Hinweise", ""]
    if not report["flags"]:
        lines.append("Keine Auffälligkeiten.")
    for f in report["flags"]:
        lines.append(
            f"- **{f['class']}** `{f['id']}` {_labels(f['labels'])}: {f['message']} (Regel `{f['rule']}`)"
        )
    return "\n".join(lines) + "\n"


def _labels(labels: dict[str, str]) -> str:
    return ", ".join(f"{k}={v}" for k, v in labels.items()) or "-"


def _n(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument(
        "--targets", action="store_true", help="evaluate the acceptance targets"
    )
    parser.add_argument("--format", choices=("json", "md"), default="md")
    args = parser.parse_args()
    catalogue = lib.load_catalogue()
    baseline, candidate = (
        lib.load_result(args.baseline),
        lib.load_result(args.candidate),
    )
    report = compare(baseline, candidate, catalogue)
    target_rows = targets(baseline, candidate, catalogue) if args.targets else None
    if args.format == "json":
        print(json.dumps({**report, "targets": target_rows}, indent=1))
    else:
        print(to_markdown(report, target_rows), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
