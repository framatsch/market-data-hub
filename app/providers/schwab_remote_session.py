"""Remote token source for the Schwab provider.

Holds the access token fetched from an optional, external Schwab token service in
memory and builds a schwab-py client from it. schwab-py never refreshes on its own
here: the token dict handed to it has no ``refresh_token``.

Details that matter (verified by the spike recorded in the change design, D2):

* schwab-py builds its session with ``leeway=300``, so authlib rejects a token 300 s
  before the ``expires_at`` it is given. The client therefore receives
  ``int(real expires_at) + 300``. The real ``expires_at`` is kept separately (cache,
  ``rejected_expires_at``, status) and the client is rebuilt before
  ``real expires_at - margin``.
* authlib only checks expiry for an integer ``expires_at``.
* An expired token raises ``InvalidTokenError`` (not an httpx error) without any
  network call. It is handled like a Schwab 401.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.config import resolve_token_service_target
from app.observability.metrics import SCHWAB_TOKEN_FETCH
from app.providers.schwab_token_client import (
    AccessToken,
    AppNotAllowed,
    InvalidServiceKey,
    ReauthRequired,
    RefreshRateLimited,
    SchwabTokenServiceClient,
    ServiceStatus,
    TokenServiceError,
    TokenServiceUnavailable,
)
from app.utils.errors import ProviderConnectionError

try:
    from authlib.integrations.base_client.errors import InvalidTokenError
except ImportError:  # pragma: no cover

    class InvalidTokenError(Exception):  # type: ignore[no-redef]
        """Placeholder when authlib is not installed."""


try:
    from schwab.auth import client_from_access_functions
except ImportError:  # pragma: no cover
    client_from_access_functions = None

logger = logging.getLogger(__name__)

# schwab-py's fixed authlib leeway (seconds); see module docstring.
SCHWAB_PY_LEEWAY_SECONDS = 300
# Not a secret: schwab-py only uses the app secret for refreshes, which never happen.
_APP_SECRET_PLACEHOLDER = "unused-no-refresh"
# After a transient service failure with a still-valid cached token, do not hammer
# the service on every request.
TRANSIENT_BACKOFF_SECONDS = 10.0
# A replaced schwab-py client may still serve requests in flight; close it later.
CLIENT_CLOSE_GRACE_SECONDS = 120.0
# Wait applied after a 429 that carries no usable Retry-After.
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 10.0
MAX_RATE_LIMIT_WAIT_SECONDS = 300.0
_HTTP_UNAUTHORIZED = 401

REAUTH_MESSAGE = "Schwab re-authorization required at the token service"


def build_token_dict(token: AccessToken, now: float | None = None) -> dict[str, Any]:
    """Token dict for ``client_from_access_functions``: no refresh token, shifted expiry."""
    now_ts = time.time() if now is None else now
    real_expires = int(token.expires_at.timestamp())
    return {
        "creation_timestamp": int(now_ts),
        "token": {
            "access_token": token.access_token,
            "token_type": token.token_type,
            "expires_at": real_expires + SCHWAB_PY_LEEWAY_SECONDS,  # int, see docstring
            "expires_in": max(0, real_expires - int(now_ts)),
        },
    }


class RemoteSchwabClient:
    """Wraps a schwab-py client; retries once after a forced refresh on a 401.

    Coroutine methods are wrapped. Everything else (enums such as ``Options``)
    passes through to the current inner client.
    """

    def __init__(
        self,
        session: RemoteTokenSession,
        inner: Any,
        token: AccessToken,
    ) -> None:
        self._session = session
        self._state: tuple[Any, AccessToken] = (inner, token)

    def swap(self, inner: Any, token: AccessToken) -> None:
        self._state = (inner, token)

    def __getattr__(self, name: str) -> Any:
        inner, _token = self._state
        attr = getattr(inner, name)
        if inspect.isclass(attr) or not callable(attr):
            return attr  # enums such as ``Options``, plain attributes

        def call(*args: Any, **kwargs: Any) -> Any:
            # schwab-py request methods are plain functions returning an awaitable.
            current_inner, used_token = self._state
            first = getattr(current_inner, name)(*args, **kwargs)
            if not inspect.isawaitable(first):
                return first
            return self._run(name, first, used_token, args, kwargs)

        return call

    async def _run(
        self,
        name: str,
        first: Any,
        used_token: AccessToken,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        try:
            response = await first
        except InvalidTokenError:
            pass
        else:
            if getattr(response, "status_code", None) != _HTTP_UNAUTHORIZED:
                return response
        # Schwab (or authlib) rejected the token: one forced refresh, one retry.
        refreshed = await self._session.recover(used_token)
        new_inner, _ = refreshed._state
        try:
            return await getattr(new_inner, name)(*args, **kwargs)
        except InvalidTokenError as exc:
            raise ProviderConnectionError(
                "Schwab rejected the token again after a forced refresh.",
                details={"reason": "schwab_rejected", "hint": "Check the Schwab login at the token service."},
            ) from exc


class RemoteTokenSession:
    """In-memory token cache with single-flight fetch for one Schwab app."""

    def __init__(
        self,
        *,
        url: str,
        app_id: str,
        timeout: float,
        margin_seconds: float,
        probe_seconds: float,
        api_key_loader: Callable[[], Awaitable[str | None]],
        on_reauth_required: Callable[[], None],
        on_recovered: Callable[[], None],
        transport: Any = None,
    ) -> None:
        # ``url`` may be the client URL ``<base>/v1/schwab/apps/<app_id>``; its
        # app id then wins over ``app_id`` (SCHWAB_TOKEN_SERVICE_APP_ID).
        self._url = url
        self._url_error: str | None = None
        try:
            self._base_url, self._app_id = (
                resolve_token_service_target(url, app_id) if url else ("", app_id)
            )
        except ValueError as exc:
            self._base_url, self._app_id, self._url_error = "", app_id, str(exc)
        self._timeout = timeout
        self._margin = margin_seconds
        self._probe_seconds = probe_seconds
        self._api_key_loader = api_key_loader
        self._on_reauth_required = on_reauth_required
        self._on_recovered = on_recovered
        self._transport = transport
        self._lock = asyncio.Lock()
        self._service: SchwabTokenServiceClient | None = None
        self._token: AccessToken | None = None
        self._client: RemoteSchwabClient | None = None
        self._probe_task: asyncio.Task[None] | None = None
        self._backoff_until = 0.0
        self._backoff_error: tuple[str, dict[str, Any]] | None = None
        self._refresh_blocked_until = 0.0
        self._reauth_required = False
        self._retired: dict[asyncio.Task[None], Any] = {}
        self.last_refresh_at: datetime | None = None

    @property
    def app_id(self) -> str:
        """Effective Schwab app id (from the URL, else SCHWAB_TOKEN_SERVICE_APP_ID)."""
        return self._app_id

    # -- state ----------------------------------------------------------------

    @property
    def token(self) -> AccessToken | None:
        return self._token

    def drop_token(self, *, retire: bool = True) -> None:
        """Forget the token and client; the old schwab-py client is closed later."""
        client = self._client
        self._token = None
        self._client = None
        if retire and client is not None:
            self._retire(client._state[0])

    def _due(self, now: datetime | None = None) -> bool:
        token = self._token
        if token is None or self._client is None:
            return True
        return token.seconds_remaining(now) <= self._margin

    def _usable(self) -> bool:
        return self._token is not None and self._token.seconds_remaining() > 0

    # -- service --------------------------------------------------------------

    async def _svc(self) -> SchwabTokenServiceClient:
        if self._service is not None:
            return self._service
        if not self._url:
            raise ProviderConnectionError(
                "Schwab token service URL is not configured. "
                "Set token_service_url or SCHWAB_TOKEN_SERVICE_URL.",
                details={"reason": "not_configured", "setting": "SCHWAB_TOKEN_SERVICE_URL"},
            )
        if self._url_error is not None:
            raise ProviderConnectionError(
                f"Schwab token service URL is invalid: {self._url_error}.",
                details={"reason": "invalid_url", "setting": "token_service_url"},
            )
        api_key = await self._api_key_loader()
        if self._service is not None:  # another task created it while we awaited
            return self._service
        if not api_key:
            raise ProviderConnectionError(
                "Schwab token service API key is not configured. Store the "
                "credential token_service_api_key or set SCHWAB_TOKEN_SERVICE_API_KEY.",
                details={"reason": "not_configured", "setting": "token_service_api_key"},
            )
        self._service = SchwabTokenServiceClient(
            self._base_url,
            api_key,
            app_id=self._app_id,
            timeout=self._timeout,
            transport=self._transport,
        )
        return self._service

    async def aclose(self) -> None:
        await self.stop_probe()
        service, self._service = self._service, None
        client = self._client
        self.drop_token(retire=False)
        if client is not None:
            await self._close_inner(client._state[0])
        for task, inner in list(self._retired.items()):
            task.cancel()
            await self._close_inner(inner)
        self._retired.clear()
        if service is not None:
            await service.aclose()

    @staticmethod
    async def _close_inner(inner: Any) -> None:
        close = getattr(inner, "close_async_session", None) or getattr(
            inner, "close", None
        )
        if close is None:
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.debug("Closing the Schwab client failed", exc_info=True)

    def _retire(self, inner: Any) -> None:
        """Close a replaced client after a grace period (requests may still use it)."""

        async def _later() -> None:
            await asyncio.sleep(CLIENT_CLOSE_GRACE_SECONDS)
            await self._close_inner(inner)

        try:
            task = asyncio.create_task(_later())
        except RuntimeError:  # no running loop: the client is garbage collected
            return
        self._retired[task] = inner

        def _done(finished: asyncio.Task[None]) -> None:
            self._retired.pop(finished, None)

        task.add_done_callback(_done)

    # -- token handling ---------------------------------------------------------

    def _install(self, token: AccessToken) -> RemoteSchwabClient:
        factory = client_from_access_functions
        if factory is None:
            raise ProviderConnectionError(
                "schwab-py is not installed. Install dependencies and retry.",
                details={"dependency": "schwab-py"},
            )
        from app.config import settings

        def _read() -> dict[str, Any]:
            return build_token_dict(token)

        def _write(*_args: Any, **_kwargs: Any) -> None:
            # schwab-py tried to refresh on its own, which must not happen here.
            logger.warning("schwab-py attempted a token refresh in remote mode")

        inner = factory(
            token.app_key,
            _APP_SECRET_PLACEHOLDER,
            _read,
            _write,
            asyncio=settings.SCHWAB_ASYNCIO,
        )
        self._token = token
        self.last_refresh_at = datetime.now(UTC)
        if self._client is None:
            self._client = RemoteSchwabClient(self, inner, token)
        else:
            old_inner = self._client._state[0]
            self._client.swap(inner, token)
            self._retire(old_inner)
        self._backoff_until = 0.0
        self._backoff_error = None
        return self._client

    def _raise_if_reauth_required(self) -> None:
        if self._reauth_required:
            raise ProviderConnectionError(
                f"{REAUTH_MESSAGE}.",
                details={"reason": "reauth_required", "hint": "Log in at the token service."},
            )

    async def get_client(self) -> RemoteSchwabClient:
        client = self._client
        if client is not None and not self._due():
            return client
        async with self._lock:
            self._raise_if_reauth_required()
            client = self._client
            if client is not None and not self._due():
                return client
            if time.monotonic() < self._backoff_until:
                # A recorded failure comes first: after a revoked key the cached
                # token must not be served any more.
                if self._backoff_error is not None:
                    message, details = self._backoff_error
                    raise ProviderConnectionError(message, details=dict(details))
                if client is not None and self._usable():
                    return client
            try:
                token = await (await self._svc()).fetch_access_token()
            except TokenServiceError as exc:
                cached = self._cached_after_failure(exc)
                if cached is not None:
                    return cached
                error = self._to_provider_error(exc)
                if not isinstance(exc, ReauthRequired):
                    if isinstance(exc, InvalidServiceKey | AppNotAllowed):
                        self.drop_token()
                    self._backoff_until = time.monotonic() + TRANSIENT_BACKOFF_SECONDS
                    self._backoff_error = (error.message, dict(error.details))
                raise error from None
            SCHWAB_TOKEN_FETCH.labels("ok").inc()
            return self._install(token)

    def _cached_after_failure(self, exc: TokenServiceError) -> RemoteSchwabClient | None:
        """Keep serving with a still-valid cached token on a transient failure."""
        if isinstance(exc, TokenServiceUnavailable) and self._usable() and self._client:
            self._count(exc)
            self._backoff_until = time.monotonic() + TRANSIENT_BACKOFF_SECONDS
            self._backoff_error = None
            logger.warning("Token service unavailable; using the cached Schwab token")
            return self._client
        return None

    async def recover(self, rejected: AccessToken) -> RemoteSchwabClient:
        """Forced refresh after Schwab rejected ``rejected`` (single-flight).

        Returns the client to use for the retry.
        """
        async with self._lock:
            self._raise_if_reauth_required()
            current = self._token
            if current is not None and current.expires_at_raw != rejected.expires_at_raw:
                # Another request already refreshed: use the current client.
                if self._client is not None:
                    return self._client
            if time.monotonic() < self._refresh_blocked_until:
                raise ProviderConnectionError(
                    "Token service rate-limited the Schwab token refresh; "
                    "no new refresh is attempted yet.",
                    details={"reason": "rate_limited", "retry_after": round(self._refresh_blocked_until - time.monotonic(), 1)},
                )
            try:
                token = await (await self._svc()).force_refresh(rejected)
            except RefreshRateLimited as exc:
                wait = exc.retry_after if exc.retry_after is not None else DEFAULT_RATE_LIMIT_WAIT_SECONDS
                self._refresh_blocked_until = time.monotonic() + min(
                    max(wait, 0.0), MAX_RATE_LIMIT_WAIT_SECONDS
                )
                raise self._to_provider_error(exc) from None
            except TokenServiceError as exc:
                raise self._to_provider_error(exc) from None
            SCHWAB_TOKEN_FETCH.labels("refresh_ok").inc()
            return self._install(token)

    # -- errors -----------------------------------------------------------------

    @staticmethod
    def _count(exc: TokenServiceError) -> None:
        if isinstance(exc, ReauthRequired):
            result = "reauth_required"
        elif isinstance(exc, TokenServiceUnavailable):
            result = "unavailable"
        elif isinstance(exc, InvalidServiceKey):
            result = "invalid_key"
        elif isinstance(exc, AppNotAllowed):
            result = "app_not_allowed"
        else:
            result = "error"
        SCHWAB_TOKEN_FETCH.labels(result).inc()

    def _to_provider_error(self, exc: TokenServiceError) -> ProviderConnectionError:
        """Map a token-service error; ``details["reason"]`` is the structured cause."""
        self._count(exc)
        if isinstance(exc, ReauthRequired):
            self._reauth_required = True
            self.drop_token()
            self._on_reauth_required()
            self.start_probe()
            return ProviderConnectionError(
                f"{REAUTH_MESSAGE}.",
                details={"reason": "reauth_required", "hint": "Log in at the token service."},
            )
        if isinstance(exc, AppNotAllowed):
            logger.error("Token service key is not bound to app '%s'", self._app_id)
            return ProviderConnectionError(
                f"Token service API key is not allowed for Schwab app '{self._app_id}'.",
                details={"reason": "app_not_allowed", "app_id": self._app_id},
            )
        if isinstance(exc, InvalidServiceKey):
            logger.error("Token service rejected the API key (%s)", exc.code)
            return ProviderConnectionError(
                "Token service rejected the API key. Check token_service_api_key.",
                details={"reason": "invalid_key", "code": exc.code},
            )
        if isinstance(exc, RefreshRateLimited):
            return ProviderConnectionError(
                "Token service rate-limited the Schwab token refresh.",
                details={"reason": "rate_limited", "retry_after": exc.retry_after},
            )
        if isinstance(exc, TokenServiceUnavailable):
            return ProviderConnectionError(
                "Schwab token service is unavailable and no valid token is cached.",
                details={"reason": "unavailable", "status_code": exc.status_code},
            )
        logger.error(
            "Unexpected token service answer (HTTP %s, %s)", exc.status_code, exc.code
        )
        return ProviderConnectionError(
            f"Token service rejected the request (HTTP {exc.status_code}).",
            details={
                "reason": "rejected_request",
                "status_code": exc.status_code,
                "code": exc.code,
            },
        )

    # -- status probe -----------------------------------------------------------

    async def status(self) -> ServiceStatus:
        return await (await self._svc()).status()

    def start_probe(self) -> None:
        if self._probe_task is not None and not self._probe_task.done():
            return

        async def _probe() -> None:
            while True:
                await asyncio.sleep(self._probe_seconds)
                try:
                    state = (await self.status()).state
                except Exception:
                    logger.debug("Token service status probe failed", exc_info=True)
                    continue
                if state == "connected":
                    self._reauth_required = False
                    self.drop_token()
                    self._on_recovered()
                    return

        self._probe_task = asyncio.create_task(_probe())

    async def stop_probe(self) -> None:
        task, self._probe_task = self._probe_task, None
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
