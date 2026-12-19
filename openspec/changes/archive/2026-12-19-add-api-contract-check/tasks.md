## 1. Public route response models

- [x] 1.1 Add `ProviderDefaults`, `AvailableProviders`, and `ProvidersResponse` (explicit 8-capability fields) in `app/models/common.py` and declare `response_model=ResponseEnvelope[ProvidersResponse]` on `GET /providers` in `app/api/routes_meta.py`
- [x] 1.2 Add `response_model` declarations on `GET /prices/{symbol}/last` (`ResponseEnvelope[PriceQuote]`), `GET /prices/{symbol}/history` (`ResponseEnvelope[list[PriceBar]]`), and `GET /options/{symbol}/quote/{option_id}` (`ResponseEnvelope[OptionQuote]`); verify CSV responses and `tests/unit/test_response_encoding.py` still pass

## 2. Deterministic public snapshot

- [x] 2.1 Add `tools/export_openapi.py` (isolated from `.env` and shell env including `MCP_ENABLED=true`, custom `APP_NAME`, `APP_ENV=prod`; `info.version = "snapshot"`; `info.title = "Market Data Hub"`; prune `/api/admin*` paths and orphaned component schemas/security schemes; sorted keys, indent 2, trailing newline; `--check` mode)
- [x] 2.2 Generate and commit `openapi/openapi.json`; verify typed price/option/provider models are present, zero `/api/admin*` paths remain, meta routes (`/health`, `/metrics`, `/market-status`, `/providers`) remain, and importing `app.main` opens no provider or Redis connection
- [x] 2.3 Add subprocess-based `tests/unit/test_openapi_snapshot.py` (drift fails with `uv run python tools/export_openapi.py` hint; byte-identical output with `MCP_ENABLED=true`, custom `APP_NAME`, and `APP_ENV=prod` in environment/temp `.env`)

## 3. Breaking gate and CI

- [x] 3.1 Commit `openapi/oasdiff-severity.txt` promoting `response-optional-property-removed err` and `response-property-became-optional err`
- [x] 3.2 Add pure stdlib `tools/check_api_breaking.py --base <ref>` (optional `--oasdiff` / `OASDIFF_BIN` with clear install hint; validate `<ref>^{commit}` before checking missing baseline; run `oasdiff breaking --fail-on ERR --severity-levels openapi/oasdiff-severity.txt`; always print findings; only waive exit code `1`; diff `## [Unreleased]` against `<ref>:CHANGELOG.md` for newly added REST-applicable `BREAKING` lines while ignoring non-REST qualifiers)
- [x] 3.3 Add `tests/unit/test_check_api_breaking.py`: diff-based `## [Unreleased]` parsing, scope filtering (unqualified, `⚠ Breaking`, `(api)`, `(rest)` vs. `(config)`, `(metrics)`, `(mcp)`, `(csv)`, `(ws)`), pre-existing `BREAKING` line rejection, valid-ref no-baseline path, invalid-ref failure, missing `oasdiff` binary error, and exit codes `0`/`1`/`102` with mocked `oasdiff`
- [x] 3.4 Add stdlib-only job `api-contract` to `.github/workflows/ci.yml` (`if: "!startsWith(github.ref, 'refs/tags/')"`, `fetch-depth: 0`, no `uv sync` or `libopenblas-dev`, pinned SHA-256-verified `oasdiff` binary, PR base `origin/${{ github.base_ref }}`, branch push base `${{ github.event.before }}` with `HEAD~1` fallback; `build-and-push` does not depend on it)

## 4. Docs and verification

- [x] 4.1 `AGENTS.md`: commands (`tools/export_openapi.py`, `tools/check_api_breaking.py --base origin/main`), the CI line under "Docker / CI", and the convention that REST `BREAKING` entries name the required change in VisioTrade and TradeSensei
- [x] 4.2 `README.md`: short note on the public OpenAPI snapshot, severity overrides, and breaking-change gate
- [x] 4.3 `CHANGELOG.md` `## [Unreleased]`: `Added` entry for the contract check
- [x] 4.4 Local smoke test with the pinned real `oasdiff` binary: verify `option_root` removal inside `ResponseEnvelope` `anyOf` is caught, `PriceBar` field removal is caught, `BREAKING (config)` does not waive a REST break, and a new `BREAKING:` line acknowledges it
- [x] 4.5 Run `uv run ruff check app/`, `uv run pytest --maxfail=1 --disable-warnings`, and `openspec validate add-api-contract-check --strict`
