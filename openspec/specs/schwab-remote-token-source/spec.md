# schwab-remote-token-source Specification

## Purpose
Optional remote source for Schwab access tokens: selecting between the local OAuth flow and an external token service, connection settings, token retrieval and renewal, forced refresh, re-authorization and outage handling, status reporting, and metrics.

## Requirements
### Requirement: Schwab token source selection
The `schwab` provider SHALL support two token sources, selected by `connection_config.token_source` with the environment default `SCHWAB_TOKEN_SOURCE`: `local` (the existing OAuth flow and key-store token, default) and `remote` (an external Schwab token service). Only one provider named `schwab` SHALL exist regardless of the token source. Local mode SHALL remain a complete, permanently supported mode that needs no token service. Changing `token_source` through `PUT /api/admin/schwab/config` SHALL reload the provider and drop any cached client and token.

#### Scenario: Default stays local
- **WHEN** neither `connection_config.token_source` nor `SCHWAB_TOKEN_SOURCE` is set
- **THEN** the provider SHALL use the local OAuth token exactly as before this change

#### Scenario: Operation without a token service
- **WHEN** the token source is `local` and no token-service URL or API key is configured
- **THEN** the provider SHALL work completely, including the local OAuth login, and SHALL make no request to any token service

#### Scenario: Switching to remote
- **WHEN** an admin sets `token_source` to `remote`
- **THEN** the provider SHALL stop reading `schwab.token_json` and `schwab.app_secret` from the key store
- **THEN** the next Schwab request SHALL obtain its access token from the token service

#### Scenario: Invalid value rejected
- **WHEN** `token_source` is set to a value other than `local` or `remote`
- **THEN** the admin API SHALL reject the update with HTTP 422

### Requirement: Token service connection settings
In remote mode the provider SHALL read the token service URL from `connection_config.token_service_url` (fallback `SCHWAB_TOKEN_SERVICE_URL`). The URL SHALL be either the client URL `<base>/v1/schwab/apps/<app_id>` (optional trailing slash, `app_id` matching `^[a-z0-9][a-z0-9-]{0,62}$`) or a plain base URL `<base>`. The Schwab app identifier, used as `{app_id}` in all token-service paths below, SHALL be the `app_id` of the client URL, or `SCHWAB_TOKEN_SERVICE_APP_ID` (default `default`) for a plain base URL; `{token_service_url}` in the paths below means `<base>`. A URL that contains `/v1/schwab` but is not a client URL SHALL be rejected with a validation error. The provider SHALL read the service API key from the credential `token_service_api_key` of provider `schwab` in the encrypted key store (fallback: environment variable `SCHWAB_TOKEN_SERVICE_API_KEY`, used only when no key is stored). The key SHALL be set through `PUT /api/admin/credentials/schwab`. It SHALL be handled like every other provider credential, including masking in `GET /api/admin/credentials` and the admin reveal endpoint. The API key SHALL NOT be exposed through MCP, or written to logs. Storing or changing the key SHALL reload the provider and drop any cached client and token. The URL SHALL use `https`, unless its host ends in `.svc` or `.svc.cluster.local`.

#### Scenario: API key entered in the admin UI
- **WHEN** an admin stores `token_service_api_key` through `PUT /api/admin/credentials/schwab`
- **THEN** the key SHALL be saved encrypted and the provider SHALL use it for the next token-service request without a restart

#### Scenario: API key handled like other credentials
- **WHEN** an admin lists the Schwab credentials
- **THEN** `token_service_api_key` SHALL appear masked like the other provider credentials and SHALL be revealable through the existing admin reveal endpoint

#### Scenario: Stored key wins over the environment
- **WHEN** both a stored `token_service_api_key` and `SCHWAB_TOKEN_SERVICE_API_KEY` are present
- **THEN** the provider SHALL use the stored key

#### Scenario: Empty stored URL
- **WHEN** the stored `token_service_url` is empty
- **THEN** the provider, the admin status and the admin UI SHALL all use `SCHWAB_TOKEN_SERVICE_URL`

#### Scenario: Missing API key
- **WHEN** remote mode is selected and neither a stored `token_service_api_key` nor `SCHWAB_TOKEN_SERVICE_API_KEY` is present
- **THEN** Schwab requests SHALL fail with `ProviderConnectionError` naming the missing setting, without calling the token service

#### Scenario: Plain HTTP to an external host
- **WHEN** `token_service_url` is `http://tokens.example.com`
- **THEN** the configuration SHALL be rejected with a validation error

#### Scenario: Client URL copied from the token service
- **WHEN** `token_service_url` is `https://tokens.example.com/v1/schwab/apps/market-data` and `SCHWAB_TOKEN_SERVICE_APP_ID` is `default`
- **THEN** the provider SHALL request `https://tokens.example.com/v1/schwab/apps/market-data/access-token`

#### Scenario: Plain base URL
- **WHEN** `token_service_url` is `https://tokens.example.com` and `SCHWAB_TOKEN_SERVICE_APP_ID` is `default`
- **THEN** the provider SHALL request `https://tokens.example.com/v1/schwab/apps/default/access-token`

#### Scenario: Endpoint URL instead of the client URL
- **WHEN** `token_service_url` is `https://tokens.example.com/v1/schwab/apps/default/access-token`
- **THEN** the configuration SHALL be rejected with a validation error

#### Scenario: Cluster-internal HTTP allowed
- **WHEN** `token_service_url` is `http://token-service.example.svc.cluster.local:8000`
- **THEN** the configuration SHALL be accepted

### Requirement: Access token retrieval from the token service
In remote mode the provider SHALL obtain the Schwab access token with `GET {token_service_url}/v1/schwab/apps/{app_id}/access-token` and the header `Authorization: Bearer <service API key>`. It SHALL use `access_token`, `expires_at` and `app_key` from the response. It SHALL keep the token only in memory and SHALL NOT refresh against Schwab's token endpoint itself. `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` SHALL be lower than 300, the minimum remaining lifetime the token service guarantees for every token it returns.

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

#### Scenario: Renewal margin must stay below the guaranteed lifetime
- **WHEN** `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` is set to 300 or more
- **THEN** the configuration SHALL be rejected with a validation error

#### Scenario: No refresh token held
- **WHEN** the provider runs in remote mode
- **THEN** no refresh token and no app secret SHALL be present in process memory, on disk or in the key store as a result of remote operation

### Requirement: Forced refresh after Schwab rejects a token
When Schwab answers HTTP 401 to a request made with a token from the token service, the provider SHALL call `POST {token_service_url}/v1/schwab/apps/{app_id}/access-token/refresh` with the JSON body `{"rejected_expires_at": <expires_at of the rejected token>}` once, rebuild the client with the returned token, and retry the original request once. A second 401 SHALL raise `ProviderConnectionError` without pausing the provider. A 403 that names a missing entitlement SHALL keep the existing `PROVIDER_NOT_ENTITLED` mapping.

#### Scenario: Revoked access token recovered
- **WHEN** Schwab returns 401 and the forced refresh returns a new token
- **THEN** the retried request SHALL succeed and the caller SHALL receive its data

#### Scenario: Forced refresh names the rejected token
- **WHEN** Schwab returns 401 for a token whose `expires_at` is `2026-12-21T10:30:00Z`
- **THEN** the forced-refresh request body SHALL contain `rejected_expires_at` `2026-12-21T10:30:00Z`
- **THEN** the provider SHALL use the returned token whether or not the token service contacted Schwab

#### Scenario: Still unauthorized after forced refresh
- **WHEN** Schwab returns 401 again after the forced refresh
- **THEN** the provider SHALL raise `ProviderConnectionError` and SHALL NOT retry further

#### Scenario: Forced refresh rate-limited
- **WHEN** the token service answers the forced refresh with 429 `REFRESH_RATE_LIMITED`
- **THEN** the provider SHALL raise `ProviderConnectionError` without retrying the Schwab request
- **THEN** no further forced refresh SHALL be sent before the `Retry-After` period has passed, capped at 300 seconds, or 10 seconds when the header is missing or not a number

### Requirement: Forced refresh suspended after a rejected fresh token
When Schwab answers 401, or any 403, to the retry with a token that a forced refresh has just delivered, the provider SHALL send no further forced refresh for that token. Tokens SHALL be told apart by their `expires_at`. While suspended, every further Schwab 401 SHALL fail at once with `ProviderConnectionError`, whose details contain `reason` `schwab_rejected`, `source` `schwab`, `status_code` and the effective `app_id`. The provider SHALL NOT be paused. One forced refresh SHALL be allowed again as soon as the token service delivers a token with a different `expires_at`, a Schwab call succeeds, the token source configuration changes, or `SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS` (default 1800, greater than 0) has passed. The system SHALL log one warning when the suspension starts and one info line when it ends.

#### Scenario: Schwab app without Market Data API product
- **WHEN** Schwab answers 401 to a request, to its retry after the forced refresh, and to the next request
- **THEN** the token service SHALL receive exactly one forced refresh and the next request SHALL fail at once with `reason` `schwab_rejected`

#### Scenario: Concurrent rejections
- **WHEN** several concurrent requests with the same token are answered with 401 and the token service answers the forced refresh with a token
- **THEN** at most one forced refresh SHALL be sent

#### Scenario: New token ends the suspension
- **WHEN** forced refreshes are suspended and the token service delivers a different token
- **THEN** the next Schwab 401 SHALL trigger one forced refresh again

#### Scenario: Cool-down ends the suspension
- **WHEN** forced refreshes are suspended and `SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS` has passed
- **THEN** the next Schwab 401 SHALL trigger one forced refresh again

### Requirement: Remote re-authorization state
When the token service answers with 503 and `code = REAUTH_REQUIRED`, the provider SHALL enter the paused state with reason `reauth_required_remote`. While paused, Schwab requests SHALL fail fast with a `ProviderConnectionError` that tells the operator to re-authorize at the token service. The provider SHALL poll `GET {token_service_url}/v1/schwab/apps/{app_id}/status` every `SCHWAB_TOKEN_SERVICE_PROBE_SECONDS` (default 60). It SHALL leave the paused state by itself when the reported state is `connected`. In remote mode the provider SHALL NOT fire the Schwab alert webhook.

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
Connection errors, timeouts (`SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS`, default 5), HTTP 5xx other than `REAUTH_REQUIRED`, and 503 `UPSTREAM_UNAVAILABLE` SHALL NOT pause the provider. If a cached token is still before its `expires_at`, the provider SHALL keep using it. Otherwise the request SHALL fail with `ProviderConnectionError`. HTTP 401 `INVALID_SERVICE_KEY`, 403 `SERVICE_KEY_DISABLED` and 403 `APP_NOT_ALLOWED` SHALL fail without retry and SHALL be logged at error level.

#### Scenario: Token service briefly down with valid cached token
- **WHEN** a renewal attempt times out and the cached token is 10 minutes from `expires_at`
- **THEN** the request SHALL proceed with the cached token

#### Scenario: Token service down and no usable token
- **WHEN** the token service is unreachable and no unexpired token is cached
- **THEN** the request SHALL fail with `ProviderConnectionError` and the provider SHALL NOT be paused

#### Scenario: Parallel requests during an outage
- **WHEN** the token service fails transiently and several requests arrive without a usable cached token
- **THEN** only one request SHALL reach the token service, and the others SHALL fail at once with the same error for a short back-off period

#### Scenario: Key not bound to the requested app
- **WHEN** the token service answers 403 `APP_NOT_ALLOWED`
- **THEN** the request SHALL fail with `ProviderConnectionError` naming the app identifier, without retry, and the provider SHALL NOT be paused

### Requirement: Local OAuth endpoints disabled in remote mode
In remote mode the endpoints `GET /api/admin/schwab/auth/url`, `GET /api/admin/schwab/callback`, `POST /api/admin/schwab/auth/callback` and `POST /api/admin/schwab/auth/token/manual` SHALL respond with HTTP 409 and a Problem Details body whose `code` is `SCHWAB_TOKEN_SOURCE_REMOTE`. Stored local credentials SHALL be kept unchanged so that switching back to `local` remains possible.

#### Scenario: Admin opens the OAuth URL in remote mode
- **WHEN** `GET /api/admin/schwab/auth/url` is called while `token_source` is `remote`
- **THEN** the response SHALL be HTTP 409 with `code` `SCHWAB_TOKEN_SOURCE_REMOTE`

#### Scenario: Switching back to local
- **WHEN** `token_source` is switched from `remote` to `local` and a valid `schwab.token_json` is still stored
- **THEN** the provider SHALL operate with the local token without a new OAuth login

### Requirement: Schwab auth status reports the token source
`GET /api/admin/schwab/auth/status` SHALL include `token_source`. In remote mode it SHALL report `status` as `active`, `expired`, `not_configured`, `unreachable`, `invalid_key` (token service rejected the API key) or `app_not_allowed` (key not bound to the app), derived from `GET /v1/schwab/apps/{app_id}/status`. It SHALL report `expires_at` and `days_remaining` from the refresh token's `refresh_token_expires_at`, and `access_token_expires_at` from the cached token. The response SHALL NOT include token values or the service API key.

#### Scenario: Remote and connected
- **WHEN** the token service reports `connected` with `refresh_token_expires_at` 3 days ahead
- **THEN** the status SHALL be `active`, `token_source` `remote` and `days_remaining` `3`

#### Scenario: API key rejected by the token service
- **WHEN** the status request is answered with 401 or 403 `SERVICE_KEY_DISABLED`
- **THEN** the status SHALL be `invalid_key`, and for 403 `APP_NOT_ALLOWED` it SHALL be `app_not_allowed`

#### Scenario: Token service unreachable
- **WHEN** the status probe cannot reach the token service
- **THEN** the status SHALL be `unreachable` and `token_source` `remote`

### Requirement: Token source metrics
The system SHALL expose the counter `mdh_schwab_token_fetch_total` with label `result` (`ok`, `refresh_ok`, `reauth_required`, `unavailable`, `invalid_key`, `app_not_allowed`, `error`). In remote mode MDH SHALL NOT export a token-expiry metric and SHALL NOT raise expiry alerts; warning about expiry is the token service's responsibility.

#### Scenario: Successful fetch counted
- **WHEN** the provider fetches a token successfully
- **THEN** `mdh_schwab_token_fetch_total{result="ok"}` SHALL increase by one

#### Scenario: Re-authorization counted
- **WHEN** the token service answers `REAUTH_REQUIRED`
- **THEN** `mdh_schwab_token_fetch_total{result="reauth_required"}` SHALL increase by one
