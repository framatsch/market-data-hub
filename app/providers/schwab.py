# market-data-hub - FastAPI data service for market and company data
# Copyright (C) 2026  Market Data Hub Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Schwab provider for US equity price data (quotes + historical OHLCV).

Authentication model:
  - Uses schwab-py's easy_client() with an OAuth2 token file (default: ./schwab_token.json).
  - Token file must be generated once via schwab-generate-token.py and rotated every 7 days.
  - Set SCHWAB_ASYNCIO=True (default) to receive an async httpx client from schwab-py.
    When SCHWAB_ASYNCIO=False, easy_client() returns a sync client — used in non-async contexts.
  - asyncio.to_thread is used for the synchronous easy_client() factory call (it only reads
    the token file and returns a client object; it does not perform any async network I/O).
"""

import asyncio
import json
import logging
import math
import os
import re
import tempfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import httpx

from app.config import settings
from app.models.options import (
    ExpirationInfo,
    ExpirationType,
    ExpiryResult,
    OptionChain,
    OptionQuote,
)
from app.models.price import PriceBar, PriceQuote
from app.observability.metrics import PROVIDER_RATE_LIMITS, UPSTREAM_REQUESTS
from app.providers.base import BaseOptionsProvider, BasePriceProvider
from app.providers.request_budget import PacerExhausted, RequestPacer
from app.providers.schwab_remote_session import (
    REAUTH_MESSAGE,
    RemoteTokenSession,
    schwab_rejected_message,
)
from app.utils.errors import (
    AppError,
    DataNotFoundError,
    DataValidationError,
    ProviderConnectionError,
    ProviderError,
    ProviderNotEntitledError,
    ProviderRateLimitedError,
    ProviderTimeoutError,
    not_entitled,
)
from app.utils.option_symbols import normalized_option_symbol, option_root
from app.utils.webhooks import validate_webhook_url

try:
    from schwab.auth import easy_client
except ImportError:  # pragma: no cover
    easy_client = None


logger = logging.getLogger(__name__)

_HTTP_OK = 200
# One liquid symbol for the token validity check (Market Data product only).
_CONNECTION_TEST_SYMBOL = "AAPL"
# A Schwab refresh token expires this many days after it was created.
SCHWAB_TOKEN_LIFETIME_DAYS = 7
# Remote causes that mean "the login or key is unusable" (vs. a service outage).
_REMOTE_AUTH_REASONS = frozenset(
    {"reauth_required", "invalid_key", "app_not_allowed", "schwab_rejected"}
)


# Message for a Schwab 401/403 on a token the token service delivered.
_remote_schwab_rejected_message = schwab_rejected_message


def token_creation_time(token_json: str) -> datetime | None:
    """Return the creation time of a stored Schwab token, or None if unknown.

    Reads the top-level ``creation_timestamp`` and falls back to the nested
    ``token`` entry. Malformed input yields None.
    """
    try:
        data = json.loads(token_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    candidates = [data.get("creation_timestamp")]
    nested = data.get("token")
    if isinstance(nested, dict):
        candidates.append(nested.get("creation_timestamp"))
    for value in candidates:
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            continue
    return None

_HTTP_RATE_LIMITED = 429
_HTTP_UNAUTHORIZED = 401
_HTTP_FORBIDDEN = 403
_OCC_OPTION_SYMBOL_RE = re.compile(r"^([A-Z]+)\s+(\d{6})([CP])(\d{8})$")

# A 403 is only an entitlement error when the body says so and does not point at the
# OAuth token; anything else keeps the token-reset behaviour.
_ENTITLEMENT_TOKENS = (
    "entitle",
    "subscription",
    "not subscribed",
    "market data agreement",
    "not permitted to access",
)
_CREDENTIAL_TOKENS = ("token", "expired", "refresh", "invalid_client", "unauthorized")


def token_days_remaining(creation: datetime, now: datetime | None = None) -> int:
    """Whole days left of a token created at ``creation`` (never negative)."""
    expires_at = creation + timedelta(days=SCHWAB_TOKEN_LIFETIME_DAYS)
    remaining = expires_at - (now or datetime.now(UTC))
    return max(0, remaining.days)


def _epoch_ms(value: Any) -> datetime | None:
    """UTC time of a Schwab epoch-millisecond field; None when missing or 0."""
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _is_entitlement_body(body: str | None) -> bool:
    text = (body or "").lower()
    if any(token in text for token in _CREDENTIAL_TOKENS):
        return False
    return any(token in text for token in _ENTITLEMENT_TOKENS)


def _native_symbol(root: str, sec_type: str) -> str:
    """Schwab identifier: ``$SPX`` indices, ``/ES`` futures, plain roots otherwise.

    Schwab lists indices and futures under their primary symbols, so there is no
    deviation table; unknown roots pass through with the type decoration.
    """
    kind = sec_type.lower()
    if kind == "index":
        return f"${root}"
    if kind == "future":
        return f"/{root}"
    return root


def _option_iv_fraction(value: Any) -> float | None:
    """Schwab option IV is percent; retain contract precision when converting."""
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            return None
        fraction = float(number / 100)
        return fraction if math.isfinite(fraction) else None
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None


def _option_root(contract: dict[str, Any]) -> str | None:
    """Use Schwab's per-contract root, then the contract's OCC symbol."""
    return option_root(contract.get("optionRoot"), contract.get("symbol"))


def _schwab_series(expiration_type: Any, root: str, standard_root: str) -> ExpirationType:
    """Map only hints verified live on 2026-12-18 (see add-option-chain-ranges 0.2).

    Schwab's ``S`` marks the standard monthly *date*, not every root on it (SPXW is
    listed under ``S`` next to SPX). ``W`` covers dailies, weeklies and quarter/month
    ends alike, and no other code was observed, so everything else stays ``unknown``.
    """
    if expiration_type == "S" and root == standard_root:
        return "monthly"
    return "unknown"


def _chunks(start: date, end: date, days: int) -> list[tuple[date, date]]:
    """Inclusive, contiguous windows of at most ``days`` calendar days."""
    windows: list[tuple[date, date]] = []
    while start <= end:
        stop = min(end, start + timedelta(days=days - 1))
        windows.append((start, stop))
        start = stop + timedelta(days=1)
    return windows


class SchwabProvider(BasePriceProvider, BaseOptionsProvider):
    """Schwab Individual Trader API provider.

    Supports:
    - get_last_price: delayed quote via get_quotes() for stocks, ETFs, indices
      (``$SPX``) and futures (``/ES``)
    - get_historical_prices: OHLCV bars (1m–1w) via price history endpoints for
      stocks, ETFs and indices; Schwab provides no futures price history
    - get_option_chain: stock, ETF and index (``$SPX``) underlyings

    Rate limiting: RequestPacer (per-second and per-minute slots, bounded wait
    SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS), see SCHWAB_RATE_LIMIT_PER_SEC/PER_MIN.
    Timeout: SCHWAB_TIMEOUT_SECONDS applied via asyncio.wait_for (default 30s).
    Token rotation: every 7 days; 401/403 clears the cached client automatically,
    except a 403 whose body names a missing entitlement (``PROVIDER_NOT_ENTITLED``).
    """

    native_intervals = frozenset({"1m", "5m", "10m", "15m", "30m", "1d", "1w"})

    price_sec_types = frozenset({"stock", "etf", "index", "future"})
    price_history_sec_types = frozenset({"stock", "etf", "index"})
    option_underlying_sec_types = frozenset({"stock", "etf", "index"})

    _INTERVAL_METHODS: dict[str, str] = {
        "1m": "get_price_history_every_minute",
        "5m": "get_price_history_every_five_minutes",
        "10m": "get_price_history_every_ten_minutes",
        "15m": "get_price_history_every_fifteen_minutes",
        "30m": "get_price_history_every_thirty_minutes",
        "1d": "get_price_history_every_day",
        "1w": "get_price_history_every_week",
    }

    def __init__(self) -> None:
        self._client: Any = None
        self._paused = False
        self._temp_token_path: str | None = None
        self._token_watcher_task: asyncio.Task[None] | None = None
        self._client_lock = asyncio.Lock()
        self.timeout_seconds = settings.SCHWAB_TIMEOUT_SECONDS
        self.rate_limit_per_sec = settings.SCHWAB_RATE_LIMIT_PER_SEC
        self.rate_limit_per_min = settings.SCHWAB_RATE_LIMIT_PER_MIN
        self.rate_limit_max_wait = settings.SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS
        self.token_source: str = settings.SCHWAB_TOKEN_SOURCE
        self.token_service_url: str = settings.SCHWAB_TOKEN_SERVICE_URL
        self._remote: RemoteTokenSession | None = None
        self._close_tasks: set[asyncio.Task[None]] = set()
        self._pause_reason: str | None = None
        self._pacer = RequestPacer(
            self.rate_limit_per_sec, self.rate_limit_per_min, self.rate_limit_max_wait
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_client_lock(self) -> asyncio.Lock:
        return self._client_lock

    def configure(self, config: Any) -> None:
        super().configure(config)
        self.timeout_seconds = config.timeout_seconds
        self.rate_limit_per_sec = config.rate_limit_per_sec
        connection = getattr(config, "connection_config", None) or {}
        self.rate_limit_per_min = connection.get(
            "rate_limit_per_min", settings.SCHWAB_RATE_LIMIT_PER_MIN
        )
        self.rate_limit_max_wait = float(
            connection.get(
                "rate_limit_max_wait_seconds",
                settings.SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS,
            )
        )
        previous = (self.token_source, self.token_service_url)
        self.token_source = connection.get(
            "token_source", settings.SCHWAB_TOKEN_SOURCE
        )
        self.token_service_url = (
            str(connection.get("token_service_url") or "").strip()
            or settings.SCHWAB_TOKEN_SERVICE_URL
        )
        if previous != (self.token_source, self.token_service_url):
            self._apply_token_config_change()
        # Update the limits in place: slots already booked stay booked, so a config
        # reload cannot open a burst above the limit.
        self._pacer.per_second = self.rate_limit_per_sec
        self._pacer.per_minute = self.rate_limit_per_min
        self._pacer.max_wait = self.rate_limit_max_wait

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def is_remote(self) -> bool:
        return self.token_source == "remote"

    def _discard_remote_session(self) -> None:
        session, self._remote = self._remote, None
        if session is None:
            return
        session.reset_rejection("token source configuration changed")
        try:
            task = asyncio.get_running_loop().create_task(session.aclose())
        except RuntimeError:  # no running loop: nothing is scheduled to clean up
            return
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)

    def reset_remote_state(self) -> None:
        """Token service credentials changed: drop the cached remote session.

        In local mode only the (unused) remote session is dropped; the local
        client and a local pause stay untouched.
        """
        self._discard_remote_session()
        if self.is_remote:
            self._client = None
            if self._pause_reason == "reauth_required_remote":
                self._paused = False
                self._pause_reason = None

    def _apply_token_config_change(self) -> None:
        """Token source or service URL changed: start from a clean state.

        Any pause (local or remote) belongs to the previous source and is cleared.
        """
        self._discard_remote_session()
        # Whatever the previous source left behind: watcher, temp token file, client.
        if self._token_watcher_task is not None:
            self._token_watcher_task.cancel()
            self._token_watcher_task = None
        self._cleanup_temp_token_file()
        old_client, self._client = self._client, None
        if old_client is not None:
            self._close_in_background(old_client)
        self._paused = False
        self._pause_reason = None

    def _close_in_background(self, client: Any) -> None:
        close = getattr(client, "close_async_session", None) or getattr(client, "close", None)
        if close is None:
            return

        async def _close() -> None:
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.debug("Closing the previous Schwab client failed", exc_info=True)

        try:
            task = asyncio.get_running_loop().create_task(_close())
        except RuntimeError:
            return
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)

    def _on_remote_reauth_required(self, session: RemoteTokenSession) -> None:
        if session is not self._remote:
            return  # a discarded session must not pause the provider
        # No webhook in remote mode: the token service alerts.
        self._paused = True
        self._pause_reason = "reauth_required_remote"
        self._client = None

    def _on_remote_recovered(self, session: RemoteTokenSession) -> None:
        if session is not self._remote:
            return
        self._paused = False
        self._pause_reason = None
        self._client = None

    async def _load_service_api_key(self) -> str | None:
        stored = await self._load_repository_credential("token_service_api_key")
        if stored:
            return stored
        fallback = settings.SCHWAB_TOKEN_SERVICE_API_KEY
        return fallback.get_secret_value() if fallback is not None else None

    def _remote_session(self) -> RemoteTokenSession:
        if self._remote is None:
            holder: list[RemoteTokenSession] = []
            session = RemoteTokenSession(
                url=self.token_service_url,
                app_id=settings.SCHWAB_TOKEN_SERVICE_APP_ID,
                timeout=settings.SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS,
                margin_seconds=settings.SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS,
                probe_seconds=settings.SCHWAB_TOKEN_SERVICE_PROBE_SECONDS,
                reject_cooldown_seconds=settings.SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS,
                api_key_loader=self._load_service_api_key,
                on_reauth_required=lambda: self._on_remote_reauth_required(holder[0]),
                on_recovered=lambda: self._on_remote_recovered(holder[0]),
            )
            holder.append(session)
            self._remote = session
        return self._remote

    def _cleanup_temp_token_file(self) -> None:
        if self._temp_token_path is None:
            return
        try:
            Path(self._temp_token_path).unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to remove Schwab temp token file", exc_info=True)
        finally:
            self._temp_token_path = None

    async def _load_repository_credential(self, credential_name: str) -> str | None:
        try:
            from app.admin.runtime import get_key_repository

            return await get_key_repository().get("schwab", credential_name)
        except RuntimeError:
            return None

    async def _resolve_callback_url(self) -> str:
        """Liest callback_url aus provider_config DB; fällt auf settings.SCHWAB_CALLBACK_URL zurück."""
        try:
            from app.admin.runtime import get_provider_config_repository

            repo = get_provider_config_repository()
            config = await asyncio.to_thread(repo._get_sync, "schwab")
            url = (config.connection_config or {}).get("callback_url")
            if url and isinstance(url, str) and url.strip():
                return str(url.strip())
        except RuntimeError:
            logger.debug(
                "Admin runtime not initialized while resolving Schwab callback URL"
            )
        except Exception:
            logger.warning(
                "Unexpected error while resolving Schwab callback URL",
                exc_info=True,
            )
        return settings.SCHWAB_CALLBACK_URL

    async def _resolve_force_refresh_token(self) -> bool:
        """Liest force_refresh_token aus provider_config DB; Standard ist True."""
        try:
            from app.admin.runtime import get_provider_config_repository

            repo = get_provider_config_repository()
            config = await asyncio.to_thread(repo._get_sync, "schwab")
            val = (config.connection_config or {}).get("force_refresh_token")
            if val is not None:
                return bool(val)
        except RuntimeError:
            logger.debug(
                "Admin runtime not initialized while resolving Schwab force_refresh_token"
            )
        except Exception:
            logger.warning(
                "Unexpected error while resolving Schwab force_refresh_token",
                exc_info=True,
            )
        return True

    async def _get_credentials(self) -> tuple[str, str]:
        key_value = await self._load_repository_credential("api_key")
        secret_value = await self._load_repository_credential("app_secret")
        if not key_value:
            raise ProviderConnectionError(
                "Schwab provider is not configured. Set schwab.api_key in admin credentials.",
                details={"credential": "schwab.api_key"},
            )
        if not secret_value:
            raise ProviderConnectionError(
                "Schwab provider is not configured. Set schwab.app_secret in admin credentials.",
                details={"credential": "schwab.app_secret"},
            )
        return key_value, secret_value

    async def _resolve_token_path(self) -> str:
        token_json = await self._load_repository_credential("token_json")
        if token_json is not None:
            try:
                creation = token_creation_time(token_json)
                if creation is not None:
                    days_remaining = token_days_remaining(creation)
                    if days_remaining <= 3:
                        logger.warning(
                            "Schwab token is near expiry",
                            extra={
                                "event": "schwab_token_expiry",
                                "days_remaining": days_remaining,
                            },
                        )
            except Exception:
                logger.warning(
                    "Failed to parse Schwab token_json while checking expiry",
                    exc_info=True,
                )

            self._cleanup_temp_token_file()
            fd, path = tempfile.mkstemp(suffix=".json")
            os.chmod(path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
                temp_file.write(token_json)
            self._temp_token_path = path
            return path

        raise ProviderConnectionError(
            "Schwab token not found. Re-authorize Schwab through the admin UI.",
            details={"hint": "Configure schwab.token_json in admin credentials."},
        )

    @staticmethod
    def _read_token_file(path: str) -> str:
        """Read the temp token file contents (runs in a worker thread)."""
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    async def _persist_token_if_changed(self) -> None:
        """Read the temp token file and persist to KeyRepository if it differs."""
        if self.is_remote:
            return
        if not hasattr(self, "_temp_token_path") or not self._temp_token_path:
            return
        try:
            if not os.path.exists(self._temp_token_path):
                return
            mtime = os.path.getmtime(self._temp_token_path)
            last_mtime = getattr(self, "_last_token_mtime", 0)
            if mtime > last_mtime:
                self._last_token_mtime = mtime
                new_token = await asyncio.to_thread(
                    self._read_token_file, self._temp_token_path
                )
                from app.admin.runtime import get_key_repository

                await get_key_repository().save("schwab", "token_json", new_token)
                logger.info("Schwab token update detected and persisted to DB.")
        except Exception as e:
            logger.error(f"Error persisting Schwab token: {e}")

    def _start_token_watcher(self) -> None:
        """Start a background task to watch for token refreshes."""
        if self.is_remote:
            return
        if self._token_watcher_task is not None and not self._token_watcher_task.done():
            return

        async def _watch() -> None:
            while not self._paused and self._client is not None:
                await asyncio.sleep(60)
                await self._persist_token_if_changed()

        self._token_watcher_task = asyncio.create_task(_watch())

    async def _get_client(self) -> Any:
        if self._paused:
            if self._pause_reason == "reauth_required_remote":
                raise ProviderConnectionError(
                    f"{REAUTH_MESSAGE}.", details={"reason": "reauth_required"}
                )
            raise ProviderConnectionError(
                "Schwab provider paused - re-authorization required"
            )
        if self.is_remote:
            return await self._remote_session().get_client()
        if self._client is not None:
            return self._client

        async with self._get_client_lock():
            if self._paused:
                raise ProviderConnectionError(
                    "Schwab provider paused - re-authorization required"
                )
            if self._client is not None:
                return self._client

            client_factory = easy_client
            if client_factory is None:
                raise ProviderConnectionError(
                    "schwab-py is not installed. Install dependencies and retry.",
                    details={"dependency": "schwab-py"},
                )

            key_value, secret_value = await self._get_credentials()
            token_path = await self._resolve_token_path()

            # Callback-URL aus provider_config DB lesen (fällt auf settings zurück)
            callback_url = await self._resolve_callback_url()

            # force_refresh_token aus provider_config DB lesen
            force_refresh = await self._resolve_force_refresh_token()

            def _create_client() -> Any:
                # easy_client() is a synchronous factory: reads the token file and
                # returns an async httpx client when asyncio=True. It does NOT perform
                # network I/O during construction, so asyncio.to_thread is safe here.
                client = client_factory(
                    api_key=key_value,
                    app_secret=secret_value,
                    callback_url=callback_url,
                    token_path=token_path,
                    asyncio=settings.SCHWAB_ASYNCIO,
                )
                if force_refresh:
                    update_fn = getattr(client, "update_tokens", None)
                    if update_fn is not None:
                        update_fn(force_refresh_token=True)
                return client

            try:
                self._client = await asyncio.to_thread(_create_client)
            except FileNotFoundError:
                self._cleanup_temp_token_file()
                raise ProviderConnectionError(
                    "Schwab token not found. Re-authorize Schwab through the admin UI.",
                    details={
                        "hint": "Configure schwab.token_json in admin credentials."
                    },
                )
            except Exception as exc:
                self._cleanup_temp_token_file()
                raise ProviderConnectionError(
                    "Failed to authenticate with Schwab. Re-authorize through the admin UI.",
                    details={"hint": f"Auth error: {type(exc).__name__}"},
                ) from exc

            # Persist immediately in case force_refresh updated the token
            await self._persist_token_if_changed()
            self._start_token_watcher()

        return self._client

    async def _check_rate_limit(self) -> None:
        """Wait for a request slot (bounded); reject as rate-limited when none is free.

        The wait happens inside the provider call, so it shows up in ``provider_ms``.
        """
        try:
            await self._pacer.acquire()
        except PacerExhausted as exc:
            PROVIDER_RATE_LIMITS.labels("schwab").inc()
            raise ProviderRateLimitedError(
                "schwab",
                details={
                    "reason": "rate limit exceeded",
                    "rate_limit_per_sec": self.rate_limit_per_sec,
                    "rate_limit_per_min": self.rate_limit_per_min,
                    "next_slot_seconds": round(exc.wait_needed, 3),
                },
            ) from exc

    def _period_to_start(self, period: str) -> datetime:
        now = datetime.now(UTC)
        mapping = {
            "1d": timedelta(days=1),
            "5d": timedelta(days=5),
            "1m": timedelta(days=30),
            "3m": timedelta(days=90),
            "6m": timedelta(days=180),
            "1y": timedelta(days=365),
            "2y": timedelta(days=730),
            "5y": timedelta(days=1825),
            "10y": timedelta(days=3650),
        }
        delta = mapping.get(period)
        if delta is None:
            raise DataValidationError(
                f"Unsupported period '{period}'.",
                details={"valid_periods": sorted(mapping.keys())},
            )
        return now - delta

    def _parse_ohlcv(
        self, data: dict[str, Any], symbol: str, source_instrument: str | None = None
    ) -> list[PriceBar]:
        candles = data.get("candles", []) if isinstance(data, dict) else []
        if not isinstance(candles, list):
            raise DataValidationError(
                "Invalid Schwab candles payload.",
                details={"symbol": symbol},
            )

        bars: list[PriceBar] = []
        for candle in candles:
            if not isinstance(candle, dict):
                continue

            try:
                ts_ms = candle["datetime"]
                ts = datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
                bars.append(
                    PriceBar(
                        symbol=symbol,
                        start=ts,
                        end=ts,
                        open=Decimal(str(candle["open"])),
                        high=Decimal(str(candle["high"])),
                        low=Decimal(str(candle["low"])),
                        close=Decimal(str(candle["close"])),
                        volume=int(candle.get("volume", 0)),
                        provider="schwab",
                        source_instrument=source_instrument,
                    )
                )
            except (KeyError, ValueError, TypeError) as exc:
                raise DataValidationError(
                    "Malformed candle in Schwab response.",
                    details={"symbol": symbol, "missing_field": str(exc)},
                ) from exc

        return bars

    def _parse_quote(
        self, symbol: str, data: dict[str, Any], native: str | None = None
    ) -> PriceQuote:
        key = native or symbol
        entry = data.get(key) or data.get(key.upper())
        if not entry and key.startswith("/"):
            # A root quote (/ES) is keyed by its active contract (/ESZ26).
            # Match provider metadata, never a prefix or the first returned item.
            matches = []
            for contract_key, candidate in data.items():
                if not isinstance(candidate, dict):
                    continue
                reference = candidate.get("reference") or {}
                if (
                    candidate.get("assetMainType") == "FUTURE"
                    and isinstance(reference, dict)
                    and reference.get("product") == key
                    and reference.get("futureIsActive") is True
                ):
                    matches.append((contract_key, candidate))
            if len(matches) == 1:
                native, entry = matches[0]
        if not entry:
            raise DataNotFoundError("Symbol", symbol)

        quote = entry.get("quote", {}) if isinstance(entry, dict) else {}
        last_price = quote.get("lastPrice")
        if last_price is None:
            raise DataNotFoundError("Quote", symbol)

        return PriceQuote(
            symbol=symbol,
            price=Decimal(str(last_price)),
            currency="USD",
            # `lastPrice` belongs to `tradeTime`. `quoteTime` is the time of bid/ask
            # and would make an old trade look fresh, so it is no fallback.
            timestamp=_epoch_ms(quote.get("tradeTime")),
            provider="schwab",
            bid=Decimal(str(quote["bidPrice"]))
            if quote.get("bidPrice") is not None
            else None,
            ask=Decimal(str(quote["askPrice"]))
            if quote.get("askPrice") is not None
            else None,
            volume=int(quote["totalVolume"])
            if quote.get("totalVolume") is not None
            else None,
            source_instrument=native if native and native != symbol else None,
        )

    def _parse_option_chain(
        self,
        symbol: str,
        data: dict[str, Any],
        expiry: date,
        min_strike: Decimal | None,
        max_strike: Decimal | None,
    ) -> list[OptionQuote]:
        options: list[OptionQuote] = []
        seen: dict[tuple[Any, ...], OptionQuote] = {}

        option_maps: tuple[tuple[Literal["call", "put"], str], ...] = (
            ("call", "callExpDateMap"),
            ("put", "putExpDateMap"),
        )

        for option_type, map_key in option_maps:
            exp_date_map = data.get(map_key)
            if not isinstance(exp_date_map, dict):
                continue

            for exp_date_key, strike_map in exp_date_map.items():
                try:
                    exp_date = date.fromisoformat(str(exp_date_key).split(":", 1)[0])
                except ValueError:
                    continue

                if exp_date != expiry:
                    continue
                if not isinstance(strike_map, dict):
                    continue

                for contracts in strike_map.values():
                    if not isinstance(contracts, list) or not contracts:
                        continue
                    for contract in contracts:
                        if not isinstance(contract, dict):
                            continue

                        strike_raw = contract.get("strikePrice")
                        if strike_raw is None:
                            continue

                        strike = Decimal(str(strike_raw))
                        if min_strike is not None and strike < min_strike:
                            continue
                        if max_strike is not None and strike > max_strike:
                            continue

                        last = contract.get("last")
                        mark = contract.get("mark")
                        price_raw = last or mark
                        if price_raw is None:
                            continue

                        raw_symbol = contract.get("symbol")
                        norm_symbol = (
                            normalized_option_symbol(raw_symbol)
                            if isinstance(raw_symbol, str)
                            else ""
                        )
                        symbol_value = str(
                            raw_symbol or contract.get("description") or ""
                        )
                        root = _option_root(contract)
                        identity = (
                            ("symbol", norm_symbol)
                            if norm_symbol
                            else ("contract", root, option_type, expiry, strike)
                        )
                        item = OptionQuote(
                            symbol=symbol_value,
                            underlying_symbol=symbol,
                            strike=strike,
                            expiry=expiry,
                            type=option_type,
                            price=Decimal(str(price_raw)),
                            bid=Decimal(str(contract["bid"]))
                            if contract.get("bid") is not None
                            else None,
                            ask=Decimal(str(contract["ask"]))
                            if contract.get("ask") is not None
                            else None,
                            volume=int(contract["totalVolume"])
                            if contract.get("totalVolume") is not None
                            else None,
                            open_interest=int(contract["openInterest"])
                            if contract.get("openInterest") is not None
                            else None,
                            implied_volatility=_option_iv_fraction(contract.get("volatility")),
                            delta=contract.get("delta"),
                            gamma=contract.get("gamma"),
                            theta=contract.get("theta"),
                            vega=contract.get("vega"),
                            provider="schwab",
                            option_root=root,
                        )
                        if previous := seen.get(identity):
                            if (previous.price, previous.bid, previous.ask) != (
                                item.price, item.bid, item.ask
                            ):
                                logger.warning(
                                    "schwab_option_duplicate symbol=%s root=%s strike=%s",
                                    item.symbol, root, strike,
                                    extra={"event": "schwab_option_duplicate"},
                                )
                            else:
                                logger.debug("Duplicate Schwab option contract: %s", item.symbol)
                            continue
                        seen[identity] = item
                        options.append(item)

        return sorted(
            options, key=lambda item: (item.type, item.strike, item.option_root or "", item.symbol)
        )

    def _mark_paused(self) -> bool:
        was_initialized = self._client is not None
        if was_initialized:
            self._paused = True
        self._client = None
        return was_initialized

    @staticmethod
    def _entitlement_error(
        response: Any, root: str, sec_type: str, instrument: str
    ) -> ProviderNotEntitledError | None:
        """A 403 whose body names a missing entitlement, never a token failure."""
        if getattr(response, "status_code", None) != _HTTP_FORBIDDEN:
            return None
        body = getattr(response, "text", None)
        if not _is_entitlement_body(body if isinstance(body, str) else None):
            return None
        return not_entitled(
            "schwab", root, sec_type, instrument=instrument, message=body
        )

    async def _handle_error_status(
        self,
        status_code: int,
        symbol: str,
        context: str,
        entitlement: ProviderNotEntitledError | None = None,
    ) -> None:
        """Map Schwab HTTP error codes to appropriate AppError types."""
        if entitlement is not None:
            raise entitlement
        if status_code == _HTTP_RATE_LIMITED:
            PROVIDER_RATE_LIMITS.labels("schwab").inc()
            raise ProviderRateLimitedError(
                "schwab", details={"status_code": status_code}
            )
        if status_code in (_HTTP_UNAUTHORIZED, _HTTP_FORBIDDEN) and self.is_remote:
            # The forced refresh and one retry already happened for a 401. Never
            # pause or alert here: the token service owns the login.
            raise self._remote_session().rejected_error(status_code)
        if status_code in (_HTTP_UNAUTHORIZED, _HTTP_FORBIDDEN):
            was_initialized = self._mark_paused()
            if was_initialized:
                await self._fire_webhook(
                    "Schwab token expired - re-authorization required via MDH Admin UI"
                )
            raise ProviderConnectionError(
                "Schwab token has expired or is invalid. Re-authorize through the admin UI.",
                details={"hint": "Token rotation required every 7 days."},
            )
        raise ProviderError(
            f"Schwab {context} request failed for {symbol}.",
            details={"status_code": status_code},
        )

    async def _fire_webhook(self, message: str) -> None:
        if self.is_remote:
            return
        webhook_url = await self._load_repository_credential("alert_webhook_url")
        if not webhook_url:
            return
        try:
            validate_webhook_url(webhook_url)
        except ValueError:
            logger.warning("Skipping Schwab webhook with unsafe URL")
            return

        try:
            from app.admin.runtime import get_provider_config_repository

            repo = get_provider_config_repository()
            config = await repo.get("schwab")
            webhook_format = (
                config.connection_config.get("alert_webhook_format", "slack")
                if config.connection_config
                else "slack"
            )
        except RuntimeError:
            logger.debug(
                "Admin runtime not initialized while resolving Schwab webhook format"
            )
            webhook_format = settings.SCHWAB_ALERT_WEBHOOK_FORMAT
        except Exception:
            logger.warning(
                "Unexpected error while resolving Schwab webhook format",
                exc_info=True,
            )
            webhook_format = settings.SCHWAB_ALERT_WEBHOOK_FORMAT

        if webhook_format == "discord":
            payload = {"content": message}
        elif webhook_format == "slack":
            payload = {"text": message}
        else:
            payload = {"message": message}

        try:
            import httpx

            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                response = await client.post(webhook_url, json=payload)
                response.raise_for_status()
        except Exception:
            logger.warning("Failed to send Schwab token-expiry webhook", exc_info=True)

    def _map_schwab_option_http_error(
        self,
        status_code: int,
        symbol: str,
        context: str,
        entitlement: ProviderNotEntitledError | None = None,
    ) -> None:
        if entitlement is not None:
            raise entitlement
        if status_code == _HTTP_UNAUTHORIZED:
            raise ProviderConnectionError(
                f"Schwab {context} request unauthorized for {symbol}.",
                details={"status_code": status_code},
            )
        if status_code == _HTTP_FORBIDDEN:
            raise ProviderConnectionError(
                f"Schwab {context} request forbidden for {symbol}.",
                details={"status_code": status_code},
            )
        if status_code == _HTTP_RATE_LIMITED:
            PROVIDER_RATE_LIMITS.labels("schwab").inc()
            raise ProviderRateLimitedError(
                "schwab", details={"status_code": status_code}
            )
        raise ProviderError(
            f"Schwab {context} request failed for {symbol}.",
            details={"status_code": status_code},
        )

    @staticmethod
    def _parse_occ_symbol(
        option_id: str,
    ) -> tuple[str, date, Literal["call", "put"], Decimal]:
        match = _OCC_OPTION_SYMBOL_RE.match(option_id)
        if not match:
            raise AppError(
                f"Invalid option symbol: {option_id}",
                "INVALID_PROVIDER",
                details={"status_code": 400},
            )

        underlying = str(match.group(1))
        expiry = datetime.strptime(str(match.group(2)), "%y%m%d").date()
        right: Literal["call", "put"] = "call" if match.group(3) == "C" else "put"
        strike = Decimal(str(match.group(4))) / Decimal(1000)
        return underlying, expiry, right, strike

    def unpause(self) -> None:
        self._paused = False
        self._pause_reason = None
        self._client = None
        if self._remote is not None:
            self._remote.drop_token()
        self._cleanup_temp_token_file()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def test_connection(self) -> dict[str, Any]:
        """Validate Schwab OAuth token with a lightweight Market Data request."""
        try:
            await self._check_rate_limit()
            client = await self._get_client()
            UPSTREAM_REQUESTS.labels("schwab").inc()
            response = await asyncio.wait_for(
                client.get_quotes([_CONNECTION_TEST_SYMBOL]),
                timeout=self.timeout_seconds,
            )

            if response.status_code == _HTTP_OK:
                return {
                    "status_code": 200,
                    "success": True,
                    "message": "Schwab OAuth token valid",
                    "details": {"endpoint": "get_quotes"},
                }

            if response.status_code in (_HTTP_UNAUTHORIZED, _HTTP_FORBIDDEN):
                if self.is_remote:
                    # The token service delivered a token; Schwab refused the call.
                    return {
                        "status_code": 401,
                        "success": False,
                        "message": _remote_schwab_rejected_message(
                            response.status_code
                        ),
                        "details": {
                            "status_code": response.status_code,
                            "source": "schwab",
                            "app_id": self._remote_session().app_id,
                            "endpoint": "get_quotes",
                        },
                    }
                self._mark_paused()
                return {
                    "status_code": 401,
                    "success": False,
                    "message": "Schwab OAuth token expired or invalid",
                    "details": {"status_code": response.status_code},
                }

            return {
                "status_code": 503,
                "success": False,
                "message": "Schwab service unavailable",
                "details": {"status_code": response.status_code},
            }
        except TimeoutError:
            return {
                "status_code": 503,
                "success": False,
                "message": "Schwab service unavailable",
                "details": {
                    "reason": "timeout",
                    "timeout_seconds": self.timeout_seconds,
                },
            }
        except Exception as exc:
            error_message = str(exc)
            lowered = error_message.lower()
            reason = (
                exc.details.get("reason")
                if self.is_remote and isinstance(exc, ProviderConnectionError)
                else None
            )
            if reason is not None:
                # Remote mode: a structured cause beats the substring heuristic.
                auth_failure = reason in _REMOTE_AUTH_REASONS
                details: dict[str, Any] = {"error": error_message, "reason": reason}
                if reason == "schwab_rejected":
                    # Token came from the service, Schwab refused it even after a refresh.
                    message = _remote_schwab_rejected_message(_HTTP_UNAUTHORIZED)
                    details.update(
                        {
                            "status_code": _HTTP_UNAUTHORIZED,
                            "source": "schwab",
                            "app_id": self._remote_session().app_id,
                            "endpoint": "get_quotes",
                        }
                    )
                elif auth_failure:
                    message = f"Token service: {error_message}"
                    details["source"] = "token_service"
                else:
                    message = "Schwab service unavailable"
                return {
                    "status_code": 401 if auth_failure else 503,
                    "success": False,
                    "message": message,
                    "details": details,
                }
            if any(
                token in lowered
                for token in ("token", "unauthor", "forbidden", "expired", "invalid")
            ):
                return {
                    "status_code": 401,
                    "success": False,
                    "message": "Schwab OAuth token expired or invalid",
                    "details": {"error": error_message},
                }
            return {
                "status_code": 503,
                "success": False,
                "message": "Schwab service unavailable",
                "details": {"error": error_message},
            }

    async def get_historical_prices(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        extended_hours: bool = False,
        sec_type: str = "stock",
    ) -> list[PriceBar]:
        native = _native_symbol(symbol, sec_type)
        source_instrument = native if native != symbol else None
        await self._check_rate_limit()
        client = await self._get_client()

        method_name = self._INTERVAL_METHODS.get(interval)
        if method_name is None:
            raise DataValidationError(
                f"Unsupported interval '{interval}'.",
                details={"valid_intervals": sorted(self._INTERVAL_METHODS.keys())},
            )

        method = getattr(client, method_name, None)
        if method is None:
            raise ProviderConnectionError(
                "Schwab client does not expose required history method.",
                details={"method": method_name},
            )

        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)

        try:
            UPSTREAM_REQUESTS.labels("schwab").inc()
            response = await asyncio.wait_for(
                method(
                    symbol=native,
                    start_datetime=start,
                    end_datetime=end,
                    need_extended_hours_data=extended_hours,
                ),
                timeout=self.timeout_seconds,
            )
        except TimeoutError:
            raise ProviderTimeoutError(
                "schwab",
                details={
                    "reason": "request timeout",
                    "timeout_seconds": self.timeout_seconds,
                },
            )

        if response.status_code != _HTTP_OK:
            await self._handle_error_status(
                response.status_code,
                symbol,
                "historical price",
                self._entitlement_error(response, symbol, sec_type, native),
            )

        bars = self._parse_ohlcv(response.json(), symbol, source_instrument)
        if not bars:
            raise DataNotFoundError("Historical data", symbol)

        return bars

    async def get_last_price(
        self,
        symbol: str,
        market_data_type: int | None = None,
        sec_type: str = "stock",
    ) -> PriceQuote:
        native = _native_symbol(symbol, sec_type)
        await self._check_rate_limit()
        client = await self._get_client()

        try:
            UPSTREAM_REQUESTS.labels("schwab").inc()
            response = await asyncio.wait_for(
                client.get_quotes([native]),
                timeout=self.timeout_seconds,
            )
        except TimeoutError:
            raise ProviderTimeoutError(
                "schwab",
                details={
                    "reason": "request timeout",
                    "timeout_seconds": self.timeout_seconds,
                },
            )

        if response.status_code != _HTTP_OK:
            await self._handle_error_status(
                response.status_code,
                symbol,
                "quote",
                self._entitlement_error(response, symbol, sec_type, native),
            )

        return self._parse_quote(symbol, response.json(), native)

    async def get_option_chain(
        self,
        symbol: str,
        expiry: date,
        min_strike: Decimal | None = None,
        max_strike: Decimal | None = None,
        right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None,
        sec_type: str = "stock",
    ) -> OptionChain:
        del (
            market_data_type
        )  # Schwab options endpoint does not expose data-type selection.

        native = _native_symbol(symbol, sec_type)
        await self._check_rate_limit()
        client = await self._get_client()

        contract_type = self._contract_type(client, right)

        try:
            UPSTREAM_REQUESTS.labels("schwab").inc()
            response = await asyncio.wait_for(
                client.get_option_chain(
                    native,
                    contract_type=contract_type,
                    from_date=expiry,
                    to_date=expiry,
                ),
                timeout=self.timeout_seconds,
            )
        except TimeoutError:
            raise ProviderTimeoutError(
                "schwab",
                details={
                    "reason": "request timeout",
                    "timeout_seconds": self.timeout_seconds,
                },
            )

        if response.status_code != _HTTP_OK:
            self._map_schwab_option_http_error(
                response.status_code,
                symbol,
                "option chain",
                self._entitlement_error(response, symbol, sec_type, native),
            )

        options = self._parse_option_chain(
            symbol, response.json(), expiry, min_strike, max_strike
        )
        if right is not None:
            options = [option for option in options if option.type == right]
        return OptionChain(
            underlying_symbol=symbol, expiry=expiry, options=options, provider="schwab"
        )

    @staticmethod
    def _contract_type(client: Any, right: Literal["call", "put"] | None) -> Any:
        """schwab-py's enum when the client exposes it, else the raw API value."""
        # Instance lookup: a wrapper client forwards ``Options`` per instance. Only a
        # real Enum counts, so a plain Mock keeps the string fallback.
        options_ns = getattr(client, "Options", None)
        enum = getattr(options_ns, "ContractType", None) if options_ns is not None else None
        if not (isinstance(enum, type) and issubclass(enum, Enum)):
            return {None: "ALL", "call": "CALL", "put": "PUT"}[right]
        name = {None: "ALL", "call": "CALL", "put": "PUT"}[right]
        return enum[name]

    async def get_option_expirations(
        self, symbol: str, start: date, end: date, *, sec_type: str = "stock"
    ) -> list[ExpirationInfo]:
        """Every listed (date, root) in the window; series only from verified hints."""
        native = _native_symbol(symbol, sec_type)
        await self._check_rate_limit()
        client = await self._get_client()
        try:
            UPSTREAM_REQUESTS.labels("schwab").inc()
            response = await asyncio.wait_for(
                client.get_option_expiration_chain(native), timeout=self.timeout_seconds
            )
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderTimeoutError("schwab", details={
                "reason": "request timeout", "timeout_seconds": self.timeout_seconds,
            })
        if response.status_code != _HTTP_OK:
            self._map_schwab_option_http_error(
                response.status_code, symbol, "option expiration",
                self._entitlement_error(response, symbol, sec_type, native),
            )
        data = response.json()
        items = data.get("expirationList") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ProviderError("Schwab expiration chain lacks an expiration list")
        standard_root = native.lstrip("$").upper()
        entries: dict[tuple[date, str], ExpirationInfo] = {}
        for item in items:
            if not isinstance(item, dict):
                raise ProviderError("Schwab expiration chain returned an invalid entry")
            try:
                expiry = date.fromisoformat(str(item.get("expirationDate"))[:10])
            except ValueError as exc:
                raise ProviderError("Schwab expiration chain returned an invalid date") from exc
            if not start <= expiry <= end:
                continue
            raw_roots = item.get("optionRoots")
            if not isinstance(raw_roots, str):
                raise ProviderError(
                    "Schwab expiration lacks option roots",
                    details={"expiry": expiry.isoformat()},
                )
            roots = [
                root.strip().upper()
                for root in raw_roots.split(",") if root.strip()
            ]
            if not roots:
                # Without roots, SPX/SPXW-style series could not be kept apart.
                raise ProviderError(
                    "Schwab expiration lacks option roots",
                    details={"expiry": expiry.isoformat()},
                )
            for root in roots:
                entries[expiry, root] = ExpirationInfo(
                    expiry=expiry, option_root=root,
                    expiration_type=_schwab_series(item.get("expirationType"), root, standard_root),
                )
        return [entries[key] for key in sorted(entries)]

    async def get_option_chains(
        self, symbol: str, start: date, end: date, min_strike: Decimal,
        max_strike: Decimal, right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None, *, sec_type: str = "stock",
        expirations: list[ExpirationInfo] | None = None,
    ) -> list[ExpiryResult]:
        """Sequential native date chunks; a failed chunk is bisected once."""
        del market_data_type  # Schwab options endpoint does not expose data-type selection.
        listing = expirations
        if listing is None:
            listing = await self.get_option_expirations(symbol, start, end, sec_type=sec_type)
        if len(listing) > settings.OPTION_RANGE_MAX_EXPIRATIONS:
            raise DataValidationError("Too many option expiry/root entries", {
                "expirations": len(listing), "limit": settings.OPTION_RANGE_MAX_EXPIRATIONS,
            })
        if not listing:
            return []
        native = _native_symbol(symbol, sec_type)
        dates = sorted({info.expiry for info in listing})
        found: dict[tuple[date, str | None], ExpiryResult] = {}
        selected = 0
        for window in _chunks(dates[0], dates[-1], settings.SCHWAB_OPTION_RANGE_CHUNK_DAYS):
            infos = [info for info in listing if window[0] <= info.expiry <= window[1]]
            if not infos:
                continue
            for result in await self._range_chunk(
                symbol, native, sec_type, window, infos, min_strike, max_strike, right,
                bisect=True,
            ):
                found[result.info.expiry, result.info.option_root] = result
                selected += len(result.chain.options) if result.chain else 0
            # Stop paging as soon as the budget is exceeded; never truncate silently.
            if selected > settings.OPTION_RANGE_MAX_CONTRACTS:
                raise DataValidationError("Too many selected option contracts", {
                    "contracts": selected, "limit": settings.OPTION_RANGE_MAX_CONTRACTS,
                })
        return [
            found[info.expiry, info.option_root]
            for info in sorted(listing, key=lambda item: (item.expiry, item.option_root or ""))
        ]

    async def _range_chunk(
        self, symbol: str, native: str, sec_type: str, window: tuple[date, date],
        infos: list[ExpirationInfo], min_strike: Decimal, max_strike: Decimal,
        right: Literal["call", "put"] | None, *, bisect: bool,
    ) -> list[ExpiryResult]:
        data = await self._range_request(symbol, native, sec_type, window, right)
        if not isinstance(data, AppError):
            return self._range_results(symbol, data, infos, min_strike, max_strike, right)
        dates = sorted({info.expiry for info in infos})
        if not bisect or len(dates) < 2:
            return [ExpiryResult(info, error=data) for info in infos]
        middle = dates[(len(dates) - 1) // 2]
        halves = (
            ((window[0], middle), [info for info in infos if info.expiry <= middle]),
            ((middle + timedelta(days=1), window[1]),
             [info for info in infos if info.expiry > middle]),
        )
        results: list[ExpiryResult] = []
        for half, members in halves:
            results.extend(await self._range_chunk(
                symbol, native, sec_type, half, members, min_strike, max_strike, right,
                bisect=False,
            ))
        return results

    async def _range_request(
        self, symbol: str, native: str, sec_type: str, window: tuple[date, date],
        right: Literal["call", "put"] | None,
    ) -> dict[str, Any] | AppError:
        """Request-level failures raise; chunk-level ones are returned for bisection."""
        await self._check_rate_limit()
        client = await self._get_client()
        try:
            UPSTREAM_REQUESTS.labels("schwab").inc()
            response = await asyncio.wait_for(
                client.get_option_chain(
                    native, contract_type=self._contract_type(client, right),
                    from_date=window[0], to_date=window[1],
                ),
                timeout=self.timeout_seconds,
            )
        except (TimeoutError, httpx.TimeoutException):
            return ProviderTimeoutError("schwab", details={
                "reason": "request timeout", "timeout_seconds": self.timeout_seconds,
            })
        if response.status_code >= 500:  # Schwab reports oversized chains as 502.
            return ProviderError(
                "Schwab option chain range request failed",
                details={"status_code": response.status_code},
            )
        if response.status_code != _HTTP_OK:
            self._map_schwab_option_http_error(
                response.status_code, symbol, "option chain",
                self._entitlement_error(response, symbol, sec_type, native),
            )
        data = response.json()
        if not isinstance(data, dict) or data.get("status") == "FAILED":
            return ProviderError("Schwab option chain range returned no chain")
        return data

    def _range_results(
        self, symbol: str, data: dict[str, Any], infos: list[ExpirationInfo],
        min_strike: Decimal, max_strike: Decimal, right: Literal["call", "put"] | None,
    ) -> list[ExpiryResult]:
        """Split one chunk by listed (date, root); an omitted listed root is a failure."""
        maps = {None: ("callExpDateMap", "putExpDateMap"),
                "call": ("callExpDateMap",), "put": ("putExpDateMap",)}[right]
        present: dict[date, set[str | None]] = {}
        for map_key in maps:
            exp_map = data.get(map_key)
            for key, strikes in (exp_map.items() if isinstance(exp_map, dict) else ()):
                try:
                    expiry = date.fromisoformat(str(key).split(":", 1)[0])
                except ValueError:
                    continue
                roots = present.setdefault(expiry, set())
                for contracts in (strikes.values() if isinstance(strikes, dict) else ()):
                    for contract in contracts if isinstance(contracts, list) else ():
                        if isinstance(contract, dict):
                            roots.add(_option_root(contract))
        parsed: dict[date, list[OptionQuote]] = {}
        results: list[ExpiryResult] = []
        for info in infos:
            if info.option_root not in present.get(info.expiry, set()):
                results.append(ExpiryResult(info, error=ProviderError(
                    "Schwab option chain omitted a listed expiry/root",
                    details={"expiry": info.expiry.isoformat(), "option_root": info.option_root},
                )))
                continue
            if info.expiry not in parsed:
                parsed[info.expiry] = self._parse_option_chain(
                    symbol, data, info.expiry, min_strike, max_strike
                )
            options = [
                option for option in parsed[info.expiry]
                if option.option_root == info.option_root
                and (right is None or option.type == right)
            ]
            results.append(ExpiryResult(info, chain=OptionChain(
                underlying_symbol=symbol, expiry=info.expiry, options=options,
                provider="schwab",
            )))
        return results

    async def get_option_quote(
        self,
        symbol: str,
        option_id: str,
        market_data_type: int | None = None,
        sec_type: str = "stock",
    ) -> OptionQuote:
        del (
            market_data_type
        )  # Schwab options endpoint does not expose data-type selection.

        await self._check_rate_limit()
        client = await self._get_client()
        try:
            UPSTREAM_REQUESTS.labels("schwab").inc()
            response = await asyncio.wait_for(
                client.get_quotes([option_id]),
                timeout=self.timeout_seconds,
            )
        except TimeoutError:
            raise ProviderTimeoutError(
                "schwab",
                details={
                    "reason": "request timeout",
                    "timeout_seconds": self.timeout_seconds,
                },
            )

        if response.status_code != _HTTP_OK:
            self._map_schwab_option_http_error(
                response.status_code,
                symbol,
                "option quote",
                self._entitlement_error(response, symbol, sec_type, option_id),
            )

        payload = response.json()
        entry = payload.get(option_id)
        if entry is None:
            raise DataNotFoundError("OptionContract", option_id)

        quote = entry.get("quote", entry) if isinstance(entry, dict) else {}
        if not isinstance(quote, dict):
            raise DataNotFoundError("OptionContract", option_id)

        delta = quote.get("delta")
        gamma = quote.get("gamma")
        theta = quote.get("theta")
        vega = quote.get("vega")

        if all(greek is None for greek in (delta, gamma, theta, vega)):
            parsed_underlying, parsed_expiry, parsed_right, parsed_strike = (
                self._parse_occ_symbol(option_id)
            )
            chain = await self.get_option_chain(
                symbol=symbol or parsed_underlying,
                expiry=parsed_expiry,
                min_strike=parsed_strike,
                max_strike=parsed_strike,
                right=parsed_right,
                sec_type=sec_type,
            )
            matches = [
                opt
                for opt in chain.options
                if normalized_option_symbol(opt.symbol) == normalized_option_symbol(option_id)
            ]
            if not matches:
                raise DataNotFoundError("OptionContract", option_id)
            return matches[0]

        parsed_underlying, parsed_expiry, parsed_right, parsed_strike = (
            self._parse_occ_symbol(option_id)
        )
        last = quote.get("lastPrice", quote.get("last"))
        mark = quote.get("mark")
        price_raw = last or mark
        if price_raw is None:
            raise DataNotFoundError("OptionQuote", option_id)

        return OptionQuote(
            symbol=option_id,
            underlying_symbol=symbol or parsed_underlying,
            strike=Decimal(str(quote.get("strikePrice", parsed_strike))),
            expiry=parsed_expiry,
            type=parsed_right,
            price=Decimal(str(price_raw)),
            bid=Decimal(str(quote["bidPrice"]))
            if quote.get("bidPrice") is not None
            else None,
            ask=Decimal(str(quote["askPrice"]))
            if quote.get("askPrice") is not None
            else None,
            volume=int(quote["totalVolume"])
            if quote.get("totalVolume") is not None
            else None,
            open_interest=int(quote["openInterest"])
            if quote.get("openInterest") is not None
            else None,
            implied_volatility=_option_iv_fraction(quote.get("volatility")),
            delta=delta,
            gamma=gamma,
            theta=theta,
            vega=vega,
            provider="schwab",
            option_root=option_root(
                next(
                    (
                        candidate.strip()
                        for candidate in (
                            quote.get("optionRoot"),
                            entry.get("optionRoot"),
                            entry["reference"].get("optionRoot")
                            if isinstance(entry.get("reference"), dict)
                            else None,
                        )
                        if isinstance(candidate, str) and candidate.strip()
                    ),
                    None,
                ),
                option_id,
            ),
        )

    async def close(self) -> None:
        """Gracefully close the underlying schwab-py HTTP session."""
        remote, self._remote = self._remote, None
        if remote is not None:
            await remote.aclose()
            self._client = None
        if self._close_tasks:
            await asyncio.gather(*self._close_tasks, return_exceptions=True)
        if self._token_watcher_task is not None:
            self._token_watcher_task.cancel()
            try:
                await self._token_watcher_task
            except asyncio.CancelledError:
                pass
            self._token_watcher_task = None

        async with self._get_client_lock():
            try:
                if self._client is None:
                    return
                close_method = getattr(self._client, "close", None)
                if close_method is None:
                    return
                maybe_coro = close_method()
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro
            finally:
                self._client = None
                self._cleanup_temp_token_file()
