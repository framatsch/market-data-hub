## Why

An operator who runs several services against the same Schwab app has a problem: every service runs its own OAuth login and refresh, and a new login revokes the refresh token another service holds for the same app. The other service then fails with `invalid_grant`, and its Schwab data returns 503 without a warning. Creating one app per service does not solve it for everyone, because Schwab limits which API products a retail developer can spread over several apps. Refresh tokens also expire after a hard 7 days, so the app has to be re-authorized weekly, separately in every service.

An optional, external **Schwab token service** can own one OAuth login per app, plus the refresh and the expiry warnings. Services that use it become clients that only read a short-lived access token for the app they are allowed to use. MDH is also reachable by agents through its MCP interface, so in remote mode no long-lived Schwab refresh token is stored in MDH. Without such a service, MDH keeps working on its own in local mode.

## What Changes

- Add a configurable **token source** to the existing `schwab` provider: `local` (today's behaviour, default) or `remote` (token service). It stays one provider, because the Schwab API, parsing, pacing and symbol mapping do not change.
- In `remote` mode, MDH fetches the access token from the token service over cluster-internal HTTP and authenticates with a per-service API key. The key is created in the token service's admin UI and entered in the MDH admin UI, where it is stored in the encrypted key store like other provider credentials (environment variable as fallback). MDH stores no `token_json`, no refresh token and no app secret, and never refreshes against Schwab itself.
- MDH caches the access token in memory until shortly before `expires_at`. On a Schwab 401 it asks the token service for a forced refresh once, then retries the request once.
- In `remote` mode the local OAuth admin endpoints (auth URL, callback, manual token, disconnect) answer `409 SCHWAB_TOKEN_SOURCE_REMOTE`. The token watcher and the 7-day expiry webhook are off, because the token service owns re-authorization and alerting.
- When the token service reports `REAUTH_REQUIRED`, the provider is paused. Unlike local mode, it recovers by itself once the token service has a valid token again, without an MDH callback.
- The admin status endpoint and the admin UI show the token source, whether the service can be reached, `expires_at` and `refresh_token_expires_at`. Token values are never shown.
- Metrics: `mdh_schwab_token_fetch_total{result}`. No expiry metric and no alert in MDH for remote mode; the token service is the only place that warns about expiry.

## Capabilities

### New Capabilities

- `schwab-remote-token-source`: the token-source switch, the token-service client contract, caching and forced refresh, remote-mode behaviour of the OAuth admin endpoints and of the paused state, status and metrics.

### Modified Capabilities

<!-- None at requirement level: in local mode the schwab-oauth, schwab-oauth-auto-flow, admin-schwab-auth and schwab-paused-state requirements apply unchanged. Behaviour in remote mode is specified as added requirements. -->

## Non-goals

- Building the token service itself. It lives in its own repository and has its own spec. This change only fixes the client contract MDH relies on (see `design.md`).
- Removing local mode. Local mode stays permanently and remains the default, so MDH runs on its own without any token service. Remote mode is optional.
- Coordinating Schwab rate limits across services. Every consumer of the same Schwab app shares its request budget, which is noted as a risk.

## Impact

- `app/providers/schwab.py`: token-source switch, remote client construction, cache, forced refresh, paused/recovery in remote mode.
- New `app/providers/schwab_token_client.py`: HTTP client for the token service.
- `app/config.py`: `SCHWAB_TOKEN_SOURCE`, `SCHWAB_TOKEN_SERVICE_URL`, `SCHWAB_TOKEN_SERVICE_APP_ID`, `SCHWAB_TOKEN_SERVICE_API_KEY`, `SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS`, `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS`.
- `app/api/routes_admin.py`: 409 guard on the OAuth routes in remote mode; extended status payload.
- Admin UI (Schwab provider details): token-source display, remote status, hidden OAuth buttons in remote mode.
- `app/observability` metrics (one counter). The existing Grafana dashboard is unchanged.
- Deployment (documented only): NetworkPolicy egress to the token service. The API key needs no deployment change when it is entered in the admin UI; `SCHWAB_TOKEN_SERVICE_API_KEY` in the environment is an optional fallback.
- REST contract: additive fields on the admin Schwab status response only. The public `/api/*` market-data contract is unchanged, so the oasdiff gate stays green.
