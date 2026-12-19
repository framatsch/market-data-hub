#!/usr/bin/env python3
"""Export the public REST contract of the hub as a deterministic OpenAPI document.

Writes ``openapi/openapi.json`` (or checks it with ``--check``). The export is
isolated from local ``.env`` files and shell settings, drops ``/api/admin`` paths
and prunes component schemas that no remaining path references.

Usage:
    uv run python tools/export_openapi.py          # regenerate the snapshot
    uv run python tools/export_openapi.py --check  # exit 1 on drift, no write
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_PATH = REPO_ROOT / "openapi" / "openapi.json"
ADMIN_PREFIX = "/api/admin"
SNAPSHOT_VERSION = "snapshot"
SNAPSHOT_TITLE = "Market Data Hub"

# Settings that influence the generated schema; forced regardless of the caller.
FORCED_ENV = {
    "APP_ENV": "test",
    "APP_NAME": SNAPSHOT_TITLE,
    "MCP_ENABLED": "false",
    "ADMIN_AUTH_ENABLED": "false",
}


def _collect_refs(node: Any, found: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/"):
            found.add(ref.removeprefix("#/components/"))
        for value in node.values():
            _collect_refs(value, found)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, found)


def _prune_components(spec: dict[str, Any]) -> None:
    """Keep only components transitively reachable from the remaining paths."""
    components: dict[str, Any] = spec.get("components") or {}
    reachable: set[str] = set()
    pending: set[str] = set()
    _collect_refs(spec.get("paths", {}), pending)
    # Security requirements reference schemes by name, not via $ref.
    names: set[str] = set()
    for item in spec.get("paths", {}).values():
        for operation in item.values():
            if isinstance(operation, dict):
                for requirement in operation.get("security", []) or []:
                    names.update(requirement)
    for requirement in spec.get("security", []) or []:
        names.update(requirement)
    pending.update(f"securitySchemes/{name}" for name in names)

    while pending:
        ref = pending.pop()
        if ref in reachable:
            continue
        reachable.add(ref)
        kind, _, name = ref.partition("/")
        target = components.get(kind, {}).get(name)
        if target is not None:
            more: set[str] = set()
            _collect_refs(target, more)
            pending.update(more - reachable)

    for kind in list(components):
        kept = {
            name: value
            for name, value in components[kind].items()
            if f"{kind}/{name}" in reachable
        }
        if kept:
            components[kind] = kept
        else:
            del components[kind]
    if components:
        spec["components"] = components
    else:
        spec.pop("components", None)


def build_public_spec() -> dict[str, Any]:
    """Generate the public-only OpenAPI document of the FastAPI app."""
    sys.path.insert(0, str(REPO_ROOT))
    from app.main import app  # must follow the env isolation

    spec = app.openapi()
    spec["info"]["version"] = SNAPSHOT_VERSION
    spec["info"]["title"] = SNAPSHOT_TITLE
    spec["paths"] = {
        path: item
        for path, item in spec["paths"].items()
        if not path.startswith(ADMIN_PREFIX)
    }
    _prune_components(spec)
    return spec


def render(spec: dict[str, Any]) -> str:
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _isolate_environment() -> None:
    """Make settings independent from the shell environment and the repo `.env`."""
    for key in list(os.environ):
        if key in FORCED_ENV or key.startswith(
            ("ADMIN_", "MCP_", "APP_", "DATABASE_", "CACHE_")
        ):
            del os.environ[key]
    os.environ.update(FORCED_ENV)
    # pydantic-settings reads ".env" relative to the working directory.
    os.chdir(tempfile.mkdtemp(prefix="mdh-openapi-"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit non-zero when the committed snapshot differs; do not write",
    )
    parser.add_argument("--output", type=Path, default=SNAPSHOT_PATH)
    args = parser.parse_args()

    _isolate_environment()
    text = render(build_public_spec())

    if args.check:
        current = (
            args.output.read_text(encoding="utf-8") if args.output.exists() else ""
        )
        if current != text:
            print(
                f"{args.output} is stale. Regenerate with: "
                "uv run python tools/export_openapi.py",
                file=sys.stderr,
            )
            return 1
        print(f"{args.output} is up to date.")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
