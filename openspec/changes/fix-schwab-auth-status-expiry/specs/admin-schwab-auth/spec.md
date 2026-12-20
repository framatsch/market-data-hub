## MODIFIED Requirements

### Requirement: Schwab auth status endpoint
`GET /api/admin/schwab/auth/status` SHALL return the current state of the Schwab token including its real expiry and paused state. The expiry SHALL be the stored token's `creation_timestamp` plus 7 days, the lifetime of a Schwab refresh token. `days_remaining` SHALL be the number of whole days until that expiry and SHALL NOT be negative. When the expiry has passed, `status` SHALL be `expired`. When the stored token has no creation time, `expires_at` SHALL be `null` and `days_remaining` SHALL be omitted.

#### Scenario: Token present and valid
- **WHEN** `schwab.token_json` exists in `KeyRepository` and its `creation_timestamp` is 2 days old
- **THEN** response is `{"status": "active", "paused": false, "token_configured": true, "storage": "sqlite", "expires_at": "<creation time + 7 days, ISO datetime>", "days_remaining": 5}`

#### Scenario: Token close to expiry
- **WHEN** the token's `creation_timestamp` is 6 days and 2 hours old
- **THEN** `status` is `active` and `days_remaining` is `0`

#### Scenario: Refresh token lifetime passed
- **WHEN** the token's `creation_timestamp` is 8 days old and the provider is not paused
- **THEN** response has `"status": "expired"`, `"days_remaining": 0` and `expires_at` in the past

#### Scenario: Token without creation time
- **WHEN** the stored token has no `creation_timestamp`
- **THEN** response has `"status": "active"`, `"expires_at": null` and no `days_remaining`

#### Scenario: Provider paused
- **WHEN** `SchwabProvider._paused = True`
- **THEN** response is `{"status": "expired", "paused": true, "token_configured": true, "storage": "sqlite", "expires_at": null, "days_remaining": 0}`

#### Scenario: No token configured
- **WHEN** `schwab.token_json` does not exist in `KeyRepository` and `SCHWAB_TOKEN_PATH` fallback does not exist
- **THEN** response is `{"status": "not_configured", "paused": false, "token_configured": false}`

#### Scenario: Legacy token file fallback
- **WHEN** `schwab.token_json` does not exist in `KeyRepository` but `SCHWAB_TOKEN_PATH` exists
- **THEN** response includes `{"token_configured": true, "storage": "file-fallback"}` and the expiry is computed from that file's creation time
