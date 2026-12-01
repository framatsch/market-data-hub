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

"""Consistency checks for doc/observability/mdh-dashboard.json."""

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "doc" / "observability" / "mdh-dashboard.json"
CATALOGUE = ROOT / "doc" / "perf" / "queries.yaml"


@pytest.fixture(scope="module")
def dashboard() -> dict:
    return json.loads(DASHBOARD.read_text(encoding="utf-8"))


def _panels(dashboard: dict) -> list[dict]:
    return dashboard["panels"]


def _prom_targets(dashboard: dict):
    for panel in _panels(dashboard):
        if panel.get("datasource", {}).get("type") != "prometheus":
            continue
        for target in panel.get("targets", []):
            yield panel, target


def _normalise(query: str) -> str:
    """Replace dashboard variables by .* and drop match-all matchers."""
    query = re.sub(r'=~"\$(channel|route|provider|source)"', '=~".*"', query)
    query = re.sub(r'\w+=~"\.\*"\s*,?\s*', "", query)
    query = re.sub(r",\s*}", "}", query)
    query = re.sub(r"\{\s*\}", "", query)
    return re.sub(r"\s+", " ", query).strip()


def test_dashboard_is_valid_and_identified(dashboard):
    assert dashboard["uid"] == "mdh-data-sources"
    names = {v["name"] for v in dashboard["templating"]["list"]}
    assert {"DS_PROMETHEUS", "DS_LOKI", "route"} <= names
    assert "endpoint" not in names
    route = next(v for v in dashboard["templating"]["list"] if v["name"] == "route")
    assert route["query"]["query"] == "label_values(mdh_data_requests_total, route)"
    assert route["allValue"] == ".*"


def test_prometheus_queries_do_not_use_endpoint_label(dashboard):
    for panel, target in _prom_targets(dashboard):
        text = target.get("expr", "") + target.get("legendFormat", "")
        assert not re.search(r"\b(exported_)?endpoint\b", text), panel["title"]
    for panel in _panels(dashboard):
        if panel.get("datasource", {}).get("type") == "prometheus":
            assert "endpoint" not in json.dumps(panel.get("transformations", [])), panel["title"]


def test_loki_defaults_and_route_filter(dashboard):
    selector = next(
        v for v in dashboard["templating"]["list"] if v["name"] == "loki_selector"
    )
    assert selector["query"] == '{namespace="market-data-hub", container="app"}'
    for panel in _panels(dashboard):
        if panel.get("datasource", {}).get("type") != "loki":
            continue
        for target in panel["targets"]:
            expr = target["expr"]
            assert '| json | __error__="" | event=~' in expr, panel["title"]
            assert 'endpoint=~"$route"' in expr, panel["title"]


def test_catalogue_panels_use_catalogue_queries(dashboard):
    catalogue = {
        q["id"]: q for q in yaml.safe_load(CATALOGUE.read_text(encoding="utf-8"))["queries"]
    }
    checked = 0
    for panel, target in _prom_targets(dashboard):
        cid = target.get("catalogue_id")
        if cid is None:
            continue
        assert cid in catalogue, f"{panel['title']}: unknown catalogue id {cid}"
        expected = _normalise(catalogue[cid]["query"].replace("{{window}}", "$__range"))
        assert _normalise(target["expr"]) == expected, f"{panel['title']} / {cid}"
        checked += 1
    assert checked >= 15


def test_panel_ids_unique_and_grid_without_overlap(dashboard):
    panels = _panels(dashboard)
    ids = [p["id"] for p in panels]
    assert len(ids) == len(set(ids))

    cells: dict[tuple[int, int], str] = {}
    for panel in panels:
        grid = panel["gridPos"]
        assert 0 <= grid["x"] and grid["x"] + grid["w"] <= 24, panel["title"]
        for x in range(grid["x"], grid["x"] + grid["w"]):
            for y in range(grid["y"], grid["y"] + grid["h"]):
                other = cells.get((x, y))
                assert other is None, f"{panel['title']} overlaps {other}"
                cells[(x, y)] = panel["title"]


def test_removed_panels_stay_removed(dashboard):
    titles = " | ".join(p["title"] for p in _panels(dashboard))
    assert "B4 Redis hit ratio per" not in titles
    assert "B4 Latency heatmap" in titles
    assert "A8 Provider rate-limit rejections" in titles


def test_deploy_annotation_comes_from_metrics(dashboard):
    """Deploy markers survive a Grafana restart: derived from kube-state-metrics."""
    annotations = dashboard["annotations"]["list"]
    assert any(a.get("builtIn") == 1 for a in annotations)
    deploy = next(a for a in annotations if a.get("name") == "MDH deploys")
    assert deploy["datasource"]["uid"] == "${DS_PROMETHEUS}"
    assert "kube_pod_container_info" in deploy["expr"]
    assert "count by (image_spec)" in deploy["expr"]
    assert "offset $__interval" in deploy["expr"]
