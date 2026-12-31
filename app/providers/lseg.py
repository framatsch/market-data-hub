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

import asyncio
import io
import logging
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar, cast

import pandas as pd

from app.config import settings
from app.models.company import CompanyProfile, CompanySummary
from app.models.price import PriceBar, PriceQuote
from app.models.volatility import (
    ImpliedVolatilityTenor,
    VolatilityHistory,
    VolatilityPoint,
    VolatilitySecType,
    VolatilitySnapshot,
    VolatilityTenorDays,
    combine_iv,
    quantize_iv,
    uniform_tenors,
)
from app.observability.metrics import UPSTREAM_REQUESTS
from app.providers.base import (
    BaseCompanyProvider,
    BasePriceProvider,
    BaseVolatilityProvider,
)
from app.providers.credentials import get_provider_credential_sync
from app.utils.errors import (
    AppError,
    DataNotFoundError,
    DataValidationError,
    ProviderConnectionError,
    ProviderError,
    ProviderNotEntitledError,
    not_entitled,
)
from app.utils.symbols import canonical_symbol

logger = logging.getLogger(__name__)
_REFINITIV_HTTPX_PROXY_PATCHED = False

# Lazy import refinitiv to avoid import errors if not installed
try:
    import refinitiv.data as rd
    from refinitiv.data.content import historical_pricing, search

    REFINITIV_AVAILABLE = True
except ImportError:
    REFINITIV_AVAILABLE = False
    logger.warning("refinitiv.data not available - LSEG provider will not work")

T = TypeVar("T")
IV_FIDS = [f"{tenor}D_A_IM_{side}" for tenor in (30, 60, 90) for side in ("C", "P")]
META_FIDS = ["TRADE_DATE", "DSPLY_NAME", "UNDERLYING", "INST_DESC", "GN_TXT16_5"]


# Provider error text that means "the account is not permitted", not "no data".
_PERMISSION_TOKENS = (
    "usernotpermission",
    "user has no permission",
    "user does not have permission",
    "insufficient scope",
)

# Canonical (CME Globex) futures roots that LSEG lists under another RIC root.
_FUTURES_ROOT_OVERRIDES = {
    "ZC": "C",
    "ZW": "W",
    "ZS": "S",
    "ZN": "TY",
    "ZB": "US",
}


COMPANY_SEARCH_FIELDS = (
    "RIC,TickerSymbol,CommonName,IssuerCommonName,ExchangeName,ExchangeCode,"
    "Currency,RCSTRBC2012Name,RCSTRBC2012Leaf,NumberOfEmployees"
)
US_PRIMARY_FILTER = "ExchangeCountry eq 'USA' and IsPrimaryRIC eq true"
# Some US lines (GOOG, BRK B) carry no primary RIC; take the active main-issue quote.
US_ACTIVE_ISSUE_FILTER = (
    "ExchangeCountry eq 'USA' and AssetState eq 'AC' and IsPrimaryIssueRIC eq true"
)
_SHARE_CLASS_SUFFIX = re.compile(r"^([A-Z0-9]+)[./-]([A-Z])$")


def _lseg_ticker_symbol(ticker: str) -> str:
    """LSEG's TickerSymbol writes share classes with a space: BRK.B -> 'BRK B'."""
    return _SHARE_CLASS_SUFFIX.sub(r"\1 \2", ticker.upper())


def _search_text(row: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _search_int(value: Any) -> int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if math.isfinite(number) and number >= 0 else None


def _trbc_sector_industry(row: dict[str, Any]) -> tuple[str | None, str | None]:
    """TRBC path is economic sector / business sector / group / industry / activity."""
    path = _search_text(row, "RCSTRBC2012Name")
    if not path:
        return None, _search_text(row, "RCSTRBC2012Leaf")
    levels = [part for part in path.split("\\") if part]
    industry = levels[3] if len(levels) >= 4 else levels[-1]
    return levels[0], industry


def _is_permission_error(error: BaseException) -> bool:
    message = str(error).lower()
    return any(token in message for token in _PERMISSION_TOKENS)


def _native_instrument(root: str, sec_type: str) -> str | None:
    """LSEG RIC for non-equity types: ``.SPX`` indices, ``ESc1`` front-month futures.

    Stocks and ETFs return None and go through the equity RIC search. Unknown
    roots pass through unchanged.
    """
    kind = sec_type.lower()
    if kind == "index":
        return f".{root}"
    if kind == "future":
        return f"{_FUTURES_ROOT_OVERRIDES.get(root, root)}c1"
    return None


def _volatility_instrument(
    symbol: str, sec_type: VolatilitySecType, ric: str | None = None
) -> str:
    """Resolve constant-maturity ATMIV records without an instrument search."""
    if sec_type not in {"stock", "etf", "index", "future"}:
        raise DataValidationError(f"Invalid volatility security type: {sec_type}")
    if ric is not None:
        return ric
    root = symbol.upper()
    return f"{root}ATMIV" if sec_type == "future" else f"{root}ATMIV.U"


def _equity_underlying_root(value: Any) -> str | None:
    """Ticker root of an equity underlying RIC: ``AAPL.O`` -> ``AAPL``, ``SPY`` -> ``SPY``."""
    text = _volatility_text(value)
    return text.split(".", 1)[0].upper() if text else None


def _percent_iv(value: Any) -> Decimal | None:
    try:
        return quantize_iv(Decimal(str(value)) / 100)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _bar_time(value: Any) -> datetime | None:
    """UTC time of a price bar from its index value; None when it has no time."""
    if not isinstance(value, (datetime, date)) or pd.isna(value):
        return None
    stamp = pd.Timestamp(value)
    stamp = stamp.tz_localize(UTC) if stamp.tzinfo is None else stamp.tz_convert(UTC)
    return cast(datetime, stamp.to_pydatetime())


def _volatility_text(value: Any) -> str | None:
    if value is None or pd.isna(value):
        return None
    return str(value).strip() or None


def _patch_refinitiv_httpx_proxy_handling() -> None:
    """Patch refinitiv-data proxy handling for httpx>=0.26.

    refinitiv-data 1.6.2 passes a proxies dict into httpx.Client(proxy=...),
    but httpx>=0.26 expects a single proxy URL for `proxy`.
    """
    global _REFINITIV_HTTPX_PROXY_PATCHED
    if _REFINITIV_HTTPX_PROXY_PATCHED or not REFINITIV_AVAILABLE:
        return

    try:
        from refinitiv.data._core.session import http_service
    except Exception:
        return

    original_sync = http_service.get_httpx_client
    original_async = http_service.get_httpx_client_async

    def _normalize_proxy(proxies: Any) -> Any:
        if not isinstance(proxies, dict):
            return proxies

        for key in ("https://", "http://", "all://", "https", "http", "all"):
            url = proxies.get(key)
            if url:
                return url

        return None

    def patched_get_httpx_client(proxies: Any, **kwargs: Any) -> Any:
        return original_sync(_normalize_proxy(proxies), **kwargs)

    def patched_get_httpx_client_async(proxies: Any, **kwargs: Any) -> Any:
        return original_async(_normalize_proxy(proxies), **kwargs)

    http_service.get_httpx_client = patched_get_httpx_client
    http_service.get_httpx_client_async = patched_get_httpx_client_async
    _REFINITIV_HTTPX_PROXY_PATCHED = True
    logger.info("Applied refinitiv-data proxy compatibility patch for httpx>=0.26")


class LSEGProvider(BaseCompanyProvider, BasePriceProvider, BaseVolatilityProvider):
    """Refinitiv (LSEG) prices, company data and underlying ATM IV.

    ⚠️  Options NOT supported - use IBKR provider instead.
    LSEG subscription lacks 'trapi.data.pricing.read' scope required for real-time Greeks.
    """

    native_intervals = frozenset({"1m", "5m", "30m", "1h", "1d", "1w"})

    # Index RICs (``.SPX``) and front-month continuation RICs (``ESc1``) are
    # documented LSEG instrument codes; entitlement is decided by LSEG at runtime.
    price_sec_types = frozenset({"stock", "etf", "index", "future"})
    price_history_sec_types = price_sec_types
    volatility_sec_types = frozenset({"stock", "etf", "index", "future"})
    volatility_history_sec_types = volatility_sec_types
    volatility_tenors = frozenset({30, 60, 90})

    def __init__(self) -> None:
        if not REFINITIV_AVAILABLE:
            raise ImportError("refinitiv.data package is required for LSEG provider")

        _patch_refinitiv_httpx_proxy_handling()

        # Session management
        self._session = None
        self._session_created_at: datetime | None = None
        self._session_ttl = timedelta(minutes=55)  # Refresh before 1h expiry
        # Serialises session creation (worker threads call _get_session concurrently)
        self._session_lock = threading.Lock()

        # RIC conversion cache (ticker -> RIC mapping)
        self._ric_cache: dict[str, tuple[str, datetime]] = {}
        self._ric_cache_ttl = timedelta(hours=24)

        # Quote caching for performance
        self._quote_cache: dict[str, tuple[PriceQuote, datetime]] = {}

        # Rate limiting — no maxlen: manual popleft manages window to avoid eviction races
        self._request_times: deque[float] = deque()

        logger.info("LSEGProvider initialized")

    # ========================================================================
    # Session Management
    # ========================================================================

    async def test_connection(self) -> dict[str, Any]:
        """Validate LSEG credentials by opening a Refinitiv session."""
        return await asyncio.to_thread(self._test_connection_sync)

    def _test_connection_sync(self) -> dict[str, Any]:
        try:
            self._get_session()

            return {
                "status_code": 200,
                "success": True,
                "message": "LSEG session active",
                "details": {
                    "session_created_at": self._session_created_at.isoformat()
                    if self._session_created_at
                    else None
                },
            }
        except Exception as exc:
            error_message = str(exc)
            lowered = error_message.lower()
            if any(
                token in lowered
                for token in (
                    "auth",
                    "unauthor",
                    "forbidden",
                    "invalid credential",
                    "signon",
                )
            ):
                return {
                    "status_code": 401,
                    "success": False,
                    "message": "LSEG authentication failed",
                    "details": {"error": error_message},
                }
            return {
                "status_code": 503,
                "success": False,
                "message": "LSEG service unavailable",
                "details": {"error": error_message},
            }

    def _session_needs_refresh(self) -> bool:
        """Return whether the current Refinitiv session must be (re)created."""
        now = datetime.now(UTC)

        if self._session is None or self._session_created_at is None:
            logger.debug("Session is None or not created yet, creating new session...")
            return True
        if not self._is_session_open(self._session):
            logger.info("Refinitiv session is not open, refreshing...")
            return True
        if not self._is_default_session_open():
            logger.info("Refinitiv default session is not open, refreshing...")
            return True
        if now - self._session_created_at > self._session_ttl:
            logger.info(f"Session TTL exceeded ({self._session_ttl}), refreshing...")
            return True

        age = (now - self._session_created_at).total_seconds()
        logger.debug(f"Session valid, age: {age:.1f}s")
        return False

    def _get_session(self) -> Any:
        """Get or create Refinitiv session with smart refresh.

        Session creation is serialised (double-checked): ``_open_session`` captures
        the process-global stdout/stderr, so concurrent creations must not overlap.
        """
        if self._session_needs_refresh():
            with self._session_lock:
                if self._session_needs_refresh():
                    self._create_session()

        if (
            self._session is None
            or not self._is_session_open(self._session)
            or not self._is_default_session_open()
        ):
            raise ProviderConnectionError(
                "LSEG session is not open after initialization"
            )

        return self._session

    def _is_default_session_open(self) -> bool:
        """Return whether Refinitiv's global default session is our open session."""
        try:
            default_session = rd.session.get_default()
        except Exception:
            if self._session is not None and self._is_session_open(self._session):
                rd.session.set_default(self._session)
                return True
            return False

        if default_session is not self._session:
            if self._session is not None and self._is_session_open(self._session):
                rd.session.set_default(self._session)
                return True
            return self._is_session_open(default_session)

        return self._is_session_open(default_session)

    def _is_session_open(self, session: Any) -> bool:
        """Return whether a Refinitiv session object is currently open."""
        for attr_name in ("is_open", "opened", "is_opened"):
            attr = getattr(session, attr_name, None)
            if callable(attr):
                return bool(attr())
            if attr is not None:
                return bool(attr)

        state = getattr(session, "state", None)
        if state is not None:
            state_value = getattr(state, "name", state)
            normalized_state = str(state_value).lower()
            if any(
                token in normalized_state for token in ("closed", "close", "pending")
            ):
                return False
            return any(token in normalized_state for token in ("opened", "open"))

        return True

    def _create_session(self) -> None:
        """Create new Refinitiv session."""
        try:
            logger.info("Creating new Refinitiv session...")

            # Workaround for httpx proxy issue in refinitiv.data v1.6.2
            # Clear proxy environment variables that cause TypeError in httpx
            import os

            for proxy_var in [
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "http_proxy",
                "https_proxy",
                "ALL_PROXY",
                "all_proxy",
            ]:
                if proxy_var in os.environ:
                    del os.environ[proxy_var]

            app_key = get_provider_credential_sync("lseg", "app_key")
            username = get_provider_credential_sync("lseg", "username")
            password = get_provider_credential_sync("lseg", "password")

            session = rd.session.platform.Definition(
                app_key=app_key,
                grant=rd.session.platform.GrantPassword(
                    username=username,
                    password=password,
                ),
                signon_control=True,
            ).get_session()

            logger.info("Session definition created, opening session...")
            open_output = self._open_session(session)
            if open_output:
                logger.warning("Refinitiv session open output: %s", open_output)
                self._raise_if_auth_error(open_output)

            if not self._is_session_open(session):
                raise ProviderConnectionError(
                    "LSEG session did not open successfully.",
                    details={
                        "error": open_output
                        or "Session open returned without an open session"
                    },
                )

            logger.info("Session opened, setting as default...")
            rd.session.set_default(session)

            self._session = session
            self._session_created_at = datetime.now(UTC)
            logger.info("✅ Refinitiv session created successfully")

            # refinitiv.data creates its own plain-text StreamHandler on rd.* loggers
            # (lazy, after session open). Patch them to use our JSON formatter.
            from app.logging_config import patch_refinitiv_loggers

            patch_refinitiv_loggers()

        except ProviderConnectionError:
            raise
        except Exception as e:
            logger.error(
                f"❌ Failed to create Refinitiv session: {type(e).__name__}: {e}"
            )
            self._raise_if_auth_error(str(e))
            raise ProviderConnectionError(
                "Could not authenticate with Refinitiv. Check LSEG credentials.",
                details={"hint": f"Auth error: {type(e).__name__}", "error": str(e)},
            )

    def _open_session(self, session: Any) -> str:
        """Open a Refinitiv session and return any output printed by the SDK."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                session.open()
        except Exception as exc:
            output = "\n".join(
                part.strip()
                for part in (stdout.getvalue(), stderr.getvalue(), str(exc))
                if part.strip()
            )
            self._raise_if_auth_error(output)
            raise
        return "\n".join(
            part.strip()
            for part in (stdout.getvalue(), stderr.getvalue())
            if part.strip()
        )

    def _raise_if_auth_error(self, error_text: str) -> None:
        """Surface LSEG auth failures with their real message."""
        lowered = error_text.lower()
        if "access_denied" in lowered or "invalid username or password" in lowered:
            raise ProviderConnectionError(
                "LSEG authentication failed: Invalid username or password.",
                details={"error": error_text},
            )

    # ========================================================================
    # RIC Conversion with Caching
    # ========================================================================

    def _ticker_to_ric(self, ticker: str) -> str:
        """Convert ticker to RIC with 24h caching.

        Strategy: Try to find the equity (stock/ETF) version, not futures/options.
        """
        # Check cache
        if ticker in self._ric_cache:
            ric, cached_at = self._ric_cache[ticker]
            if datetime.now(UTC) - cached_at < self._ric_cache_ttl:
                logger.debug(f"RIC cache hit for {ticker}: {ric}")
                return ric

        lseg_ticker = _lseg_ticker_symbol(ticker)
        # Try multiple search views/filters
        search_strategies = [
            # Strategy 0: US primary listing across all quote types. EQUITY_QUOTES has
            # no US ETF quotes, so without this SPY resolved to SPYm.BA (ARS).
            {
                "name": "US_PRIMARY_QUOTE",
                "view": search.Views.QUOTES,
                "filter": f"TickerSymbol eq '{lseg_ticker}' and {US_PRIMARY_FILTER}",
                "select": "RIC, TickerSymbol, ExchangeCode",
            },
            {
                "name": "US_ACTIVE_ISSUE_QUOTE",
                "view": search.Views.QUOTES,
                "filter": f"TickerSymbol eq '{lseg_ticker}' and {US_ACTIVE_ISSUE_FILTER}",
                "select": "RIC, TickerSymbol, ExchangeCode",
            },
            # Strategy 1: EQUITY_QUOTES with TickerSymbol filter (may return futures/options)
            {
                "name": "EQUITY_QUOTES_WITH_FILTER",
                "view": search.Views.EQUITY_QUOTES,
                "filter": f"TickerSymbol eq '{ticker}'",
                "select": "RIC, DisplayName, TickerSymbol, ExchCode",
            },
            # Strategy 2: EQUITY_INSTRUMENTS with TickerSymbol filter
            {
                "name": "EQUITY_INSTRUMENTS_WITH_FILTER",
                "view": search.Views.EQUITY_INSTRUMENTS,
                "filter": f"TickerSymbol eq '{ticker}'",
                "select": "RIC, TickerSymbol",
            },
        ]

        for search_attempt in range(2):
            # Ensure session exists immediately before Refinitiv content calls.
            self._get_session()

            # Cache miss - search API with fallback strategies
            logger.debug(f"RIC cache miss for {ticker}, searching...")
            self._throttle()

            for strategy in search_strategies:
                try:
                    logger.debug(f"Trying RIC search strategy: {strategy['name']}")

                    definition_params = {
                        "query": ticker,
                        "view": strategy["view"],
                        "select": strategy["select"],
                        "top": 10,  # Get more results to filter for non-futures/options
                    }

                    if strategy["filter"]:
                        definition_params["filter"] = strategy["filter"]

                    response = search.Definition(**definition_params).get_data()

                    if response.data.df is not None and not response.data.df.empty:
                        # Filter to prefer non-futures RICs (avoid 'c1', 'c2', etc. suffixes)
                        rics = response.data.df["RIC"].tolist()

                        # Prefer RICs without continuation/futures markers
                        for ric_val in rics:
                            ric_str = str(ric_val)
                            # Skip continuation contracts, options, and other derivatives
                            if not any(
                                x in ric_str.lower()
                                for x in [
                                    "c1",
                                    "c2",
                                    "c3",
                                    "c4",
                                    "p6.ba",
                                    "call",
                                    "put",
                                ]
                            ):
                                self._ric_cache[ticker] = (ric_str, datetime.now(UTC))
                                logger.info(
                                    f"Ticker {ticker} mapped to RIC {ric_str} (strategy: {strategy['name']})"
                                )
                                return ric_str

                        # If no clean RIC found, use first one anyway (fallback)
                        ric_str = str(rics[0])
                        self._ric_cache[ticker] = (ric_str, datetime.now(UTC))
                        logger.warning(
                            f"Ticker {ticker} mapped to RIC {ric_str} (no clean RIC, using first result)"
                        )
                        return ric_str

                except Exception as e:
                    logger.debug(f"Strategy {strategy['name']} failed: {e}")
                    if self._is_session_closed_error(e):
                        self._session = None
                        self._session_created_at = None
                        if search_attempt == 0:
                            logger.info(
                                f"RIC search hit closed LSEG session for {ticker}; refreshing session and retrying once"
                            )
                            break
                        raise ProviderConnectionError(
                            "LSEG session is not open. Retry the request after the session is refreshed.",
                            details={"error": str(e), "ticker": ticker},
                        )
                    continue

            if search_attempt == 0:
                logger.info(
                    f"RIC search returned no results for {ticker}; refreshing LSEG session and retrying once"
                )
                self._session = None
                self._session_created_at = None

        # All strategies failed
        logger.error(
            f"RIC search failed for {ticker} after {len(search_strategies)} strategies"
        )
        raise DataNotFoundError(
            "Ticker",
            ticker,
            details={"reason": "No RIC found for ticker", "ticker": ticker},
        )

    def _is_session_closed_error(self, error: Exception) -> bool:
        """Detect Refinitiv errors caused by requests on a closed session."""
        return "session is not opened" in str(error).lower()

    # ========================================================================
    # Rate Limiting & Throttling
    # ========================================================================

    def _throttle(self) -> None:
        """Ensure rate limit is respected."""
        now = time.time()

        # Remove timestamps older than 1 second
        while self._request_times and now - self._request_times[0] > 1.0:
            self._request_times.popleft()

        # If at rate limit, wait
        if len(self._request_times) >= settings.LSEG_RATE_LIMIT_PER_SEC:
            sleep_time = 1.0 - (now - self._request_times[0])
            if sleep_time > 0:
                logger.debug(f"Rate limit reached, sleeping {sleep_time:.2f}s")
                time.sleep(sleep_time)

        self._request_times.append(time.time())
        # Called once before every SDK data request.
        UPSTREAM_REQUESTS.labels("lseg").inc()

    # ========================================================================
    # Quote Caching
    # ========================================================================

    def _get_cached_quote(self, symbol: str) -> PriceQuote | None:
        """Get cached quote if still valid."""
        if settings.LSEG_CACHE_TTL_SECONDS <= 0:
            return None

        if symbol in self._quote_cache:
            quote, cached_at = self._quote_cache[symbol]
            age = (datetime.now(UTC) - cached_at).total_seconds()

            if age < settings.LSEG_CACHE_TTL_SECONDS:
                logger.debug(f"Cache hit for {symbol} (age: {age:.1f}s)")
                return quote

        return None

    def _cache_quote(self, symbol: str, quote: PriceQuote) -> None:
        """Cache quote data."""
        if settings.LSEG_CACHE_TTL_SECONDS > 0:
            self._quote_cache[symbol] = (quote, datetime.now(UTC))

    # ========================================================================
    # Retry Logic with Exponential Backoff
    # ========================================================================

    def _retry_with_backoff(
        self, func: Callable[..., T], *args: Any, **kwargs: Any
    ) -> T:
        """Execute function with retry logic and exponential backoff."""
        max_retries = 3
        base_delay = 1.0

        for attempt in range(max_retries):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                # Check if retryable error
                if not self._is_retryable_error(e):
                    raise

                if attempt < max_retries - 1:
                    delay = base_delay * (2**attempt)
                    logger.warning(
                        f"Attempt {attempt + 1} failed: {e}. Retrying in {delay}s..."
                    )
                    time.sleep(delay)
                else:
                    logger.error(f"All {max_retries} attempts failed")
                    raise ProviderConnectionError(
                        f"Refinitiv API failed after {max_retries} retries",
                        details={"error": str(e), "attempts": max_retries},
                    )
        raise RuntimeError("Unreachable")

    def _is_retryable_error(self, error: Exception) -> bool:
        """Check if error should trigger retry."""
        error_str = str(error).lower()

        # DO NOT retry on data availability errors
        non_retryable_keywords = [
            "no data to return",
            "system cannot return data",
            "not found",
            "no such",
            "unknown",
            "invalid ric",
            *_PERMISSION_TOKENS,
        ]
        if any(keyword in error_str for keyword in non_retryable_keywords):
            return False

        # Retry on connection, timeout, rate limit, server errors
        return any(
            keyword in error_str
            for keyword in ["timeout", "connection", "429", "500", "502", "503"]
        )

    # ========================================================================
    # Data Validation & Extraction
    # ========================================================================

    def _validate_and_extract(
        self, df: pd.DataFrame, symbol: str, source_instrument: str | None = None
    ) -> PriceQuote:
        """Extract and validate quote data from DataFrame."""
        if df is None or df.empty:
            raise DataNotFoundError("Quote", symbol)

        row = df.iloc[0]

        # Extract fields with safe handling
        def safe_decimal(field_name: str, required: bool = False) -> Decimal | None:
            if field_name not in df.columns:
                if required and settings.LSEG_STRICT_VALIDATION:
                    raise DataValidationError(
                        f"Required field '{field_name}' missing for {symbol}"
                    )
                return None

            value = row[field_name]
            if pd.isna(value):
                if required and settings.LSEG_STRICT_VALIDATION:
                    raise DataValidationError(
                        f"Required field '{field_name}' is NaN for {symbol}"
                    )
                return None

            return Decimal(str(value))

        # Build PriceQuote
        # Fields from historical_pricing: TRDPRC_1, OPEN_PRC, HIGH_1, LOW_1, BID, ASK, ACVOL_UNS, VWAP
        price = safe_decimal("TRDPRC_1", required=True)
        if price is None:
            price = Decimal(0)

        return PriceQuote(
            symbol=symbol,
            price=price,  # Last trade price from historical data
            currency="USD",  # Refinitiv returns USD prices
            provider="lseg",
            bid=safe_decimal("BID"),
            ask=safe_decimal("ASK"),
            open=safe_decimal("OPEN_PRC"),
            high=safe_decimal("HIGH_1"),
            low=safe_decimal("LOW_1"),
            volume=int(row["ACVOL_UNS"])
            if "ACVOL_UNS" in df.columns and pd.notna(row["ACVOL_UNS"])
            else None,
            timestamp=_bar_time(df.index[0]),
            source_instrument=source_instrument,
        )

    # ========================================================================
    # Price Provider Methods (BasePriceProvider)
    # ========================================================================

    async def get_last_price(
        self, symbol: str, market_data_type: int | None = None, sec_type: str = "stock"
    ) -> PriceQuote:
        """Get current price quote for a symbol.

        Note: LSEG uses historical pricing summaries (daily) and does not support
        IBKR-style market data types, so `market_data_type` is ignored. `sec_type`
        selects the RIC: equity search for stocks/ETFs, ``.ROOT`` for indices and
        ``ROOTc1`` for futures (with the `_FUTURES_ROOT_OVERRIDES` table).
        """
        # Log only if caller passed a market_data_type to make behavior explicit
        if market_data_type is not None:
            logger.info(
                f"LSEGProvider: market_data_type={market_data_type} is ignored; using historical summaries (daily)."
            )
        return await asyncio.to_thread(
            self._get_last_price_sync,
            symbol,
            market_data_type,
            sec_type,
        )

    def _get_last_price_sync(
        self,
        symbol: str,
        market_data_type: int | None = None,
        sec_type: str = "stock",
    ) -> PriceQuote:
        native = _native_instrument(symbol, sec_type)
        # The instrument keys the cache so a stock and a future with one root differ.
        cache_key = native or symbol
        cached = self._get_cached_quote(cache_key)
        if cached:
            return cached

        # Index/future RICs bypass the equity RIC search
        ric = native or self._ticker_to_ric(symbol)

        # Fetch quote using historical_pricing (like test_connect.py does)
        def fetch_quote() -> Any:
            self._get_session()
            self._throttle()

            # Use historical_pricing to get the most recent bar
            response = historical_pricing.summaries.Definition(
                universe=ric,
                interval=historical_pricing.Intervals.DAILY,
                count=1,  # Get most recent day
            ).get_data()

            if response.data.df is None or response.data.df.empty:
                raise DataNotFoundError(
                    "Quote",
                    symbol,
                    details={"ric": ric, "reason": "No historical data returned"},
                )

            return response.data.df

        try:
            df = self._retry_with_backoff(fetch_quote)
        except Exception as exc:
            if _is_permission_error(exc):
                raise not_entitled(
                    "lseg", symbol, sec_type, instrument=ric, message=exc
                ) from exc
            raise
        quote = self._validate_and_extract(df, symbol, native)

        # Cache result
        self._cache_quote(cache_key, quote)

        return quote

    def _fetch_volatility_data(
        self,
        fetch: Callable[[], pd.DataFrame],
        instrument: str,
        reason: str,
        canonical: str | None = None,
    ) -> pd.DataFrame:
        """Use existing retries and classify entitlement errors before no-data errors."""
        try:
            return self._retry_with_backoff(fetch)
        except Exception as exc:
            message = str(exc).lower()
            if _is_permission_error(exc):
                raise ProviderNotEntitledError(
                    "lseg",
                    symbol=canonical,
                    instrument=instrument,
                    provider_message=str(exc),
                ) from exc
            if isinstance(exc, (DataNotFoundError, DataValidationError, ProviderError)):
                raise
            if any(
                token in message for token in ("no data", "not found", "invalid ric")
            ):
                raise DataNotFoundError(
                    "ImpliedVolatility", instrument, details={"reason": reason}
                ) from exc
            raise ProviderError(
                "Failed to retrieve LSEG implied volatility",
                details={"instrument": instrument, "error": str(exc)},
            ) from exc

    @staticmethod
    def _validate_volatility_market(
        row: pd.Series, sec_type: VolatilitySecType, ric: str | None, symbol: str
    ) -> None:
        if ric is not None:
            return
        expected = ["COMFUT", "CMEG"] if sec_type == "future" else ["OPRA"]
        market = _volatility_text(row.get("GN_TXT16_5"))
        market = market.upper() if market else None
        if (
            market is None
            and sec_type == "index"
            and _volatility_text(row.get("Instrument"))
            == _volatility_instrument(symbol, sec_type)
            and _volatility_text(row.get("UNDERLYING"))
            == _native_instrument(symbol.upper(), sec_type)
        ):
            # LSEG can omit GN_TXT16_5 on index ATMIV records while returning
            # valid IV. The exact record and cash-index underlying still prove
            # its identity. An explicit conflicting market remains an error.
            return
        if (
            market is None
            and sec_type in {"stock", "etf"}
            and _volatility_text(row.get("Instrument"))
            == _volatility_instrument(symbol, sec_type)
            and _equity_underlying_root(row.get("UNDERLYING")) == symbol.upper()
        ):
            # LSEG no longer fills GN_TXT16_5 on equity ATMIV records (verified for
            # AAPL, MSFT and SPY) although the IV values are valid. The exact ``.U``
            # equity-option record plus its underlying (``AAPL.O`` or ``SPY``) prove
            # the identity; a futures record (``ESATMIV``) or an explicit conflicting
            # market remains an error.
            return
        if market not in expected:
            raise DataValidationError(
                "LSEG volatility instrument market does not match the security type",
                details={
                    "expected_market": expected,
                    "market": market,
                    "underlying_name": _volatility_text(row.get("INST_DESC")),
                },
            )

    async def get_implied_volatility(
        self,
        symbol: str,
        sec_type: VolatilitySecType = "stock",
        ric: str | None = None,
    ) -> VolatilitySnapshot:
        """Fetch daily/hourly constant-maturity ATM IV, not per-option Greeks."""
        return await asyncio.to_thread(
            self._get_implied_volatility_sync, symbol, sec_type, ric
        )

    def _get_implied_volatility_sync(
        self, symbol: str, sec_type: VolatilitySecType, ric: str | None
    ) -> VolatilitySnapshot:
        instrument = _volatility_instrument(symbol, sec_type, ric)

        def fetch() -> pd.DataFrame:
            self._get_session()
            self._throttle()
            return rd.get_data(instrument, IV_FIDS + META_FIDS)

        frame = self._fetch_volatility_data(
            fetch, instrument, "no_iv_data", canonical_symbol(symbol, sec_type)
        )
        tenors: dict[int, ImpliedVolatilityTenor] = {}
        if frame is not None and not frame.empty:
            row = frame.iloc[0]
            for days in (30, 60, 90):
                call = _percent_iv(row.get(f"{days}D_A_IM_C"))
                put = _percent_iv(row.get(f"{days}D_A_IM_P"))
                tenors[days] = ImpliedVolatilityTenor(
                    tenor_days=days, iv_call=call, iv_put=put, iv=combine_iv(call, put)
                )
        if not any(tenor.iv is not None for tenor in tenors.values()):
            raise DataNotFoundError(
                "ImpliedVolatility", instrument, details={"reason": "no_iv_data"}
            )
        self._validate_volatility_market(row, sec_type, ric, symbol)
        trade_date = pd.to_datetime(row.get("TRADE_DATE"), errors="coerce")
        market = _volatility_text(row.get("GN_TXT16_5"))
        return VolatilitySnapshot(
            symbol=symbol.upper(),
            sec_type=sec_type,
            method="provider_atm_index",
            source_instrument=instrument,
            underlying=_volatility_text(row.get("UNDERLYING")),
            underlying_name=_volatility_text(row.get("INST_DESC")),
            market=market.upper() if market else None,
            as_of=trade_date.date() if pd.notna(trade_date) else None,
            implied=uniform_tenors(tenors),
            provider="lseg",
        )

    async def get_implied_volatility_history(
        self,
        symbol: str,
        start: date,
        end: date,
        tenor_days: VolatilityTenorDays = 30,
        sec_type: VolatilitySecType = "stock",
        ric: str | None = None,
    ) -> VolatilityHistory:
        """Fetch ascending daily ATM IV points; no provider-level cache."""
        return await asyncio.to_thread(
            self._get_implied_volatility_history_sync,
            symbol,
            start,
            end,
            tenor_days,
            sec_type,
            ric,
        )

    def _get_implied_volatility_history_sync(
        self,
        symbol: str,
        start: date,
        end: date,
        tenor_days: VolatilityTenorDays,
        sec_type: VolatilitySecType,
        ric: str | None,
    ) -> VolatilityHistory:
        if start > end or tenor_days not in self.volatility_tenors:
            raise DataValidationError("Invalid IV date range or tenor (30, 60, 90)")
        instrument = _volatility_instrument(symbol, sec_type, ric)

        # Validate history identity too, without requiring a current IV snapshot.
        if ric is None:

            def fetch_metadata() -> pd.DataFrame:
                self._get_session()
                self._throttle()
                return rd.get_data(instrument, META_FIDS)

            metadata = self._fetch_volatility_data(
                fetch_metadata,
                instrument,
                "no_iv_history",
                canonical_symbol(symbol, sec_type),
            )
            if (
                metadata is None
                or metadata.empty
                or (
                    _volatility_text(metadata.iloc[0].get("GN_TXT16_5")) is None
                    and _volatility_text(metadata.iloc[0].get("UNDERLYING")) is None
                )
            ):
                raise DataNotFoundError(
                    "ImpliedVolatility", instrument, details={"reason": "no_iv_history"}
                )
            self._validate_volatility_market(metadata.iloc[0], sec_type, ric, symbol)

        fields = [f"{tenor_days}D_A_IM_C", f"{tenor_days}D_A_IM_P"]

        def fetch_history() -> pd.DataFrame:
            self._get_session()
            self._throttle()
            # LSEG's daily lower bound is exclusive; filter back to [start, end] below.
            query_start = start - timedelta(days=1) if start > date.min else start
            return (
                historical_pricing.summaries.Definition(
                    universe=instrument,
                    interval=historical_pricing.Intervals.DAILY,
                    start=query_start.isoformat(),
                    end=end.isoformat(),
                    fields=fields,
                )
                .get_data()
                .data.df
            )

        frame = self._fetch_volatility_data(
            fetch_history,
            instrument,
            "no_iv_history",
            canonical_symbol(symbol, sec_type),
        )
        points = []
        if frame is not None:
            for index, row in frame.iterrows():
                call = _percent_iv(row.get(fields[0]))
                put = _percent_iv(row.get(fields[1]))
                iv = combine_iv(call, put)
                point_date = pd.to_datetime(index, errors="coerce")
                if (
                    iv is not None
                    and pd.notna(point_date)
                    and start <= point_date.date() <= end
                ):
                    points.append(
                        VolatilityPoint(
                            date=point_date.date(), iv_call=call, iv_put=put, iv=iv
                        )
                    )
        if not points:
            raise DataNotFoundError(
                "ImpliedVolatility", instrument, details={"reason": "no_iv_history"}
            )
        return VolatilityHistory(
            symbol=symbol.upper(),
            sec_type=sec_type,
            source_instrument=instrument,
            tenor_days=tenor_days,
            points=points,
            provider="lseg",
        )

    async def get_historical_prices(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        extended_hours: bool = False,
        sec_type: str = "stock",
    ) -> list[PriceBar]:
        """
        Get historical price bars for a symbol.

        Note:
            - sec_type selects the RIC: equity search (stock/ETF), ``.ROOT`` (index)
              or the ``ROOTc1`` continuous front-month series (future)
            - Intraday intervals (1m, 5m, etc.) limited to ~20 trading days max
            - Very old intraday data (>2 years) may not be available; use daily intervals
        """
        return await asyncio.to_thread(
            self._get_historical_prices_sync,
            symbol,
            interval,
            start,
            end,
            extended_hours,
            sec_type,
        )

    def _get_historical_prices_sync(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        extended_hours: bool = False,
        sec_type: str = "stock",
    ) -> list[PriceBar]:
        # Ensure start/end are timezone-aware (convert naive to UTC)
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)

        # Index/future RICs bypass the equity RIC search
        native = _native_instrument(symbol, sec_type)
        ric = native or self._ticker_to_ric(symbol)

        # Map interval to Refinitiv format
        refinitiv_interval = self._map_interval(interval)

        # Validate intraday requests - LSEG has limitations
        duration = end - start
        is_intraday = interval in ["1m", "5m", "15m", "30m", "1h"]

        if is_intraday:
            # Check if request is too old for intraday
            if duration.days > 365 * 2:  # >2 years
                logger.warning(
                    f"Intraday interval {interval} requested for {duration.days} days (>2 years). "
                    f"LSEG may not have this historical data. Consider using daily interval."
                )

            # Warn if requesting too many intraday bars at once
            estimated_bars = min(1000, duration.days * 390)
            if estimated_bars > 500:
                logger.warning(
                    f"Large intraday request: ~{estimated_bars} bars for {duration.days} days. "
                    f"This may exceed LSEG limits. Consider shorter date ranges."
                )

        # Calculate number of bars needed
        if interval == "1d":
            count = duration.days + 1
        elif interval == "1w":
            count = duration.days // 7 + 1
        elif is_intraday:
            # For intraday, cap at 1000 bars (LSEG limitation)
            count = min(1000, duration.days * 390)
        else:
            count = 100  # Default

        logger.debug(
            f"LSEG historical request: RIC={ric}, interval={interval}, count={count}, duration={duration.days}d"
        )

        # Fetch historical data with retry
        def fetch_historical() -> Any:
            self._get_session()
            self._throttle()

            # Format dates for LSEG (YYYY-MM-DD for daily, full ISO for intraday)
            # Summaries Definition supports start and end strings
            start_str = (
                start.strftime("%Y-%m-%d") if interval == "1d" else start.isoformat()
            )
            end_str = end.strftime("%Y-%m-%d") if interval == "1d" else end.isoformat()

            kwargs = {
                "universe": ric,
                "interval": refinitiv_interval,
                "start": start_str,
                "end": end_str,
            }

            if not extended_hours and is_intraday:
                kwargs["sessions"] = [historical_pricing.MarketSession.NORMAL]

            response = historical_pricing.summaries.Definition(**kwargs).get_data()

            if response.data.df is None or response.data.df.empty:
                raise DataNotFoundError(
                    "Historical data",
                    symbol,
                    details={
                        "ric": ric,
                        "interval": interval,
                        "duration_days": duration.days,
                        "note": "LSEG limitation: intraday data only available for ~2 years; very old data needs daily interval",
                    },
                )

            return response.data.df

        try:
            df = self._retry_with_backoff(fetch_historical)
        except ProviderConnectionError as e:
            # Re-wrap connection errors with data availability context
            error_msg = str(e).lower()
            if (
                "system cannot return data" in error_msg
                or "no data to return" in error_msg
            ):
                raise DataNotFoundError(
                    "Historical data",
                    f"{symbol} ({interval}, {duration.days}d)",
                    details={
                        "ric": ric,
                        "interval": interval,
                        "duration_days": duration.days,
                        "reason": "Data not available in LSEG archives",
                        "suggestions": [
                            "Try a shorter date range",
                            "Use daily interval instead of intraday for data >2 years old",
                            "Try more recent dates (last 2 years typically available)",
                        ],
                    },
                )
            raise
        except Exception as e:
            # Catch any other RDError or exception from LSEG
            if _is_permission_error(e):
                raise not_entitled(
                    "lseg", symbol, sec_type, instrument=ric, message=e
                ) from e
            error_msg = str(e).lower()
            if "system cannot return data" in error_msg or "no data" in error_msg:
                raise DataNotFoundError(
                    "Historical data",
                    f"{symbol} ({interval}, {duration.days}d)",
                    details={
                        "ric": ric,
                        "interval": interval,
                        "duration_days": duration.days,
                        "reason": "Data not available in LSEG archives",
                        "suggestions": [
                            "Try a shorter date range",
                            "Use daily interval instead of intraday for data >2 years old",
                            "Try more recent dates (last 2 years typically available)",
                        ],
                        "original_error": str(e),
                    },
                )
            raise

        # Convert DataFrame to PriceBar list
        bars = []
        for idx, row in df.iterrows():
            try:
                # Parse timestamp from index (row.name is the date index)
                timestamp = pd.to_datetime(
                    row.name if hasattr(row, "name") else idx
                ).to_pydatetime()
                # Make timezone-aware if naive
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=UTC)

                # Historical pricing columns: TRDPRC_1, OPEN_PRC, HIGH_1, LOW_1, ACVOL_UNS
                bar = PriceBar(
                    symbol=symbol,
                    start=timestamp,
                    end=timestamp,
                    open=Decimal(str(row["OPEN_PRC"]))
                    if "OPEN_PRC" in df.columns and pd.notna(row["OPEN_PRC"])
                    else Decimal(0),
                    high=Decimal(str(row["HIGH_1"]))
                    if "HIGH_1" in df.columns and pd.notna(row["HIGH_1"])
                    else Decimal(0),
                    low=Decimal(str(row["LOW_1"]))
                    if "LOW_1" in df.columns and pd.notna(row["LOW_1"])
                    else Decimal(0),
                    close=Decimal(str(row["TRDPRC_1"]))
                    if "TRDPRC_1" in df.columns and pd.notna(row["TRDPRC_1"])
                    else Decimal(0),
                    volume=int(row["ACVOL_UNS"])
                    if "ACVOL_UNS" in df.columns and pd.notna(row["ACVOL_UNS"])
                    else 0,
                    provider="lseg",
                    source_instrument=native,
                )
                bars.append(bar)
            except Exception as e:
                logger.warning(f"Skipping bar due to error: {e}")
                continue

        # Filter by date range
        bars = [bar for bar in bars if start <= bar.start <= end]

        return bars

    def _map_interval(self, interval: str) -> Any:
        """Map API interval to Refinitiv Intervals enum."""
        mapping = {
            "1m": historical_pricing.Intervals.MINUTE,
            "5m": historical_pricing.Intervals.FIVE_MINUTES,
            "30m": historical_pricing.Intervals.THIRTY_MINUTES,
            "1h": historical_pricing.Intervals.HOURLY,
            "1d": historical_pricing.Intervals.DAILY,
            "1w": historical_pricing.Intervals.WEEKLY,
        }
        if interval not in mapping:
            raise ProviderError(
                f"Unsupported interval '{interval}' for LSEG provider.",
                details={"supported_intervals": list(mapping.keys())},
            )
        return mapping[interval]

    # ========================================================================
    # Company Provider Methods (BaseCompanyProvider) - Search API
    # ========================================================================
    # The platform session has no DataGrid scope (TR.* fields), so profiles come
    # from the Search API's quote records. It carries no website/description.

    async def get_company_profile(self, symbol: str) -> CompanyProfile:
        return await asyncio.to_thread(self._get_company_profile_sync, symbol)

    def _get_company_profile_sync(self, symbol: str) -> CompanyProfile:
        ric = self._ticker_to_ric(symbol)
        rows = self._search_quotes(filter=f"RIC eq '{ric}'", top=1)
        if not rows:
            raise DataNotFoundError(
                "Company", symbol, details={"ric": ric, "reason": "No search record"}
            )
        row = rows[0]
        sector, industry = _trbc_sector_industry(row)
        return CompanyProfile(
            symbol=symbol,
            name=_search_text(row, "IssuerCommonName", "CommonName") or symbol,
            exchange=_search_text(row, "ExchangeName", "ExchangeCode") or "UNKNOWN",
            currency=_search_text(row, "Currency") or "USD",
            sector=sector,
            industry=industry,
            employees=_search_int(row.get("NumberOfEmployees")),
            provider="lseg",
        )

    async def search_companies(self, query: str) -> list[CompanySummary]:
        return await asyncio.to_thread(self._search_companies_sync, query)

    def _search_companies_sync(self, query: str) -> list[CompanySummary]:
        # Tickers resolve to US primary listings, so search those first.
        rows = self._search_quotes(query=query, filter=US_PRIMARY_FILTER, top=10)
        if not rows:
            rows = self._search_quotes(query=query, top=10)
        results: list[CompanySummary] = []
        for row in rows:
            ticker = _search_text(row, "TickerSymbol")
            if not ticker:
                continue
            results.append(
                CompanySummary(
                    symbol=ticker,
                    name=_search_text(row, "IssuerCommonName", "CommonName") or ticker,
                    exchange=_search_text(row, "ExchangeName", "ExchangeCode")
                    or "UNKNOWN",
                    sector=_trbc_sector_industry(row)[0],
                    provider="lseg",
                )
            )
        return results

    def _search_quotes(
        self, query: str | None = None, filter: str | None = None, top: int = 10
    ) -> list[dict[str, Any]]:
        # QUOTES, not EQUITY_QUOTES: the latter has no US ETF quotes (e.g. SPY).
        params: dict[str, Any] = {
            "view": search.Views.QUOTES,
            "select": COMPANY_SEARCH_FIELDS,
            "top": top,
        }
        if query is not None:
            params["query"] = query
        if filter is not None:
            params["filter"] = filter

        def fetch() -> Any:
            self._get_session()
            self._throttle()
            return search.Definition(**params).get_data().data.df

        try:
            df = self._retry_with_backoff(fetch)
        except Exception as exc:
            if _is_permission_error(exc):
                raise not_entitled(
                    "lseg", query or filter or "", "stock", message=exc
                ) from exc
            if isinstance(exc, AppError):
                raise
            raise ProviderError(
                "LSEG company search failed", details={"error": str(exc)}
            ) from exc
        if df is None or df.empty:
            return []
        return cast(list[dict[str, Any]], df.to_dict(orient="records"))
