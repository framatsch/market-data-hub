## Context

`SchwabProvider` (`app/providers/schwab.py`) builds a schwab-py client with `easy_client()` from a temp token file. The file is written from the encrypted key store (`schwab.token_json`). schwab-py refreshes the access token on its own (30-minute lifetime), and a watcher task writes rotated tokens back to the key store every 60 s. Re-authorization happens through the MDH admin OAuth flow (`/api/admin/schwab/auth/url` → `/api/admin/schwab/callback`). A 401/403 after a refresh pauses the provider and fires a webhook. The pause is reset only by a successful callback.

order-hub and TradeSensei run the same flow against the same Schwab app. This change makes MDH a client of a shared **Schwab token service**. That service is a separate repository and deployment, reached only inside the cluster, with an OIDC-protected login UI for the human re-authorization.

## Token service contract (client view)

This is the contract MDH depends on. The token service's own spec is authoritative. If the two diverge, MDH follows the token-service spec, and this section is updated in the same change.

All endpoints require `Authorization: Bearer <service-api-key>`. Each client service has its own key, so one key can be revoked without affecting the others. Responses never contain the refresh token or the app secret.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/v1/schwab/access-token` | Current access token. The service refreshes it first when less than its own margin remains. |
| `POST` | `/v1/schwab/access-token/refresh` | Force one refresh. Used after Schwab answered 401 for a token the service considered valid. The service rate-limits this route. |
| `GET` | `/v1/schwab/status` | Connection state without token values. |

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

`/v1/schwab/status` body: `{"state": "connected"|"reauth_required"|"not_configured", "expires_at": ..., "refresh_token_expires_at": ..., "last_refresh_at": ...}`.

Errors use Problem Details (`application/problem+json`) with a `code`:

| HTTP | `code` | Meaning for MDH |
|---|---|---|
| 401 | `INVALID_SERVICE_KEY` | Misconfiguration. Not retried. Logged as an error. |
| 403 | `SERVICE_KEY_DISABLED` | Key revoked. Not retried. |
| 503 | `REAUTH_REQUIRED` | The refresh token is expired or revoked, so a human must log in at the token service. |
| 503 | `UPSTREAM_UNAVAILABLE` | Schwab's token endpoint failed. Transient. |
| 429 | `REFRESH_RATE_LIMITED` | Forced refresh called too often. |

## Goals / Non-Goals

**Goals:** MDH holds no long-lived Schwab secret in remote mode. There is one place to re-authorize. Clients keep serving with a cached token through short token-service outages. Local mode keeps working unchanged.

**Non-Goals:** implementing the token service; cross-service rate-limit coordination; removing local mode.

## Decisions

### D1 One provider, switchable token source (not a second provider)

The setting is `connection_config.token_source` (`local` | `remote`), with env default `SCHWAB_TOKEN_SOURCE=local`, and is editable through `PUT /api/admin/schwab/config`.

- **Why:** Schwab's API, response parsing, pacing, symbol mapping and entitlement handling are identical. Two providers (as with `ibkr`/`ibkrweb`, which really are two different APIs) would duplicate all of that and show two equal Schwab entries in VisioTrade and over MCP.
- **Alternative rejected:** a separate `schwabremote` provider.

### D2 Build the client with `client_from_access_functions`, never let schwab-py refresh

schwab-py 1.5.1 offers `auth.client_from_access_functions(api_key, app_secret, token_read_func, token_write_func, asyncio=...)`. In remote mode:

- `token_read_func` returns `{"creation_timestamp": <now>, "token": {"access_token": ..., "token_type": "Bearer", "expires_at": <epoch>, "expires_in": <s>}}`, with no `refresh_token`.
- `token_write_func` is a no-op that logs a warning when called, because a call means schwab-py tried to refresh.
- `api_key` = `app_key` from the token service; `app_secret` = a fixed non-secret placeholder, since it is used only for refresh, which never happens.
- The provider rebuilds the client when `expires_at − SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS` (default 120) has passed, before the next request. That keeps schwab-py from ever reaching its own expiry path.

**Risk:** authlib may still try a refresh when its clock thinks the token has expired. Task 2.4 verifies that, without a `refresh_token`, a refresh attempt fails fast instead of hanging. Such a failure is treated like a Schwab 401 (D4).

**Alternative:** drop schwab-py and call the REST API with httpx directly. That is too large a change for this step.

### D3 In-memory cache with single-flight

The `(token, expires_at)` pair is held in the provider instance. Concurrent requests that need a new token share one fetch (`asyncio.Lock`, double-checked, like `_get_client`). The token never touches disk or the key store.

### D4 Forced refresh on Schwab 401, at most once per request

On a Schwab 401 in remote mode, `_handle_error_status` does the following:

1. Calls `POST /v1/schwab/access-token/refresh`.
2. Rebuilds the client.
3. Retries the original request once.

A second 401 propagates as `ProviderConnectionError` and does not pause the provider. A 403 that names a missing entitlement keeps today's `PROVIDER_NOT_ENTITLED` mapping. This replaces the local-mode rule "401/403 after refresh ⇒ pause + webhook".

### D5 Paused state in remote mode recovers by itself

On `REAUTH_REQUIRED` the provider sets `_paused = True` and records `paused_reason = "reauth_required_remote"`. Requests fail fast with `ProviderConnectionError("Schwab re-authorization required at the token service")`. A background probe calls `GET /v1/schwab/status` every `SCHWAB_TOKEN_SERVICE_PROBE_SECONDS` (default 60). When the state is `connected` again, it clears the pause and drops the cached client. MDH fires **no** webhook in remote mode, because the token service alerts.

### D6 Local OAuth endpoints are guarded in remote mode

`GET /schwab/auth/url`, `GET /schwab/callback`, `POST /schwab/auth/callback`, `POST /schwab/auth/token/manual` and the disconnect action return `409` with `code = SCHWAB_TOKEN_SOURCE_REMOTE` and a hint naming the token service. Stored `token_json`/`app_secret` are not deleted when the source switches. That way switching back to `local` works as a fallback, but MDH does not read them in remote mode.

### D7 Status endpoint reports the real remaining lifetime

`GET /api/admin/schwab/auth/status` adds `token_source`. In remote mode it reports `status` from the token service (`active` | `expired` | `not_configured` | `unreachable`), `expires_at` = the refresh-token expiry, `access_token_expires_at`, and `days_remaining` computed from `refresh_token_expires_at`.

**Observation, local mode, out of scope:** today the endpoint always reports `now + 7 days` and `days_remaining = 7` while a token exists. It does not read `creation_timestamp`, so the UI never warns before expiry. This contributed to the unnoticed expiry on 2026-12-20 and should be fixed separately.

### D8 Secrets and transport

- `SCHWAB_TOKEN_SERVICE_API_KEY` comes only from the environment, a Kubernetes Secret fed from Bitwarden through External Secrets. It is not stored in the key store, not shown in the admin API, and not reachable over MCP. Rotating it means the Secret changes and Stakater Reloader restarts the pod (`secret.reloader.stakater.com/reload` annotation).
- `SCHWAB_TOKEN_SERVICE_URL` must be `https://`, unless the host ends in `.svc` or `.svc.cluster.local` (cluster-internal, protected by NetworkPolicy). Anything else is rejected at config load.
- Neither the token nor the API key is ever logged. The HTTP client redacts the `Authorization` header in error details.

### D9 Metrics

- `mdh_schwab_token_fetch_total{result="ok|refresh_ok|reauth_required|unavailable|invalid_key|error"}` (counter).
- `mdh_schwab_token_expires_at_seconds{token="access|refresh"}` (gauge, Unix time, from the last successful fetch).

A Grafana panel ("Schwab token: days until refresh-token expiry", alert below 2 days) goes into `doc/observability/`.

## Risks / Trade-offs

- **The token service becomes a dependency for Schwab data.** Mitigation: the cached access token stays valid up to 30 minutes, and local mode remains available as a fallback.
- **Shared rate limits.** MDH, order-hub and TradeSensei share one app's request budget, while MDH's pacer only sees its own traffic. This is accepted for now (Schwab observed at 174 req/min without 429).
- **schwab-py internals** (D2). Covered by task 2.4. If it fails, the fallback is a thin httpx wrapper for the few endpoints MDH uses.

## Migration Plan

1. Deploy the token service and log in once there.
2. Create the Secret key `SCHWAB_TOKEN_SERVICE_API_KEY`, add the Reloader annotation, and add NetworkPolicy egress from MDH to the token service.
3. Deploy MDH with this change, still on `token_source=local`.
4. Switch `token_source` to `remote` in the admin UI, then verify `/schwab/auth/status` and one option chain.
5. Rollback: switch `token_source` back to `local`. This needs a valid local `token_json`, so re-authorize locally if needed.

## Open Questions

- Should MDH stop shipping its own Schwab OAuth UI once all three services are remote? Proposed: yes, in a follow-up change.
