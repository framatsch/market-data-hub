## Context

`SchwabProvider` (`app/providers/schwab.py`) builds a schwab-py client with `easy_client()` from a temp token file. The file is written from the encrypted key store (`schwab.token_json`). schwab-py refreshes the access token on its own (30-minute lifetime), and a watcher task writes rotated tokens back to the key store every 60 s. Re-authorization happens through the MDH admin OAuth flow (`/api/admin/schwab/auth/url` → `/api/admin/schwab/callback`). A 401/403 after a refresh pauses the provider and fires a webhook. The pause is reset only by a successful callback.

An operator may run other services with the same OAuth flow against the same Schwab app. This change lets MDH optionally act as a client of a shared **Schwab token service**. That service is a separate deployment with its own login UI for the human re-authorization.

## Token service contract (client view)

This is the contract MDH depends on. The token service's own spec is authoritative. If the two diverge, MDH follows the token-service spec, and this section is updated in the same change.

The token service manages one OAuth login per **Schwab app**. Each app has its own `app_id`. The usual setup is a single app subscribed to both API products (Market Data, and Accounts and Trading), with the `app_id` `default`. An operator may register more apps, for example one per product.

All endpoints require `Authorization: Bearer <service-api-key>`. Each client service has its own key, so one key can be revoked without affecting the others. Each key is bound to the `app_id`s it may read; the MDH key is bound to the app it reads. The token service enforces this binding on every route and answers 403 `APP_NOT_ALLOWED` otherwise. Responses never contain the refresh token or the app secret.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/v1/schwab/apps/{app_id}/access-token` | Current access token of that app. The service refreshes it first when less than its own margin remains. |
| `POST` | `/v1/schwab/apps/{app_id}/access-token/refresh` | Force one refresh. Used after Schwab answered 401 for a token the service considered valid. Idempotent per rejected token, see below. The service rate-limits this route. |
| `GET` | `/v1/schwab/apps/{app_id}/status` | Connection state of that app without token values. |

The token service shows each app's **client URL** `<base>/v1/schwab/apps/<app_id>` for copying. MDH accepts that URL as `token_service_url` / `SCHWAB_TOKEN_SERVICE_URL` and takes the `app_id` from it (pattern `^[a-z0-9][a-z0-9-]{0,62}$`; an optional trailing slash is ignored). A plain base URL `<base>` stays valid; then MDH uses `SCHWAB_TOKEN_SERVICE_APP_ID` (default `default`). An `app_id` in the URL wins over `SCHWAB_TOKEN_SERVICE_APP_ID`. A URL that contains `/v1/schwab` in any other form (for example ending in `/access-token` or `/status`, or without an `app_id`) is rejected. Request paths are always built from the base, so they are never doubled. Order Hub and TradeSensei use the same rule (decided 2026-12-20). One helper, `split_client_url` in `app/providers/schwab_token_client.py` (wrapped by `split_token_service_url` in `app/config.py`, which adds the scheme and host rules), does the parsing for config validation, the admin API, the provider and the admin status.

`200` body of both access-token routes:

```json
{
  "access_token": "<opaque>",
  "token_type": "Bearer",
  "expires_at": "2026-12-21T10:30:00Z",
  "refresh_token_expires_at": "2026-12-27T09:00:00Z",
  "app_key": "<schwab app key / client_id>"
}
```

Minimum remaining lifetime: every token returned by either access-token route has at least 300 seconds left until `expires_at`. The service refreshes earlier than any client asks, so a client whose renewal margin is below 300 seconds (default 120) never receives the same nearly expired token again.

The forced-refresh request carries the JSON body `{"rejected_expires_at": "<expires_at of the token Schwab rejected>"}`. The route is idempotent: if the service already holds a token with a later `expires_at`, it returns that token without calling Schwab and without counting against the rate limit. Only otherwise does it refresh at Schwab. Several clients of one app that see the same rejected token therefore cause one refresh.

`.../status` body: `{"state": "connected"|"reauth_required"|"not_configured", "expires_at": ..., "refresh_token_expires_at": ..., "last_refresh_at": ...}`.

Errors use Problem Details (`application/problem+json`) with a `code`:

| HTTP | `code` | Meaning for MDH |
|---|---|---|
| 401 | `INVALID_SERVICE_KEY` | Misconfiguration. Not retried. Logged as an error. |
| 403 | `SERVICE_KEY_DISABLED` | Key revoked. Not retried. Logged as an error. |
| 403 | `APP_NOT_ALLOWED` | The key is valid but not bound to the requested `app_id`. Misconfiguration. Not retried. Logged as an error. |
| 503 | `REAUTH_REQUIRED` | The refresh token is expired or revoked, so a human must log in at the token service. |
| 503 | `UPSTREAM_UNAVAILABLE` | Schwab's token endpoint failed. Transient. |
| 503 | `ENCRYPTION_UNAVAILABLE` | The token service cannot decrypt its stored data; the operator must act there. Treated like a transient outage. |
| 429 | `REFRESH_RATE_LIMITED` | Forced refresh called too often. |
| 422 | `VALIDATION_ERROR` | The forced-refresh body was rejected. A client defect. Not retried, logged as an error, does not pause the provider. |

## Goals / Non-Goals

**Goals:** MDH holds no long-lived Schwab secret in remote mode. There is one place to re-authorize. Clients keep serving with a cached token through short token-service outages. Local mode keeps working unchanged.

**Non-Goals:** implementing the token service; cross-service rate-limit coordination; removing local mode.

## Decisions

### D1 One provider, switchable token source (not a second provider)

The setting is `connection_config.token_source` (`local` | `remote`), with env default `SCHWAB_TOKEN_SOURCE=local`, and is editable through `PUT /api/admin/schwab/config`.

- **Why:** Schwab's API, response parsing, pacing, symbol mapping and entitlement handling are identical. Two providers (as with `ibkr`/`ibkrweb`, which really are two different APIs) would duplicate all of that and show two equal Schwab entries to API clients and over MCP.
- **Alternative rejected:** a separate `schwabremote` provider.

### D2 Build the client with `client_from_access_functions`, never let schwab-py refresh

schwab-py 1.5.1 offers `auth.client_from_access_functions(api_key, app_secret, token_read_func, token_write_func, asyncio=...)`. In remote mode:

- `token_read_func` returns `{"creation_timestamp": <now>, "token": {"access_token": ..., "token_type": "Bearer", "expires_at": <int epoch + 300>, "expires_in": <s>}}`, where the `+ 300` compensates the schwab-py session leeway (see the spike result), with no `refresh_token`.
- `token_write_func` is a no-op that logs a warning when called, because a call means schwab-py tried to refresh.
- `api_key` = `app_key` from the token service; `app_secret` = a fixed non-secret placeholder, since it is used only for refresh, which never happens.
- The provider rebuilds the client when `expires_at − SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` (default 120) has passed, before the next request. That keeps schwab-py from ever reaching its own expiry path.

**Spike result (task 0.1, 2026-12-20, schwab-py 1.5.1, authlib 1.7.2, httpx 0.26.0, respx mocks, no real Schwab call): passed.**

- A token dict without `refresh_token` makes schwab-py perform the API call normally (`Authorization: Bearer <access_token>`, status 200). authlib never calls the token endpoint (0 token requests), `token_write_func` is never called, and a refresh attempt is therefore not even possible.
- If authlib considers the token expired, it does not hang: it raises `authlib.integrations.base_client.errors.InvalidTokenError` immediately (under 1 ms, no network request). Control: the same expired token *with* a `refresh_token` does attempt a refresh against the token endpoint, which is what we avoid.
- **Constraint found:** schwab-py builds the session with `leeway=300`, so authlib treats a token as expired 300 s before its `expires_at`. A token with 200 s left raises `InvalidTokenError` before any request, although the Schwab token is still valid. The token service's minimum remaining lifetime is 300 s, so a service token with exactly 300 s left would fail at once. Therefore `token_read_func` MUST report `expires_at` shifted by +300 s (the schwab-py leeway) so that authlib's expiry coincides with the real expiry. Verified: real 100 s left with the shifted value ⇒ 200; real expiry passed ⇒ `InvalidTokenError`.
- authlib only checks expiry when `expires_at` is an `int` (a float disables the check, then Schwab answers 401). `token_read_func` MUST return an integer `expires_at`.
- Confirmed by the coordinator's parallel spike in another code base (299 s left fails at once, 301 s works). The provider keeps the **real** `expires_at` separately (cache, `rejected_expires_at`, status) and only the value handed to schwab-py is shifted. `InvalidTokenError` is not an httpx error (it is `authlib.integrations.base_client.errors.InvalidTokenError`), so remote mode must catch it explicitly.
- The provider's own renewal (before `expires_at − margin`, margin 120 s) stays the primary mechanism. `InvalidTokenError` raised by schwab-py is treated like a Schwab 401 (D4: forced refresh, one retry).

**Risk (resolved by the spike):** authlib may still try a refresh when its clock thinks the token has expired. Task 0.1 verified that, without a `refresh_token`, authlib never refreshes and fails fast instead of hanging (see the spike result above). Such a failure is treated like a Schwab 401 (D4).

**Alternative:** drop schwab-py and call the REST API with httpx directly. That is too large a change for this step.

### D3 In-memory cache with single-flight

The `(token, expires_at)` pair is held in the provider instance. Concurrent requests that need a new token share one fetch (`asyncio.Lock`, double-checked, like `_get_client`). The token never touches disk or the key store.

### D4 Forced refresh on Schwab 401, at most once per request

On a Schwab 401 in remote mode, `_handle_error_status` does the following:

1. Calls `POST /v1/schwab/apps/{app_id}/access-token/refresh` with `rejected_expires_at` set to the `expires_at` of the rejected token.
2. Rebuilds the client.
3. Retries the original request once.

A second 401 propagates as `ProviderConnectionError` and does not pause the provider. A 403 that names a missing entitlement keeps today's `PROVIDER_NOT_ENTITLED` mapping. This replaces the local-mode rule "401/403 after refresh ⇒ pause + webhook".

### D5 Paused state in remote mode recovers by itself

On `REAUTH_REQUIRED` the provider sets `_paused = True` and records `paused_reason = "reauth_required_remote"`. Requests fail fast with `ProviderConnectionError("Schwab re-authorization required at the token service")`. A background probe calls `GET /v1/schwab/apps/{app_id}/status` every `SCHWAB_TOKEN_SERVICE_PROBE_SECONDS` (default 60). When the state is `connected` again, it clears the pause and drops the cached client. MDH fires **no** webhook in remote mode, because the token service alerts.

### D6 Local OAuth endpoints are guarded in remote mode

`GET /schwab/auth/url`, `GET /schwab/callback`, `POST /schwab/auth/callback`, `POST /schwab/auth/token/manual` return `409` with `code = SCHWAB_TOKEN_SOURCE_REMOTE` and a hint naming the token service. Stored `token_json`/`app_secret` are not deleted when the source switches. That way switching back to `local` works as a fallback, but MDH does not read them in remote mode.

### D7 Status endpoint reports the real remaining lifetime

`GET /api/admin/schwab/auth/status` adds `token_source`. In remote mode it reports `status` from the token service (`active` | `expired` | `not_configured` | `unreachable` | `invalid_key` | `app_not_allowed`), `expires_at` = the refresh-token expiry, `access_token_expires_at`, and `days_remaining` computed from `refresh_token_expires_at`.

**Observation, local mode, out of scope:** today the endpoint always reports `now + 7 days` and `days_remaining = 7` while a token exists. It does not read `creation_timestamp`, so the UI never warns before expiry. A second local-mode defect: `test_connection` calls `get_accounts`, which belongs to the Accounts and Trading product and is expected to fail for an app that only has Market Data (not yet verified against Schwab). Decided 2026-12-20: both are fixed in a separate small bugfix change that ships before this one, because local mode stays permanently and the fix does not depend on the token service.

### D8 Secrets and transport

- The service API key is created in the token service's admin UI and entered in the MDH admin UI through `PUT /api/admin/credentials/schwab` as credential `token_service_api_key`. It is stored in the encrypted key store next to the other provider credentials (decided 2026-12-20: token source, URL and key are all set in one place, the admin UI, and no deployment change is needed). It is handled exactly like every other provider credential, including masking in `GET /credentials` and the admin reveal endpoint: the only difference between local and remote mode in the admin UI is the token-source switch and which fields are filled in (Schwab app key and secret for `local`; token-service URL and API key for `remote`). The environment variable `SCHWAB_TOKEN_SERVICE_API_KEY` is a fallback, used only when no key is stored. Storing or changing the key reloads the provider and drops the cached client and token, so no restart is needed. The key is never logged and not reachable over MCP.
- `SCHWAB_TOKEN_SERVICE_URL` (client URL or plain base URL, see "Token service contract") must be `https://`, unless the host ends in `.svc` or `.svc.cluster.local` (cluster-internal, protected by NetworkPolicy). Anything else is rejected at config load.
- Neither the token nor the API key is ever logged. The HTTP client redacts the `Authorization` header in error details.

### D9 Metrics

- `mdh_schwab_token_fetch_total{result="ok|refresh_ok|reauth_required|unavailable|invalid_key|app_not_allowed|error"}` (counter).

Decided 2026-12-20: MDH exports no token-expiry metric and adds no Grafana panel or alert for remote mode. Expiry is the token service's concern, and a second gauge would only duplicate its alert. The remaining days are visible in the MDH admin status and at the token service. The existing dashboard is not changed.

## Risks / Trade-offs

- **The token service becomes a dependency for Schwab data.** Mitigation: the cached access token stays valid up to 30 minutes, and local mode remains available as a fallback.
- **Shared rate limits.** If another client of the token service reads tokens of the same app, it shares that app's request budget with MDH, while MDH's pacer only sees its own traffic. This is accepted for now.
- **schwab-py internals** (D2). Covered by task 0.1. If it fails, the fallback is a thin httpx wrapper for the few endpoints MDH uses.

## Migration Plan

1. Deploy the token service and log in once there.
2. Create an API key for MDH in the token service's admin UI, bound to the app. Add NetworkPolicy egress from MDH to the token service where NetworkPolicies are used.
3. Deploy MDH with this change, still on `token_source=local`.
4. In the admin UI enter the token-service URL and the API key, switch `token_source` to `remote`, then verify `/schwab/auth/status` and one option chain.
5. Rollback: switch `token_source` back to `local`. This needs a valid local `token_json`, so re-authorize locally if needed. Warning: a local login for a Schwab app that the token service also manages revokes the token service's refresh token and breaks every other client of that app. Use `local` only for an app that no token service manages, or re-login at the token service afterwards.

## Open Questions

- Resolved 2026-12-20: MDH keeps its own Schwab OAuth flow and UI permanently. Local mode is the default; the token service stays an optional dependency.
