import json
import re
import tomllib
from pathlib import Path

from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]


def _pyproject_version() -> str:
    with open(ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["project"]["version"]


def _same(left: str, right: str) -> bool:
    """Release candidates are written `1.10.0-rc.1` (SemVer, npm, git tag) and
    `1.10.0rc1` (PEP 440, uv.lock): compare them as versions, not as strings."""
    return Version(left) == Version(right)


def test_uv_lock_matches_pyproject_version():
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    match = re.search(
        r'^name = "market-data-hub"\nversion = "([^"]+)"', lock, re.MULTILINE
    )
    assert match, "market-data-hub entry not found in uv.lock"
    assert _same(match.group(1), _pyproject_version())


def test_admin_package_versions_match_pyproject_version():
    expected = _pyproject_version()
    package = json.loads((ROOT / "admin/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "admin/package-lock.json").read_text(encoding="utf-8"))

    assert _same(package["version"], expected)
    assert _same(lock["version"], expected)
    assert _same(lock["packages"][""]["version"], expected)
