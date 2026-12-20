## ADDED Requirements

### Requirement: Schwab token source selection
The `schwab` provider SHALL support two token sources, selected by `connection_config.token_source` with the environment default `SCHWAB_TOKEN_SOURCE`: `local` (the existing OAuth flow and key-store token, default) and `remote` (an external Schwab token service). Only one provider named `schwab` SHALL exist regardless of the token source. Changing `token_source` through `PUT /api/admin/schwab/config` SHALL reload the provider and drop any cached client and token.

#### Scenario: Default stays local
- **WHEN** neither `connection_config.token_source` nor `SCHWAB_TOKEN_SOURCE` is set
- **THEN** the provider SHALL use the local OAuth token exactly as before this change

#### Scenario: Switching to remote
- **WHEN** an admin sets `token_source` to `remote`
- **THEN** the provider SHALL stop reading `schwab.token_json` and `schwab.app_secret` from the key store
- **THEN** the next Schwab request SHALL obtain its access token from the token service

#### Scenario: Invalid value rejected
- **WHEN** `token_source` is set to a value other than `local` or `remote`
- **THEN** the admin API SHALL reject the update with HTTP 422

### Requirement: Token service connection settings
In remote mode the provider SHALL read the token service base URL from `connection_config.token_service_url` (fallback `SCHWAB_TOKEN_SERVICE_URL`) and the service API key only from the environment variable `SCHWAB_TOKEN_SERVICE_API_KEY`. The API key SHALL NOT be stored in the key store, returned by any admin endpoint, exposed through MCP, or written to logs. The URL SHALL use `https`, unless its host ends in `.svc` or `.svc.cluster.local`.

#### Scenario: Missing API key
- **WHEN** remote mode is selected and `SCHWAB_TOKEN_SERVICE_API_KEY` is empty
- **THEN** Schwab requests SHALL fail with `ProviderConnectionError` naming the missing setting, without calling the token service

#### Scenario: Plain HTTP to an external host
- **WHEN** `token_service_url` is `http://tokens.example.com`
- **THEN** the configuration SHALL be rejected with a validation error

#### Scenario: Cluster-internal HTTP allowed
- **WHEN** `token_service_url` is `http://schwab-token-service.auth.svc.cluster.local:8000`
- **THEN** the configuration SHALL be accepted

### Requirement: Access token retrieval from the token service
In remote mode the provider SHALL obtain the Schwab access token with `GET {token_service_url}/v1/schwab/access-token` and the header `Authorization: Bearer <SCHWAB_TOKEN_SERVICE_API_KEY>`. It SHALL use `access_token`, `expires_at` and `app_key` from the response. It SHALL keep the token only in memory and SHALL NOT refresh against Schwab's token endpoint itself.

#### Scenario: First request in remote mode
- **WHEN** a Schwab request is made and no token is cached
- **THEN** the provider SHALL fetch a token from the token service, build the Schwab client with it, and perform the request

#### Scenario: Concurrent first requests share one fetch
- **WHEN** ten Schwab requests start at the same time with no cached token
- **THEN** the provider SHALL call the token service exactly once

#### Scenario: Token reused while valid
- **WHEN** a cached token's `expires_at` is more than `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` (default 120) in the future
- **THEN** the provider SHALL reuse the cached token without calling the token service

#### Scenario: Token renewed before expiry
- **WHEN** less than `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` remain until the cached token's `expires_at`
- **THEN** the provider SHALL fetch a new token and rebuild the Schwab client before the next request

#### Scenario: No refresh token held
- **WHEN** the provider runs in remote mode
- **THEN** no refresh token and no app secret SHALL be present in process memory, on disk or in the key store as a result of remote operation

### Requirement: Forced refresh after Schwab rejects a token
When Schwab answers HTTP 401 to a request made with a token from the token service, the provider SHALL call `POST {token_service_url}/v1/schwab/access-token/refresh` once, rebuild the client with the returned token, and retry the original request once. A second 401 SHALL raise `ProviderConnectionError` without pausing the provider. A 403 that names a missing entitlement SHALL keep the existing `PROVIDER_NOT_ENTITLED` mapping.

#### Scenario: Revoked access token recovered
- **WHEN** Schwab returns 401 and the forced refresh returns a new token
- **THEN** the retried request SHALL succeed and the caller SHALL receive its data

#### Scenario: Still unauthorized after forced refresh
- **WHEN** Schwab returns 401 again after the forced refresh
- **THEN** the provider SHALL raise `ProviderConnectionError` and SHALL NOT retry further

#### Scenario: Forced refresh rate-limited
- **WHEN** the token service answers the forced refresh with 429 `REFRESH_RATE_LIMITED`
- **THEN** the provider SHALL raise `ProviderConnectionError` without retrying the Schwab request

### Requirement: Remote re-authorization state
When the token service answers with 503 and `code = REAUTH_REQUIRED`, the provider SHALL enter the paused state with reason `reauth_required_remote`. While paused, Schwab requests SHALL fail fast with a `ProviderConnectionError` that tells the operator to re-authorize at the token service. The provider SHALL poll `GET {token_service_url}/v1/schwab/status` every `SCHWAB_TOKEN_SERVICE_PROBE_SECONDS` (default 60). It SHALL leave the paused state by itself when the reported state is `connected`. In remote mode the provider SHALL NOT fire the Schwab alert webhook.

#### Scenario: Refresh token expired at the token service
- **WHEN** the token service returns 503 `REAUTH_REQUIRED`
- **THEN** the provider SHALL be paused and subsequent requests SHALL fail without calling Schwab or the token-retrieval endpoint

#### Scenario: Automatic recovery after re-login
- **WHEN** the provider is paused with reason `reauth_required_remote` and the status probe reports `connected`
- **THEN** the provider SHALL clear the paused state and the next request SHALL fetch a new token

#### Scenario: No webhook in remote mode
- **WHEN** the provider is paused in remote mode
- **THEN** no request SHALL be sent to `SCHWAB_ALERT_WEBHOOK_URL`

### Requirement: Transient token service failures
Connection errors, timeouts (`SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS`, default 5), HTTP 5xx other than `REAUTH_REQUIRED`, and 503 `UPSTREAM_UNAVAILABLE` SHALL NOT pause the provider. If a cached token is still before its `expires_at`, the provider SHALL keep using it. Otherwise the request SHALL fail with `ProviderConnectionError`. HTTP 401 `INVALID_SERVICE_KEY` and 403 `SERVICE_KEY_DISABLED` SHALL fail without retry and SHALL be logged at error level.

#### Scenario: Token service briefly down with valid cached token
- **WHEN** a renewal attempt times out and the cached token is 10 minutes from `expires_at`
- **THEN** the request SHALL proceed with the cached token

#### Scenario: Token service down and no usable token
- **WHEN** the token service is unreachable and no unexpired token is cached
- **THEN** the request SHALL fail with `ProviderConnectionError` and the provider SHALL NOT be paused

### Requirement: Local OAuth endpoints disabled in remote mode
In remote mode the endpoints `GET /api/admin/schwab/auth/url`, `GET /api/admin/schwab/callback`, `POST /api/admin/schwab/auth/callback`, `POST /api/admin/schwab/auth/token/manual` and the Schwab disconnect action SHALL respond with HTTP 409 and a Problem Details body whose `code` is `SCHWAB_TOKEN_SOURCE_REMOTE`. Stored local credentials SHALL be kept unchanged so that switching back to `local` remains possible.

#### Scenario: Admin opens the OAuth URL in remote mode
- **WHEN** `GET /api/admin/schwab/auth/url` is called while `token_source` is `remote`
- **THEN** the response SHALL be HTTP 409 with `code` `SCHWAB_TOKEN_SOURCE_REMOTE`

#### Scenario: Switching back to local
- **WHEN** `token_source` is switched from `remote` to `local` and a valid `schwab.token_json` is still stored
- **THEN** the provider SHALL operate with the local token without a new OAuth login

### Requirement: Schwab auth status reports the token source
`GET /api/admin/schwab/auth/status` SHALL include `token_source`. In remote mode it SHALL report `status` as `active`, `expired`, `not_configured` or `unreachable`, derived from `GET /v1/schwab/status`. It SHALL report `expires_at` and `days_remaining` from the refresh token's `refresh_token_expires_at`, and `access_token_expires_at` from the cached token. The response SHALL NOT include token values or the service API key.

#### Scenario: Remote and connected
- **WHEN** the token service reports `connected` with `refresh_token_expires_at` 3 days ahead
- **THEN** the status SHALL be `active`, `token_source` `remote` and `days_remaining` `3`

#### Scenario: Token service unreachable
- **WHEN** the status probe cannot reach the token service
- **THEN** the status SHALL be `unreachable` and `token_source` `remote`

### Requirement: Token source metrics
The system SHALL expose the counter `mdh_schwab_token_fetch_total` with label `result` (`ok`, `refresh_ok`, `reauth_required`, `unavailable`, `invalid_key`, `error`). It SHALL expose the gauge `mdh_schwab_token_expires_at_seconds` with label `token` (`access`, `refresh`), holding the Unix time from the last successful token-service response.

#### Scenario: Successful fetch counted
- **WHEN** the provider fetches a token successfully
- **THEN** `mdh_schwab_token_fetch_total{result="ok"}` SHALL increase by one and both expiry gauges SHALL be updated

#### Scenario: Re-authorization counted
- **WHEN** the token service answers `REAUTH_REQUIRED`
- **THEN** `mdh_schwab_token_fetch_total{result="reauth_required"}` SHALL increase by one
