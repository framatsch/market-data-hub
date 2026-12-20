## Why

`GET /api/admin/schwab/auth/status` reports `expires_at = now + 7 days` and `days_remaining = 7` whenever a Schwab token is stored. It does not look at the token's age. The dashboard chip that turns red below 3 days therefore never warns, and a Schwab refresh token can expire after its hard 7 days without anyone noticing. The provider already reads the token's `creation_timestamp` for a log warning, so the information exists.

A second defect is suspected in the connection test: `test_connection()` calls `get_accounts`, which belongs to Schwab's Accounts and Trading product. A Schwab app can subscribe to only one product, and MDH needs Market Data. With a Market-Data-only app the test is expected to fail although the token is valid. This still has to be confirmed against Schwab (task 1.1).

## What Changes

- The status endpoint computes `expires_at` and `days_remaining` from the stored token's `creation_timestamp` plus 7 days, reports `expired` once that time has passed, and reports `expires_at: null` when the token has no creation time.
- If task 1.1 confirms the defect: `test_connection()` validates the token with a Market Data request instead of an account request.

## Capabilities

### New Capabilities

(none)

### Modified Capabilities

- `admin-schwab-auth`: "Schwab auth status endpoint" reports the real remaining lifetime.
- `provider-connection-test`: "Schwab provider SHALL test OAuth token validity" uses a Market Data request.

## Impact

- `app/api/routes_admin.py`: `get_schwab_auth_status`.
- `app/providers/schwab.py`: `test_connection()`; a small shared helper for the token creation time (also used by `_resolve_token_path`).
- Admin UI: no change; the existing chip starts to show real values.
- REST contract: no new fields; `days_remaining` and `expires_at` keep their types (`expires_at` may now be `null` for a token without creation time).
- Independent of `add-schwab-remote-token-source`; ships before it.
