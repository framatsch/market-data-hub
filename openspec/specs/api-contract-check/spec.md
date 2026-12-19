# api-contract-check Specification

## Purpose
Guard the public REST contract consumed by VisioTrade and TradeSensei: typed OpenAPI response models, a committed deterministic public-only snapshot (`openapi/openapi.json`), and an `oasdiff`-based CI gate that fails on breaking changes unless `CHANGELOG.md` acknowledges them with a new REST-applicable `BREAKING` line.

## Requirements
### Requirement: Typed public REST OpenAPI schemas
`GET /prices/{symbol}/last`, `GET /prices/{symbol}/history`, `GET /options/{symbol}/quote/{option_id}`, and `GET /providers` SHALL declare concrete Pydantic `response_model` definitions so their JSON response payloads are represented in `openapi/openapi.json`. `GET /providers` SHALL model all eight capability keys (`price`, `company`, `options`, `news`, `volatility`, `earnings_upcoming`, `earnings_history`, `earnings`) explicitly in both `defaults` and `available`. Existing `format=csv` responses SHALL continue to work unchanged.

#### Scenario: Price models appear in OpenAPI
- **WHEN** `tools/export_openapi.py` generates `openapi/openapi.json`
- **THEN** `GET /prices/{symbol}/last` references `ResponseEnvelope[PriceQuote]`, `GET /prices/{symbol}/history` references `ResponseEnvelope[list[PriceBar]]`, and `GET /options/{symbol}/quote/{option_id}` references `ResponseEnvelope[OptionQuote]`

#### Scenario: Providers capability keys are explicit
- **WHEN** `tools/export_openapi.py` generates `openapi/openapi.json`
- **THEN** `GET /providers` references `ProvidersResponse` containing explicit properties for all eight capabilities in both `defaults` and `available`

#### Scenario: CSV responses remain unaffected
- **WHEN** a client requests `format=csv` on `GET /prices/{symbol}/last`, `GET /prices/{symbol}/history`, or `GET /options/{symbol}/quote/{option_id}`
- **THEN** the endpoint returns its CSV `Response`/`StreamingResponse` without failing `response_model` validation

### Requirement: Committed public OpenAPI snapshot
The repository SHALL contain the generated OpenAPI document for the public consumer contract at `openapi/openapi.json`, produced by `tools/export_openapi.py` deterministically: sorted keys, two-space indentation, trailing newline, `MCP_ENABLED=false`, `info.version` set to `"snapshot"`, `info.title` set to `"Market Data Hub"`, isolated from local `.env` and shell environment settings (including `APP_ENV=prod` and custom `APP_NAME`). The export SHALL exclude all paths starting with `/api/admin` and any component schemas (and security schemes) not transitively referenced from the remaining paths, while retaining meta routes (`/health`, `/metrics`, `/market-status`, `/providers`). A unit test running the exporter in a subprocess SHALL fail when the committed snapshot differs from the schema generated from the current code, and its failure message SHALL name the command `uv run python tools/export_openapi.py`.

#### Scenario: Route change without snapshot update
- **WHEN** a developer adds a required query parameter to `GET /prices/{symbol}/history` without regenerating the snapshot
- **THEN** `uv run pytest tests/unit/` fails in the snapshot test with the regeneration hint

#### Scenario: Admin route change leaves snapshot unchanged
- **WHEN** a developer adds or removes a route under `/api/admin/`
- **THEN** `tools/export_openapi.py` produces a byte-identical `openapi/openapi.json`

#### Scenario: Version bump does not change the snapshot
- **WHEN** only the version in `pyproject.toml` changes
- **THEN** `tools/export_openapi.py` produces a byte-identical `openapi/openapi.json`

#### Scenario: Environment-independent export
- **WHEN** the export runs on the same commit with different `.env` contents or environment variables including `MCP_ENABLED=true`, a custom `APP_NAME`, and `APP_ENV=prod`
- **THEN** all runs succeed and produce byte-identical output with `info.title` equal to `"Market Data Hub"` and without `/mcp` paths

### Requirement: Breaking-change gate for the public REST API
`tools/check_api_breaking.py --base <git-ref>` SHALL be pure Python stdlib (with no third-party imports or `app/` imports) and accept an optional `--oasdiff` flag or `OASDIFF_BIN` environment variable, failing non-zero with installation instructions when `oasdiff` is unavailable. It SHALL first verify that `<git-ref>` resolves to a valid commit (`<git-ref>^{commit}`), failing non-zero if invalid or unfetched. It SHALL exit zero with a notice when `<git-ref>` is a valid commit that has no `openapi/openapi.json`. Otherwise it SHALL run `oasdiff breaking --fail-on ERR --severity-levels openapi/oasdiff-severity.txt` comparing `<git-ref>:openapi/openapi.json` with the current `openapi/openapi.json`, where `openapi/oasdiff-severity.txt` sets `response-optional-property-removed` and `response-property-became-optional` to `err`. Only `oasdiff` exit code `1` (breaking findings) SHALL be eligible for changelog acknowledgement; any other non-zero exit code (such as `101` or `102`) SHALL fail unconditionally. Exit code `1` SHALL be waived only when the `## [Unreleased]` section of working-tree `CHANGELOG.md` contains at least one newly added REST-applicable `BREAKING` line relative to `<git-ref>:CHANGELOG.md` (matching case-insensitive `BREAKING` with no parenthesized scope qualifier, including `⚠ Breaking`, or with `(api)`/`(rest)`, while ignoring explicitly non-REST qualifiers such as `(config)`, `(metrics)`, `(mcp)`, `(csv)`, `(ws)`). It SHALL always print the findings. CI SHALL run the check in a stdlib-only job `api-contract` with a pinned, SHA-256-verified `oasdiff` binary, using base `origin/<base branch>` for pull requests and `${{ github.event.before }}` (falling back to `HEAD~1` when zero or unreachable) for branch pushes, while skipping `refs/tags/*` pushes.

#### Scenario: Unacknowledged breaking change on defaulted Pydantic field
- **WHEN** a pull request removes the defaulted response field `option_root` from `GET /options/{symbol}/expirations` and `## [Unreleased]` has no new REST-applicable `BREAKING` line
- **THEN** the `api-contract` job fails and lists the removed field

#### Scenario: Unacknowledged breaking change on newly typed price model
- **WHEN** a pull request removes a field from `PriceBar` returned by `GET /prices/{symbol}/history` and `## [Unreleased]` has no new REST-applicable `BREAKING` line
- **THEN** the `api-contract` job fails and lists the removed field

#### Scenario: Acknowledged breaking change
- **WHEN** the same pull request adds a new `- **BREAKING:** ...` line under `## [Unreleased]`
- **THEN** the job passes and still prints the finding

#### Scenario: Pre-existing BREAKING line in base does not waive a new break
- **WHEN** `<git-ref>:CHANGELOG.md` already contains a `- **BREAKING:** ...` line under `## [Unreleased]` and a new pull request introduces a breaking REST change without adding a new REST-applicable `BREAKING` line
- **THEN** the check fails

#### Scenario: Non-REST scoped BREAKING line does not waive a REST break
- **WHEN** a pull request adds `- **BREAKING (config):** ...` (or `(metrics)`) under `## [Unreleased]` alongside a breaking REST change
- **THEN** the check fails

#### Scenario: Additive change
- **WHEN** a pull request adds an optional query parameter to `GET /volatility/{symbol}/history`
- **THEN** the job passes without a changelog entry

#### Scenario: First introduction
- **WHEN** `<git-ref>` is a valid commit that has no `openapi/openapi.json`
- **THEN** the check passes and reports that no baseline exists

#### Scenario: Invalid base ref fails
- **WHEN** `tools/check_api_breaking.py --base does-not-exist` runs
- **THEN** the check exits non-zero and reports that the base ref cannot be resolved

#### Scenario: oasdiff parse or CLI error fails unconditionally
- **WHEN** `oasdiff` exits with code `102` (or `101`) even though working-tree `CHANGELOG.md` adds a new `- **BREAKING:** ...` line under `## [Unreleased]`
- **THEN** the check exits non-zero and prints the error output

