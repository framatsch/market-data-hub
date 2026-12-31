# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.20.0] - 2026-12-31

### Changed

- **BREAKING** (api): `timestamp` of `GET /prices/{symbol}/last` can be `null`, which means that the provider reported no time and the age of the price is unknown. Today only `schwab` and `lseg` can return it. API consumers must treat `null` as "unknown age", not as fresh.

### Fixed

- `schwab`: `timestamp` of `GET /prices/{symbol}/last` is the time of the last trade (`tradeTime`) instead of the time of the request.
- `lseg`: `timestamp` of `GET /prices/{symbol}/last` is the date of the daily bar the price comes from (00:00 UTC, as in `/history`) instead of the time of the request. Before the session's bar exists, this is the previous trading day.

## [1.19.0] - 2026-12-29

### Added
- Admin sidebar: the menu button is shown on every screen size. From 900 px on it collapses the sidebar, and the browser remembers the choice.

### Changed
- Admin pages use smaller margins on a phone.

### Fixed
- Admin sidebar on a phone: the menu closes after a page was chosen, and a phone in landscape (600 to 900 px) gets the overlay menu instead of the fixed sidebar.
- Admin provider drawer: it opens above the app bar, which hid its title and close button.

## [1.18.5] - 2026-12-24

### Fixed

- `ibkrweb`: `open`, `high` and `low` of `GET /prices/{symbol}/last` are `null` instead of `0.00` as long as IBKR has no value for the session (stocks and ETFs before the open, `open` of indices).

## [1.18.4] - 2026-12-24

### Fixed

- `ibkr`: `GET /prices/{symbol}/last` no longer returns a price of `0.0` when neither the snapshot nor the daily history has a price. It answers 404 `DATA_NOT_FOUND`, or a provider error when the history request failed.
- `schwab`: a missing market-data entitlement on `GET /options/{symbol}/quote/{option_id}` is reported as 403 `PROVIDER_NOT_ENTITLED` instead of a connection error.
- `prixe`, `polygon`, `finnhub`: an API key changed in the Admin UI is used from the next request on, without restarting the service or the provider.
- `GET /market-status` and the MCP tool `get_market_status` answer 501 `CAPABILITY_NOT_SUPPORTED` for providers without a market status (all except `polygon`) instead of an internal error.
- MCP: missing or invalid tool arguments return `-32602` instead of `-32603`, malformed JSON and batches return HTTP 400 with `-32700` / `-32600` instead of HTTP 500, provider names are case-insensitive in every tool, and an SSE session no longer stays registered when the client leaves right after connecting.
- Admin UI: the "Not Configured" filter includes `prixe` when its API key is missing.

## [1.18.3] - 2026-12-20

### Fixed

- Schwab remote token source: when Schwab rejects (401/403) a token even right after a forced refresh at the token service (for example because the Schwab app is not subscribed to the Market Data API product), MDH no longer forces a new refresh on every following request (which could run into the service's `429 REFRESH_RATE_LIMITED`). Further 401s fail at once with "Schwab rejected the request (HTTP <code>) with the token from the token service: …" (`reason: "schwab_rejected"`, `source: "schwab"`, `app_id`). One forced refresh is allowed again once the service hands out a different token, a Schwab call succeeds, the token source or URL changes, or the new `SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS` (default `1800`) has passed. Concurrent 401s cause at most one forced refresh. Logs: one warning when the breaker opens, one info line when it resets. The provider still does not pause; re-authorization handling, the connection test and local mode are unchanged.

## [1.18.2] - 2026-12-20

### Fixed
- Version in `pyproject.toml` was not bumped for 1.18.1.

## [1.18.1] - 2026-12-20

### Changed

- Schwab remote token source: `test_connection` now says which side failed. A Schwab 401/403 on a token the token service delivered returns "Schwab rejected the request (HTTP <code>) with the token from the token service: …" (Market Data API product not subscribed, or token revoked; check each API product with "Test connection" in the token service), with `source: "schwab"`, the effective `app_id` and `endpoint` in `details`. Token-service auth failures (API key invalid or disabled, app not allowed, re-authorization required) return "Token service: <reason>" with `source: "token_service"`. Both replace "Schwab OAuth token expired or invalid" in remote mode; status codes and local mode are unchanged.

## [1.18.0] - 2026-12-20

### Changed

- Schwab remote token source: the **Token service URL** (`token_service_url`, `SCHWAB_TOKEN_SERVICE_URL`) may now be the complete client URL copied from the token service, `https://…/v1/schwab/apps/<app_id>`. Its app id wins over `SCHWAB_TOKEN_SERVICE_APP_ID`; a plain base URL keeps working and uses `SCHWAB_TOKEN_SERVICE_APP_ID`. A URL that contains `/v1/schwab` in any other form (for example ending in `/access-token`) is rejected. `GET /api/admin/schwab/auth/status` reports the effective `app_id` in remote mode, and the admin UI shows it.

## [1.17.0] - 2026-12-20

### Added

- Optional remote Schwab token source: `SCHWAB_TOKEN_SOURCE=remote` (or the Admin UI) lets an external token service hold the Schwab login. MDH fetches short-lived access tokens, renews them before expiry, performs one forced refresh and retry after a Schwab `401`, and recovers by itself after a re-login. New settings `SCHWAB_TOKEN_SERVICE_*` and `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS`, credential `token_service_api_key`, counter `mdh_schwab_token_fetch_total`. Local mode stays the default and is unchanged. In remote mode the local OAuth endpoints answer `409` and `GET /api/admin/schwab/auth/status` reports `token_source`.

### Fixed

- `GET /api/admin/schwab/auth/status` computed the expiry as "now + 7 days". It now uses the token's `creation_timestamp`, reports `expired` once 7 days have passed, and `expires_at: null` for a token without a creation time.
- The Schwab connection test validates the token with a Market Data request instead of an account request.

## [1.16.0] - 2026-12-19

### Fixed

- Release 1.15.0 has no Docker image: its tag CI failed because `admin/package.json` still said 1.14.0. 1.16.0 ships the 1.15.0 content with consistent version files.

## [1.15.0] - 2026-12-19

### Added

- Public REST contract check: `openapi/openapi.json` (public-only OpenAPI snapshot, generated by `tools/export_openapi.py`, guarded by a staleness test) and `tools/check_api_breaking.py`, which runs `oasdiff` against the base ref in the new CI job `api-contract`. Breaking findings fail unless the change adds a new REST-applicable `BREAKING` line under `## [Unreleased]`.
- `GET /prices/{symbol}/last`, `GET /prices/{symbol}/history`, `GET /options/{symbol}/quote/{option_id}` and `GET /providers` now declare typed response models in OpenAPI (`ProvidersResponse` models all eight capability keys). Wire format and CSV output are unchanged.

## [1.14.0] - 2026-12-19

### Added

- `GET /options/{symbol}/expirations` lists every `(expiry, option_root)` in an inclusive window without contracts. `GET /options/{symbol}/chains` returns bounded option chains for every listed expiry/root in that window. Windows take `from`/`to` or `dte_min`/`dte_max` as calendar days in `America/New_York`, must start no earlier than today, need an upper bound and span at most 400 days. `/chains` requires both `min_strike` and `max_strike`. Both routes support `format=csv`. Range CSV keeps a metadata-only row for empty or unavailable entries. The two routes have distinct OpenAPI response models (`OptionChainRange`, `list[ExpirationEntry]`). `/chain` is unchanged.
- Results fail closed. One failed expiry fails the request unless `allow_partial=true` opts in to marked `unavailable` entries. If every entry fails, or the error concerns entitlement or the listing, the request always fails. More than 40 expiry/root entries or 2,000 selected contracts return 422 with count and limit, never a truncated result. Missing open interest stays `null`.
- `expiration_type` reports the listed series only when a provider hint verifies it; otherwise it is `unknown`. Schwab `S` with the standard root (`SPX` for `I:SPX`) is `monthly`. Schwab `W` covers dailies, weeklies and quarter/month ends, so it stays `unknown`, as does `SPXW` on a standard date. IBKR Web, IBKR TWS and Polygon report `unknown`.
- Provider range paths:
  - Schwab: `expirationchain` listing, then sequential native 14-day date windows. A failed window is bisected once.
  - IBKR Web: complete month listings from every listed strike; one sampled strike was proven incomplete. Listings are cached for 1 h.
  - IBKR TWS: `reqSecDefOptParams` with one connection per request.
  - Polygon: paginated reference contracts and snapshots.
  - Futures underlyings return 501 in range and listing mode.
- MCP tools `get_option_chains` and `get_option_expirations` have the same validation and data as HTTP.
- Settings: `OPTION_RANGE_MAX_EXPIRATIONS` (40), `OPTION_RANGE_MAX_DAYS` (400), `OPTION_RANGE_MAX_CONTRACTS` (2000), `OPTION_RANGE_CONCURRENCY` (4), `SCHWAB_OPTION_RANGE_CHUNK_DAYS` (14) and `CACHE_TTL_OPTION_EXPIRATIONS_SECONDS` (3600).
- Separate `options:chains`/`options:expirations` cache keys, capped at the next ET midnight. Partial results are never cached.
- Metrics `mdh_option_range_expirations` and `mdh_option_range_expiry_failures_total`, with a dashboard panel.

### Fixed

- Polygon single-expiry chains follow `next_url` pages instead of returning only the first page.

### Deployment

- Live acceptance, SPY 30–60 DTE puts 550–600:
  - IBKR Web (2026-12-18): a cold two-month sweep took about 660 gateway requests and 157 s; warm chains about 2 s.
  - IBKR TWS (paper, 2026-12-18): same dates, roots and contracts as IBKR Web.
  - Schwab (2026-12-19): the same SPY dates and 2×11 contracts in about 1 s, and `I:SPX` with 10 SPXW entries in two sequential 14-day windows, without bisection.
- Polygon live validation is pending: the configured key returns 403 for options.
- An IBKR Web listing whose months are not yet cached can take minutes. Prefer DTE windows that stay within few months.

## [1.13.0] - 2026-12-18

### Added

- Option quotes from Schwab, Polygon, IBKR TWS and IBKR Web now include an optional `option_root` contract identity. Schwab single-expiry index chains preserve both SPX and SPXW contracts at the same `(type, strike)`; consumers must not treat that pair as unique. Non-futures option-chain CSV now has one row per contract with an `option_root` column, rather than a single row containing a nested options list.

### Deployment

- Clear the `options_chain` cache scope once after deployment: pre-change responses may contain only one root and omit `option_root`, and market-closed cache extension can keep them until the next open.
- The client currently collapses options by strike and side in GEX repricing; its root-aware migration is a separate follow-up. Do not claim SPX/SPXW GEX correctness in the client until that calculation is updated. No direct MDH option-chain/CSV consumer was found in TradeSensei's current default branch.

## [1.12.1] - 2026-12-06

### Fixed

- MCP JSON-RPC 2.0 compliance in `app/api/mcp.py`: map `AppError` and unexpected exceptions to integer JSON-RPC error codes (`-32601`, `-32602`, `-32603`, `-32000`) with `error.data.app_code` instead of string/missing codes, ignore `notifications/*` (including `notifications/cancelled`), and never emit SSE/HTTP error replies for notifications (`id` omitted / `None`).

## [1.12.0] - 2026-12-05

### Changed

- OpenSpec change `add-futures-option-chains` archived; delta specs merged into `openspec/specs/` (`futures-option-chains`, `ibkr-web-provider`, `provider-symbol-mapping`, `symbol-namespaces`).

## [1.11.0] - 2026-12-05

### Changed

- **BREAKING (config):** `HISTORY_STORE_WARMUP_AT_UTC` is replaced by `HISTORY_STORE_WARMUP_AT_ET` (New York time, default `17:15`), so the distance to the US close no longer moves with daylight saving time (22:15 UTC in winter, 21:15 UTC in summer). The old setting is removed without alias; a deployment that set it must switch to the new name.
- `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` defaults to `10` (was `5`): five calendar days covered only about three trading days across a weekend.
- Warm-up results: a series counts as `synced` only when its stored coverage reaches the newest closed period after the run. A provider answer without it (typically LSEG has not published the day's IV yet) counts as `incomplete` in `mdh_history_store_warmup_series_total{result="incomplete"}` (explicit zero from startup, no effect on the run status).
- OpenSpec change `optimize-store-answer-path` archived; delta specs merged into `openspec/specs/` (`response-serialization`, `history-store-warmup`, `market-history-store`).

### Fixed

- History store warm-up & upsert hardening: skip redundant bar reads and resync-interval throttling during warm-up, classify stale/unavailable/partial warm-up outcomes directly from `Served` with warning logs, guard `warmup_loop` against early wake-ups, fail the run cleanly when candidate loading fails, and deduplicate same-day bars within a single `upsert_bars` batch.

### Tests

- Response-serialization contract test over all cached routes against the previous HTTP body (`cache.cached_endpoints` guard, including `EnvelopeMeta` extra-field preservation), plus expanded history-store warm-up unit and integration coverage.

## [1.10.0] - 2026-12-04

First stable release of the 1.10 line. It consolidates `1.10.0-rc.1`, `1.10.0-rc.2` and the changes after rc.2. Rollback switches: `HISTORY_STORE_REVALIDATE_IN_BACKGROUND=false`, `HISTORY_STORE_WARMUP_ENABLED=false`, `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS=0`.

### Added

- Stale-while-revalidate for the history store: a daily, weekly or monthly price series (and an IV series) whose store holds every closed bar is answered from the store at once with `X-Data-Source: postgres`; the forming period is reloaded by one background task per series (`HISTORY_STORE_REVALIDATE_IN_BACKGROUND`, default `true`). The forming bar lags by up to `HISTORY_STORE_RESYNC_SECONDS` plus one provider round trip. New `mdh_history_store_reads_total{result="revalidate"}`. Background tasks are cancelled at shutdown.
- After-close warm-up of the history store: once per weekday at `HISTORY_STORE_WARMUP_AT_UTC` (default `22:15`) every daily/weekly/monthly price series and IV series requested within `HISTORY_STORE_WARMUP_LOOKBACK_DAYS` (default 5) loads its newest closed bar, so the first request of the next session is a store answer instead of a blocking provider call (`HISTORY_STORE_WARMUP_ENABLED`, default `true`). Runs through the request's store path (series lock, pacer) inside the revalidation slots. New metrics `mdh_history_store_warmup_runs_total{status}`, `mdh_history_store_warmup_series_total{dataset,result}`, `mdh_history_store_warmup_duration_seconds`, result `warmup` in `mdh_history_store_reads_total`; dashboard panels D6/D7 and catalogue entries.
- `history_series.requested_at` (migration `0005`): last served request of a series, kept in memory and persisted with the series' next write; the warm-up does not count as a request. The same migration removes duplicate bars (see Fixed).
- Schwab request pacing (`RequestPacer`): per-second slot (`5`) and optional per-minute slot (`SCHWAB_RATE_LIMIT_PER_MIN`) with a bounded wait (`SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS=2.0`; `0` restores immediate rejection). New `ProviderRateLimitedError` (a `ProviderTimeoutError`, same error code); pacer rejections and HTTP 429 increment `mdh_provider_rate_limits_total{provider="schwab"}`. The pacer covers history, last-price, option-chain and option-quote calls. Both limits and the maximum wait are editable in the Schwab connection config of the Admin UI (`rate_limit_per_min`, `rate_limit_max_wait_seconds`; a config reload keeps booked slots).
- `mdh_db_pool_wait_seconds` (time to obtain a pooled connection) and the settings `STORE_POOL_SIZE` / `STORE_POOL_MAX_OVERFLOW` (default 10 / 10).
- Upstream attempt counting (`mdh_provider_upstream_requests_total`) for Schwab, LSEG and IBKR. Rate-limit, upstream and concurrent-miss counters are exported as `0` from startup.
- HTTP endpoint groups `volatility`, `earnings` and `market-status` (previously `other`).
- Performance tooling: `doc/perf/queries.yaml` (core query catalogue), `doc/perf/baselines/`, `scripts/perf_collect.py` (incl. `--at <RFC 3339>` for windows bounded to one US session), `scripts/perf_compare.py`, `scripts/store_bench.py` (store-only `prices:history` latency per concurrency level with `Server-Timing` layer times) and the agent skill `mdh-perf-review`.
- `doc/observability/mdh-dashboard.json`: the "MDH – Data Sources & Latency" dashboard as source of truth (range counts and peak rate, latency heatmap, percentile tables with sample counts, complete provider panels, working Loki panels) and the annotation "MDH deploys" (first appearance of each image in `kube_pod_container_info`), so deploy markers need no Grafana database state.

### Changed

- **BREAKING (metrics):** the label `endpoint` of all `mdh_*` HTTP, data, cache, DB and concurrent-miss metrics is now `route`. `endpoint` collided with the label a scrape target attaches itself and appeared as `exported_endpoint`. Queries across the cut-over need `label_replace(..., "route", "$1", "exported_endpoint", "(.+)")`. The audit log field `endpoint` is unchanged.
- **BREAKING (metrics):** `mdh_provider_request_duration_seconds{status="timeout"}` now only counts real timeouts; Schwab rate-limit rejections and 429 responses move to `status="rate_limited"`.
- **BREAKING (metrics):** new histogram buckets (23 boundaries from 0.5 ms to 30 s) for the data, cache, DB and provider histograms. Percentiles across the release are not comparable within one query window.
- A history request that needs no provider call takes one read transaction and no write transaction (previously 2–5 transactions, including a write on every request). After a provider step the series coverage is taken from the written values.
- Daily `X-Data-Source` of revalidated series changes from `postgres+provider` to `postgres`. Clients need no change.
- Cached JSON data answers are encoded once with pydantic-core; the same bytes are the HTTP body and the Redis entry, and a cache hit returns them without decoding. The JSON is unchanged (Decimal values stay strings, timestamps keep `Z`); only whitespace is more compact. Redis stores responses as a header line plus the raw body instead of base64; entries of older releases stay readable. Routes with a per-request `post` hook (`earnings:next`) and CSV keep the previous path.
- Schwab pacer: `SCHWAB_RATE_LIMIT_PER_MIN` defaults to `0` (per-minute window off). Schwab had accepted up to 174 calls per minute without HTTP 429, while a limit of 110 rejected 306 calls of two client bursts (`503 PROVIDER_TIMEOUT`, `rate_limited`). The window can still be set in the Admin UI.
- `doc/perf/queries.yaml`: `loki_request_completed_count` counts only successful data-request events (data routes, `status_code < 400`, MCP `status="ok"`), the population of `mdh_data_requests_total`.
- Performance baseline: `doc/perf/baselines/CURRENT` names `2026-12-03T2100Z-390m.json`, the US session of 2026-12-03 on `1.10.0-rc.2`. Compared with the 2026-11-30 baseline: `prices:history` mean 1.06 s → 0.28 s and p95 2.23 s → 0.81 s, `postgres` p95 0.60 s → 0.15 s, DB read p95 208 ms → 30 ms, provider error ratio 2.45 % → 0.63 %, Loki and metrics count the same 1228 requests, all 36 dashboard panels have data. Accepted deviations from the acceptance targets: `postgres+provider` share 35.5 % and p95 2.67 s (first request of a series per day blocks on the provider; follow-up change `optimize-store-answer-path`), store transactions per store answer 3.9 (includes background revalidations), Redis hit ratios of `companies:profile` and `volatility:stats` (request pattern against the TTLs, no code change).
- OpenSpec change `optimize-data-latency-observability` archived; its delta specs are merged into `openspec/specs/`.

### Fixed

- History store: background revalidations are bounded per process (`HISTORY_STORE_REVALIDATE_CONCURRENCY`, default 2). A burst of store answers (the client loading ~80 daily series) started ~10 background Schwab calls per second, filled the pacer queue and got foreground option-chain calls rejected with `503 PROVIDER_TIMEOUT`.
- History store: a background revalidation no longer holds the series lock while it waits for the provider, so requests for the same series keep being answered from the store; its result is discarded when a request synchronised the series meanwhile.
- History store: a failed background revalidation sets `sync_failed_at` (retries are throttled) and never disables the store. With `HISTORY_STORE_REVALIDATE_IN_BACKGROUND=false` the forming IV day no longer makes the tail due, so the rollback switch restores the previous IV behaviour.
- History store: daily and weekly series held two bars for one trading date when a load right after the close stored the bar stamped New York midnight and Schwab later returned it stamped Chicago midnight (211 dates in 86 series on 2026-12-04). Clients received two candles for the day and derived weekly/monthly bars counted the volume twice. A write now replaces other stamps of the same dates; migration `0005` removes the existing duplicates, keeping the latest stamp.
- Schwab rate-limit rejections were reported as provider timeouts and never counted as rate limits.
- Audit events (`request_completed`, ...) were lost from stdout once LSEG's `redirect_stdout` left a stale stream behind. structlog now writes to a dedicated stream on a duplicate of file descriptor 1, and LSEG session creation is serialised.

## [1.10.0-rc.2] - 2026-12-02

### Fixed

- History store: background revalidations are bounded per process (`HISTORY_STORE_REVALIDATE_CONCURRENCY`, default 2). A burst of store answers (the client loading ~80 daily series) started ~10 background Schwab calls per second, filled the pacer queue and got foreground option-chain calls rejected with `503 PROVIDER_TIMEOUT`.
- History store: a background revalidation no longer holds the series lock while it waits for the provider, so requests for the same series keep being answered from the store; its result is discarded when a request synchronised the series meanwhile.

### Changed

- Schwab pacer: `SCHWAB_RATE_LIMIT_PER_MIN` defaults to `0` (per-minute window off). With 110 the pacer rejected 306 calls of two client bursts at once (`503 PROVIDER_TIMEOUT`, `rate_limited`), although Schwab had accepted up to 174 calls per minute without HTTP 429. The per-second limit (5) with the 2 s wait stays. The window can still be set in the Admin UI.
- `doc/observability/mdh-dashboard.json`: annotation query "MDH deploys" (first appearance of each image in `kube_pod_container_info`), so deploy markers need no Grafana database state.
- `doc/perf/queries.yaml`: `loki_request_completed_count` counts only successful data-request events (data routes, `status_code < 400`, MCP `status="ok"`), the population of `mdh_data_requests_total`. Deploy markers of 1.10.0-rc.1 set to 2026-12-01T06:23:16Z.

## [1.10.0-rc.1] - 2026-12-01

Release candidate: roll out before a US session and run the acceptance of `openspec/changes/optimize-data-latency-observability` (tasks 8 and 9) against it. Rollback switches: `HISTORY_STORE_REVALIDATE_IN_BACKGROUND=false`, `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS=0`.

### Added

- Stale-while-revalidate for the history store: a daily, weekly or monthly price series (and an IV series) whose store holds every closed bar is answered from the store at once with `X-Data-Source: postgres`; the forming period is reloaded by one background task per series (`HISTORY_STORE_REVALIDATE_IN_BACKGROUND`, default `true`). The forming bar lags by up to `HISTORY_STORE_RESYNC_SECONDS` plus one provider round trip. New `mdh_history_store_reads_total{result="revalidate"}`. Background tasks are cancelled at shutdown.
- Schwab request pacing (`RequestPacer`): per-second and per-minute slots with a bounded wait (`SCHWAB_RATE_LIMIT_PER_MIN=110`, `SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS=2.0`; `0` restores immediate rejection). New `ProviderRateLimitedError` (a `ProviderTimeoutError`, same error code); pacer rejections and HTTP 429 increment `mdh_provider_rate_limits_total{provider="schwab"}`. The pacer covers history, last-price, option-chain and option-quote calls. Both limits and the maximum wait are editable in the Schwab connection config of the Admin UI (`rate_limit_per_min`, `rate_limit_max_wait_seconds`; a config reload keeps booked slots).
- `mdh_db_pool_wait_seconds` (time to obtain a pooled connection) and the settings `STORE_POOL_SIZE` / `STORE_POOL_MAX_OVERFLOW` (default 10 / 10).
- Upstream attempt counting (`mdh_provider_upstream_requests_total`) for Schwab, LSEG and IBKR. Rate-limit, upstream and concurrent-miss counters are exported as `0` from startup.
- HTTP endpoint groups `volatility`, `earnings` and `market-status` (previously `other`).
- `doc/perf/queries.yaml` (core query catalogue), `doc/perf/baselines/` (baseline of 2026-11-30), `scripts/perf_collect.py`, `scripts/perf_compare.py` and the agent skill `mdh-perf-review`.
- `doc/observability/mdh-dashboard.json`: the "MDH – Data Sources & Latency" dashboard as source of truth (range counts and peak rate, latency heatmap, percentile tables with sample counts, complete provider panels, working Loki panels).

### Changed

- **BREAKING (metrics):** the label `endpoint` of all `mdh_*` HTTP, data, cache, DB and concurrent-miss metrics is now `route`. `endpoint` collided with the label a scrape target attaches itself and appeared as `exported_endpoint`. Queries across the cut-over need `label_replace(..., "route", "$1", "exported_endpoint", "(.+)")`. The audit log field `endpoint` is unchanged.
- **BREAKING (metrics):** `mdh_provider_request_duration_seconds{status="timeout"}` now only counts real timeouts; Schwab rate-limit rejections and 429 responses move to `status="rate_limited"`.
- **BREAKING (metrics):** new histogram buckets (23 boundaries from 0.5 ms to 30 s) for the data, cache, DB and provider histograms. Percentiles across the release are not comparable within one query window.
- A history request that needs no provider call takes one read transaction and no write transaction (previously 2–5 transactions, including a write on every request). After a provider step the series coverage is taken from the written values.
- Daily `X-Data-Source` of revalidated series changes from `postgres+provider` to `postgres`. Clients need no change.

### Fixed

- With `HISTORY_STORE_REVALIDATE_IN_BACKGROUND=false` the forming IV day no longer makes the tail due, so the rollback switch restores the previous IV behaviour. A failed background revalidation sets `sync_failed_at` (retries are throttled) and never disables the store.
- Audit events (`request_completed`, ...) were lost from stdout once LSEG's `redirect_stdout` left a stale stream behind. structlog now writes to a dedicated stream on a duplicate of file descriptor 1, and LSEG session creation is serialised.
- Schwab rate-limit rejections were reported as provider timeouts and never counted as rate limits.

## [1.9.0] - 2026-11-24

### Added

- Futures option chains for ES and CL via `ibkrweb` and `ibkr`, including an optional `trading_class` selector in REST and MCP. The chain reports the actual underlying futures contract and price, multiplier, class, and listing exchange. Futures CSV repeats these fields per option. Futures option quotes remain unsupported. Verified live: `F:ES` and `F:CL` chains from `ibkr` (TWS) and `ibkrweb` match in strikes, symbols, class, multiplier, exchange and underlying contract.

### Notes

- The first `ibkr` futures chain request can take 10–20 s (contract details for all strikes of an expiry), which can exceed the default 10 s provider timeout; later requests take a few seconds.

## [1.8.1] - 2026-11-22

### Fixed

- The 1.8.0 build failed in the CI lint step (`ruff` I001, unsorted imports in `app/api/mcp.py`), so no 1.8.0 image was published; 1.8.1 contains everything of 1.8.0.
- `mypy --strict app/` passes again (25 errors in 10 files): missing annotations, untyped lambdas in the earnings store calls, loosely typed earnings symbol status values and stale `type: ignore` comments. No behaviour change.

### Changed

- `app/` is formatted with `ruff format` (formatting only).

## [1.8.0] - 2026-11-21

### Added

- `GET /companies/{symbol}` (and the MCP tool `get_company_profile`) now answers well-known indices (`I:SPX`, `I:NDX`, `I:DJX`, `I:RUT`, `I:VIX`) and fills missing sector and description of the SPDR sector ETFs (`XLK`, `XLF`, `XLE`, `XLV`, `XLI`, `XLY`, `XLP`, `XLU`, `XLB`, `XLRE`, `XLC`) and `SPY`, `QQQ`, `DIA`, `IWM` from a curated reference table (`app/utils/instrument_reference.py`). Index profiles need no provider and report `provider: "reference"`; provider values always win over the table, which also answers when the provider does not know the ETF. Unknown indices answer 404.

### Fixed

- Financial Datasets company profiles of ETFs answered HTTP 500; a ticker without a company name is now a 404 and a missing exchange no longer breaks the profile.

## [1.7.1] - 2026-11-21

### Fixed

- Provider failures no longer surface as HTTP 500: a Polygon rate limit (429) is reported as 503 and HTTP errors map through the shared provider error mapping, IBKR answers 404 when a contract cannot be qualified (for example a bare `SPX`, which is a stock; indices need `I:SPX` or `sec_type=index`), and Financial Datasets "Invalid ticker" answers 404.
- Polygon error messages no longer contain the `apiKey` query parameter. Rotate any Polygon key that was served by an earlier version.

## [1.7.0] - 2026-11-20

### Added

- Optional IBKR Web API provider (`ibkrweb`) for the Client Portal Gateway, with prices, historical bars, stock/ETF options, company data and 30-day implied-volatility snapshots. Includes session controls in Admin and an optional local `cpgw` Compose profile. No IBKR credentials are stored by MDH. Futures history is front-month only; IV history and news are not supported. Set `login_url` (`IBKRWEB_LOGIN_URL`) when the browser reaches the gateway under a different address than MDH, e.g. under Compose.
- Financial Datasets company news (`GET /companies/{symbol}/news`, MCP `get_company_news`, Admin `News` capability chip and default news provider selection): up to 10 recent English articles from `/news`, with local date/category/limit filters, shared title-keyword categorisation and stable URL-based IDs.
- `Server-Timing`, `X-Data-Source` and `X-Data-Provider` on market-data responses,
  including cache revalidation and CSV exports. Every HTTP response carries a
  validated or generated `X-Request-ID` for log correlation.
- Bounded-label data-source and layer timing metrics for HTTP and MCP, structured
  audit fields, and a concurrent Redis miss counter. See the
  [Grafana dashboard specification](doc/observability/grafana-dashboard-spec.md).

### Fixed

- Removed the static `ACTIVE PROVIDERS` list from the startup log banner, which omitted newer
  providers and did not reflect runtime configuration changes.
- A failing provider reconfiguration no longer aborts reloading the remaining providers in the
  registry.

## [1.6.0] - 2026-11-19

### Added

- EarningsAPI provider (`earningsapi`, free key): upcoming report dates, reported quarters and
  revenue estimate/actual from `/v2/earnings` (per symbol) and `/v2/calendar/earnings` (day
  calendar). Request pacing for 60 per minute, request budget defaults 100 per day and 1,000
  per month, connection test, key in the encrypted key store.
- Day-calendar window for providers with a day calendar (`EARNINGS_DAY_CALENDAR_WEEKDAYS`,
  default 7) and per-symbol refresh rules (`EARNINGS_SYMBOL_RESYNC_DAYS`, default 7); moved
  report dates replace stale events in the store (`calendar-day:YYYY-MM-DD` sync scopes).
- `revenue_estimate` and `revenue_actual` on earnings events (JSON, CSV, MCP); Alembic
  migration `0004`.
- `kind` parameter (`all`, `upcoming`, `reported`) for `GET /earnings/calendar`,
  `GET /companies/{symbol}/earnings` and the MCP tool `get_earnings_calendar`.
- `GET /providers`: `available.earnings_upcoming`, `available.earnings_history`,
  `defaults.earnings_upcoming`, `defaults.earnings_history` and `defaults.earnings`;
  composed earnings responses carry `meta.providers`.

### Changed

- Earnings are split into two interfaces and capabilities, `earnings_upcoming`
  (`BaseEarningsUpcomingProvider`) and `earnings_history` (`BaseEarningsHistoryProvider`);
  `earnings` stays in the catalog as their union. The setting `default_earnings_provider` is
  replaced by `default_earnings_upcoming_provider` and `default_earnings_history_provider`
  (migrated once, still accepted as shorthand for both). Admin UI: two default dropdowns and
  `Earnings upcoming` / `Earnings history` chips.
- A history-only provider asked for upcoming events answers 501 with `details.supported`
  naming the providers of that role.

## [1.5.1] - 2026-11-18

### Fixed

- Financial Datasets: daily and weekly bars were shifted back by one day because the live API
  sends bare trading dates (`2026-11-17`) although its schema documents UTC timestamps. Bare
  dates are now taken as the trading day.
- Financial Datasets: later 8-K filings repeat prior-year periods as comparatives and were
  reported as the earnings release of that period. Filings more than 120 days after the period
  end are ignored, so earnings keep their real report date.
- Financial Datasets: EPS derived as annual minus quarters arrived unrounded
  (e.g. `0.9712633647579039`); it is now rounded to cents.
- Admin UI: stored history intervals are labelled `native`, `derived` or `not available`.
  Before, every interval that was not native was shown as `derived`, even when the provider
  has no smaller bars to aggregate it from (e.g. `1h`/`4h` for Financial Datasets).

### Changed

- Dockerfile: the Admin UI is built with Node 22 (was Node 20).

## [1.5.0] - 2026-11-17

### Added

- Earnings calendar: new provider capability `earnings` with the endpoints
  `GET /earnings/next`, `GET /earnings/calendar` and `GET /companies/{symbol}/earnings`
  (CSV export) and the MCP tools `get_next_earnings` and `get_earnings_calendar`. Events carry
  report date, release time (`bmo`/`amc`/`during`/`unknown`), the date status as stated by the
  provider, EPS estimate/actual/surprise and provenance (`meta.provider`, `meta.data_as_of`,
  `meta.stale`, per-symbol `meta.symbols`). Only announced dates are delivered; MDH never
  estimates a date. Events are stored in the history store and refreshed on request (one
  market-wide calendar request per 24 h); provider failures serve stored events as stale.
  New settings `EARNINGS_CALENDAR_RESYNC_HOURS`, `EARNINGS_ACTUALS_WINDOW_DAYS`,
  `EARNINGS_RETRY_MINUTES`, `CACHE_TTL_EARNINGS_SECONDS`; new admin cache scope `earnings`,
  system default `default_earnings_provider` and Alembic migration `0003`.
- Providers `alphavantage` (free key: announced calendar, quarterly history, `1d`/`1w` bars of
  the latest 100 trading days, end-of-day quote; bars are **not split-adjusted**) and
  `financialdatasets` (pay per request: filing-based earnings history, prices, company
  profile; implemented against its pinned OpenAPI schema with contract tests). Both are
  disabled by default.
- Request budgets for metered providers: `request_budget_per_day` / `request_budget_per_month`
  shared by all capabilities of a provider, counted atomically in Redis (process-local
  fallback), refusing requests over the budget before they are sent with 429
  `PROVIDER_QUOTA_EXHAUSTED`. `GET /api/admin/providers/{name}/usage`, a usage display in the
  Admin UI and the metric `mdh_provider_upstream_requests_total`.
- Admin UI: Earnings capability chip, Default Earnings Provider, earnings cache TTL, budget
  settings and usage, price adjustment in the provider details. UI tests with Vitest
  (`npm test` in `admin/`).

### Fixed

- Admin provider configuration: the default `Retry Backoff` of `0.5` s made browsers refuse to
  submit the form (step mismatch).
- LSEG resolved US ETF tickers to foreign listings (e.g. `SPY` → `SPYm.BA` in ARS, `QQQ` →
  `QQQ.CD`), so LSEG ETF quotes and history were wrong. Ticker lookup now prefers the US
  primary listing (`SPY`, `QQQ.O`, `GLD`), then the active US main-issue quote (`GOOG.O`), and
  falls back to the previous search. Share classes map to LSEG's spaced ticker
  (`BRK.B` → `BRK B` → `BRKb`). Already stored LSEG ETF series are not reloaded automatically.
- LSEG company profile and search returned hard-coded placeholder data. They now come from
  the LSEG Search API (name, exchange, currency, TRBC sector/industry, employees; stocks and
  ETFs). Website and description stay empty: the account has no DataGrid scope.

## [1.4.0] - 2026-11-16

### Added

- Optional history store (PostgreSQL, enabled by `DATABASE_URL`): closed price bars of
  `1h`, `4h`, `1d`, `1w` (selectable per provider via `history_store_intervals`, default
  `["1d"]`) and daily IV points are loaded once and topped up incrementally with split
  detection. IV Rank/Percentile are computed from stored points. Fail-open on database
  errors; Compose profile `postgres`; admin status/clear endpoints and a History Store card.
- Stored data is served with `meta.stale = true` when a provider fails; daily bars of another
  provider may be served (`meta.source_provider`). Stale responses are never cached.
- `meta.data_as_of` on option chain, price history and volatility responses
  (`X-MDH-Data-As-Of` for CSV), preserved across response-cache hits.
- Canonical price intervals `1m 5m 15m 1h 4h 1d 1w` work against every price provider:
  missing intervals are derived by aggregating smaller bars (`source_interval` on the bar,
  clock-aligned `America/New_York` buckets, ISO weeks, whole-bucket range widening).
  `60m` and `1wk` are aliases. Admin API/UI list native and derived intervals per provider.

### Fixed

- LSEG implied volatility for stocks and ETFs failed with 422 "market does not match the
  security type" because LSEG no longer fills the market field `GN_TXT16_5` on equity ATMIV
  records. A missing market is now accepted when the exact `<SYMBOL>ATMIV.U` record and its
  underlying (`AAPL.O`, `SPY`) match the requested symbol, as already done for indices; futures
  records and an explicitly conflicting market remain errors.
- The benign websocket "close status: 1001" ERROR log that LSEG snapshot requests produce on a normal close is
  suppressed; other close codes are still logged.
- History store: naive bar timestamps (for example IBKR daily bars) were stored in the system
  time zone instead of UTC.

### Changed

- Response-cache keys of daily-or-longer history use the UTC date of `start`/`end` and the
  normalized interval. The first and last daily bar are selected by date, not timestamp.
- **BREAKING**: LSEG `15m` returns real 15-minute bars (derived from `5m`); LSEG `2m` is
  rejected with 422. An unsupported interval returns 422 `DATA_VALIDATION_ERROR`.

## [1.3.2] - 2026-11-14

### Fixed

- IBKR connection handling: concurrent requests no longer open several sockets on one
  client. Previously a race leaked a socket that kept the client id busy at the gateway
  (error 326 `client id already in use`), so every later IBKR request failed with an
  empty error until the pod was restarted. Connects are now serialized, failed attempts
  close their socket, the IB error handler is registered once, the gateway startup sync
  of positions/orders/executions is skipped (connect ~0.1 s instead of ~8 s), and
  connection errors name the cause (e.g. client id conflict, `TimeoutError`).
- `GET /providers` listed a hard-coded `available` set (Schwab missing, LSEG shown for
  options, Finnhub shown for company data). It is now derived from the enabled providers
  and the capabilities they implement.
- Admin UI About dialog showed a stale version (`admin/package.json` was never bumped
  for releases). It now reads the version from `GET /health`, which exposes the new
  `version` field (backend `APP_VERSION`), so it always matches the running image.
- `skills/bump_version.py` also refreshes `uv.lock`, and a unit test verifies that
  `pyproject.toml`, `uv.lock` and the admin package files carry the same version.

## [1.3.1] - 2026-11-14

### Fixed

- IBKR provider now applies the gateway settings saved in the Admin UI (`host`,
  `port`, `client_id`, `market_data_type`). Previously it only read the
  `IBKR_HOST`/`IBKR_PORT` environment defaults (`127.0.0.1:4001`), so "Test
  connection" failed with `Connection refused` for any remote gateway. Changing
  the endpoint now drops an open connection so the next request reconnects to the
  new gateway.

## [1.3.0] - 2026-11-09

### Added

- Namespaced symbols with one grammar across REST, MCP and WebSocket: bare symbols
  are stocks/ETFs, `I:`/`^` are indices, `F:`/`/` futures and `O:` option ids. A
  central parser (`app/utils/symbols.py`) resolves prefix/`sec_type` conflicts and
  responses return canonical symbols.
- Per-provider symbol mapping (IBKR Index/ContFuture, LSEG `.ROOT`/`ROOTc1`,
  Schwab `$ROOT`/`/ROOT`, Polygon `I:ROOT`) with declared support sets; unsupported
  combinations answer 501 `CAPABILITY_NOT_SUPPORTED` before any provider call.
- New 403 `PROVIDER_NOT_ENTITLED` error for runtime subscription/entitlement denials
  (applied after previous-close and delayed-data fallbacks); Admin UI shows provider
  support sets.

### Changed

- **Breaking:** `symbol` in responses is canonical (`I:SPX`, `F:ES`; stocks
  unchanged); missing subscriptions answer 403 instead of 503; `.SPX`/`$SPX` input
  is rejected; index/future requests at providers without a mapping answer 501;
  cache keys changed (old entries expire).

### Fixed

- Stored credentials encrypted with another `APP_ENCRYPTION_KEY` no longer break
  provider configuration or the admin credential list; they are logged and treated
  as unconfigured.
- Schwab futures quotes are keyed by the active contract; LSEG index ATMIV records
  without a market field are handled.

## [1.2.1] - 2026-11-07

### Added

- Production `docker-compose.release.yml` (plus `env.example` and `README.md`) is
  attached to every GitHub release, pinned to the matching image tag; releases
  list their `ghcr.io/framatsch/market-data-hub` image.

### Changed

- Repository and GHCR images moved to the `framatsch` GitHub account
  (`ghcr.io/framatsch/market-data-hub`); Admin UI links updated.
- README consolidated: removed unsupported LSEG sections and verbose internals.

## [1.2.0] - 2026-11-06

### Added

- Underlying implied-volatility snapshots and daily history from LSEG and IBKR,
  plus provider-independent IV Rank/Percentile through three REST endpoints and
  three MCP tools. All underlying IV uses four-place decimal fractions; provider
  support metadata and a DB-backed default expose supported markets and tenors.
  New settings: `IBKR_IV_TIMEOUT_SECONDS` (default `10`, IV tick wait) and
  `CACHE_TTL_VOLATILITY_SECONDS` (default `900`, Redis cache for IV
  snapshots/stats/open history, no market-closed extension).
- Shared, fail-open Redis response caching for option chains and historical prices,
  including JSON/CSV HIT/MISS headers, ETag revalidation, and client bypass headers.
- Extended caching to company profiles, search, news (JSON/CSV), market status,
  and six MCP tools with forced refresh; added capability-aware keys, configurable
  TTLs, market-status transition caps, and matching Admin UI counts/clear scopes.
- Market- and bar-state-aware TTLs with runtime policy overrides, authenticated
  admin status/policy/confirmed scoped clearing APIs, and a Response Cache card
  on the Admin Settings page.
- Compose Redis service with persistent RDB snapshots, bounded LRU memory and
  internal-only networking; hermetic cache tests and isolated Compose verification.
- `schwab_cli.py`: CLI to download Schwab accounts, positions and transactions
  into the wrapped JSON format used by the Trade Sensei importer (with unit tests).

### Changed

- Removed unsupported LSEG news integration from provider capabilities, the
  public provider catalog and REST/MCP guidance. Use Finnhub, IBKR or mock for
  news; an obsolete LSEG news default is treated as unconfigured. Clear old
  `company_news` cache entries for `provider=lseg` when upgrading with Redis.
- Schwab option-chain and option-quote `implied_volatility` now uses a decimal
  fraction (`0.22345` = 22.345%), consistent with IBKR, Polygon and underlying
  IV values. Multiply by 100 for percentage display. Missing/NaN values and
  negative sentinels such as `-999` now return `null`.

### Fixed

- Normalized historical REST/MCP request date ranges to UTC before provider
  calls, fixing IBKR's naive/aware datetime subtraction error when `end` is
  omitted or timezone forms are mixed. Both channels use UTC-aware current-time
  defaults and derive a missing start from the effective end minus 30 days.
- Admin UI TypeScript and React Hooks lint failures: typed API results and errors,
  derived form defaults that preserve local edits, valid sidebar route matching,
  and OAuth polling timer cleanup.
- Resolved the `E402` lint error in `app/logging_config.py` (misplaced
  `typing` import), so `ruff check app/` passes cleanly.

### Documentation

- Updated README, provider/Finnhub/news guides and Copilot instructions for the
  LSEG news removal, underlying IV and response-cache changes; synced and
  archived the OpenSpec changes (`underlying-implied-volatility`,
  `extend-response-cache-coverage`).

## [1.1.3] - 2026-09-03

### Changed
- **Config:** Implemented dynamic versioning for the UI and API. The frontend now reads its version directly from `package.json`, and the Python backend (FastAPI and MCP server) reads it directly from `pyproject.toml` via `tomllib`.
- **Release:** Automated the `bump_version.py` skill to seamlessly handle `git push`, tag pushing, and `gh release create` to trigger Discord notifications automatically.

## [1.1.2] - 2026-09-02

### Fixed
- **Admin UI:** Configured provider credentials rendered as empty input fields instead of masked values. Two changes in 1.1.1 landed four hours apart and were never reconciled: `22aff53` made the frontend read a cleartext `value` field from `GET /api/admin/credentials`, then `2889502` hardened that endpoint back to metadata-only without touching any frontend file. The leftover `cred.value` was always `undefined` and silently collapsed to `''` via `|| ''`. Configured secrets now render as a mask, and the visibility toggle fetches plaintext on demand through the already-existing rate-limited, audit-logged `/api/admin/credentials/{provider}/{credential}/reveal` endpoint — which the frontend had never called. This supersedes the "cleartext backend transmission" approach described in the 1.1.1 notes below; the metadata-only backend posture is retained unchanged.

### Changed
- Consolidated four drifting copies of the credential TypeScript type into a single `CredentialMetadata` in `admin/src/types.ts`, corrected `provider_name` → `provider` to match the actual API response, and removed the phantom `value` field that TypeScript could not catch because `fetcher()` results are unvalidated type assertions. Added `CredentialReveal` for the reveal endpoint.

## [1.1.1] - 2026-08-14

### Fixed
- **API/MCP:** Fix service discovery on Kubernetes by adding `proxy_headers=True` to Uvicorn, ensuring `url_for` generates the correct external URL behind an Ingress.

### Added
- Admin Settings UI and Backend API (including provider test-connection endpoints and capabilities display).
- News service integration.
- **Schwab Provider** implementation (including OAuth flow and options support).
- Discord webhook support for alerts and test connections.
- Support for secure provider credentials storage via `keys.db` (including a generation script).
- Remote MCP connection support (e.g., for Claude integration) and provider overrides.
- **Regular Trading Hours (RTH):** Added `extended_hours` query parameter (default: `false`) for historical prices. Intraday intervals now automatically filter out pre/after-market data for IBKR, Polygon, and LSEG by default.
- Auto-sync background token watcher for Schwab OAuth integration.

### Changed
- **Security:** Moved all provider API keys and credentials (including Finnhub) to the secure `keys.db`, removing them from environment variables.
- Consolidated provider admin UI, integrating Schwab OAuth settings directly into `routes_admin.py`.
- Refactored Admin UI credential masking to use native browser password fields and cleartext backend transmission, removing complex "fetch-on-demand" logic.
- Gated auto-reload functionality strictly behind `APP_ENV=dev` and `RELOAD=true`.
- Refactored LSEG provider (test connections now validate session only).
- Updated CI/CD pipeline to use `devel` branch triggers and Docker GHCR tags.
- Consolidated agent memory instructions and runtime configuration documentation.
- Refactored service-layer provider access to use async context-managed registry usage paths, enabling in-flight tracking and safer provider reload/close behavior.

### Fixed
- Fixed silent fallbacks for unsupported historical data intervals across all providers (LSEG, IBKR, Polygon). Requests for unknown intervals (e.g. `4h`) now correctly fail with a `ProviderError` (HTTP 400).
- Fixed Claude remote MCP connection issues.
- Fixed Prixe provider to correctly send ticker instead of symbol.
- Fixed empty default provider dropdowns and removed custom logo in Admin UI.
- Fixed admin credential handling and log attribution.
- Resolved integration test flakiness by using mock providers for MCP tests.
- Cleaned up unused variables and linting errors across the codebase.
- Hardened admin static asset serving against path traversal and malformed path inputs (including null-byte edge cases).
- Changed admin credentials listing to metadata-only and added guarded credential reveal behavior with explicit validation, per-user rate limiting, and reveal audit context.
- Moved LSEG quote/history/news blocking operations off the event loop via thread offloading and added regression coverage.
- Improved provider registry reload safety with copy-on-write swap, deferred close semantics, and in-flight provider drain tracking.
- Fixed Schwab token persistence/watcher robustness (correct repository import, typed watcher task lifecycle, and logged fallback behavior).
- Fixed strict typing regressions and updated service tests for async context-manager based provider access.


## [1.0.0] - 2026-05-31
### Added
- Integrated **Polygon.io** provider for high-performance US stocks and options data.
- Added **Prixe** provider for real-time stock price lookup.
- Implemented `ENABLED_PROVIDERS` environment variable for selective provider loading.
- New **Startup Protocol** banner in logs for immediate visibility of active features.
- Enabled **CORS** support to allow connection from the web-based MCP Inspector.
- Comprehensive **unit test suite** with 140+ tests and over 70% coverage.
- Detailed **Provider Setup Guide** (`doc/providers-setup.md`).
- Integrated **MCP (Model Context Protocol)** directly into the FastAPI router.

### Changed
- Removed deprecated Schwab provider.
- Refactored `LSEGProvider` to use explicit date ranges for historical data.
- Isolated network-intensive integration tests from default test runs and CI.
- Updated project tools in `tools/` for the Market Data Hub structure.

### Fixed
- Improved resilience of `ProviderRegistry` against missing dependencies.
- Fixed IBKR connection hangs during test teardown.
- Corrected Pydantic model mappings for various data providers.

## [0.1.0] - 2026-05-30
### Added
- Initial project setup with FastAPI and MCP support.
- Integration with IBKR, LSEG, Schwab, and Finnhub providers.
- Basic price, company, and options endpoints.

[1.16.0]: https://github.com/framatsch/market-data-hub/compare/v1.15.0...v1.16.0
[1.15.0]: https://github.com/framatsch/market-data-hub/compare/v1.14.0...v1.15.0
[1.8.0]: https://github.com/framatsch/market-data-hub/compare/v1.7.1...v1.8.0
[1.7.1]: https://github.com/framatsch/market-data-hub/compare/v1.7.0...v1.7.1
