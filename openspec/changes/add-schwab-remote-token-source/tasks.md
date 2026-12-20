## 1. Configuration

- [ ] 1.1 Add `SCHWAB_TOKEN_SOURCE` (`local`|`remote`, default `local`), `SCHWAB_TOKEN_SERVICE_URL`, `SCHWAB_TOKEN_SERVICE_API_KEY`, `SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS` (5), `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` (120) and `SCHWAB_TOKEN_SERVICE_PROBE_SECONDS` (60) to `app/config.py`, and document them in `.env.example`
- [ ] 1.2 Extend `SchwabConfigUpdate` with `token_source` and `token_service_url`, using a 422 on invalid values and the URL rule (https unless `.svc`/`.svc.cluster.local`)
- [ ] 1.3 Ensure `SCHWAB_TOKEN_SERVICE_API_KEY` is excluded from config dumps, admin responses, MCP and log records (redaction test)

## 2. Token service client

- [ ] 2.1 Create `app/providers/schwab_token_client.py` with `fetch_access_token()`, `force_refresh()` and `status()` (httpx, timeout, Problem Details parsing to typed errors: `ReauthRequired`, `TokenServiceUnavailable`, `InvalidServiceKey`, `RefreshRateLimited`)
- [ ] 2.2 Redact the `Authorization` header from exception details and logs
- [ ] 2.3 Unit tests with `respx` for every response class of the contract table in `design.md`
- [ ] 2.4 Spike: verify that a schwab-py 1.5.1 client built with `client_from_access_functions` and a token dict without `refresh_token` performs API calls and fails fast (does not hang) if authlib attempts a refresh, and record the result in `design.md` D2

## 3. Provider integration

- [ ] 3.1 Branch `SchwabProvider._get_client()` on the token source. In remote mode, build the client via `client_from_access_functions` (D2), with an in-memory token cache and single-flight lock (D3)
- [ ] 3.2 Rebuild the client before `expires_at − margin`, and keep using a valid cached token on transient token-service errors
- [ ] 3.3 Disable `_resolve_token_path`, `_persist_token_if_changed`, the token watcher and the expiry webhook in remote mode
- [ ] 3.4 Implement the forced refresh plus a single retry on Schwab 401 in remote mode (D4), keeping the `PROVIDER_NOT_ENTITLED` mapping
- [ ] 3.5 Implement remote paused state `reauth_required_remote` with the status probe task and automatic recovery (D5), and cancel the probe on provider shutdown and on a token-source switch
- [ ] 3.6 Reload the provider on a `token_source` change and drop the cached client and token
- [ ] 3.7 Unit tests: default local unchanged; remote first fetch; ten concurrent requests ⇒ one fetch; renewal before expiry; 401 ⇒ refresh ⇒ retry success; second 401 ⇒ error without pause; `REAUTH_REQUIRED` ⇒ paused, no webhook; probe ⇒ recovery; transient error with valid cache ⇒ request proceeds

## 4. Admin API and UI

- [ ] 4.1 Guard the OAuth routes (`/schwab/auth/url`, `/schwab/callback`, `/schwab/auth/callback`, `/schwab/auth/token/manual`, disconnect) with 409 `SCHWAB_TOKEN_SOURCE_REMOTE` in remote mode
- [ ] 4.2 Extend `GET /schwab/auth/status` with `token_source`, the remote status mapping, `access_token_expires_at` and real `days_remaining` from `refresh_token_expires_at`
- [ ] 4.3 Admin UI, Schwab provider details: a token-source selector, the token-service URL field, a remote status panel (state, days remaining, last refresh), and the OAuth buttons hidden in remote mode
- [ ] 4.4 API tests for the 409 guard and both status variants

## 5. Observability

- [ ] 5.1 Add `mdh_schwab_token_fetch_total{result}` and `mdh_schwab_token_expires_at_seconds{token}` to `app/observability/metrics.py`
- [ ] 5.2 Add a Grafana panel "Schwab refresh token — days remaining" (threshold below 2 days) to the MDH dashboard JSON in `doc/observability/`
- [ ] 5.3 Document the alert suggestion (refresh token below 48 h) next to the dashboard. The token service is the primary alert source

## 6. Documentation and rollout

- [ ] 6.1 README / operations doc: the token-source switch, required Secret key, Stakater Reloader annotation, NetworkPolicy egress to the token service, and the migration and rollback steps from `design.md`
- [ ] 6.2 Run `openspec validate add-schwab-remote-token-source --strict`, `uv run pytest`, `ruff` and `mypy`
- [ ] 6.3 Confirm the oasdiff REST contract gate is green. Only additive admin fields change
