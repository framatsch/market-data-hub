import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "check_api_breaking.py"
_spec = importlib.util.spec_from_file_location("check_api_breaking", SCRIPT)
assert _spec and _spec.loader
cab = importlib.util.module_from_spec(_spec)
sys.modules["check_api_breaking"] = cab
_spec.loader.exec_module(cab)


def _changelog(*lines: str) -> str:
    body = "\n".join(lines)
    return f"# Changelog\n\n## [Unreleased]\n{body}\n\n## [1.0.0] - 2026-01-01\n- **BREAKING:** old\n"


# --- changelog parsing -------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "- **BREAKING:** removed field",
        "- **Breaking**: removed field",
        "- ⚠ Breaking: removed field",
        "- BREAKING: removed field",
        "- **BREAKING (api):** removed field",
        "- **BREAKING (rest):** removed field",
        "* breaking (REST): removed field",
    ],
)
def test_rest_applicable_breaking_lines(line: str) -> None:
    assert cab.is_rest_breaking(line)


@pytest.mark.parametrize(
    "line",
    [
        "- **BREAKING (config):** env renamed",
        "- **BREAKING (metrics):** metric renamed",
        "- **BREAKING (mcp):** tool renamed",
        "- **BREAKING (csv):** column order",
        "- **BREAKING (ws):** message",
        "- Fixed something that is not breaking",
        "- Added a field",
    ],
)
def test_non_rest_lines_are_ignored(line: str) -> None:
    assert not cab.is_rest_breaking(line)


def test_only_unreleased_section_counts() -> None:
    text = _changelog("- Added x")
    assert cab.unreleased_section(text) == ["- Added x", ""]
    assert cab.new_rest_breaking_lines(text, text) == []


def test_new_lines_diff_against_base() -> None:
    old = "- **BREAKING:** earlier break"
    base = _changelog(old)
    assert cab.new_rest_breaking_lines(base, base) == []
    current = _changelog(old, "- **BREAKING:** new break")
    assert cab.new_rest_breaking_lines(base, current) == ["- **BREAKING:** new break"]
    assert cab.new_rest_breaking_lines("", current) == sorted(
        [old, "- **BREAKING:** new break"]
    )


# --- end to end with real git and a fake oasdiff -----------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "openapi").mkdir()
    (tmp_path / "openapi" / "openapi.json").write_text('{"v": 1}\n')
    (tmp_path / "openapi" / "oasdiff-severity.txt").write_text("")
    (tmp_path / "CHANGELOG.md").write_text(_changelog("- Added x"))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "openapi" / "openapi.json").write_text('{"v": 2}\n')
    return tmp_path


@pytest.fixture
def fake_oasdiff(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("bin") / "oasdiff"
    path.write_text(
        '#!/bin/sh\necho "FINDING: removed property option_root"\n'
        'echo "parse detail" >&2\nexit "${FAKE_OASDIFF_RC:-0}"\n'
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _run(repo: Path, base: str, oasdiff: Path | None, rc: int = 0, **kw):
    env = {**os.environ, "FAKE_OASDIFF_RC": str(rc)}
    env.pop("OASDIFF_BIN", None)
    cmd = [sys.executable, str(SCRIPT), "--base", base, "--repo", str(repo)]
    if oasdiff:
        cmd += ["--oasdiff", str(oasdiff)]
    return subprocess.run(
        cmd, capture_output=True, text=True, env={**env, **kw}, check=False
    )


def test_pass_when_no_findings(repo: Path, fake_oasdiff: Path) -> None:
    result = _run(repo, "HEAD", fake_oasdiff, rc=0)
    assert result.returncode == 0
    assert "FINDING" in result.stdout


def test_break_without_changelog_fails(repo: Path, fake_oasdiff: Path) -> None:
    result = _run(repo, "HEAD", fake_oasdiff, rc=1)
    assert result.returncode == 1
    assert "FINDING" in result.stdout


def test_new_breaking_line_acknowledges_and_prints_findings(
    repo: Path, fake_oasdiff: Path
) -> None:
    (repo / "CHANGELOG.md").write_text(
        _changelog("- Added x", "- **BREAKING:** removed option_root")
    )
    result = _run(repo, "HEAD", fake_oasdiff, rc=1)
    assert result.returncode == 0
    assert "FINDING" in result.stdout


def test_non_rest_scope_does_not_waive(repo: Path, fake_oasdiff: Path) -> None:
    (repo / "CHANGELOG.md").write_text(
        _changelog("- Added x", "- **BREAKING (config):** env renamed")
    )
    assert _run(repo, "HEAD", fake_oasdiff, rc=1).returncode == 1


def test_pre_existing_breaking_line_in_base_does_not_waive(
    repo: Path, fake_oasdiff: Path
) -> None:
    (repo / "CHANGELOG.md").write_text(_changelog("- **BREAKING:** earlier"))
    _git(repo, "commit", "-q", "-am", "earlier break")
    (repo / "openapi" / "openapi.json").write_text('{"v": 3}\n')
    assert _run(repo, "HEAD", fake_oasdiff, rc=1).returncode == 1


@pytest.mark.parametrize("rc", [101, 102])
def test_oasdiff_errors_are_never_waived(
    repo: Path, fake_oasdiff: Path, rc: int
) -> None:
    (repo / "CHANGELOG.md").write_text(
        _changelog("- **BREAKING:** removed option_root")
    )
    result = _run(repo, "HEAD", fake_oasdiff, rc=rc)
    assert result.returncode == 1
    assert "parse detail" in result.stderr
    assert str(rc) in result.stderr


def test_valid_ref_without_baseline_passes(repo: Path) -> None:
    _git(repo, "rm", "-q", "-r", "--cached", "openapi")
    _git(repo, "commit", "-q", "-m", "drop snapshot")
    _git(repo, "tag", "nosnap")
    (repo / "openapi" / "openapi.json").write_text('{"v": 2}\n')
    result = _run(repo, "nosnap", None)
    assert result.returncode == 0
    assert "No baseline" in result.stdout


def test_invalid_ref_fails(repo: Path, fake_oasdiff: Path) -> None:
    result = _run(repo, "does-not-exist", fake_oasdiff)
    assert result.returncode != 0
    assert "cannot be resolved" in result.stderr


def test_missing_oasdiff_binary_fails_with_hint(repo: Path, tmp_path: Path) -> None:
    import shutil

    git_only = tmp_path / "git-only"
    git_only.mkdir()
    (git_only / "git").symlink_to(shutil.which("git") or "git")
    result = _run(repo, "HEAD", None, PATH=str(git_only))
    assert result.returncode != 0
    assert "oasdiff binary not found" in result.stderr
