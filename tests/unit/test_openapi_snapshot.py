import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPORT = REPO_ROOT / "tools" / "export_openapi.py"
SNAPSHOT = REPO_ROOT / "openapi" / "openapi.json"


def _export(tmp_path: Path, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = tmp_path / "openapi.json"
    full_env = {**os.environ, **(env or {})}
    result = subprocess.run(
        [sys.executable, str(EXPORT), "--output", str(out)],
        capture_output=True,
        text=True,
        env=full_env,
        cwd=tmp_path,
        check=False,
    )
    text = out.read_text(encoding="utf-8") if out.exists() else ""
    return result.returncode, text, result.stderr


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> str:
    code, text, err = _export(tmp_path_factory.mktemp("export"))
    assert code == 0, err
    return text


def test_snapshot_is_up_to_date(generated: str) -> None:
    committed = SNAPSHOT.read_text(encoding="utf-8")
    assert committed == generated, (
        "openapi/openapi.json is stale. Regenerate with: "
        "uv run python tools/export_openapi.py"
    )


def test_snapshot_contains_only_public_contract(generated: str) -> None:
    spec = json.loads(generated)
    assert spec["info"]["title"] == "Market Data Hub"
    assert spec["info"]["version"] == "snapshot"
    assert not [p for p in spec["paths"] if p.startswith(("/api/admin", "/mcp"))]
    for path in ("/health", "/metrics", "/market-status", "/providers"):
        assert path in spec["paths"]
    assert generated.endswith("\n")


def test_typed_public_routes(generated: str) -> None:
    spec = json.loads(generated)

    def ref(path: str) -> str:
        schema = spec["paths"][path]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        return schema["$ref"]

    assert ref("/prices/{symbol}/last").endswith("ResponseEnvelope_PriceQuote_")
    assert ref("/prices/{symbol}/history").endswith("ResponseEnvelope_list_PriceBar__")
    assert ref("/options/{symbol}/quote/{option_id}").endswith(
        "ResponseEnvelope_OptionQuote_"
    )
    capabilities = {
        "price",
        "company",
        "options",
        "news",
        "volatility",
        "earnings_upcoming",
        "earnings_history",
        "earnings",
    }
    schemas = spec["components"]["schemas"]
    assert set(schemas["ProviderDefaults"]["properties"]) == capabilities
    assert set(schemas["AvailableProviders"]["properties"]) == capabilities


def test_export_is_environment_independent(generated: str, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("APP_NAME=Other\nMCP_ENABLED=true\n")
    code, text, err = _export(
        tmp_path,
        {"MCP_ENABLED": "true", "APP_NAME": "Custom Name", "APP_ENV": "prod"},
    )
    assert code == 0, err
    assert text == generated


def test_check_mode_reports_drift(tmp_path: Path) -> None:
    stale = tmp_path / "openapi.json"
    stale.write_text("{}\n")
    result = subprocess.run(
        [sys.executable, str(EXPORT), "--check", "--output", str(stale)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 1
    assert "uv run python tools/export_openapi.py" in result.stderr
    assert stale.read_text() == "{}\n"
