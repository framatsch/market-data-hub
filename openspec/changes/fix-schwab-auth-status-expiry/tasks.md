## 1. Verify

- [ ] 1.1 Confirm against Schwab whether `get_accounts` fails for an app that only has the Market Data product while a Market Data call succeeds. If `get_accounts` works, drop section 3 and the `provider-connection-test` delta from this change

## 2. Status endpoint

- [x] 2.1 Add a helper that returns the token creation time from stored `token_json` (top-level `creation_timestamp`, falling back to the nested token entry), and use it in `_resolve_token_path`
- [x] 2.2 `get_schwab_auth_status`: `expires_at = creation + 7 days`, `days_remaining` = whole days left (never negative), `status = "expired"` when that time has passed, `expires_at: null` and no `days_remaining` when no creation time is known; apply the same to the legacy token file fallback
- [x] 2.3 Tests: fresh token ⇒ 7 days; token 5 days old ⇒ 2; token 8 days old ⇒ `expired` and 0; token without creation time; paused; not configured

## 3. Connection test

- [x] 3.1 `test_connection()`: replace `get_accounts` with one Market Data request for a liquid symbol, keeping the response shape, the messages and the 401 / 503 mapping
- [x] 3.2 Tests for success, 401 and timeout

## 4. Checks

- [ ] 4.1 Run `openspec validate fix-schwab-auth-status-expiry --strict`, `uv run pytest`, `ruff` and `mypy`; confirm the oasdiff REST contract gate is green
