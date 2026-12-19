#!/usr/bin/env python3
"""Fail when the public REST contract breaks without a new REST `BREAKING` note.

Compares ``<base>:openapi/openapi.json`` with the working-tree
``openapi/openapi.json`` using ``oasdiff breaking``. Breaking findings (exit code 1)
are only waived when ``## [Unreleased]`` in ``CHANGELOG.md`` contains a newly added,
REST-applicable ``BREAKING`` line compared to ``<base>:CHANGELOG.md``. Any other
``oasdiff`` failure (invalid arguments, parse errors) always fails.

Pure Python stdlib: no third-party or ``app/`` imports.

Usage:
    python3 tools/check_api_breaking.py --base origin/main
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = "openapi/openapi.json"
SEVERITY_FILE = "openapi/oasdiff-severity.txt"
CHANGELOG = "CHANGELOG.md"

OASDIFF_HINT = (
    "oasdiff binary not found. Install it from "
    "https://github.com/oasdiff/oasdiff/releases (or `go install "
    "github.com/oasdiff/oasdiff@latest`), then pass --oasdiff <path> or set "
    "OASDIFF_BIN."
)

# Scopes that do not concern the REST contract: they never waive a REST break.
REST_SCOPES = {"api", "rest"}

_UNRELEASED_RE = re.compile(r"^##\s*\[unreleased\]", re.IGNORECASE)
_NEXT_SECTION_RE = re.compile(r"^##\s*\[")
_BREAKING_RE = re.compile(
    r"^\s*[-*+]\s*(?:\*\*|__)?\s*(?:\u26a0\ufe0f?\s*)?breaking\b"
    r"\s*(?:\((?P<scope>[^)]*)\))?",
    re.IGNORECASE,
)


def unreleased_section(text: str) -> list[str]:
    """Lines of the `## [Unreleased]` section (without the heading)."""
    lines: list[str] = []
    inside = False
    for line in text.splitlines():
        if _UNRELEASED_RE.match(line):
            inside = True
            continue
        if inside and _NEXT_SECTION_RE.match(line):
            break
        if inside:
            lines.append(line)
    return lines


def is_rest_breaking(line: str) -> bool:
    """True for BREAKING lines without a scope or scoped to `api` / `rest`."""
    match = _BREAKING_RE.match(line)
    if not match:
        return False
    scope = match.group("scope")
    if scope is None:
        return True
    parts = {part.strip().lower() for part in scope.split(",")}
    return bool(parts & REST_SCOPES)


def new_rest_breaking_lines(base_text: str, current_text: str) -> list[str]:
    """REST-applicable BREAKING lines present in `current` beyond those in `base`."""
    base = Counter(
        line.strip() for line in unreleased_section(base_text) if is_rest_breaking(line)
    )
    current = Counter(
        line.strip()
        for line in unreleased_section(current_text)
        if is_rest_breaking(line)
    )
    return sorted((current - base).elements())


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=False
    )


def _find_oasdiff(explicit: str | None) -> str | None:
    candidate = explicit or os.environ.get("OASDIFF_BIN")
    if candidate:
        return candidate if shutil.which(candidate) else None
    return shutil.which("oasdiff")


def run(base: str, repo: Path, oasdiff_arg: str | None) -> int:
    if _git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode:
        print(
            f"ERROR: base ref '{base}' cannot be resolved to a commit "
            "(typo, or not fetched: use fetch-depth: 0).",
            file=sys.stderr,
        )
        return 2

    if _git(repo, "cat-file", "-e", f"{base}:{SNAPSHOT}").returncode:
        print(f"No baseline: {base} has no {SNAPSHOT}; nothing to compare.")
        return 0

    current_spec = repo / SNAPSHOT
    if not current_spec.exists():
        print(f"ERROR: {SNAPSHOT} is missing in the working tree.", file=sys.stderr)
        return 2

    oasdiff = _find_oasdiff(oasdiff_arg)
    if oasdiff is None:
        print(f"ERROR: {OASDIFF_HINT}", file=sys.stderr)
        return 2

    base_spec_text = _git(repo, "show", f"{base}:{SNAPSHOT}").stdout
    with tempfile.TemporaryDirectory(prefix="mdh-api-base-") as tmp:
        base_spec = Path(tmp) / "openapi-base.json"
        base_spec.write_text(base_spec_text, encoding="utf-8")
        result = subprocess.run(
            [
                oasdiff,
                "breaking",
                str(base_spec),
                str(current_spec),
                "--fail-on",
                "ERR",
                "--severity-levels",
                str(repo / SEVERITY_FILE),
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )

    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)

    if result.returncode == 0:
        print("OK: no breaking changes in the public REST contract.")
        return 0
    if result.returncode != 1:
        print(
            f"ERROR: oasdiff failed with exit code {result.returncode} "
            "(not a breaking-change finding; cannot be waived by CHANGELOG.md).",
            file=sys.stderr,
        )
        return 1

    base_changelog = _git(repo, "show", f"{base}:{CHANGELOG}")
    base_text = base_changelog.stdout if base_changelog.returncode == 0 else ""
    changelog = repo / CHANGELOG
    current_text = changelog.read_text(encoding="utf-8") if changelog.exists() else ""
    added = new_rest_breaking_lines(base_text, current_text)
    if added:
        print("Breaking REST changes acknowledged by new CHANGELOG entries:")
        for line in added:
            print(f"  {line}")
        return 0

    print(
        "FAIL: breaking REST changes found, but `## [Unreleased]` in CHANGELOG.md "
        "has no newly added REST-applicable BREAKING line.\n"
        "Add e.g. `- **BREAKING:** <route>: <change>; VisioTrade: <required "
        "change>; TradeSensei: <required change>`. Scoped entries such as "
        "`BREAKING (config)` do not count.",
        file=sys.stderr,
    )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="git ref to compare against")
    parser.add_argument("--oasdiff", help="path to the oasdiff binary (or OASDIFF_BIN)")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args()
    return run(args.base, args.repo, args.oasdiff)


if __name__ == "__main__":
    raise SystemExit(main())
