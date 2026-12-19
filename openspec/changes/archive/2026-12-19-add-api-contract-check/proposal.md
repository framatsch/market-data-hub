## Why

The MDH REST API has two consumers in other repositories: VisioTrade (server-side client) and TradeSensei. Neither has tests in this repository, so a change that removes a response field, renames a query parameter or makes a parameter required is only noticed when a consumer fails in production.

The hub deliberately has no URL versioning (`/v1`): past REST breaks were semantic fixes (canonical symbols in 1.3.0, LSEG `15m` in 1.4.0) that every consumer had to receive anyway, and extensions are added additively. That only works if additive and breaking changes are reliably told apart. Today that depends on the author remembering to write a `BREAKING` changelog entry.

## What Changes

- Declare concrete Pydantic `response_model` definitions on the currently untyped public routes before locking in the baseline snapshot:
  - `GET /prices/{symbol}/last` → `ResponseEnvelope[PriceQuote]`
  - `GET /prices/{symbol}/history` → `ResponseEnvelope[list[PriceBar]]`
  - `GET /options/{symbol}/quote/{option_id}` → `ResponseEnvelope[OptionQuote]`
  - `GET /providers` → `ResponseEnvelope[ProvidersResponse]` with explicit 8-capability submodels (`ProviderDefaults`, `AvailableProviders`).
- Commit the generated public-only OpenAPI document as `openapi/openapi.json`, produced deterministically by `tools/export_openapi.py`. Export-time filtering removes `/api/admin/*` paths plus orphaned admin-only component schemas so `openapi/openapi.json` represents only the public consumer contract (zero churn on admin-only PRs).
- A unit test fails when the snapshot is stale, so every public contract change shows up in the diff.
- Commit `openapi/oasdiff-severity.txt` promoting `response-optional-property-removed` and `response-property-became-optional` to `err`, so Pydantic v2 defaulted fields (such as `option_root`, `bid`, `ask`, and Greeks) are protected against silent removal or relaxation.
- `tools/check_api_breaking.py --base <git-ref>` (pure Python stdlib) compares `<git-ref>:openapi/openapi.json` with the current `openapi/openapi.json` using `oasdiff breaking --fail-on ERR --severity-levels openapi/oasdiff-severity.txt`. It fails when breaking findings exist and working-tree `CHANGELOG.md` `## [Unreleased]` has no **newly added** REST-applicable `BREAKING` line relative to `<git-ref>:CHANGELOG.md` (accepting unqualified `BREAKING`, `⚠ Breaking`, and `BREAKING (api)`/`BREAKING (rest)`, while ignoring non-REST qualifiers such as `BREAKING (config)` or `BREAKING (metrics)`).
- New stdlib-only CI job `api-contract` in `.github/workflows/ci.yml` (no `uv sync` or `libopenblas-dev`) runs the check with a pinned, SHA-256-verified `oasdiff` binary for pull requests (base `origin/<base branch>`) and branch pushes (base `${{ github.event.before }}`, falling back to `HEAD~1`), skipping `v*` tag pushes.
- Convention in `AGENTS.md`: a REST `BREAKING` entry names the required change in VisioTrade and TradeSensei.

## Capabilities

### New Capabilities

- `api-contract-check`: typed public REST OpenAPI schemas, committed public-only OpenAPI snapshot, staleness test, Pydantic-aware `oasdiff` severity overrides, and CI breaking-change gate tied to newly added REST-scoped `BREAKING` changelog entries.

### Modified Capabilities

(none)

## Impact

- **Code:** `app/api/routes_prices.py`, `app/api/routes_options.py`, `app/api/routes_meta.py`, `app/models/common.py`; new `tools/export_openapi.py`, `tools/check_api_breaking.py`, `openapi/openapi.json`, `openapi/oasdiff-severity.txt`, `tests/unit/test_openapi_snapshot.py`, `tests/unit/test_check_api_breaking.py`.
- **CI:** new stdlib-only job `api-contract` (pinned `oasdiff` release binary with SHA-256 checksum verification, `fetch-depth: 0`, skips `v*` tags); no new Python dependency.
- **Docs:** `AGENTS.md` (workflow and changelog convention), `README.md` (short note).
- **Runtime:** wire JSON shapes, CSV exports, cache keys, metrics, and the Docker image are unchanged. Adding `response_model` enables FastAPI Pydantic validation/serialization on non-cached JSON returns for `/prices/{symbol}/last`, `/options/{symbol}/quote/{option_id}`, and `/providers` (FastAPI skips `response_model` for `Response`/`StreamingResponse` CSV paths).
- **Not covered:** CSV column layout (`format=csv`), MCP tool schemas and WebSocket messages are not described in OpenAPI; changes there still need a manual `BREAKING` judgement.
