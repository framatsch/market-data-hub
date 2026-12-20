"""Async client for an external Schwab token service.

The token service holds the single Schwab OAuth login and hands out short-lived
access tokens. This module implements the client side of its HTTP contract:

* ``GET  /v1/schwab/apps/{app_id}/access-token``
* ``POST /v1/schwab/apps/{app_id}/access-token/refresh`` with the JSON body
  ``{"rejected_expires_at": "<expires_at of the token Schwab rejected>"}``
* ``GET  /v1/schwab/apps/{app_id}/status``

All requests carry ``Authorization: Bearer <service API key>``. Errors use
Problem Details (``application/problem+json``) with a ``code`` and are mapped to
the typed exceptions below.

The module is deliberately self-contained: it depends only on ``httpx`` and the
standard library, so it can be copied into another code base unchanged. Pass
either the client URL copied from the token service
(``<base>/v1/schwab/apps/<app_id>``) or the base URL plus ``app_id``.

Secrets: the service API key is only ever put into the ``Authorization`` request
header. It never appears in exceptions, ``repr`` output or log records, and the
original ``httpx`` exceptions (which carry the request and its headers) are not
chained into the raised errors. Access tokens are excluded from ``repr``.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

__all__ = [
    "AccessToken",
    "AppNotAllowed",
    "InvalidServiceKey",
    "InvalidTokenServiceResponse",
    "ReauthRequired",
    "RefreshRateLimited",
    "SchwabTokenServiceClient",
    "ServiceKeyDisabled",
    "ServiceStatus",
    "TokenServiceError",
    "TokenServiceUnavailable",
    "redact_headers",
]

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_APP_ID = "default"
API_PREFIX = "/v1/schwab"
_APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def split_client_url(url: str) -> tuple[str, str | None]:
    """Split a token-service URL into ``(base_url, app_id)``.

    ``<base>/v1/schwab/apps/<app_id>`` (optional trailing slash) yields the
    base and the app id. A URL without ``/v1/schwab`` is a plain base URL and
    yields ``(base, None)``. Any other URL containing ``/v1/schwab`` (for
    example one ending in ``/access-token`` or ``/status``) raises
    ``ValueError``. Only the path is checked here; scheme and host rules are
    the caller's.
    """
    cleaned = url.strip().rstrip("/")
    path = urlsplit(cleaned).path
    marker = path.find(API_PREFIX)
    if marker < 0:
        return cleaned, None
    tail = path[marker + len(API_PREFIX) :].split("/")
    # The client URL gives tail == ["", "apps", "<app_id>"].
    if len(tail) != 3 or tail[0] or tail[1] != "apps" or not _APP_ID_RE.match(tail[2]):
        raise ValueError(
            "token service URL must be the client URL "
            "<base>/v1/schwab/apps/<app_id> or a plain base URL"
        )
    return cleaned[: len(cleaned) - len(path) + marker], tail[2]
_MAX_DETAIL_CHARS = 200
_REDACTED = "[REDACTED]"
_SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class TokenServiceError(Exception):
    """Base class of every error raised by this client.

    Attributes carry no secret: ``status_code`` is the HTTP status (``None`` for
    transport errors), ``code`` the Problem Details ``code`` when present.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class InvalidServiceKey(TokenServiceError):
    """401 ``INVALID_SERVICE_KEY``: the API key is unknown. Misconfiguration, do not retry."""


class ServiceKeyDisabled(InvalidServiceKey):
    """403 ``SERVICE_KEY_DISABLED``: the API key was revoked. Do not retry."""


class AppNotAllowed(TokenServiceError):
    """403 ``APP_NOT_ALLOWED``: the key is not bound to the requested ``app_id``."""

    def __init__(self, message: str, *, app_id: str, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.app_id = app_id


class ReauthRequired(TokenServiceError):
    """503 ``REAUTH_REQUIRED``: the Schwab refresh token expired or was revoked.

    A human must log in again at the token service; retrying does not help.
    """


class TokenServiceUnavailable(TokenServiceError):
    """The service could not deliver a token right now. Transient, retry later.

    Covers connection errors, timeouts, 5xx answers including 503
    ``UPSTREAM_UNAVAILABLE``, and unusable responses.
    """


class InvalidTokenServiceResponse(TokenServiceUnavailable):
    """The service answered 2xx, but the body does not match the contract."""


class RefreshRateLimited(TokenServiceError):
    """429 ``REFRESH_RATE_LIMITED``: forced refresh was called too often."""

    def __init__(self, message: str, *, retry_after: float | None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AccessToken:
    """Access token as returned by the service. ``access_token`` is hidden in ``repr``."""

    access_token: str = field(repr=False)
    expires_at: datetime
    app_key: str
    token_type: str = "Bearer"
    refresh_token_expires_at: datetime | None = None
    # ``expires_at`` exactly as sent by the service. Echoed back as
    # ``rejected_expires_at`` so the service can match the token byte for byte.
    expires_at_raw: str = ""

    def seconds_remaining(self, now: datetime | None = None) -> float:
        """Seconds until ``expires_at`` (negative once expired)."""
        return (self.expires_at - (now or datetime.now(UTC))).total_seconds()


@dataclass(frozen=True)
class ServiceStatus:
    """Connection state of one app at the service (no token values)."""

    state: str  # "connected" | "reauth_required" | "not_configured"
    expires_at: datetime | None = None
    refresh_token_expires_at: datetime | None = None
    last_refresh_at: datetime | None = None


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Copy of ``headers`` with credential-bearing values replaced."""
    return {
        name: (_REDACTED if name.lower() in _SENSITIVE_HEADERS else value)
        for name, value in headers.items()
    }


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class SchwabTokenServiceClient:
    """Client of the Schwab token service for one Schwab app.

    :param base_url: service base URL, e.g. ``https://tokens.example.com``, or the
        client URL ``https://tokens.example.com/v1/schwab/apps/<app_id>``, whose
        app id then wins over ``app_id``.
    :param api_key: the service API key (sent as a Bearer token).
    :param app_id: Schwab app identifier at the service (path segment ``{app_id}``).
    :param timeout: per-request timeout in seconds.
    :param transport: optional ``httpx`` transport, mainly for tests.

    Use as an async context manager or call :meth:`aclose` when done.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        app_id: str = DEFAULT_APP_ID,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url.strip():
            raise ValueError("base_url must not be empty")
        if not api_key:
            raise ValueError("api_key must not be empty")
        if not app_id.strip():
            raise ValueError("app_id must not be empty")
        # The client URL copied from the token service carries the app id; it
        # wins over ``app_id`` and is never appended twice.
        base, url_app_id = split_client_url(base_url)
        self._base_url = base
        self._api_key = api_key
        self._app_id = url_app_id or app_id.strip()
        self._timeout = timeout
        # No redirects: a redirect must never carry the Authorization header elsewhere.
        self._http = httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, transport=transport
        )

    def __repr__(self) -> str:
        return (
            f"SchwabTokenServiceClient(base_url={self._base_url!r}, "
            f"app_id={self._app_id!r}, api_key={_REDACTED!r})"
        )

    @property
    def app_id(self) -> str:
        return self._app_id

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> SchwabTokenServiceClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # -- public API ---------------------------------------------------------

    async def fetch_access_token(self) -> AccessToken:
        """Return the app's current access token (the service refreshes it if needed)."""
        response = await self._request("GET", "access-token")
        return self._parse_token(response)

    async def force_refresh(
        self, rejected_expires_at: AccessToken | datetime | str
    ) -> AccessToken:
        """Ask for a new token after Schwab rejected the one expiring at ``rejected_expires_at``.

        Idempotent at the service: if it already holds a later token it returns
        that one without calling Schwab.
        """
        body = {"rejected_expires_at": _format_rejected(rejected_expires_at)}
        response = await self._request("POST", "access-token/refresh", json=body)
        return self._parse_token(response)

    async def status(self) -> ServiceStatus:
        """Return the connection state of the app (no token values)."""
        response = await self._request("GET", "status")
        data = self._json_object(response)
        state = data.get("state")
        if not isinstance(state, str) or not state:
            raise InvalidTokenServiceResponse(
                "Token service status response has no 'state'",
                status_code=response.status_code,
            )
        return ServiceStatus(
            state=state,
            expires_at=_optional_datetime(data.get("expires_at")),
            refresh_token_expires_at=_optional_datetime(
                data.get("refresh_token_expires_at")
            ),
            last_refresh_at=_optional_datetime(data.get("last_refresh_at")),
        )

    # -- internals ----------------------------------------------------------

    def _url(self, suffix: str) -> str:
        app = quote(self._app_id, safe="")
        return f"{self._base_url}/v1/schwab/apps/{app}/{suffix}"

    async def _request(
        self, method: str, suffix: str, *, json: dict[str, Any] | None = None
    ) -> httpx.Response:
        url = self._url(suffix)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
        }
        try:
            response = await self._http.request(method, url, headers=headers, json=json)
        except httpx.TimeoutException:
            logger.warning("Token service request timed out", extra={"path": suffix})
            raise TokenServiceUnavailable(
                f"Token service did not answer within {self._timeout:g}s"
            ) from None
        except httpx.HTTPError as exc:
            # Only the exception class is reported: httpx errors reference the
            # request and with it the Authorization header.
            logger.warning(
                "Token service request failed",
                extra={"path": suffix, "error_type": type(exc).__name__},
            )
            raise TokenServiceUnavailable(
                f"Token service request failed ({type(exc).__name__})"
            ) from None
        if 200 <= response.status_code < 300:
            return response
        raise self._error_for(response)

    def _error_for(self, response: httpx.Response) -> TokenServiceError:
        status = response.status_code
        code, detail = _problem_details(response)
        suffix = f": {detail}" if detail else ""
        common: dict[str, Any] = {"status_code": status, "code": code}

        if status == 401:
            return InvalidServiceKey(
                f"Token service rejected the API key{suffix}", **common
            )
        if status == 403 and code == "SERVICE_KEY_DISABLED":
            return ServiceKeyDisabled(
                f"Token service API key is disabled{suffix}", **common
            )
        if status == 403:
            return AppNotAllowed(
                f"Token service API key is not allowed to use app "
                f"'{self._app_id}'{suffix}",
                app_id=self._app_id,
                **common,
            )
        if status == 429:
            return RefreshRateLimited(
                f"Token service rate-limited the refresh{suffix}",
                retry_after=_retry_after(response),
                **common,
            )
        if status == 503 and code == "REAUTH_REQUIRED":
            return ReauthRequired(
                f"Schwab re-authorization required at the token service{suffix}",
                **common,
            )
        if status >= 500:
            return TokenServiceUnavailable(
                f"Token service unavailable (HTTP {status}){suffix}", **common
            )
        return TokenServiceError(
            f"Unexpected token service answer (HTTP {status}){suffix}", **common
        )

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise InvalidTokenServiceResponse(
                "Token service response is not a JSON object",
                status_code=response.status_code,
            )
        return data

    def _parse_token(self, response: httpx.Response) -> AccessToken:
        data = self._json_object(response)
        access_token = data.get("access_token")
        app_key = data.get("app_key")
        raw_expires = data.get("expires_at")
        if not isinstance(access_token, str) or not access_token:
            raise InvalidTokenServiceResponse(
                "Token service response has no access_token",
                status_code=response.status_code,
            )
        if not isinstance(app_key, str) or not app_key:
            raise InvalidTokenServiceResponse(
                "Token service response has no app_key",
                status_code=response.status_code,
            )
        expires_at = _optional_datetime(raw_expires)
        if expires_at is None or not isinstance(raw_expires, str):
            raise InvalidTokenServiceResponse(
                "Token service response has no valid expires_at",
                status_code=response.status_code,
            )
        token_type = data.get("token_type")
        return AccessToken(
            access_token=access_token,
            expires_at=expires_at,
            expires_at_raw=raw_expires,
            app_key=app_key,
            token_type=token_type if isinstance(token_type, str) else "Bearer",
            refresh_token_expires_at=_optional_datetime(
                data.get("refresh_token_expires_at")
            ),
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _optional_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (``Z`` allowed) as an aware datetime, else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _format_rejected(value: AccessToken | datetime | str) -> str:
    if isinstance(value, AccessToken):
        return value.expires_at_raw or _format_datetime(value.expires_at)
    if isinstance(value, datetime):
        return _format_datetime(value)
    return value


def _format_datetime(value: datetime) -> str:
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _problem_details(response: httpx.Response) -> tuple[str | None, str | None]:
    """Extract ``code`` and a short ``detail``/``title`` from a Problem Details body."""
    try:
        data = response.json()
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    code = data.get("code")
    text = data.get("detail") or data.get("title")
    return (
        code if isinstance(code, str) else None,
        text[:_MAX_DETAIL_CHARS] if isinstance(text, str) and text else None,
    )


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        parsed = float(raw)
    except ValueError:
        return None
    return max(0.0, parsed) if math.isfinite(parsed) else None
