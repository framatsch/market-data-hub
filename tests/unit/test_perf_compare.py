# market-data-hub - FastAPI data service for market and company data
# Copyright (C) 2026  Market Data Hub Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""scripts/perf_compare.py with the 2026-11-30 baseline as fixture."""

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import perf_compare as pc
import perf_lib as lib

BASELINE_FILE = ROOT / "doc" / "perf" / "baselines" / "2026-11-30T1805Z-24h.json"


@pytest.fixture
def catalogue():
    return lib.load_catalogue()


@pytest.fixture
def baseline():
    return lib.load_result(BASELINE_FILE)


@pytest.fixture
def candidate(baseline):
    later = copy.deepcopy(baseline)
    later["evaluated_at"] = "2026-12-03T21:00:00Z"
    later["effective_window_start"] = "2026-12-02T14:30:00Z"
    return later


def set_value(result, cid, labels, value, samples=None):
    for row in result["results"][cid]["values"]:
        if row["labels"] == labels:
            row["value"] = value
            if samples is not None:
                row["samples"] = samples
            return
    raise AssertionError(f"{cid} {labels} not found")


def flags(report, rule=None, cid=None):
    return [
        f
        for f in report["flags"]
        if (rule is None or f["rule"] == rule) and (cid is None or f["id"] == cid)
    ]


def test_current_names_an_existing_baseline():
    current = lib.current_baseline_path()
    assert current.parent == BASELINE_FILE.parent
    assert current.is_file()


def test_converted_initial_baseline_is_kept(baseline):
    assert baseline["effective_window_start"] == "2026-11-30T08:02:00Z"
    assert baseline["evaluated_at"] == "2026-11-30T18:05:44Z"


def test_two_samples_are_insufficient_and_raise_no_regression(
    catalogue, baseline, candidate
):
    labels = {"route": "earnings:next", "source": "postgres+provider"}
    set_value(
        candidate, "data_p95_by_route_source", labels, 60.0, samples=2
    )  # absurd jump

    report = pc.compare(baseline, candidate, catalogue)

    insufficient = flags(report, "quantile-insufficient", "data_p95_by_route_source")
    assert any(f["labels"] == labels for f in insufficient)
    assert not [
        f for f in flags(report, "quantile-regression") if f["labels"] == labels
    ]


def test_regression_needs_20_percent_and_50_ms(catalogue, baseline, candidate):
    set_value(
        candidate, "data_p95_by_source", {"source": "postgres+provider"}, 3.2
    )  # +32 %, +770 ms
    set_value(
        candidate, "data_p95_by_source", {"source": "redis"}, 0.0594
    )  # +31 %, but only +14 ms
    set_value(candidate, "data_p95_by_source", {"source": "postgres"}, 0.62)  # +3 %

    report = pc.compare(baseline, candidate, catalogue)

    hit = [f["labels"]["source"] for f in flags(report, "quantile-regression")]
    assert hit == ["postgres+provider"]


def test_improvement_is_not_a_regression(catalogue, baseline, candidate):
    set_value(candidate, "data_p95_by_source", {"source": "postgres+provider"}, 1.1)

    report = pc.compare(baseline, candidate, catalogue)
    row = next(
        r
        for r in report["rows"]
        if r["id"] == "data_p95_by_source"
        and r["labels"] == {"source": "postgres+provider"}
    )

    assert row["delta"] == pytest.approx(1.1 - 2.4315217, abs=1e-3)
    assert row["delta_rel"] == pytest.approx(-0.547, abs=1e-3)
    assert not flags(report, "quantile-regression")


def test_error_and_hit_ratio_regressions(catalogue, baseline, candidate):
    set_value(candidate, "provider_error_ratio_total", {}, 0.0245 + 0.012)
    set_value(
        candidate, "data_hit_ratio_by_route", {"route": "options:chain"}, 0.40 - 0.06
    )

    report = pc.compare(baseline, candidate, catalogue)

    assert flags(report, "error-ratio-regression", "provider_error_ratio_total")
    assert flags(report, "hit-ratio-regression", "data_hit_ratio_by_route")


def test_deploy_marker_inside_window_makes_quantiles_artefacts(
    catalogue, baseline, candidate
):
    catalogue["deploy_markers"] = {"labels": [], "buckets": ["2026-12-03T10:00:00Z"]}
    candidate["effective_window_start"] = "2026-12-02T14:30:00Z"
    set_value(candidate, "data_p95_by_source", {"source": "postgres+provider"}, 9.0)

    report = pc.compare(baseline, candidate, catalogue)

    assert flags(report, "window-spans-deploy-marker")
    assert flags(report, "bucket-cutover", "data_p95_by_source")
    assert not flags(report, "quantile-regression")
    # means and ratios are still compared
    assert any(
        r["id"] == "data_mean_by_source" and r["status"] == "both"
        for r in report["rows"]
    )


def test_marker_before_the_window_is_ignored(catalogue, baseline, candidate):
    catalogue["deploy_markers"] = {"labels": [], "buckets": ["2026-11-29T00:00:00Z"]}
    report = pc.compare(baseline, candidate, catalogue)
    assert not flags(report, "window-spans-deploy-marker")


def test_bucket_edge_quantiles_are_flagged(catalogue, baseline, candidate):
    report = pc.compare(baseline, candidate, catalogue)
    edge = flags(report, "quantile-bucket_edge", "data_p95_by_source")
    assert {f["labels"]["source"] for f in edge} == {"provider"}  # exactly 2.0 s


def test_provider_timeouts_and_empty_row_f_are_reported(catalogue, baseline, candidate):
    report = pc.compare(baseline, candidate, catalogue)

    timeouts = flags(report, "provider-timeout")
    assert timeouts and timeouts[0]["values"]["count"] == 12
    assert timeouts[0]["labels"]["provider"] == "schwab"
    empty = flags(report, "row-f-empty")
    assert empty and "Row F has no source events" in empty[0]["message"]


def test_loki_deviation_over_five_percent(catalogue, baseline, candidate):
    candidate["results"]["loki_request_completed_count"]["values"] = [
        {"labels": {}, "value": 700.0, "samples": 700.0}
    ]
    report = pc.compare(baseline, candidate, catalogue)
    assert flags(report, "loki-deviation")
    candidate["results"]["loki_request_completed_count"]["values"][0]["value"] = 820.0
    assert not flags(pc.compare(baseline, candidate, catalogue), "loki-deviation")


def test_new_and_gone_label_sets(catalogue, baseline, candidate):
    candidate["results"]["data_count_by_source"]["values"].append(
        {"labels": {"source": "memory"}, "value": 5.0, "samples": 5.0}
    )
    candidate["results"]["data_count_by_source"]["values"] = [
        r
        for r in candidate["results"]["data_count_by_source"]["values"]
        if r["labels"] != {"source": "redis"}
    ]
    report = pc.compare(baseline, candidate, catalogue)
    status = {
        r["labels"]["source"]: r["status"]
        for r in report["rows"]
        if r["id"] == "data_count_by_source"
    }
    assert status["memory"] == "new" and status["redis"] == "gone"


def test_empty_catalogue_query_is_an_artefact(catalogue, baseline, candidate):
    candidate["results"]["data_count_by_source"]["values"] = []
    report = pc.compare(baseline, candidate, catalogue)
    assert flags(report, "no-series", "data_count_by_source")


def test_targets_fail_on_baseline_data(catalogue, baseline):
    rows = {t["target"]: t["status"] for t in pc.targets(baseline, baseline, catalogue)}
    assert rows["postgres+provider p95"] == "FAIL"
    assert rows["store transactions per store answer"] == "FAIL"
    assert rows["Schwab timeout + rate_limited at peak >= 6 req/s"] == "FAIL"
    assert rows["non-row panels with data"] == "manual"
    assert rows["Redis error ratio not above baseline"] == "PASS"


def test_targets_pass_for_an_improved_window(catalogue, baseline, candidate):
    set_value(candidate, "data_p95_by_source", {"source": "postgres+provider"}, 1.45)
    set_value(candidate, "data_p99_by_source", {"source": "postgres+provider"}, 3.1)
    set_value(candidate, "data_p95_by_source", {"source": "postgres"}, 0.2)
    candidate["results"]["db_count_total"]["values"][0]["value"] = 300.0
    candidate["results"]["provider_calls"]["values"] = [
        r
        for r in candidate["results"]["provider_calls"]["values"]
        if r["labels"]["status"] != "timeout"
    ]
    set_value(candidate, "provider_error_ratio_total", {}, 0.004, samples=500)
    candidate["results"]["loki_request_completed_count"]["values"] = [
        {"labels": {}, "value": 830.0, "samples": 830.0}
    ]

    rows = {
        t["target"]: t["status"] for t in pc.targets(baseline, candidate, catalogue)
    }

    assert (
        rows["postgres+provider p95"]
        == rows["postgres+provider p99"]
        == rows["postgres p95"]
        == "PASS"
    )
    assert rows["store transactions per store answer"] == "PASS"
    assert rows["Schwab timeout + rate_limited at peak >= 6 req/s"] == "PASS"
    assert rows["provider error ratio (A6)"] == "PASS"
    assert rows["Loki request_completed vs data requests"] == "PASS"


def test_p99_target_is_insufficient_below_200_samples(catalogue, baseline, candidate):
    set_value(
        candidate,
        "data_p99_by_source",
        {"source": "postgres+provider"},
        3.0,
        samples=120,
    )
    rows = {
        t["target"]: t["status"] for t in pc.targets(baseline, candidate, catalogue)
    }
    assert rows["postgres+provider p99"] == "insufficient"


def test_markdown_report_is_german_and_lists_flags(catalogue, baseline, candidate):
    report = pc.compare(baseline, candidate, catalogue)
    text = pc.to_markdown(report, pc.targets(baseline, candidate, catalogue))
    assert (
        "# Performance-Vergleich" in text
        and "## Abnahmeziele" in text
        and "## Hinweise" in text
    )
    assert "Row F has no source events" in text


def test_window_helpers():
    assert lib.parse_window("24h").total_seconds() == 86400
    assert lib.parse_window("7d").days == 7
    with pytest.raises(ValueError):
        lib.parse_window("yesterday")
    assert lib.render(
        'rate(x{a="b"}[{{window}}]) by (route)', "1h", "exported_endpoint"
    ) == ('rate(x{a="b"}[1h]) by (exported_endpoint)')


def test_derive_samples_projects_counts_onto_groups(catalogue):
    results = {
        "data_count_by_route_source": {
            "values": [
                {"labels": {"route": "a", "source": "redis"}, "value": 3.0},
                {"labels": {"route": "a", "source": "provider"}, "value": 2.0},
            ]
        },
        "data_hit_ratio_by_route": {
            "values": [{"labels": {"route": "a"}, "value": 0.6}]
        },
    }
    lib.derive_samples(results, catalogue)
    assert results["data_hit_ratio_by_route"]["values"][0]["samples"] == 5.0
