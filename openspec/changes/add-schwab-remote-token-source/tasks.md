## 0. Spike (gate, before all other tasks)

- [x] 0.1 Spike: verify that a schwab-py 1.5.1 client built with `client_from_access_functions` and a token dict without `refresh_token` performs API calls and fails fast (does not hang) if authlib attempts a refresh, and record the result in `design.md` D2. If the spike fails, stop and switch D2 to the thin httpx wrapper before starting section 1

## 1. Configuration

- [x] 1.1 Add `SCHWAB_TOKEN_SOURCE` (`local`|`remote`, default `local`), `SCHWAB_TOKEN_SERVICE_URL`, `SCHWAB_TOKEN_SERVICE_APP_ID` (default `default`), `SCHWAB_TOKEN_SERVICE_API_KEY` (fallback only), `SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS` (5), `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` (120, rejected at 300 or more) and `SCHWAB_TOKEN_SERVICE_PROBE_SECONDS` (60) to `app/config.py`, and document them in `.env.example`
- [x] 1.2 Extend `SchwabConfigUpdate` with `token_source` and `token_service_url`, using a 422 on invalid values and the URL rule (https unless `.svc`/`.svc.cluster.local`)
- [x] 1.3 Add credential `token_service_api_key` to the allowed Schwab credentials (`PUT /credentials/schwab`), handled like every other provider credential (encrypted, masked in `GET /credentials`, revealable by an admin). The stored key wins over the environment fallback, and storing it reloads the provider. Redaction test: the key never appears in MCP or logs

## 2. Token service client

- [x] 2.1 Create `app/providers/schwab_token_client.py` with `fetch_access_token()`, `force_refresh(rejected_expires_at)` and `status()` (httpx, timeout, Problem Details parsing to typed errors: `ReauthRequired`, `TokenServiceUnavailable`, `InvalidServiceKey`, `AppNotAllowed`, `RefreshRateLimited`)
- [x] 2.2 Redact the `Authorization` header from exception details and logs
- [x] 2.3 Unit tests with `respx` for every response class of the contract table in `design.md`

## 3. Provider integration

- [x] 3.1 Branch `SchwabProvider._get_client()` on the token source. In remote mode, build the client via `client_from_access_functions` (D2), with an in-memory token cache and single-flight lock (D3)
- [x] 3.2 Rebuild the client before `expires_at − margin`, and keep using a valid cached token on transient token-service errors
- [x] 3.3 Disable `_resolve_token_path`, `_persist_token_if_changed`, the token watcher and the expiry webhook in remote mode
- [x] 3.4 Implement the forced refresh plus a single retry on Schwab 401 in remote mode (D4), keeping the `PROVIDER_NOT_ENTITLED` mapping
- [x] 3.5 Implement remote paused state `reauth_required_remote` with the status probe task and automatic recovery (D5), and cancel the probe on provider shutdown and on a token-source switch
- [x] 3.6 Reload the provider on a `token_source` change and drop the cached client and token
- [x] 3.7 Unit tests: default local unchanged; remote first fetch; ten concurrent requests ⇒ one fetch; renewal before expiry; 401 ⇒ refresh ⇒ retry success; second 401 ⇒ error without pause; `REAUTH_REQUIRED` ⇒ paused, no webhook; probe ⇒ recovery; transient error with valid cache ⇒ request proceeds

## 4. Admin API and UI

- [x] 4.1 Guard the OAuth routes (`/schwab/auth/url`, `/schwab/callback`, `/schwab/auth/callback`, `/schwab/auth/token/manual`) with 409 `SCHWAB_TOKEN_SOURCE_REMOTE` in remote mode
- [x] 4.2 Extend `GET /schwab/auth/status` with `token_source`, the remote status mapping, `access_token_expires_at` and real `days_remaining` from `refresh_token_expires_at`
- [x] 4.3 Admin UI, Schwab provider details: a token-source selector, the token-service URL field, a API-key field (same control as other provider credentials), a remote status panel (state, days remaining, last refresh), and the OAuth buttons hidden in remote mode
- [x] 4.4 API tests for the 409 guard and both status variants
- [x] 4.5 Accept the client URL `<base>/v1/schwab/apps/<app_id>` copied from the token service as `token_service_url` / `SCHWAB_TOKEN_SERVICE_URL` (its `app_id` wins over `SCHWAB_TOKEN_SERVICE_APP_ID`; a plain base URL keeps working; other `/v1/schwab` forms are rejected), parsed by one helper used by config, admin API, provider and status; report the effective `app_id` in the remote status, update the admin UI helper text, and add unit tests

## 5. Observability

- [x] 5.1 Add `mdh_schwab_token_fetch_total{result}` to `app/observability/metrics.py`. No expiry gauge, no dashboard panel and no alert rule for remote mode

## 6. Documentation and rollout

- [x] 6.1 README / operations doc: the token-source switch, creating the API key at the token service and entering it in the admin UI, the environment fallback, NetworkPolicy egress to the token service, and the migration and rollback steps from `design.md`
- [x] 6.2 Run `openspec validate add-schwab-remote-token-source --strict`, `uv run pytest`, `ruff` and `mypy`
- [x] 6.3 Confirm the oasdiff REST contract gate is green. Only additive admin fields change
