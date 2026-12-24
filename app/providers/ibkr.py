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
import inspect
import math
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ib_async import (
    IB,
    ContFuture,
    Contract,
    ContractDetails,
    Future,
    FuturesOption,
    Index,
    Option,
    StartupFetch,
    Stock,
    Ticker,
)
from ib_async import IB as _RealIB  # not affected by tests patching ``IB``
from ib_async.objects import BarData, HistoricalNews

from app.config import settings
from app.models.company import CompanyProfile, CompanySummary
from app.models.news import NewsArticle
from app.models.options import ExpirationInfo, ExpiryResult, OptionChain, OptionQuote
from app.models.price import PriceBar, PriceQuote
from app.models.volatility import (
    ImpliedVolatilityTenor,
    VolatilityHistory,
    VolatilityPoint,
    VolatilitySecType,
    VolatilitySnapshot,
    VolatilityTenorDays,
    quantize_iv,
    uniform_tenors,
)
from app.observability.metrics import UPSTREAM_REQUESTS
from app.providers.base import (
    BaseCompanyProvider,
    BaseNewsProvider,
    BaseOptionsProvider,
    BasePriceProvider,
    BaseVolatilityProvider,
)
from app.providers.futures_options import (
    FuturesOptionTerms,
    futures_option_exchange,
    select_trading_class,
)
from app.providers.ibkr_common import (
    FUTURES_EXCHANGES,
    INDEX_EXCHANGES,
    INDEX_ROOT_OVERRIDES,
    NATIVE_INTERVALS,
    exchange_timezone,
    select_front_month,
    tws_trading_hours_open,
)
from app.utils.errors import (
    AppError,
    CapabilityNotSupportedError,
    DataNotFoundError,
    DataValidationError,
    ProviderConnectionError,
    ProviderError,
    ProviderNotAvailableError,
    ProviderNotEntitledError,
    ProviderTimeoutError,
    not_entitled,
)
from app.utils.logging import logger
from app.utils.option_symbols import option_root
from app.utils.symbols import canonical_symbol

# Ensure event loop compatibility
# ib_async.util.patchAsyncio()


# Gateway requests that count as one upstream attempt each. ``qualifyContractsAsync``
# is deliberately not listed: it calls ``self.reqContractDetailsAsync`` once per
# contract, which resolves to the wrapped instance attribute and is counted there.
_METERED_IB_CALLS = (
    "reqMktData",
    "reqHistoricalDataAsync",
    "reqContractDetailsAsync",
    "reqSecDefOptParamsAsync",
    "reqHistoricalNewsAsync",
)


def _meter_ib(ib: Any) -> Any:
    """Count every request sent through a real ``IB`` object (upstream attempts)."""
    if not isinstance(ib, _RealIB):
        return ib

    def wrap(name: str) -> None:
        original = getattr(ib, name)

        if inspect.iscoroutinefunction(original):

            async def call_async(*args: Any, **kwargs: Any) -> Any:
                UPSTREAM_REQUESTS.labels("ibkr").inc()
                return await original(*args, **kwargs)

            setattr(ib, name, call_async)
        else:

            def call(*args: Any, **kwargs: Any) -> Any:
                UPSTREAM_REQUESTS.labels("ibkr").inc()
                return original(*args, **kwargs)

            setattr(ib, name, call)

    for name in _METERED_IB_CALLS:
        wrap(name)
    return ib


class IBKRProvider(
    BasePriceProvider,
    BaseOptionsProvider,
    BaseCompanyProvider,
    BaseNewsProvider,
    BaseVolatilityProvider,
):
    """Implementation for IBKR provider using ib_async.

    Instrument types: stocks/ETFs (SMART), indices (``Index`` contract, with the
    ``INDEX_ROOT_OVERRIDES`` table) and futures (front-month ``Future`` for last
    price, ``ContFuture`` for history). Options cover stock/ETF and ES/CL futures.
    """

    native_intervals = frozenset(NATIVE_INTERVALS)

    price_sec_types = frozenset({"stock", "etf", "index", "future"})
    price_history_sec_types = frozenset({"stock", "etf", "index", "future"})
    volatility_sec_types = frozenset({"stock", "etf", "index", "future"})
    volatility_history_sec_types = frozenset({"stock", "etf", "index"})
    volatility_tenors = frozenset({30})
    option_underlying_sec_types = frozenset({"stock", "etf", "future"})
    range_fetch_includes_listing = True

    def __init__(self) -> None:
        self.ib = _meter_ib(IB())
        self.host = settings.IBKR_HOST
        self.port = settings.IBKR_PORT
        self.client_id = settings.IBKR_CLIENT_ID
        self.connect_on_request = settings.IBKR_CONNECT_ON_REQUEST
        self.market_data_type = settings.IBKR_MARKET_DATA_TYPE
        self.fallback_on_subscription_error = (
            settings.IBKR_FALLBACK_ON_SUBSCRIPTION_ERROR
        )

        # Keep track if we are currently connected implementation-wise
        self._connected = False
        # Serializes connects: concurrent connectAsync calls on one IB object leak
        # a socket that keeps the client id busy at the gateway (error 326).
        self._connect_lock = asyncio.Lock()
        self._error_handler_installed = False
        self._client_id_conflict = False

        # Track subscription errors
        self._subscription_errors: list[dict[str, Any]] = []
        self._volatility_request_ids: set[int] = set()

        # Track explicitly requested market data type (None = using default)
        self._requested_market_data_type: int | None = None

        # Track if Level 1 subscription error occurred (for strict failure)
        self._level1_subscription_error: bool = False

    def configure(self, config: Any) -> None:
        """Apply admin runtime config; ``connection_config`` overrides env defaults."""
        super().configure(config)
        connection_config = getattr(config, "connection_config", None)
        if not isinstance(connection_config, dict):
            return

        host = connection_config.get("host")
        host = host.strip() if isinstance(host, str) and host.strip() else self.host
        port = self._config_int(connection_config.get("port"), self.port)
        client_id = self._config_int(connection_config.get("client_id"), self.client_id)
        self.market_data_type = self._config_int(
            connection_config.get("market_data_type"), self.market_data_type
        )

        endpoint_changed = (host, port, client_id) != (
            self.host,
            self.port,
            self.client_id,
        )
        self.host, self.port, self.client_id = host, port, client_id

        if endpoint_changed and self.ib.isConnected():
            logger.info(
                f"IBKR gateway settings changed, reconnecting to {host}:{port} "
                f"(Client ID: {client_id})"
            )
            self.ib.disconnect()
            self._connected = False

    @staticmethod
    def _config_int(value: Any, default: int) -> int:
        if isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    async def _get_tickers_snapshot(
        self, contracts: Sequence[Contract], skip_on_error: bool = True,
        min_option_fraction: float = 0.5,
    ) -> list[Ticker]:
        """
        Request market data snapshots for given contracts and wait for data.
        If skip_on_error is True, ignores subscription errors and returns available data.
        For options, uses streaming mode for better data quality. Option waits
        end once ``min_option_fraction`` of the contracts have a price; range
        requests pass 1.0 because they fail closed on any missing contract.
        """
        logger.debug(f"Requesting market data snapshot for {len(contracts)} contracts")
        tickers = []
        failed_contracts = []

        # Determine if we're dealing with options
        is_option = any(c.secType in {"OPT", "FOP"} for c in contracts)
        snapshot_mode = not is_option  # Use streaming for options, snapshot for stocks

        logger.debug(
            f"Using {'streaming' if not snapshot_mode else 'snapshot'} mode for {len(contracts)} contracts"
        )

        try:
            for c in contracts:
                try:
                    ticker = self.ib.reqMktData(c, "", snapshot_mode, False)
                    tickers.append(ticker)
                except Exception as e:
                    error_msg = str(e)
                    contract_info = (
                        f"{c.symbol} {c.strike if hasattr(c, 'strike') else 'N/A'}"
                    )

                    if skip_on_error and self._handle_subscription_error(
                        error_msg, contract_info
                    ):
                        # Only log warning for Level 1, debug for Level 2/3
                        if self._get_effective_market_data_type() == 1:
                            logger.warning(
                                f"Skipping contract due to subscription error: {c}"
                            )
                        else:
                            logger.debug(f"Skipping contract (subscription info): {c}")
                        failed_contracts.append(c)
                    else:
                        raise

            # Wait for data (longer for options)
            timeout = 10.0 if is_option else 4.0
            start_wait = datetime.now()

            while (datetime.now() - start_wait).total_seconds() < timeout:
                # For options, check for bid/ask or close price
                if is_option:
                    futures = [
                        t for t in tickers if t.contract and t.contract.secType == "FUT"
                    ]
                    options = [
                        t
                        for t in tickers
                        if not (t.contract and t.contract.secType == "FUT")
                    ]
                    # Check for any valid market data indicator
                    valid_count = sum(
                        1
                        for t in options
                        if (self._is_valid(t.bid) and t.bid != -1)
                        or (self._is_valid(t.ask) and t.ask != -1)
                        or (self._is_valid(t.last) and t.last != -1)
                        or (self._is_valid(t.close) and t.close != -1)
                    )

                    if valid_count > 0:
                        logger.debug(
                            f"Got data for {valid_count}/{len(options)} option contracts"
                        )

                    if valid_count >= max(1, len(options) * min_option_fraction) and all(
                        self._futures_option_underlying_price(t) is not None
                        for t in futures
                    ):
                        break
                else:
                    if all(t.time or t.last or t.close for t in tickers):
                        break
                await asyncio.sleep(0.5)
        finally:
            # Cancel streaming subscriptions if we used them
            if not snapshot_mode:
                logger.debug(f"Cancelling {len(tickers)} streaming subscriptions")
                for t in tickers:
                    if t.contract:
                        self.ib.cancelMktData(t.contract)

        # Check if Level 1 subscription error occurred
        if self._level1_subscription_error:
            error_details = (
                self._subscription_errors[-1] if self._subscription_errors else {}
            )
            self._level1_subscription_error = False  # Reset flag
            raise ProviderNotEntitledError(
                "ibkr",
                instrument=(contracts[0].localSymbol or contracts[0].symbol)
                if contracts
                else None,
                provider_message=error_details.get("error_string")
                or error_details.get("error"),
                details={
                    "hint": "Level 1 (Live) market data requires a subscription; "
                    "use market_data_type=2 or 3 for frozen/delayed data."
                },
            )

        if failed_contracts:
            # Only log warning for Level 1, debug for Level 2/3
            if self._get_effective_market_data_type() == 1:
                logger.warning(
                    f"Failed to get data for {len(failed_contracts)} contracts due to subscription issues"
                )
            else:
                logger.debug(
                    f"Skipped {len(failed_contracts)} contracts (subscription not available for delayed data)"
                )

        valid_tickers = [
            t for t in tickers if t.time or t.last or t.close or self._is_valid(t.bid)
        ]
        logger.debug(
            f"Snapshot complete. Got data for {len(valid_tickers)}/{len(tickers)} contracts"
        )
        return tickers

    async def close(self) -> None:
        """Gracefully disconnect from IBKR."""
        if self.ib.isConnected():
            logger.info("Disconnecting from IBKR...")
            self.ib.disconnect()
            self._connected = False

    async def test_connection(self) -> dict[str, Any]:
        """Validate connectivity to IBKR TWS/Gateway."""
        if self.ib.isConnected():
            return self._connection_ok(already_connected=True)

        async with self._connect_lock:
            if self.ib.isConnected():
                return self._connection_ok(already_connected=True)

            try:
                await self._connect_gateway()
                return self._connection_ok(already_connected=False)
            except Exception as exc:
                error_message = self._describe_connect_error(exc)
                lowered = error_message.lower()
                if any(
                    token in lowered
                    for token in (
                        "auth",
                        "credential",
                        "login",
                        "unauthorized",
                        "forbidden",
                    )
                ):
                    return {
                        "status_code": 401,
                        "success": False,
                        "message": "Authentication failed",
                        "details": {"error": error_message},
                    }

                return {
                    "status_code": 503,
                    "success": False,
                    "message": "IBKR TWS/Gateway not reachable",
                    "details": {"error": error_message},
                }
            finally:
                # A probe must not keep the client id busy for real requests.
                if self.ib.isConnected():
                    self.ib.disconnect()

    def _connection_ok(self, *, already_connected: bool) -> dict[str, Any]:
        return {
            "status_code": 200,
            "success": True,
            "message": "Connected to IBKR",
            "details": {
                "host": self.host,
                "port": self.port,
                "client_id": self.client_id,
                "already_connected": already_connected,
            },
        }

    def _is_valid(self, val: Any) -> bool:
        return val is not None and not (isinstance(val, float) and math.isnan(val))

    def _to_decimal(self, val: Any) -> Decimal | None:
        if self._is_valid(val):
            return Decimal(str(val))
        return None

    def _get_effective_market_data_type(self) -> int:
        """Get the effective market data type being used (explicit request or default)."""
        return (
            self._requested_market_data_type
            if self._requested_market_data_type is not None
            else self.market_data_type
        )

    def _extract_greeks(self, ticker: Ticker) -> dict[str, Any]:
        """Extract Greeks from ticker.modelGreeks if available."""
        greeks: dict[str, Any] = {
            "implied_volatility": None,
            "delta": None,
            "gamma": None,
            "vega": None,
            "theta": None,
        }

        if ticker.modelGreeks:
            mg = ticker.modelGreeks
            if self._is_valid(mg.impliedVol):
                greeks["implied_volatility"] = Decimal(str(mg.impliedVol))
            if self._is_valid(mg.delta):
                greeks["delta"] = Decimal(str(mg.delta))
            if self._is_valid(mg.gamma):
                greeks["gamma"] = Decimal(str(mg.gamma))
            if self._is_valid(mg.vega):
                greeks["vega"] = Decimal(str(mg.vega))
            if self._is_valid(mg.theta):
                greeks["theta"] = Decimal(str(mg.theta))

        return greeks

    def _install_error_handler(self) -> None:
        """Register the IB error handler exactly once (events survive reconnects)."""
        if not self._error_handler_installed:
            self.ib.errorEvent += self._on_ib_error
            self._error_handler_installed = True

    async def _connect_gateway(self) -> None:
        """Open the API socket. Caller must hold ``_connect_lock``.

        Skips the startup sync of positions/orders/executions/account updates,
        which the hub never uses and which otherwise costs several seconds of
        timeouts per connect. A failed attempt never leaves a socket behind.
        """
        self._install_error_handler()
        self._client_id_conflict = False
        try:
            await self.ib.connectAsync(
                self.host, self.port, self.client_id, fetchFields=StartupFetch(0)
            )
        except BaseException:
            self.ib.disconnect()
            self._connected = False
            raise

    def _describe_connect_error(self, exc: Exception) -> str:
        if self._client_id_conflict:
            return (
                f"client id {self.client_id} is already in use at "
                f"{self.host}:{self.port} (IBKR error 326)"
            )
        return str(exc) or type(exc).__name__

    async def _ensure_connection(self) -> None:
        """Ensure we have an active connection to IBKR."""
        if self.ib.isConnected():
            return

        async with self._connect_lock:
            if self.ib.isConnected():
                return

            try:
                logger.info(
                    f"Connecting to IBKR at {self.host}:{self.port} (Client ID: {self.client_id})"
                )
                await self._connect_gateway()

                # Set default market data type
                await self._set_market_data_type(None)

                self._connected = True
            except Exception as e:
                message = self._describe_connect_error(e)
                logger.error(f"Failed to connect to IBKR: {message}")
                raise ProviderConnectionError(f"Could not connect to IBKR: {message}")
            else:
                logger.debug("Successfully connected to IBKR")

    def _on_ib_error(
        self, reqId: int, errorCode: int, errorString: str, contract: Contract
    ) -> None:
        """
        Handle IBKR errors/warnings.
        Error 10089/10091 are subscription warnings.
        - For Level 1 (Live): Set flag to raise exception later
        - For Level 2/3 (Frozen/Delayed): Gracefully degrade to available data
        """
        if errorCode == 326:
            self._client_id_conflict = True
        if reqId in self._volatility_request_ids:
            return
        if errorCode in (10089, 10091):
            # Check if Level 1 is being used (explicitly requested or default)
            effective_type = self._get_effective_market_data_type()
            if effective_type == 1:
                # Level 1 requires subscription - set flag to fail later
                error_msg = (
                    f"Level 1 (Live) market data requires subscription. {errorString}"
                )
                logger.error(error_msg)
                self._level1_subscription_error = True
                # Store details for later exception
                self._subscription_errors.append(
                    {
                        "request_id": reqId,
                        "error_code": errorCode,
                        "error_string": errorString,
                        "contract": str(contract),
                    }
                )
            else:
                # Level 2/3: Subscription warnings are expected, data still available
                # Only log at DEBUG level to reduce noise
                logger.debug(
                    f"Market data subscription info (Error {errorCode}, Level {effective_type}): {errorString}"
                )
        elif errorCode < 2000:  # Errors (vs warnings which are >= 2000)
            logger.error(f"IBKR Error {errorCode} for reqId {reqId}: {errorString}")
        else:
            logger.debug(f"IBKR Info {errorCode}: {errorString}")

    def _handle_subscription_error(
        self, error_msg: str, contract_info: str = ""
    ) -> bool:
        """
        Handle subscription/permission errors gracefully.
        Returns True if we should continue with fallback, False if we should raise.
        """
        if "subscription" in error_msg.lower() or "10091" in error_msg:
            self._subscription_errors.append(
                {
                    "contract": contract_info,
                    "error": error_msg,
                    "timestamp": datetime.now(),
                }
            )
            # Log level based on market data type: ERROR for Level 1, DEBUG for Level 2/3
            if self._requested_market_data_type == 1:
                logger.error(
                    f"Subscription error (Level 1): {error_msg}. Contract: {contract_info}"
                )
            else:
                logger.debug(
                    f"Subscription info (Level {self._requested_market_data_type or self.market_data_type}): {error_msg}. Contract: {contract_info}"
                )
            return self.fallback_on_subscription_error
        return False

    async def _set_market_data_type(self, market_data_type: int | None = None) -> None:
        """
        Change market data type dynamically.
        1=Live, 2=Frozen, 3=Delayed, 4=Delayed Frozen
        If market_data_type is None, uses default from config.
        """
        try:
            mdt = (
                market_data_type
                if market_data_type is not None
                else self.market_data_type
            )
            self._requested_market_data_type = (
                market_data_type  # Track explicit request (None means default)
            )
            self.ib.reqMarketDataType(mdt)
            logger.info(
                f"Market data type set to {mdt} (explicitly requested: {market_data_type}, effective: {mdt})"
            )
        except Exception as e:
            logger.error(f"Failed to set market data type: {e}")

    async def _get_trading_hours(self, contract: Contract) -> tuple[str, str] | None:
        """
        Get trading hours string and timezone for a contract via reqContractDetails.

        Format examples:
        - "20260122:0400-20260122:2000;20260123:0400-20260123:2000" (new format from Gateway)
        - "NYSESTD;0930-1600" (old format)
        - "NYSESTD;0930-1600:CLOSED;20220101-20220102" (with closed dates)

        Returns:
            Tuple of (trading_hours, timezone_id) or None on error.
            Examples:
            - ("20260122:0930-20260122:1600", "US/Eastern") for US stocks
            - ("20260122:0900-20260122:1745", "MET") for German stocks
            - ("20260122:0900-20260123:1530", "Japan") for Japanese stocks
        """
        try:
            await self._ensure_connection()
            details = await self.ib.reqContractDetailsAsync(contract)
            if details and len(details) > 0:
                # ib_async returns ContractDetails directly, not wrapped in another object
                cd = details[0]
                trading_hours = cd.tradingHours
                timezone_id = cd.timeZoneId
                logger.debug(
                    f"Trading hours for {contract.symbol}: {trading_hours} (timezone: {timezone_id})"
                )
                return (trading_hours, timezone_id)
            logger.debug(f"No contract details available for {contract.symbol}")
            return None
        except Exception as e:
            logger.debug(f"Failed to get trading hours for {contract.symbol}: {e}")
            return None

    def _is_market_open(
        self, trading_hours: str | None, timezone_id: str | None = None
    ) -> bool | None:
        """Determine market-open status from TWS trading hours and timezone."""
        if not trading_hours:
            logger.debug("No trading hours information available")
            return None

        try:
            if timezone_id:
                try:
                    now = datetime.now(exchange_timezone(timezone_id))
                except Exception as e:
                    logger.warning(
                        f"Could not load timezone '{timezone_id}': {e}, using UTC"
                    )
                    now = datetime.now(UTC)
            else:
                now = datetime.now(exchange_timezone())
            return tws_trading_hours_open(trading_hours, now)
        except Exception as e:
            logger.warning(f"Error parsing trading hours '{trading_hours}': {e}")
            return None

    async def _get_market_open_status(self, contract: Contract) -> bool | None:
        """
        Get current market open status for a contract.
        Fetches trading hours and timezone, then determines if market is currently open.

        Returns:
            True if market is open, False if closed, None if unable to determine
        """
        try:
            result = await self._get_trading_hours(contract)
            if result:
                trading_hours, timezone_id = result
                return self._is_market_open(trading_hours, timezone_id)
            return None
        except Exception as e:
            logger.debug(f"Error determining market open status: {e}")
            return None

    async def _disconnect(self) -> None:
        """Disconnect if configured to do so."""
        if self.connect_on_request and self.ib.isConnected():
            self.ib.disconnect()
            self._connected = False
            logger.debug("Disconnected from IBKR")

    def _contract_for(
        self, root: str, sec_type: str = "stock", *, continuous: bool = False
    ) -> Contract:
        """Native IBKR contract for a canonical root and resolved type.

        Futures are returned unqualified (a concrete month needs
        `_resolve_contract`); `continuous=True` yields the `ContFuture` series.
        Index roots deviating from the primary listing live in
        `INDEX_ROOT_OVERRIDES`; unknown roots pass through.
        """
        kind = sec_type.lower()
        if kind == "index":
            native = INDEX_ROOT_OVERRIDES.get(root, root)
            return Index(native, self._get_index_exchange(native))
        if kind == "future":
            exchange = FUTURES_EXCHANGES.get(root, "")
            if continuous:
                return ContFuture(root, exchange=exchange)
            return Future(root, exchange=exchange)
        return Stock(root, "SMART", "USD")

    async def _resolve_contract(
        self, root: str, sec_type: str, *, continuous: bool = False
    ) -> Contract:
        """Concrete contract: the front-month future, or its continuous series."""
        if sec_type.lower() != "future":
            return self._contract_for(root, sec_type)
        if continuous and root in FUTURES_EXCHANGES:
            return self._contract_for(root, "future", continuous=True)
        front, _ = await self._front_month_future(root, "MarketData", "no_front_month")
        if continuous:
            return ContFuture(root, exchange=front.exchange)
        return front

    @staticmethod
    def _source_instrument(root: str, contract: Contract) -> str | None:
        """Native identifier actually queried, when it differs from the root."""
        native = contract.localSymbol or contract.symbol
        return native if native and native != root else None

    async def _fetch_bars(
        self,
        contract: Contract,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        extended_hours: bool,
    ) -> list[PriceBar]:
        """Request historical bars for an already resolved contract."""
        bar_size = self._map_interval(interval)
        duration_str = self._calculate_duration(start, end)
        source = self._source_instrument(symbol, contract)

        logger.info(
            f"Fetching historical prices for {symbol} ({interval}) from {start} to {end}"
        )

        # whatToShow='TRADES' gives OHLCV
        bars: list[BarData] = await self.ib.reqHistoricalDataAsync(
            contract,
            endDateTime=end,
            durationStr=duration_str,
            barSizeSetting=bar_size,
            whatToShow="TRADES",
            useRTH=not extended_hours,
            formatDate=1,  # Flow date as string
        )

        if not bars:
            # Usually an empty list implies no data
            return []

        result = []
        for b in bars:
            # Date is a date for '1 day' bars and a datetime for intraday bars.
            bar_start = b.date
            if isinstance(bar_start, date) and not isinstance(bar_start, datetime):
                bar_start = datetime.combine(bar_start, datetime.min.time())

            # Simplification: the bar end is not derived from the interval.
            bar_end = bar_start

            result.append(
                PriceBar(
                    symbol=symbol,
                    start=bar_start,
                    end=bar_end,
                    open=Decimal(str(b.open)),
                    high=Decimal(str(b.high)),
                    low=Decimal(str(b.low)),
                    close=Decimal(str(b.close)),
                    volume=int(b.volume),
                    provider="ibkr",
                    source_instrument=source,
                )
            )

        logger.info(f"Retrieved {len(result)} bars for {symbol}")
        return result

    async def get_historical_prices(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        extended_hours: bool = False,
        sec_type: str = "stock",
    ) -> list[PriceBar]:
        try:
            await self._ensure_connection()
            contract = await self._resolve_contract(symbol, sec_type, continuous=True)
            return await self._fetch_bars(
                contract, symbol, interval, start, end, extended_hours
            )
        except ProviderNotEntitledError as exc:
            exc.details.setdefault("symbol", canonical_symbol(symbol, sec_type))
            raise
        except Exception as e:
            logger.error(f"Error getting historical prices for {symbol}: {e}")
            if any(
                token in str(e).lower()
                for token in ("no market data permissions", "not subscribed", "354")
            ):
                raise not_entitled(
                    "ibkr",
                    symbol,
                    sec_type,
                    instrument=self._source_instrument(
                        symbol, self._contract_for(symbol, sec_type)
                    ),
                    message=e,
                ) from e
            raise ProviderError(f"IBKR error: {e}")
        finally:
            await self._disconnect()

    async def get_last_price(
        self, symbol: str, market_data_type: int | None = None, sec_type: str = "stock"
    ) -> PriceQuote:
        """
        Get the latest price quote for a stock, ETF, index or front-month future.

        Args:
            symbol: Canonical root (``AAPL``, ``SPX``, ``ES``); never prefixed
            market_data_type: 1=Live (Level 2), 2=Frozen (OPRA), 3=Delayed (default)
            sec_type: "stock", "etf", "index" or "future"

        Returns:
            PriceQuote with:
            - For Level 1 (Live): bid, ask, volume from real-time market data (requires subscription)
            - For Level 2/3 (Frozen/Delayed): Falls back to historical daily close price
              - price: Close from last trading day
              - bid/ask: NOT available (requires subscription for live bid/ask)
              - volume: NOT available in historical fallback

        Note:
            - Futures resolve the nearest non-expired contract; ``source_instrument``
              carries its local symbol (e.g. ``ESZ6``).
            - The historical fallback reuses the resolved contract, so an index
              stays an index and a future stays the same month.
            - A missing subscription raises ``ProviderNotEntitledError`` (403)
              once the configured fallbacks are exhausted.
        """
        entitlement_errors: list[str] = []
        handler_registered = False
        contract: Contract | None = None

        def on_entitlement_error(
            req_id: int, code: int, message: str, error_contract: Contract | None
        ) -> None:
            if code not in (354, 10089, 10091):
                return
            if (
                contract is not None
                and error_contract is not None
                and error_contract.conId not in (0, contract.conId)
            ):
                return
            entitlement_errors.append(f"{code}: {message}")

        def entitlement_error(details: Any = None) -> ProviderNotEntitledError:
            assert contract is not None
            message = entitlement_errors[-1] if entitlement_errors else None
            if message is None and isinstance(details, dict):
                message = details.get("error_string") or details.get("error")
            return not_entitled(
                "ibkr",
                symbol,
                sec_type,
                instrument=contract.localSymbol or contract.symbol,
                message=message or "Market data subscription required",
            )

        try:
            await self._ensure_connection()
            # Reset subscription errors from previous calls (e.g., from options queries)
            self._subscription_errors.clear()
            self._level1_subscription_error = False
            # Set market data type if explicitly requested (1=Live,2=Frozen,3=Delayed)
            if market_data_type is not None:
                await self._set_market_data_type(market_data_type)

            contract = await self._resolve_contract(symbol, sec_type)
            if sec_type.lower() != "future":
                # Qualify contract to get conId etc specific to SMART
                await self.ib.qualifyContractsAsync(contract)
                if not getattr(contract, "conId", 0):
                    # Unknown contract (e.g. bare SPX as a stock): not a provider fault.
                    raise DataNotFoundError(
                        "Symbol", canonical_symbol(symbol, sec_type)
                    )
            logger.debug(f"Resolved contract for {symbol}: {contract}")

            self.ib.errorEvent += on_entitlement_error
            handler_registered = True

            # Request snapshot using helper
            tickers = await self._get_tickers_snapshot([contract])

            # Should have data
            if not tickers:
                raise DataNotFoundError(
                    "MarketData", symbol, details={"reason": "No market data"}
                )
            ticker = tickers[0]

            # For Level 1: if any subscription error was recorded, abort as not entitled
            if (
                self._get_effective_market_data_type() == 1
                and self._subscription_errors
            ):
                details = self._subscription_errors[-1]
                # Reset flag for subsequent calls
                self._level1_subscription_error = False
                self._subscription_errors.clear()
                raise entitlement_error(details)

            # Use last price, or close, or mid...
            # If market is closed, look for 'close' or 'last'.
            # snapshot=True usually returns available data.
            logger.debug(f"Raw ticker for {symbol}: {ticker}")
            price: Any = ticker.last if self._is_valid(ticker.last) else ticker.close
            if not self._is_valid(price):
                price = ticker.close

            if not self._is_valid(price):
                # If Level 1 requested, abort instead of fallback
                if self._get_effective_market_data_type() == 1:
                    details = (
                        self._subscription_errors[-1]
                        if self._subscription_errors
                        else {"reason": "snapshot not available"}
                    )
                    # Reset flags for subsequent calls
                    self._level1_subscription_error = False
                    self._subscription_errors.clear()
                    raise entitlement_error(details)
                # Otherwise, fall back to historical data of the same contract
                effective_type = self._get_effective_market_data_type()
                logger.info(
                    f"Snapshot not available for {symbol} (market_data_type={effective_type}), falling back to historical daily data"
                )
                end_dt = datetime.now()
                start_dt = end_dt - timedelta(days=7)
                price = None
                fallback_error: Exception | None = None
                try:
                    bars = await self._fetch_bars(
                        contract, symbol, "1d", start_dt, end_dt, False
                    )
                    if bars:
                        last_bar = bars[-1]
                        price = last_bar.close
                        # Log detailed fallback info: date and close price
                        logger.info(
                            f"Using historical fallback for {symbol}: "
                            f"Date={last_bar.start.strftime('%Y-%m-%d')}, "
                            f"Close={last_bar.close}, "
                            f"Volume={last_bar.volume} "
                            f"(Note: bid/ask not available for Level 2/3 stocks without subscription)"
                        )
                    else:
                        logger.warning(f"No historical data available for {symbol}")
                except Exception as ex:
                    logger.warning(f"Fallback to historical data failed: {ex}")
                    fallback_error = ex
                if price is None:
                    # The fallback is exhausted: a recorded denial is an entitlement error
                    if entitlement_errors:
                        raise entitlement_error()
                    if fallback_error is not None:
                        raise fallback_error
                    # Never invent a price: a quote of 0 looks like real data.
                    raise DataNotFoundError(
                        "MarketData",
                        canonical_symbol(symbol, sec_type),
                        details={"reason": "No market data"},
                    )

            quote = PriceQuote(
                symbol=symbol,
                price=Decimal(str(price)),
                currency=contract.currency,
                timestamp=ticker.time if ticker.time else datetime.now(),
                provider="ibkr",
                bid=self._to_decimal(ticker.bid),
                ask=self._to_decimal(ticker.ask),
                volume=int(ticker.volume) if self._is_valid(ticker.volume) else 0,
                is_market_open=await self._get_market_open_status(contract),
                source_instrument=self._source_instrument(symbol, contract),
            )
            logger.info(f"Got quote for {symbol}: {quote}")
            return quote

        except ProviderNotEntitledError as exc:
            exc.details.setdefault("symbol", canonical_symbol(symbol, sec_type))
            raise
        except DataNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error getting last price for {symbol}: {e}")
            # If Level 1 was requested and subscription error occurred, signal provider not available
            if self._get_effective_market_data_type() == 1:
                raise ProviderError(f"IBKR error: {e}", code="PROVIDER_NOT_AVAILABLE")
            raise ProviderError(f"IBKR error: {e}")
        finally:
            if handler_registered:
                self.ib.errorEvent -= on_entitlement_error
            await self._disconnect()

    def _validate_volatility_request(
        self,
        sec_type: VolatilitySecType,
        ric: str | None,
        *,
        history: bool = False,
        tenor_days: VolatilityTenorDays = 30,
    ) -> None:
        if ric is not None:
            raise DataValidationError("The ric override is only supported by LSEG")
        if sec_type not in self.volatility_sec_types:
            raise DataValidationError(f"Invalid volatility security type: {sec_type}")
        if history:
            if tenor_days not in (30, 60, 90):
                raise DataValidationError("IV tenor must be 30, 60 or 90 days")
            if sec_type not in self.volatility_history_sec_types:
                raise CapabilityNotSupportedError(
                    "ibkr",
                    "history",
                    sec_type=sec_type,
                    tenor_days=tenor_days,
                    supported=sorted(self.volatility_history_sec_types),
                )
            if tenor_days not in self.volatility_tenors:
                raise CapabilityNotSupportedError(
                    "ibkr",
                    "history",
                    sec_type=sec_type,
                    tenor_days=tenor_days,
                    supported=sorted(self.volatility_tenors),
                )

    async def _volatility_contract(
        self, symbol: str, sec_type: VolatilitySecType
    ) -> tuple[Contract, ContractDetails | None]:
        root = symbol.upper()
        if sec_type != "future":
            contract = self._contract_for(root, sec_type)
            qualified = await self.ib.qualifyContractsAsync(contract)
            qualified_contract = qualified[0] if qualified else None
            if not isinstance(qualified_contract, Contract):
                raise DataNotFoundError("Contract", root)
            details = await self.ib.reqContractDetailsAsync(qualified_contract)
            return qualified_contract, details[0] if details else None

        return await self._front_month_future(root, "ImpliedVolatility", "no_iv_data")

    async def _front_month_future(
        self, root: str, entity: str, reason: str
    ) -> tuple[Contract, ContractDetails]:
        """Nearest non-expired contract of a futures root (7-day roll buffer)."""
        exchange = FUTURES_EXCHANGES.get(root)
        details = await self.ib.reqContractDetailsAsync(
            Future(root, exchange=exchange or "")
        )
        contracts = [
            (detail.contract, detail)
            for detail in details
            if detail.contract is not None and detail.contract.secType == "FUT"
        ]
        if exchange is None:
            exchanges = sorted(
                {
                    future_contract.exchange
                    for future_contract, _ in contracts
                    if future_contract.exchange
                }
            )
            if len(exchanges) != 1:
                raise DataValidationError(
                    "Unknown futures root must resolve to exactly one exchange",
                    details={"symbol": root, "exchanges": exchanges},
                )
        candidates = []
        for future_contract, detail in contracts:
            expiry = future_contract.lastTradeDateOrContractMonth.split(" ")[0]
            if len(expiry) != 8:
                expiry = getattr(detail, "realExpirationDate", "")
            try:
                last_trade = datetime.strptime(expiry, "%Y%m%d").date()
            except ValueError:
                continue
            candidates.append((last_trade, (future_contract, detail)))
        selected = select_front_month(candidates, date.today())
        if selected is None:
            raise DataNotFoundError(entity, root, details={"reason": reason})
        return selected

    @staticmethod
    def _volatility_error(exc: Exception, instrument: str, reason: str) -> AppError:
        if isinstance(exc, AppError):
            return exc
        message = str(exc).lower()
        details = {"instrument": instrument}
        if isinstance(exc, TimeoutError) or "timeout" in message:
            return ProviderTimeoutError("ibkr", details=details)
        if any(
            token in message
            for token in (
                "354",
                "10089",
                "not subscribed",
                "no permission",
                "not entitled",
                "no market data permissions",
            )
        ):
            return ProviderNotEntitledError(
                "ibkr", instrument=instrument, provider_message=str(exc)
            )
        if "hmds query returned no data" in message or "no data" in message:
            return DataNotFoundError(
                "ImpliedVolatility", instrument, details={"reason": reason}
            )
        if isinstance(exc, (ConnectionError, OSError)) or "connection" in message:
            return ProviderConnectionError(
                "IBKR implied volatility connection failed", details=details
            )
        return ProviderError(
            "Failed to retrieve IBKR implied volatility",
            details={**details, "error": str(exc)},
        )

    def _release_volatility_request(self, request_id: int | None) -> None:
        if request_id is None:
            return
        self._volatility_request_ids.discard(request_id)
        remaining = [
            error
            for error in self._subscription_errors
            if error.get("request_id") != request_id
        ]
        if len(remaining) != len(self._subscription_errors):
            self._subscription_errors = remaining
            self._level1_subscription_error = any(
                error.get("error_code") in (10089, 10091) for error in remaining
            )

    async def _request_implied_volatility(
        self, contract: Contract
    ) -> tuple[Decimal, Ticker]:
        errors: list[str] = []
        request_id: int | None = None

        def on_error(
            req_id: int, code: int, message: str, error_contract: Contract | None
        ) -> None:
            if code not in (354, 10089):
                return
            if request_id is not None:
                if req_id != request_id:
                    return
            elif error_contract is None or error_contract.conId != contract.conId:
                return
            errors.append(message)

        self.ib.errorEvent += on_error
        try:
            ticker = self.ib.reqMktData(contract, "106", False, False)
            request_id = self.ib.wrapper.ticker2ReqId.get("mktData", {}).get(ticker)
            if request_id is not None:
                self._volatility_request_ids.add(request_id)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + settings.IBKR_IV_TIMEOUT_SECONDS
            while True:
                if errors:
                    raise ProviderNotEntitledError(
                        "ibkr",
                        instrument=contract.localSymbol or contract.symbol,
                        provider_message=errors[-1],
                    )
                iv = quantize_iv(ticker.impliedVolatility)
                if iv is not None and iv > 0:
                    return iv, ticker
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise DataNotFoundError(
                        "ImpliedVolatility",
                        contract.localSymbol or contract.symbol,
                        details={"reason": "no_iv_data"},
                    )
                await asyncio.sleep(min(0.1, remaining))
        finally:
            try:
                self.ib.cancelMktData(contract)
            finally:
                self.ib.errorEvent -= on_error
                self._release_volatility_request(request_id)

    async def get_implied_volatility(
        self,
        symbol: str,
        sec_type: VolatilitySecType = "stock",
        ric: str | None = None,
    ) -> VolatilitySnapshot:
        """Fetch IBKR's combined 30-day IV model using a streaming tick 106."""
        self._validate_volatility_request(sec_type, ric)
        instrument = symbol.upper()
        used_delayed_fallback = False
        try:
            await self._ensure_connection()
            contract, details = await self._volatility_contract(symbol, sec_type)
            instrument = contract.localSymbol or contract.symbol
            await self._set_market_data_type(self.market_data_type)
            try:
                iv, ticker = await self._request_implied_volatility(contract)
            except Exception as exc:
                error = self._volatility_error(exc, instrument, "no_iv_data")
                if (
                    self.market_data_type != 1
                    or not self.fallback_on_subscription_error
                    or not isinstance(error, ProviderNotEntitledError)
                ):
                    if error is exc:
                        raise
                    raise error from exc
                used_delayed_fallback = True
                await self._set_market_data_type(3)
                iv, ticker = await self._request_implied_volatility(contract)

            as_of = None
            if ticker.time is not None:
                timezone_name = getattr(details, "timeZoneId", "") or "America/New_York"
                exchange_timezone: tzinfo
                try:
                    exchange_timezone = ZoneInfo(timezone_name)
                except ZoneInfoNotFoundError:
                    exchange_timezone = UTC
                timestamp = ticker.time
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=UTC)
                as_of = timestamp.astimezone(exchange_timezone).date()
            return VolatilitySnapshot(
                symbol=symbol.upper(),
                sec_type=sec_type,
                method="provider_model_30d",
                source_instrument=instrument,
                underlying=contract.symbol,
                underlying_name=getattr(details, "longName", None) or None,
                market=contract.primaryExchange or contract.exchange or None,
                as_of=as_of,
                implied=uniform_tenors(
                    {
                        30: ImpliedVolatilityTenor(tenor_days=30, iv=iv),
                    }
                ),
                provider="ibkr",
            )
        except ProviderNotEntitledError as exc:
            exc.details.setdefault("symbol", canonical_symbol(symbol, sec_type))
            raise
        except AppError:
            raise
        except Exception as exc:
            raise self._volatility_error(exc, instrument, "no_iv_data") from exc
        finally:
            if used_delayed_fallback:
                await self._set_market_data_type(self.market_data_type)
            await self._disconnect()

    async def get_implied_volatility_history(
        self,
        symbol: str,
        start: date,
        end: date,
        tenor_days: VolatilityTenorDays = 30,
        sec_type: VolatilitySecType = "stock",
        ric: str | None = None,
    ) -> VolatilityHistory:
        """Fetch daily stock/ETF/index IV; futures history is deliberately rejected."""
        self._validate_volatility_request(
            sec_type, ric, history=True, tenor_days=tenor_days
        )
        if start > end:
            raise DataValidationError("IV history start must not be after end")
        instrument = symbol.upper()
        errors: dict[int, str] = {}
        request_id: int | None = None

        def on_error(
            req_id: int, code: int, message: str, contract: Contract | None
        ) -> None:
            if code in (354, 10089) or any(
                token in message.lower()
                for token in (
                    "no permission",
                    "not entitled",
                    "no market data permissions",
                    "hmds query returned no data",
                )
            ):
                errors[req_id] = f"{code}: {message}"

        try:
            await self._ensure_connection()
            contract, _ = await self._volatility_contract(symbol, sec_type)
            instrument = contract.localSymbol or contract.symbol
            days = (end - start).days + 1
            duration = f"{days} D" if days <= 365 else f"{math.ceil(days / 365)} Y"
            end_time = (
                ""
                if end >= date.today()
                else datetime.combine(
                    end,
                    datetime.max.time().replace(microsecond=0),
                    ZoneInfo("America/New_York"),
                )
            )
            self.ib.errorEvent += on_error
            try:
                # The SDK's own timer swallows timeouts as an empty list; classify ours.
                bars = await asyncio.wait_for(
                    self.ib.reqHistoricalDataAsync(
                        contract,
                        endDateTime=end_time,
                        durationStr=duration,
                        barSizeSetting="1 day",
                        whatToShow="OPTION_IMPLIED_VOLATILITY",
                        useRTH=True,
                        formatDate=1,
                        timeout=0,
                    ),
                    timeout=getattr(self, "timeout_seconds", 60),
                )
                request_id = getattr(bars, "reqId", None)
            finally:
                self.ib.errorEvent -= on_error
            message = errors.get(request_id) if request_id is not None else None
            if message:
                raise self._volatility_error(
                    RuntimeError(message), instrument, "no_iv_history"
                )
            points = []
            for bar in bars:
                point_date = bar.date
                if isinstance(point_date, datetime):
                    point_date = point_date.date()
                elif isinstance(point_date, str):
                    point_date = date.fromisoformat(point_date)
                iv = quantize_iv(bar.close)
                if iv is not None and iv > 0 and start <= point_date <= end:
                    points.append(VolatilityPoint(date=point_date, iv=iv))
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
                provider="ibkr",
            )
        except ProviderNotEntitledError as exc:
            exc.details.setdefault("symbol", canonical_symbol(symbol, sec_type))
            raise
        except AppError:
            raise
        except Exception as exc:
            raise self._volatility_error(exc, instrument, "no_iv_history") from exc
        finally:
            self._release_volatility_request(request_id)
            await self._disconnect()

    async def _range_option_params(self, symbol: str) -> list[Any]:
        """Qualify the underlying once, then request all option classes/expiries."""
        timeout = getattr(self, "timeout_seconds", settings.PROVIDER_REQUEST_TIMEOUT)
        underlying = Stock(symbol, "SMART", "USD")
        qualified = await asyncio.wait_for(
            self.ib.qualifyContractsAsync(underlying), timeout=timeout
        )
        if not qualified or underlying.conId <= 0:
            raise DataNotFoundError("Symbol", symbol)
        tws_errors: list[tuple[int, str]] = []

        def on_error(
            _req_id: int, code: int, message: str, _contract: Contract | None
        ) -> None:
            if code < 2000 and code not in (10089, 10091):
                tws_errors.append((code, message))

        error_event = getattr(self.ib, "errorEvent", None)
        if error_event is not None:
            error_event += on_error
        try:
            params = await asyncio.wait_for(
                self.ib.reqSecDefOptParamsAsync(
                    underlying.symbol, "", underlying.secType, underlying.conId
                ),
                timeout=timeout,
            )
        finally:
            if error_event is not None:
                error_event -= on_error
        if tws_errors:
            code, message = tws_errors[-1]
            if code in (354, 10167, 10168):
                raise ProviderNotEntitledError(
                    "ibkr", instrument=symbol, provider_message=message
                )
            raise ProviderError(
                f"IBKR option definition request failed (error {code})",
                details={"error_code": code, "error": message},
            )
        if not isinstance(params, list):
            raise ProviderError("Invalid IBKR option definition payload")
        return params

    @staticmethod
    def _wrap_range_error(exc: Exception, symbol: str, sec_type: str) -> AppError:
        if isinstance(exc, AppError):
            if isinstance(exc, ProviderNotEntitledError):
                exc.details.setdefault("symbol", canonical_symbol(symbol, sec_type))
            return exc
        if isinstance(exc, TimeoutError):
            return ProviderTimeoutError("ibkr")
        if isinstance(exc, (ConnectionError, OSError)):
            return ProviderConnectionError(f"IBKR connection failed: {exc}")
        return ProviderError(f"IBKR option range failed: {type(exc).__name__}")

    @staticmethod
    def _range_definitions(
        chains: list[Any], start: date, end: date
    ) -> tuple[list[ExpirationInfo], dict[tuple[date, str], set[float]]]:
        """Reconcile exchange duplicates without merging trading classes."""
        strikes: dict[tuple[date, str], set[float]] = {}
        for chain in chains:
            trading_class = (getattr(chain, "tradingClass", "") or "").strip().upper()
            if not trading_class:
                raise ProviderError("IBKR option definition lacks trading class")
            for value in chain.expirations:
                try:
                    expiry = datetime.strptime(value, "%Y%m%d").date()
                except ValueError as exc:
                    raise ProviderError("Invalid IBKR option expiration") from exc
                if start <= expiry <= end:
                    strikes.setdefault((expiry, trading_class), set()).update(chain.strikes)
        entries = [
            ExpirationInfo(expiry=expiry, option_root=root, expiration_type="unknown")
            for expiry, root in sorted(strikes)
        ]
        return entries, strikes

    async def get_option_expirations(
        self, symbol: str, start: date, end: date, *, sec_type: str = "stock"
    ) -> list[ExpirationInfo]:
        if sec_type not in {"stock", "etf"}:
            raise CapabilityNotSupportedError(
                "ibkr", "option_expirations", sec_type=sec_type,
                supported=["stock", "etf"],
            )
        await self._ensure_connection()
        try:
            params = await self._range_option_params(symbol)
            return self._range_definitions(params, start, end)[0]
        except Exception as exc:
            raise self._wrap_range_error(exc, symbol, sec_type) from exc
        finally:
            await self._disconnect()

    async def get_option_chains(
        self, symbol: str, start: date, end: date, min_strike: Decimal,
        max_strike: Decimal, right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None, *, sec_type: str = "stock",
        expirations: list[ExpirationInfo] | None = None,
    ) -> list[ExpiryResult]:
        """One TWS connection/definition call, bounded qualification and snapshots."""
        if sec_type not in {"stock", "etf"}:
            raise CapabilityNotSupportedError(
                "ibkr", "option_chains", sec_type=sec_type,
                supported=["stock", "etf"],
            )
        await self._ensure_connection()
        try:
            self._subscription_errors.clear()
            self._level1_subscription_error = False
            await self._set_market_data_type(market_data_type)
            params = await self._range_option_params(symbol)
            listing, strikes = self._range_definitions(params, start, end)
            if len(listing) > settings.OPTION_RANGE_MAX_EXPIRATIONS:
                raise DataValidationError("Too many option expiry/root entries", {
                    "expirations": len(listing), "limit": settings.OPTION_RANGE_MAX_EXPIRATIONS,
                })
            if expirations is not None and {
                (info.expiry, info.option_root) for info in expirations
            } != {(info.expiry, info.option_root) for info in listing}:
                raise ProviderError("IBKR option definition changed during range request")
            side = ("C", "P") if right is None else (("C",) if right == "call" else ("P",))
            candidates: dict[tuple[date, str], list[Contract]] = {}
            for info in listing:
                root = info.option_root or ""
                key = (info.expiry, root)
                candidates[key] = [
                    Option(symbol, info.expiry.strftime("%Y%m%d"), strike, kind, "SMART",
                           tradingClass=root)
                    for strike in sorted(strikes[key])
                    if min_strike <= Decimal(str(strike)) <= max_strike
                    for kind in side
                ]
            qualified: dict[tuple[date, str], list[Contract]] = {key: [] for key in candidates}
            errors: dict[tuple[date, str], AppError] = {}
            for key, contracts in candidates.items():
                for offset in range(0, len(contracts), 50):
                    batch = contracts[offset: offset + 50]
                    try:
                        await self.ib.qualifyContractsAsync(*batch)
                    except (
                        ProviderNotEntitledError,
                        ProviderConnectionError,
                        ProviderNotAvailableError,
                        CapabilityNotSupportedError,
                    ) as exc:
                        if isinstance(exc, ProviderNotEntitledError):
                            exc.details.setdefault("symbol", canonical_symbol(symbol, sec_type))
                        raise
                    except (ConnectionError, OSError) as exc:
                        raise ProviderConnectionError(f"IBKR connection failed: {exc}") from exc
                    except Exception as exc:
                        errors[key] = ProviderError("IBKR option qualification failed")
                        logger.warning("IBKR option qualification failed: %s", type(exc).__name__)
                        break
                    qualified[key].extend(contract for contract in batch if contract.conId > 0)
            count = sum(len(items) for key, items in qualified.items() if key not in errors)
            if count > settings.OPTION_RANGE_MAX_CONTRACTS:
                raise DataValidationError("Too many selected option contracts", {
                    "contracts": count, "limit": settings.OPTION_RANGE_MAX_CONTRACTS,
                })
            results: list[ExpiryResult] = []
            for info in listing:
                key = (info.expiry, info.option_root or "")
                if key in errors:
                    results.append(ExpiryResult(info, error=errors[key]))
                    continue
                contracts = qualified[key]
                options: list[OptionQuote] = []
                failed = False
                for offset in range(0, len(contracts), 50):
                    batch = contracts[offset: offset + 50]
                    try:
                        tickers = await self._get_tickers_snapshot(
                            batch, skip_on_error=False, min_option_fraction=1.0
                        )
                    except (
                        ProviderNotEntitledError,
                        ProviderConnectionError,
                        ProviderNotAvailableError,
                        CapabilityNotSupportedError,
                    ) as exc:
                        if isinstance(exc, ProviderNotEntitledError):
                            exc.details.setdefault("symbol", canonical_symbol(symbol, sec_type))
                        raise
                    except (ConnectionError, OSError) as exc:
                        raise ProviderConnectionError(f"IBKR connection failed: {exc}") from exc
                    except Exception as exc:
                        errors[key] = ProviderError("IBKR option snapshot failed")
                        logger.warning("IBKR option snapshot failed: %s", type(exc).__name__)
                        failed = True
                        break
                    received = {ticker.contract.conId: ticker for ticker in tickers if ticker.contract}
                    for contract in batch:
                        ticker = received.get(contract.conId)
                        if ticker is None or all(
                            self._to_decimal(value) is None or self._to_decimal(value) == -1
                            for value in (ticker.last, ticker.close, ticker.bid, ticker.ask)
                        ):
                            failed = True
                            continue
                        options.append(self._option_quote_from_ticker(symbol, info.expiry, ticker))
                    if failed:
                        break
                if failed:
                    results.append(ExpiryResult(info, error=errors.get(key) or ProviderTimeoutError("ibkr")))
                else:
                    results.append(ExpiryResult(info, chain=OptionChain(
                        underlying_symbol=symbol, expiry=info.expiry,
                        options=options, provider="ibkr",
                    )))
            return results
        except Exception as exc:
            raise self._wrap_range_error(exc, symbol, sec_type) from exc
        finally:
            await self._disconnect()

    async def get_option_chain(
        self,
        symbol: str,
        expiry: date,
        min_strike: Decimal | None = None,
        max_strike: Decimal | None = None,
        right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None,
        *,
        sec_type: str = "stock",
        trading_class: str | None = None,
    ) -> OptionChain:
        if sec_type == "future":
            return await self._get_futures_option_chain(
                symbol.upper(),
                expiry,
                min_strike,
                max_strike,
                right,
                market_data_type,
                trading_class,
            )
        try:
            logger.info(
                f"Fetching option chain for {symbol} expiry {expiry} (market_data_type={market_data_type})"
            )
            await self._ensure_connection()

            # Set market data type if explicitly requested
            if market_data_type is not None:
                await self._set_market_data_type(market_data_type)

            # 1. Qualify underlying
            underlying = Stock(symbol, "SMART", "USD")
            await self.ib.qualifyContractsAsync(underlying)

            # 2. Get params
            chains = await self.ib.reqSecDefOptParamsAsync(
                underlying.symbol, "", underlying.secType, underlying.conId
            )

            if not chains:
                raise DataNotFoundError(
                    "OptionChain", symbol, details={"reason": "No option chain found"}
                )

            # Filter for specific expiry
            exp_str = expiry.strftime("%Y%m%d")

            relevant_strikes = set()

            # Accumulate all strikes that exist for this expiry across exchanges
            for c in chains:
                if exp_str in c.expirations:
                    relevant_strikes.update(c.strikes)

            if not relevant_strikes:
                all_expiries = sorted(
                    list(set(e for c in chains for e in c.expirations))
                )
                logger.warning(
                    f"No options found for {symbol} at expiry {exp_str}. Available: {all_expiries[:5]}... ({len(all_expiries)} total)"
                )
                return OptionChain(
                    underlying_symbol=symbol, expiry=expiry, options=[], provider="ibkr"
                )

            # Filter strikes
            sorted_strikes = sorted(list(relevant_strikes))
            if min_strike:
                sorted_strikes = [
                    k for k in sorted_strikes if Decimal(str(k)) >= min_strike
                ]
            if max_strike:
                sorted_strikes = [
                    k for k in sorted_strikes if Decimal(str(k)) <= max_strike
                ]

            # 3. Create Contract objects for all strikes (Call and Put)
            contracts = []
            for k in sorted_strikes:
                if right is None or right == "call":
                    contracts.append(Option(symbol, exp_str, k, "C", "SMART"))
                if right is None or right == "put":
                    contracts.append(Option(symbol, exp_str, k, "P", "SMART"))

            # 4. Request market data for them?
            # Doing snapshot for ALL might be slow.
            # Let's try to qualify them first (gets conIds)
            # Qualify in batches or one by one? Bulk is better.
            # However, if some are invalid, qualifyContractsAsync might fail or leave them without conId.
            # We must filter out those without conId before requesting data to avoid hashing errors.
            await self.ib.qualifyContractsAsync(*contracts)

            valid_contracts = [c for c in contracts if c.conId > 0]
            if len(valid_contracts) < len(contracts):
                logger.warning(
                    f"Optimization: Filtered {len(contracts) - len(valid_contracts)} invalid option contracts"
                )

            if not valid_contracts:
                logger.warning("No valid option contracts found after qualification")
                return OptionChain(
                    underlying_symbol=symbol, expiry=expiry, options=[], provider="ibkr"
                )

            tickers = await self._get_tickers_snapshot(valid_contracts)

            options_data = [
                self._option_quote_from_ticker(symbol, expiry, t) for t in tickers
            ]
            logger.info(f"Retrieved {len(options_data)} options for {symbol}")
            return OptionChain(
                underlying_symbol=symbol,
                expiry=expiry,
                options=options_data,
                provider="ibkr",
            )

        except ProviderNotEntitledError as exc:
            exc.details.setdefault("symbol", canonical_symbol(symbol, "stock"))
            raise
        except ProviderConnectionError:
            raise
        except Exception as e:
            logger.error(f"Error getting option chain for {symbol}: {e}")
            raise ProviderError(f"IBKR error: {e}")
        finally:
            await self._disconnect()

    def _option_quote_from_ticker(
        self, symbol: str, expiry: date, ticker: Ticker
    ) -> OptionQuote:
        contract = ticker.contract
        assert contract is not None
        greeks = self._extract_greeks(ticker)
        interest = (
            ticker.callOpenInterest if contract.right == "C" else ticker.putOpenInterest
        )
        return OptionQuote(
            symbol=contract.localSymbol,
            option_root=option_root(contract.tradingClass, contract.localSymbol),
            underlying_symbol=symbol,
            strike=Decimal(str(contract.strike)),
            expiry=expiry,
            type="call" if contract.right == "C" else "put",
            price=self._to_decimal(ticker.last)
            or self._to_decimal(ticker.close)
            or Decimal("0.0"),
            bid=self._to_decimal(ticker.bid) if ticker.bid != -1 else None,
            ask=self._to_decimal(ticker.ask) if ticker.ask != -1 else None,
            volume=int(ticker.volume) if self._is_valid(ticker.volume) else 0,
            open_interest=int(interest) if self._is_valid(interest) else None,
            implied_volatility=greeks["implied_volatility"],
            delta=greeks["delta"],
            gamma=greeks["gamma"],
            vega=greeks["vega"],
            theta=greeks["theta"],
            provider="ibkr",
        )

    def _futures_option_underlying_price(self, ticker: Ticker) -> Decimal | None:
        for value in (ticker.last, ticker.close):
            price = self._to_decimal(value)
            if price is not None and price.is_finite() and price != -1:
                return price
        return None

    async def _get_futures_option_chain(
        self,
        root: str,
        expiry: date,
        min_strike: Decimal | None,
        max_strike: Decimal | None,
        right: Literal["call", "put"] | None,
        market_data_type: int | None,
        trading_class: str | None,
    ) -> OptionChain:
        exchange = futures_option_exchange(root, "ibkr")
        symbol = canonical_symbol(root, "future")
        try:
            await self._ensure_connection()
            if market_data_type is not None:
                await self._set_market_data_type(market_data_type)
            exp_str = expiry.strftime("%Y%m%d")
            side = {"call": "C", "put": "P"}[right] if right else ""
            query = FuturesOption(root, exp_str, right=side, exchange=exchange)
            details = await asyncio.wait_for(
                self.ib.reqContractDetailsAsync(query),
                timeout=getattr(
                    self, "timeout_seconds", settings.PROVIDER_REQUEST_TIMEOUT
                ),
            )
            rows = [
                (row, contract)
                for row in details
                if (contract := row.contract) is not None
                and contract.secType == "FOP"
                and contract.conId > 0
                and (row.realExpirationDate or contract.lastTradeDateOrContractMonth)[
                    :8
                ]
                == exp_str
                and contract.right in {"C", "P"}
            ]
            selected = select_trading_class(
                root,
                expiry,
                (contract.tradingClass for _, contract in rows),
                trading_class,
            )
            if selected is None:
                return OptionChain(
                    underlying_symbol=symbol, expiry=expiry, options=[], provider="ibkr"
                )
            chosen = [
                (row, contract)
                for row, contract in rows
                if contract.tradingClass.upper() == selected
            ]
            _, series = chosen[0]
            terms = FuturesOptionTerms(
                selected,
                series.exchange or exchange,
                Decimal(series.multiplier) if series.multiplier else None,
            )
            if any(
                (contract.exchange or exchange) != terms.exchange
                or (Decimal(contract.multiplier) if contract.multiplier else None)
                != terms.multiplier
                for _, contract in chosen
            ):
                raise ProviderError("Inconsistent IBKR futures option terms")
            contracts: dict[tuple[Decimal, str], Contract] = {}
            for _, contract in chosen:
                strike = Decimal(str(contract.strike))
                if (
                    (side and contract.right != side)
                    or (min_strike is not None and strike < min_strike)
                    or (max_strike is not None and strike > max_strike)
                ):
                    continue
                if not contract.localSymbol:
                    raise ProviderError("Missing IBKR futures option local symbol")
                if not contract.exchange:
                    contract.exchange = terms.exchange
                existing = contracts.setdefault((strike, contract.right), contract)
                if existing.conId != contract.conId:
                    raise ProviderError(
                        "Multiple IBKR futures options for one strike and right"
                    )
            if not contracts:
                return terms.chain(root, expiry, "ibkr", [])

            underlying_ids = {row.underConId for row, _ in chosen if row.underConId > 0}
            if len(underlying_ids) > 1:
                raise ProviderError("Inconsistent IBKR futures option underlyings")
            conid = next(iter(underlying_ids), None)
            underlying = None
            batch = [contracts[key] for key in sorted(contracts)]
            if conid is not None:
                future = Future(conId=conid, exchange=terms.exchange)
                qualified = await self.ib.qualifyContractsAsync(future)
                underlying = next(
                    (
                        item
                        for item in qualified
                        if isinstance(item, Contract) and item.conId == conid
                    ),
                    None,
                )
                if underlying is not None:
                    batch.insert(0, underlying)

            options = []
            underlying_price = None
            for ticker in await self._get_tickers_snapshot(batch):
                contract = ticker.contract
                if contract is None:
                    continue
                if contract.secType == "FOP":
                    options.append(
                        self._option_quote_from_ticker(symbol, expiry, ticker)
                    )
                elif conid is not None and contract.conId == conid:
                    underlying_price = self._futures_option_underlying_price(ticker)
            return terms.chain(
                root,
                expiry,
                "ibkr",
                options,
                underlying_contract=(underlying.localSymbol or None)
                if underlying
                else None,
                underlying_price=underlying_price,
            )
        except ProviderNotEntitledError as exc:
            exc.details.setdefault("symbol", symbol)
            exc.details.setdefault("sec_type", "future")
            raise
        except TimeoutError as exc:
            raise ProviderTimeoutError("ibkr", {"symbol": symbol}) from exc
        except AppError:
            raise
        except Exception as exc:
            raise ProviderError(f"IBKR error: {exc}") from exc
        finally:
            await self._disconnect()

    async def get_option_quote(
        self, symbol: str, option_id: str, market_data_type: int | None = None
    ) -> OptionQuote:
        """
        Get a specific option quote.

        Args:
            symbol: Underlying symbol
            option_id: The contract localSymbol or unique identifier
            market_data_type: Market data type (1=Live, 2=Frozen, 3=Delayed, default from config)
        """
        try:
            logger.info(
                f"Fetching option quote for {symbol} id {option_id} (market_data_type={market_data_type})"
            )
            await self._ensure_connection()

            # Set market data type if explicitly requested
            if market_data_type is not None:
                await self._set_market_data_type(market_data_type)

            # We need to define contract. If we have localSymbol, we can use it.
            # But we also need exchange etc.
            contract = Contract()
            contract.symbol = (
                symbol  # Underlying? No, for Option, symbol is underlying.
            )
            contract.secType = "OPT"
            contract.localSymbol = option_id  # Try this
            contract.exchange = "SMART"
            contract.currency = "USD"

            await self.ib.qualifyContractsAsync(contract)

            if not contract.conId:
                # Try searching by parsing?
                # Maybe option_id is more descriptive?
                raise DataNotFoundError("OptionContract", option_id)

            tickers = await self._get_tickers_snapshot([contract], skip_on_error=True)
            ticker = tickers[0] if tickers else None

            if not ticker:
                raise DataNotFoundError(
                    "MarketData", option_id, details={"reason": "No market data"}
                )

            greeks = self._extract_greeks(ticker)

            # open_interest: Use callOpenInterest or putOpenInterest based on contract right
            if contract.right == "C" and self._is_valid(ticker.callOpenInterest):
                open_interest_val = int(ticker.callOpenInterest)
            elif contract.right == "P" and self._is_valid(ticker.putOpenInterest):
                open_interest_val = int(ticker.putOpenInterest)
            else:
                open_interest_val = None

            return OptionQuote(
                symbol=contract.localSymbol,
                option_root=option_root(contract.tradingClass, contract.localSymbol),
                underlying_symbol=symbol,
                strike=Decimal(str(contract.strike)),
                expiry=datetime.strptime(
                    contract.lastTradeDateOrContractMonth, "%Y%m%d"
                ).date(),
                type="call" if contract.right == "C" else "put",
                # Try last, then close as fallback for price
                price=self._to_decimal(ticker.last)
                or self._to_decimal(ticker.close)
                or Decimal("0.0"),
                # Only include bid/ask if valid (not -1)
                bid=self._to_decimal(ticker.bid) if ticker.bid != -1 else None,
                ask=self._to_decimal(ticker.ask) if ticker.ask != -1 else None,
                volume=int(ticker.volume) if self._is_valid(ticker.volume) else 0,
                open_interest=open_interest_val,
                implied_volatility=greeks["implied_volatility"],
                delta=greeks["delta"],
                gamma=greeks["gamma"],
                vega=greeks["vega"],
                theta=greeks["theta"],
                provider="ibkr",
            )

        except ProviderNotEntitledError as exc:
            exc.details.setdefault("symbol", canonical_symbol(symbol, "stock"))
            raise
        except Exception as e:
            logger.error(f"Error getting option quote {option_id}: {e}")
            raise ProviderError(f"IBKR error: {e}")
        finally:
            await self._disconnect()

    def _map_interval(self, interval: str) -> str:
        # Common mappings
        if interval == "1m":
            return "1 min"
        if interval == "2m":
            return "2 mins"
        if interval == "5m":
            return "5 mins"
        if interval == "15m":
            return "15 mins"
        if interval == "30m":
            return "30 mins"
        if interval == "1h":
            return "1 hour"
        if interval == "1d":
            return "1 day"
        if interval == "1w":
            return "1 week"

        raise ProviderError(
            f"Unsupported interval '{interval}' for IBKR provider.",
            details={
                "supported_intervals": list(NATIVE_INTERVALS),
            },
        )

    def _calculate_duration(self, start: datetime, end: datetime) -> str:
        diff = end - start
        if diff.days >= 365:
            years = diff.days // 365
            return f"{years + 1} Y"  # Approx
        if diff.days >= 30:
            months = diff.days // 30
            return f"{months + 1} M"
        if diff.days >= 1:
            return f"{diff.days + 1} D"

        # Less than 1 day
        seconds = diff.total_seconds()
        return f"{int(seconds) + 60} S"

    def _get_index_exchange(self, symbol: str) -> str:
        """Get primary exchange for index symbols."""
        return INDEX_EXCHANGES.get(symbol.upper(), "CBOE")

    # ==================== Company Data Methods ====================

    async def get_company_profile(self, symbol: str) -> CompanyProfile:
        """
        Fetch company profile from IBKR.
        Note: IBKR provides limited company data. This includes basic contract information.
        For detailed fundamentals, use LSEG provider.
        """
        await self._ensure_connection()

        try:
            contract = Stock(symbol, "SMART", "USD")
            qualified: list[Contract] = cast(
                list[Contract], await self.ib.qualifyContractsAsync(contract)
            )

            if not qualified or not qualified[0]:
                raise DataNotFoundError(
                    "Company",
                    symbol,
                    details={"reason": "Contract could not be qualified"},
                )

            qualified_contract = qualified[0]

            return CompanyProfile(
                symbol=symbol,
                name=getattr(qualified_contract, "longName", symbol),
                exchange=qualified_contract.exchange or "UNKNOWN",
                currency=qualified_contract.currency or "USD",
                provider="ibkr",
            )

        except DataNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error fetching company profile for {symbol} from IBKR: {e}")
            raise ProviderError(
                f"IBKR company lookup failed for {symbol}", details={"error": str(e)}
            )

    async def search_companies(self, query: str) -> list[CompanySummary]:
        """
        Search for companies in IBKR.
        Note: IBKR does not provide a search API. This attempts to qualify the query as a symbol.
        For full company search, use LSEG provider.
        """
        await self._ensure_connection()

        try:
            # Try to treat query as a symbol
            contract = Stock(query.upper(), "SMART", "USD")
            qualified: list[Contract] = cast(
                list[Contract], await self.ib.qualifyContractsAsync(contract)
            )

            if not qualified or not qualified[0]:
                return []

            qualified_contract = qualified[0]

            return [
                CompanySummary(
                    symbol=query.upper(),
                    name=getattr(qualified_contract, "longName", query.upper()),
                    exchange=qualified_contract.exchange or "UNKNOWN",
                    provider="ibkr",
                )
            ]

        except Exception as e:
            logger.warning(f"Error searching companies in IBKR for '{query}': {e}")
            return []

    async def get_company_news(
        self,
        symbol: str,
        from_date: date,
        to_date: date,
        limit: int = 20,
        offset: int = 0,
        language: str = "en",
        category: str | None = None,
    ) -> list[NewsArticle]:
        """Get news articles for a company from IBKR."""
        await self._ensure_connection()

        try:
            # 1. Create and qualify contract
            contract = Stock(symbol, "SMART", "USD")
            qualified: list[Contract] = cast(
                list[Contract], await self.ib.qualifyContractsAsync(contract)
            )
            if not qualified:
                raise DataNotFoundError("Contract", symbol)

            qualified_contract = qualified[0]

            # 2. Request historical news from IBKR
            news_items = cast(
                list[HistoricalNews],
                await self.ib.reqHistoricalNewsAsync(
                    conId=qualified_contract.conId,
                    providerCodes="",  # All news providers
                    startDateTime=f"{from_date.isoformat()} 00:00:00",
                    endDateTime=f"{to_date.isoformat()} 23:59:59",
                    totalResults=limit + offset,
                ),
            )

            if not news_items:
                return []

            # 3. Apply offset and limit
            news_items = news_items[offset : offset + limit]

            # 4. Parse news items
            articles = []
            for item in news_items:
                article_id = f"ibkr:{item.articleId}"

                # Parse timestamp
                published_at = (
                    item.time.replace(tzinfo=datetime.now().astimezone().tzinfo)
                    if not item.time.tzinfo
                    else item.time
                )

                # 5. Detect category from headline (IBKR doesn't provide explicit categories)
                title_lower = item.headline.lower()
                article_category = None
                if (
                    "earnings" in title_lower
                    or "profit" in title_lower
                    or "revenue" in title_lower
                ):
                    article_category = "earnings"
                elif (
                    "merger" in title_lower
                    or "acquisition" in title_lower
                    or "buyout" in title_lower
                ):
                    article_category = "merger"
                elif (
                    "product" in title_lower
                    or "launch" in title_lower
                    or "release" in title_lower
                ):
                    article_category = "product"
                elif (
                    "lawsuit" in title_lower
                    or "regulation" in title_lower
                    or "sec" in title_lower
                ):
                    article_category = "legal"

                # 6. Apply category filter
                if category and article_category != category:
                    continue

                # 7. Create article object
                articles.append(
                    NewsArticle(
                        article_id=article_id,
                        title=item.headline,
                        summary=item.headline,  # IBKR doesn't provide separate summary
                        published_at=published_at,
                        source=item.providerCode,
                        url="",  # IBKR doesn't provide direct URLs
                        full_text=None,  # Not available in historical news
                        category=article_category,
                        image=None,
                        sentiment=None,
                    )
                )

            return articles

        except DataNotFoundError:
            raise
        except Exception as e:
            logger.error(f"IBKR news error for {symbol}: {e}")
            raise ProviderError(f"Failed to fetch news from IBKR: {e!s}")
            return []
