## Why

A Schwab retail developer account allows a single app. Market Data Hub, order-hub and TradeSensei all use that one app, and each runs its own OAuth login and refresh. The refresh token lasts a hard 7 days. Every service has to be re-authorized separately, and the services refresh against each other. On 2026-12-20 MDH's refresh token was found expired (`invalid_grant`), and Schwab option chains returned 503 without anyone being warned.

A small, internal **Schwab token service** will own the OAuth login, the refresh and the expiry warnings. The three services become clients that only read a short-lived access token from it. MDH is also reachable by agents through its MCP interface, so a refresh token with trading scope should not be stored in MDH at all.

## What Changes

- Add a configurable **token source** to the existing `schwab` provider: `local` (today's behaviour, default) or `remote` (token service). It stays one provider, because the Schwab API, parsing, pacing and symbol mapping do not change.
- In `remote` mode, MDH fetches the access token from the token service over cluster-internal HTTP and authenticates with a per-service API key read from the environment (Kubernetes Secret). MDH stores no `token_json`, no refresh token and no app secret, and never refreshes against Schwab itself.
- MDH caches the access token in memory until shortly before `expires_at`. On a Schwab 401 it asks the token service for a forced refresh once, then retries the request once.
- In `remote` mode the local OAuth admin endpoints (auth URL, callback, manual token, disconnect) answer `409 SCHWAB_TOKEN_SOURCE_REMOTE`. The token watcher and the 7-day expiry webhook are off, because the token service owns re-authorization and alerting.
- When the token service reports `REAUTH_REQUIRED`, the provider is paused. Unlike local mode, it recovers by itself once the token service has a valid token again, without an MDH callback.
- The admin status endpoint and the admin UI show the token source, whether the service can be reached, `expires_at` and `refresh_token_expires_at`. Token values are never shown.
- Metrics: `mdh_schwab_token_fetch_total{result}` and `mdh_schwab_token_expires_at_seconds`.

## Capabilities

### New Capabilities

- `schwab-remote-token-source`: the token-source switch, the token-service client contract, caching and forced refresh, remote-mode behaviour of the OAuth admin endpoints and of the paused state, status and metrics.

### Modified Capabilities

<!-- None at requirement level: in local mode the schwab-oauth, schwab-oauth-auto-flow, admin-schwab-auth and schwab-paused-state requirements apply unchanged. Behaviour in remote mode is specified as added requirements. -->

## Non-goals

- Building the token service itself. It lives in its own repository and has its own spec. This change only fixes the client contract MDH relies on (see `design.md`).
- Removing local mode. It stays as a fallback and is removed in a later change once all three services run in remote mode.
- Coordinating Schwab rate limits across services. All three share the one app's limits, which is noted as a risk.

## Impact

- `app/providers/schwab.py`: token-source switch, remote client construction, cache, forced refresh, paused/recovery in remote mode.
- New `app/providers/schwab_token_client.py`: HTTP client for the token service.
- `app/config.py`: `SCHWAB_TOKEN_SOURCE`, `SCHWAB_TOKEN_SERVICE_URL`, `SCHWAB_TOKEN_SERVICE_API_KEY`, `SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS`, `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS`.
- `app/api/routes_admin.py`: 409 guard on the OAuth routes in remote mode; extended status payload.
- Admin UI (Schwab provider details): token-source display, remote status, hidden OAuth buttons in remote mode.
- `app/observability` metrics; Grafana panel in `doc/observability/`.
- Deployment: new Secret key `SCHWAB_TOKEN_SERVICE_API_KEY` (Bitwarden → External Secrets), Stakater Reloader annotation, NetworkPolicy egress to the token service. These are documented here, not changed in this repo.
- REST contract: additive fields on the admin Schwab status response only. The public `/api/*` market-data contract is unchanged, so the oasdiff gate stays green.
