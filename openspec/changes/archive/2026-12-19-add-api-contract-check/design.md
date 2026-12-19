## Context

FastAPI generates `/openapi.json` from the routers in `app/main.py`. The public data API lives at `/prices`, `/companies`, `/earnings`, `/options`, `/volatility`, plus meta routes (`/health`, `/metrics`, `/market-status`, `/providers`). `/api/admin/*` serves only the bundled Admin SPA. The MCP router is mounted only when `MCP_ENABLED=true`, and `/admin` SPA routes use `include_in_schema=False`.

Today, `/prices/{symbol}/last`, `/prices/{symbol}/history`, and `/options/{symbol}/quote/{option_id}` omit `response_model` (emitting empty/untyped 200 schemas), and `/providers` uses `ResponseEnvelope[dict[str, Any]]`. All four must be typed for the OpenAPI contract check to protect their payloads.

The same check is planned for `../order-hub` (change `adopt-problem-details-errors`, section 1); both repositories should behave consistently, and the tighter rules adopted here (export-time admin filtering, diff-based REST-scoped changelog check, Pydantic severity overrides) can be mirrored back to `order-hub`.

## Goals / Non-Goals

**Goals**
- Every public JSON endpoint has a concrete Pydantic response schema in OpenAPI.
- Breaking changes to the public REST contract are detected in CI before a release.
- An intended break stays possible but must be acknowledged by a new REST-applicable changelog entry.
- No wire-format change, no new Python dependency.

**Non-Goals**
- URL versioning (`/v1`).
- Changing the error format (RFC 9457 Problem Details is not planned for MDH).
- Checking CSV columns, MCP tool schemas or WebSocket messages.
- Changing `format: str` query parameters to `Literal["json", "csv"]` on routes that currently accept case-insensitive strings.
- Documenting 4xx/5xx `ErrorResponse` payloads in OpenAPI.

## Decisions

### 1. Complete public response schemas

Add explicit `response_model` declarations so every public JSON route exposes its real Pydantic payload in OpenAPI (FastAPI bypasses `response_model` when a handler returns `Response` or `StreamingResponse`, leaving CSV paths unaffected):
- `GET /prices/{symbol}/last` → `response_model=ResponseEnvelope[PriceQuote]`
- `GET /prices/{symbol}/history` → `response_model=ResponseEnvelope[list[PriceBar]]`
- `GET /options/{symbol}/quote/{option_id}` → `response_model=ResponseEnvelope[OptionQuote]`
- `GET /providers` → `response_model=ResponseEnvelope[ProvidersResponse]`

Add `ProviderDefaults`, `AvailableProviders`, and `ProvidersResponse` in `app/models/common.py`, modelling all eight capability keys explicitly (`price`, `company`, `options`, `news`, `volatility`, `earnings_upcoming`, `earnings_history`, `earnings`) so removing or renaming a capability key is caught as a breaking change.

### 2. Deterministic public-only snapshot

`tools/export_openapi.py` isolates local `.env` and shell environment overrides before importing `app.main`: it runs with `APP_ENV=test`, `APP_NAME="Market Data Hub"`, `MCP_ENABLED=false`, and `ADMIN_AUTH_ENABLED=false`, and avoids reading the repository `.env` (for example by switching to a clean temporary working directory or disabling `env_file` prior to importing settings) so `_validate_production_admin_auth` never fails and `info.title` never drifts.

After calling `app.openapi()`, the script:
- replaces `info.version` with the constant `"snapshot"` so a version bump alone does not change the file;
- removes every path starting with `/api/admin`;
- removes component schemas (and `securitySchemes`, if any) not transitively reachable via `$ref` from the remaining paths;
- writes JSON with `sort_keys=True`, `indent=2`, and a trailing newline to `openapi/openapi.json`.

`--check` exits non-zero on drift without writing. `tests/unit/test_openapi_snapshot.py` invokes `tools/export_openapi.py` in a subprocess so already-imported `app.main` state in pytest cannot pollute settings.

Rationale for export-time filtering: 33 of 52 routes (63%) are `/api/admin/*`, and Admin and SPA change together in one release. Filtering at export time eliminates snapshot churn on admin-only PRs and keeps `openapi/openapi.json` strictly as the public consumer contract. Meta routes (`/health`, `/metrics`, `/market-status`, `/providers`) stay in scope.

### 3. Pydantic-aware breaking detection and diff-based changelog gate

- `tools/check_api_breaking.py` is pure Python stdlib (no `app/` imports or third-party dependencies). It accepts `--base <git-ref>` and an optional `--oasdiff` flag (or `OASDIFF_BIN` env var), exiting non-zero with clear installation instructions if the binary is not found locally.
- Base validation: first verify `<git-ref>` resolves to a valid commit (`git rev-parse --verify --quiet <ref>^{commit}`), failing non-zero if invalid or unfetched. Only when `<ref>` is a valid commit without `openapi/openapi.json` (`git cat-file -e <ref>:openapi/openapi.json` fails) does the check pass with a notice.
- Severity overrides: commit `openapi/oasdiff-severity.txt` containing:
  - `response-optional-property-removed err`
  - `response-property-became-optional err`
  Pydantic v2 omits every defaulted field (`= None`, `= "unknown"`, `= False`) — including `option_root`, `bid`, `ask`, Greeks, and `ResponseEnvelope.data`/`meta` — from JSON Schema `required`. Stock `oasdiff` classifies optional response property removal as `INFO`, which would silently miss breaking removals on these fields.
- Invocation: `oasdiff breaking <base_tmp> openapi/openapi.json --fail-on ERR --severity-levels openapi/oasdiff-severity.txt`.
- Exit code handling: `0` = pass; `1` = breaking findings (eligible for changelog acknowledgement); any other non-zero exit code (such as `101` invalid args or `102` parse error) = unconditional failure, never waived by `CHANGELOG.md`.
- Diff-based, REST-scoped changelog acknowledgement: parse the `## [Unreleased]` section (up to the next `## [` heading) in both working-tree `CHANGELOG.md` and `<base>:CHANGELOG.md` (treated as empty if absent at `<base>`). Match REST-applicable `BREAKING` lines: case-insensitive `BREAKING` with no parenthesized scope qualifier (including `- **BREAKING:**`, `- **Breaking**:`, `- ⚠ Breaking:`) or with `(api)` / `(rest)`, while ignoring explicitly non-REST qualifiers such as `(config)`, `(metrics)`, `(mcp)`, `(csv)`, `(ws)`. Waive exit code `1` only when working-tree `## [Unreleased]` contains at least one newly added REST-applicable `BREAKING` line compared to `<base>`, so an earlier merged break remaining in `Unreleased` cannot waive subsequent PRs.
- Findings from `oasdiff` are always printed, including when acknowledged.

Alternative rejected: compare against the latest release tag. A per-PR or per-push base reports the break in the change that introduces it.

### 4. Lightweight CI job (`api-contract`)

Independent job `api-contract` on `ubuntu-latest` with `if: "!startsWith(github.ref, 'refs/tags/')"` (skips `v*` tag pushes):
- checkout with `fetch-depth: 0`;
- pure stdlib `python3` (no `uv sync`, no `libopenblas-dev`);
- download a pinned `oasdiff` release binary and verify its SHA-256 checksum;
- base ref: `origin/${{ github.base_ref }}` on `pull_request`; on branch `push`, `${{ github.event.before }}` when non-zero and reachable (`git cat-file -e "$BASE^{commit}"`), falling back to `HEAD~1`;
- run `python3 tools/check_api_breaking.py --base "$BASE"`.

`build-and-push` does not wait for `api-contract`, so a release is not blocked by an infrastructure problem downloading `oasdiff`. The PR status still shows the failure. Snapshot staleness is enforced by `tests/unit/test_openapi_snapshot.py` inside the `quality` job (which `build-and-push` already depends on).

### 5. Consumer convention

`AGENTS.md` records: a REST `BREAKING` changelog entry names the affected route and the required change in VisioTrade and TradeSensei (or states "no change needed"). The script does not enforce this wording.

## Risks / Trade-offs

- **Snapshot churn:** every public docstring or description change updates `openapi/openapi.json`. That is intended for review visibility; admin-only changes produce no diff.
- **Gaps:** CSV, MCP and WebSocket changes are not detected. Documented in the proposal; still judged manually.
- **OpenAPI 3.1.0 + `ResponseEnvelope` `anyOf` traversal:** `oasdiff` handling of FastAPI's OpenAPI 3.1.0 output (specifically Pydantic `anyOf: [..., null]` inside `ResponseEnvelope`) and the custom severity overrides must be verified with the real pinned `oasdiff` binary during the local smoke test.
- **Python version determinism:** local dev uses Python 3.11.9 (`.python-version`) while CI runs Python 3.12; verify that generated `openapi/openapi.json` is byte-identical across both versions.
- **`oasdiff` classification edge cases:** other rules (such as response field becoming nullable) may differ from intent; a `BREAKING` entry or adjusting the change resolves it.
- **Import side effects:** importing `app.main` must not open provider or Redis connections. This is already true (connections are made in the lifespan), and the export test guards it.
