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
import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, cast
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.models.common import MarketStatus
from app.models.company import CompanyProfile, CompanySummary
from app.models.options import ExpirationInfo, ExpiryResult, OptionChain, OptionQuote
from app.models.price import PriceBar, PriceQuote
from app.providers.base import (
    BaseCompanyProvider,
    BaseOptionsProvider,
    BasePriceProvider,
)
from app.providers.credentials import get_provider_credential_sync
from app.utils.errors import (
    AppError,
    DataNotFoundError,
    DataValidationError,
    ProviderError,
    ProviderNotEntitledError,
    map_httpx_http_error,
    not_entitled,
)
from app.utils.option_symbols import occ_option_root

logger = logging.getLogger(__name__)

_API_KEY_PARAM = re.compile(r"(apiKey=)[^&\s'\"]+", re.IGNORECASE)


def _wrap_error(context: str, exc: Exception, identifier: str) -> AppError:
    """Map an unexpected Polygon failure to an `AppError` without leaking the API key.

    HTTP status errors use the shared mapping (404 -> not found, 429 -> 503), so a
    rate limit is no longer reported as an internal 500.
    """
    if isinstance(exc, AppError):
        return exc
    if isinstance(exc, httpx.HTTPStatusError):
        return map_httpx_http_error(
            provider="polygon", error=exc, entity="Ticker", identifier=identifier
        )
    message = _API_KEY_PARAM.sub(r"\1***", str(exc))
    return ProviderError(f"{context}: {message}")


def _is_not_entitled(resp: Any) -> bool:
    """HTTP 403 or a ``NOT_AUTHORIZED`` body: the plan does not cover the request.

    Invalid keys answer 401 and stay ordinary provider errors.
    """
    if resp.status_code == 403:
        return True
    try:
        body = resp.json()
    except Exception:
        return False
    return isinstance(body, dict) and body.get("status") == "NOT_AUTHORIZED"


def _snapshot_price(
    row: dict[str, Any], day: dict[str, Any], last_quote: dict[str, Any]
) -> Decimal:
    """Read Polygon snapshot price across live (`day.close`, `last_trade`, `midpoint`) and legacy fields."""
    last_trade = row.get("last_trade")
    candidates = (
        day.get("last_price"),
        day.get("close"),
        last_trade.get("price") if isinstance(last_trade, dict) else None,
        last_quote.get("midpoint"),
    )
    for value in candidates:
        if value is not None:
            return Decimal(str(value))
    return Decimal(0)


def _message(resp: Any) -> str | None:
    try:
        body = resp.json()
        if isinstance(body, dict):
            message = body.get("message")
            if isinstance(message, str):
                return message
    except Exception:
        pass
    text = getattr(resp, "text", None)
    return text if isinstance(text, str) else None


class PolygonProvider(BasePriceProvider, BaseOptionsProvider, BaseCompanyProvider):
    """Polygon.io provider for US stocks, ETFs, indices and options.

    Indices use the ``I:`` ticker (snapshot for the last price, aggregates for
    history, and as option-chain underlying). Futures are a separate Polygon
    product and are not declared. Missing plan access (HTTP 403 or
    ``NOT_AUTHORIZED``) raises ``ProviderNotEntitledError`` once the previous-close
    fallback has been tried.
    """

    native_intervals = frozenset({"1m", "5m", "1h", "1d"})

    price_sec_types = frozenset({"stock", "etf", "index"})
    price_history_sec_types = frozenset({"stock", "etf", "index"})
    option_underlying_sec_types = frozenset({"stock", "etf", "index"})

    def __init__(self) -> None:
        self.api_key: str | None = None
        self.base_url = settings.POLYGON_BASE_URL
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=10.0)

    async def _get_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        self.api_key = await asyncio.to_thread(
            get_provider_credential_sync, "polygon", "api_key"
        )
        return self.api_key

    def forget_api_key(self) -> None:
        """Drop the cached key so that the next request reads the stored one."""
        self.api_key = None

    async def close(self) -> None:
        await self._client.aclose()

    async def test_connection(self) -> dict[str, Any]:
        """Validate Polygon API key with a lightweight previous-close request."""
        try:
            api_key = await self._get_api_key()
            response = await self._client.get(
                "/v2/aggs/ticker/AAPL/prev",
                params={"apiKey": api_key, "adjusted": "true"},
            )

            if response.status_code == 200:
                return {
                    "status_code": 200,
                    "success": True,
                    "message": "Polygon API key valid",
                    "details": {"endpoint": "/v2/aggs/ticker/AAPL/prev"},
                }
            if response.status_code in (401, 403):
                return {
                    "status_code": 401,
                    "success": False,
                    "message": "Invalid Polygon API key",
                    "details": {
                        "status_code": response.status_code,
                        "response": response.text[:500],
                    },
                }

            return {
                "status_code": 503,
                "success": False,
                "message": "Polygon service unavailable",
                "details": {
                    "status_code": response.status_code,
                    "response": response.text[:500],
                },
            }
        except httpx.TimeoutException as exc:
            return {
                "status_code": 503,
                "success": False,
                "message": "Polygon service unavailable",
                "details": {"error": str(exc), "reason": "timeout"},
            }
        except Exception as exc:
            return {
                "status_code": 503,
                "success": False,
                "message": "Polygon service unavailable",
                "details": {"error": str(exc)},
            }

    def _format_ticker(self, symbol: str, sec_type: str) -> str:
        """Format symbol for Polygon API."""
        symbol = symbol.upper()
        kind = sec_type.lower()
        if kind == "option":
            # Polygon options use O: prefix
            if not symbol.startswith("O:"):
                return f"O:{symbol}"
        if kind == "index" and not symbol.startswith("I:"):
            return f"I:{symbol}"
        return symbol

    async def _option_pages(
        self, path: str, params: dict[str, Any], symbol: str, sec_type: str
    ) -> list[dict[str, Any]]:
        """Follow all Polygon pages without allowing an upstream next_url to change hosts."""
        key = await self._get_api_key()
        ticker = self._format_ticker(symbol, sec_type)
        url: str | None = path
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        while url is not None:
            parsed = urlparse(url)
            if parsed.netloc and (parsed.scheme != "https" or parsed.netloc != urlparse(self.base_url).netloc):
                raise ProviderError("Invalid Polygon options pagination URL")
            if url in seen:
                raise ProviderError("Polygon options pagination loop")
            seen.add(url)
            response = await self._client.get(
                url, params={**params, "apiKey": key} if url == path else {"apiKey": key}
            )
            if _is_not_entitled(response):
                raise not_entitled("polygon", symbol, sec_type, instrument=ticker, message=_message(response))
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("results", []), list):
                raise ProviderError("Invalid Polygon option results")
            page = payload.get("results", [])
            if any(not isinstance(item, dict) for item in page):
                raise ProviderError("Invalid Polygon option contract entry")
            rows.extend(page)
            raw_next = payload.get("next_url")
            if raw_next is not None and not isinstance(raw_next, str):
                raise ProviderError("Invalid Polygon options pagination URL")
            url = raw_next or None
        return rows

    @staticmethod
    def _source_instrument(symbol: str, ticker: str) -> str | None:
        return ticker if ticker != symbol.upper() else None

    async def _get_index_snapshot(
        self, symbol: str, ticker: str, sec_type: str
    ) -> PriceQuote | None:
        """Index value from the indices snapshot, or None when the plan lacks it."""
        resp = await self._client.get(
            "/v3/snapshot/indices",
            params={"apiKey": await self._get_api_key(), "ticker.any_of": ticker},
        )
        if _is_not_entitled(resp):
            return None
        resp.raise_for_status()
        results = resp.json().get("results") or []
        entry = results[0] if results else None
        if not entry:
            raise DataNotFoundError("Ticker", ticker)
        if entry.get("error"):
            return None
        value = entry.get("value")
        if value is None:
            value = (entry.get("session") or {}).get("close")
        if value is None:
            raise DataNotFoundError("PriceData", ticker)
        updated = entry.get("last_updated")
        return PriceQuote(
            symbol=symbol.upper(),
            price=Decimal(str(value)),
            currency="USD",
            timestamp=datetime.fromtimestamp(updated / 1e9, tz=UTC)
            if updated
            else datetime.now(UTC),
            provider="polygon",
            source_instrument=ticker,
        )

    async def get_last_price(
        self, symbol: str, market_data_type: int | None = None, sec_type: str = "stock"
    ) -> PriceQuote:
        ticker = self._format_ticker(symbol, sec_type)
        api_key = await self._get_api_key()

        url = f"/v2/last/nbbo/{ticker}"
        params = {"apiKey": api_key}

        try:
            if sec_type.lower() == "index":
                # NBBO is an equities endpoint; indices have a value snapshot.
                quote = await self._get_index_snapshot(symbol, ticker, sec_type)
                if quote is not None:
                    return quote
                logger.info(
                    f"Polygon index snapshot not covered for {ticker}. Attempting fallback to Previous Close..."
                )
                return await self._get_last_price_fallback(symbol, ticker, sec_type)

            resp = await self._client.get(url, params=params)

            # Handle 403 Forbidden - likely Free Tier trying to access real-time NBBO
            if resp.status_code == 403:
                logger.info(
                    f"Polygon NBBO restricted (403) for {ticker}. Attempting fallback to Previous Close..."
                )
                return await self._get_last_price_fallback(symbol, ticker, sec_type)

            if resp.status_code == 404:
                raise DataNotFoundError("Ticker", ticker)

            resp.raise_for_status()

            data = resp.json().get("results", {})
            if not data:
                raise DataNotFoundError("PriceData", ticker)

            price = Decimal(str(data.get("p", 0) or data.get("P", 0)))
            bid = Decimal(str(data.get("b", 0) or data.get("B", 0)))
            ask = Decimal(str(data.get("a", 0) or data.get("A", 0)))

            timestamp_ns = data.get("t", 0) or data.get("T", 0)
            timestamp = (
                datetime.fromtimestamp(timestamp_ns / 1e9)
                if timestamp_ns
                else datetime.now()
            )

            return PriceQuote(
                symbol=symbol.upper(),
                price=price,
                currency="USD",
                bid=bid,
                ask=ask,
                timestamp=timestamp,
                provider="polygon",
            )
        except (DataNotFoundError, ProviderNotEntitledError):
            raise
        except Exception as e:
            logger.error(f"Polygon API error: {e}", exc_info=True)
            raise _wrap_error("Polygon API error", e, symbol) from e

    async def _get_last_price_fallback(
        self, symbol: str, ticker: str, sec_type: str = "stock"
    ) -> PriceQuote:
        """Fallback for free tier users using the Previous Close endpoint."""
        api_key = await self._get_api_key()
        url = f"/v2/aggs/ticker/{ticker}/prev"
        params = {"apiKey": api_key, "adjusted": "true"}

        try:
            resp = await self._client.get(url, params=params)
            if _is_not_entitled(resp):
                raise not_entitled(
                    "polygon",
                    symbol,
                    sec_type,
                    instrument=ticker,
                    message=_message(resp),
                )
            resp.raise_for_status()

            results = resp.json().get("results", [])
            if not results:
                raise DataNotFoundError("FallbackPriceData", ticker)

            data = results[0]
            return PriceQuote(
                symbol=symbol.upper(),
                price=Decimal(str(data["c"])),
                currency="USD",
                bid=None,
                ask=None,
                timestamp=datetime.fromtimestamp(data["t"] / 1000),
                provider="polygon (delayed/prev)",
                source_instrument=self._source_instrument(symbol, ticker),
            )
        except (DataNotFoundError, ProviderNotEntitledError):
            raise
        except Exception as e:
            logger.error(f"Polygon fallback failed: {e}")
            raise _wrap_error("Polygon fallback failed", e, symbol) from e

    async def get_historical_prices(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        extended_hours: bool = False,
        sec_type: str = "stock",
    ) -> list[PriceBar]:
        ticker = self._format_ticker(symbol, sec_type)
        api_key = await self._get_api_key()

        # Map MDH interval to Polygon
        multiplier = 1
        timespan = "day"

        if interval == "1m":
            timespan = "minute"
        elif interval == "5m":
            multiplier = 5
            timespan = "minute"
        elif interval == "1h":
            timespan = "hour"
        elif interval == "1d":
            timespan = "day"
        else:
            raise ProviderError(
                f"Unsupported interval '{interval}' for Polygon provider.",
                details={"supported_intervals": ["1m", "5m", "1h", "1d"]},
            )

        from_str = start.strftime("%Y-%m-%d")
        to_str = end.strftime("%Y-%m-%d")

        url = f"/v2/aggs/ticker/{ticker}/range/{multiplier}/{timespan}/{from_str}/{to_str}"
        params = {"apiKey": api_key, "adjusted": "true", "sort": "asc"}

        try:
            resp = await self._client.get(url, params=params)
            if _is_not_entitled(resp):
                raise not_entitled(
                    "polygon",
                    symbol,
                    sec_type,
                    instrument=ticker,
                    message=_message(resp),
                )
            resp.raise_for_status()

            results = resp.json().get("results", [])
            bars = []
            for r in results:
                bar_start = datetime.fromtimestamp(r["t"] / 1000, tz=UTC)
                # For daily bars, 'end' is roughly same day, but MDH expects a range
                # We'll set end to start + interval logic
                bars.append(
                    PriceBar(
                        symbol=symbol.upper(),
                        start=bar_start,
                        end=bar_start,  # Simplified for now
                        open=Decimal(str(r["o"])),
                        high=Decimal(str(r["h"])),
                        low=Decimal(str(r["l"])),
                        close=Decimal(str(r["c"])),
                        volume=int(r["v"]),
                        provider="polygon",
                        source_instrument=self._source_instrument(symbol, ticker),
                    )
                )
            if not extended_hours and interval in ["1m", "5m", "1h"]:
                bars = self._filter_rth(bars)

            return bars
        except ProviderNotEntitledError:
            raise
        except Exception as e:
            logger.error(f"Polygon Aggs error: {e}")
            raise _wrap_error("Polygon Aggs error", e, symbol) from e

    def _filter_rth(self, bars: list[PriceBar]) -> list[PriceBar]:
        """Filter out extended trading hours. Keeps only 09:30-16:00 ET."""
        from datetime import time
        from zoneinfo import ZoneInfo

        filtered = []
        tz = ZoneInfo("America/New_York")
        market_open = time(9, 30)
        market_close = time(16, 0)

        for bar in bars:
            # Convert naive UTC or aware UTC to NY time
            if bar.start.tzinfo is None:
                ny_time = bar.start.replace(tzinfo=UTC).astimezone(tz)
            else:
                ny_time = bar.start.astimezone(tz)

            # Filter Monday (0) to Friday (4) and within trading hours
            if ny_time.weekday() < 5 and market_open <= ny_time.time() < market_close:
                filtered.append(bar)

        return filtered

    async def get_option_chain(
        self,
        symbol: str,
        expiry: date,
        min_strike: Decimal | None = None,
        max_strike: Decimal | None = None,
        right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None,
        **kwargs: Any,
    ) -> OptionChain:
        """Fetch option chain using Polygon Snapshots."""
        sec_type = str(kwargs.get("sec_type", "stock"))
        underlying = self._format_ticker(symbol, sec_type)
        url = f"/v3/snapshot/options/{underlying}"
        params: dict[str, str | int] = {
            "expiration_date": expiry.isoformat(),
            "limit": 250,
        }

        try:
            results = await self._option_pages(url, params, symbol, sec_type)
            quotes = []
            for r in results:
                details = r.get("details", {})
                greeks = r.get("greeks", {})

                strike = Decimal(str(details.get("strike_price", 0)))
                side: Literal["call", "put"] = "call" if details.get("contract_type") == "call" else "put"
                if (min_strike is not None and strike < min_strike) or (
                    max_strike is not None and strike > max_strike
                ) or (right is not None and side != right):
                    continue

                ticker = r.get("ticker") or details.get("ticker")
                day = r.get("day") or {}
                last_quote = r.get("last_quote") or {}
                quotes.append(
                    OptionQuote(
                        symbol=ticker,
                        option_root=occ_option_root(ticker),
                        underlying_symbol=symbol.upper(),
                        strike=strike,
                        expiry=date.fromisoformat(details.get("expiration_date")),
                        type=side,
                        price=_snapshot_price(r, day, last_quote),
                        bid=Decimal(str(last_quote.get("bid", 0) or 0)),
                        ask=Decimal(str(last_quote.get("ask", 0) or 0)),
                        volume=int(day.get("volume", 0) or 0),
                        open_interest=int(r.get("open_interest", 0) or 0),
                        delta=float(greeks.get("delta", 0) or 0),
                        gamma=float(greeks.get("gamma", 0) or 0),
                        theta=float(greeks.get("theta", 0) or 0),
                        vega=float(greeks.get("vega", 0) or 0),
                        implied_volatility=float(r.get("implied_volatility", 0) or 0),
                        provider="polygon",
                    )
                )

            return OptionChain(
                underlying_symbol=symbol.upper(),
                expiry=expiry,
                options=quotes,
                provider="polygon",
            )
        except ProviderNotEntitledError:
            raise
        except Exception as e:
            logger.error("Polygon Snapshot error (%s)", type(e).__name__)
            raise _wrap_error("Polygon Snapshot error", e, symbol) from e

    async def get_option_expirations(
        self, symbol: str, start: date, end: date, *, sec_type: str = "stock"
    ) -> list[ExpirationInfo]:
        """Page every reference contract, preserving its OCC root."""
        # Polygon's reference contracts endpoint expects the bare symbol (SPX, not I:SPX).
        params = {
            "underlying_ticker": symbol.upper(),
            "expiration_date.gte": start.isoformat(),
            "expiration_date.lte": end.isoformat(),
            "limit": 1000,
        }
        try:
            contracts = await self._option_pages(
                "/v3/reference/options/contracts", params, symbol, sec_type
            )
            entries: dict[tuple[date, str], ExpirationInfo] = {}
            for contract in contracts:
                expiry = date.fromisoformat(contract["expiration_date"])
                root = occ_option_root(contract.get("ticker"))
                if root is None:
                    raise ProviderError("Polygon option contract lacks an OCC root")
                if start <= expiry <= end:
                    entries[expiry, root] = ExpirationInfo(
                        expiry=expiry, option_root=root, expiration_type="unknown"
                    )
            return [entries[key] for key in sorted(entries)]
        except ProviderNotEntitledError:
            raise
        except Exception as exc:
            raise _wrap_error("Polygon option expiration listing failed", exc, symbol) from exc

    async def get_option_chains(
        self, symbol: str, start: date, end: date, min_strike: Decimal,
        max_strike: Decimal, right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None, *, sec_type: str = "stock",
        expirations: list[ExpirationInfo] | None = None,
    ) -> list[ExpiryResult]:
        """Bound selected reference contracts before paging their snapshots."""
        del market_data_type  # Polygon snapshot endpoint does not expose a data-type selection.
        from app.config import settings
        from app.utils.errors import ProviderTimeoutError

        listing = expirations
        if listing is None:
            listing = await self.get_option_expirations(symbol, start, end, sec_type=sec_type)
        if len(listing) > settings.OPTION_RANGE_MAX_EXPIRATIONS:
            raise DataValidationError("Too many option expiry/root entries", {
                "expirations": len(listing), "limit": settings.OPTION_RANGE_MAX_EXPIRATIONS,
            })
        if not listing:
            return []
        underlying = self._format_ticker(symbol, sec_type)
        # Reference contracts require the bare symbol (SPX); snapshots use underlying (I:SPX).
        params: dict[str, Any] = {
            "underlying_ticker": symbol.upper(),
            "expiration_date.gte": start.isoformat(),
            "expiration_date.lte": end.isoformat(),
            "strike_price.gte": str(min_strike), "strike_price.lte": str(max_strike),
            "limit": 1000,
        }
        if right:
            params["contract_type"] = right
        selected: dict[tuple[date, str], set[str]] = {
            (info.expiry, info.option_root or ""): set() for info in listing
        }
        try:
            for contract in await self._option_pages(
                "/v3/reference/options/contracts", params, symbol, sec_type
            ):
                ticker = contract.get("ticker")
                root = occ_option_root(ticker)
                expiry = date.fromisoformat(contract["expiration_date"])
                strike = Decimal(str(contract["strike_price"]))
                side = contract.get("contract_type")
                if root is None or not isinstance(ticker, str):
                    raise ProviderError("Polygon option reference lacks an OCC root")
                key = (expiry, root)
                if (start <= expiry <= end and min_strike <= strike <= max_strike
                    and (right is None or side == right)):
                    if key not in selected:
                        raise ProviderError("Polygon reference lists an unenumerated option root")
                    selected[key].add(ticker)
            count = sum(len(tickers) for tickers in selected.values())
            if count > settings.OPTION_RANGE_MAX_CONTRACTS:
                raise DataValidationError("Too many selected option contracts", {
                    "contracts": count, "limit": settings.OPTION_RANGE_MAX_CONTRACTS,
                })
            if count == 0:
                return [ExpiryResult(info, chain=OptionChain(
                    underlying_symbol=symbol.upper(), expiry=info.expiry,
                    options=[], provider="polygon",
                )) for info in listing]
            snapshots: dict[tuple[date, str], dict[str, OptionQuote]] = {
                key: {} for key in selected
            }
            snapshot_params: dict[str, Any] = {
                "expiration_date.gte": start.isoformat(),
                "expiration_date.lte": end.isoformat(),
                "strike_price.gte": str(min_strike), "strike_price.lte": str(max_strike),
                "limit": 250,
            }
            if right:
                snapshot_params["contract_type"] = right
            for row in await self._option_pages(
                f"/v3/snapshot/options/{underlying}", snapshot_params, symbol, sec_type
            ):
                details = row.get("details") or {}
                ticker = row.get("ticker") or details.get("ticker")
                root = occ_option_root(ticker)
                if root is None or not isinstance(ticker, str):
                    raise ProviderError("Polygon option snapshot lacks an OCC root")
                expiry = date.fromisoformat(details["expiration_date"])
                strike = Decimal(str(details["strike_price"]))
                side = details.get("contract_type")
                if side not in ("call", "put"):
                    raise ProviderError("Polygon option snapshot lacks a valid side")
                key = (expiry, root)
                if not (start <= expiry <= end and min_strike <= strike <= max_strike
                        and (right is None or side == right)):
                    continue
                if ticker not in selected.get(key, set()):
                    raise ProviderError("Polygon snapshot has an unlisted option contract")
                greeks = row.get("greeks") or {}
                day = row.get("day") or {}
                last_quote = row.get("last_quote") or {}
                snapshots[key][ticker] = OptionQuote(
                    symbol=ticker, underlying_symbol=symbol.upper(), strike=strike,
                    expiry=expiry, type=cast(Literal["call", "put"], side),
                    provider="polygon", option_root=root,
                    price=_snapshot_price(row, day, last_quote),
                    bid=Decimal(str(last_quote["bid"])) if last_quote.get("bid") is not None else None,
                    ask=Decimal(str(last_quote["ask"])) if last_quote.get("ask") is not None else None,
                    volume=int(day["volume"]) if day.get("volume") is not None else None,
                    open_interest=int(row["open_interest"]) if row.get("open_interest") is not None else None,
                    delta=greeks.get("delta"), gamma=greeks.get("gamma"),
                    theta=greeks.get("theta"), vega=greeks.get("vega"),
                    implied_volatility=row.get("implied_volatility"),
                )
            return [
                ExpiryResult(info, error=ProviderTimeoutError("polygon"))
                if selected[info.expiry, info.option_root or ""] - snapshots[info.expiry, info.option_root or ""].keys()
                else ExpiryResult(info, chain=OptionChain(
                    underlying_symbol=symbol.upper(), expiry=info.expiry,
                    options=list(snapshots[info.expiry, info.option_root or ""].values()),
                    provider="polygon",
                ))
                for info in listing
            ]
        except ProviderNotEntitledError:
            raise
        except Exception as exc:
            raise _wrap_error("Polygon option range failed", exc, symbol) from exc

    async def get_option_quote(
        self,
        symbol: str,
        option_id: str,
        market_data_type: int | None = None,
        sec_type: str = "stock",
    ) -> OptionQuote:
        """Fetch quote for a specific option contract."""
        api_key = await self._get_api_key()
        underlying = self._format_ticker(symbol, sec_type)
        url = f"/v3/snapshot/options/{underlying}/{self._format_ticker(option_id, 'option')}"
        params = {"apiKey": api_key}

        try:
            resp = await self._client.get(url, params=params)
            if _is_not_entitled(resp):
                raise not_entitled(
                    "polygon",
                    symbol,
                    sec_type,
                    instrument=underlying,
                    message=_message(resp),
                )
            resp.raise_for_status()
            data = resp.json().get("results", {})

            details = data.get("details", {})
            greeks = data.get("greeks", {})
            day = data.get("day", {})
            last_quote = data.get("last_quote", {})

            return OptionQuote(
                symbol=option_id.upper(),
                option_root=occ_option_root(
                    data.get("ticker") or details.get("ticker") or option_id
                ),
                underlying_symbol=symbol.upper(),
                strike=Decimal(str(details.get("strike_price", 0))),
                expiry=date.fromisoformat(details.get("expiration_date")),
                type="call" if details.get("contract_type") == "call" else "put",
                price=_snapshot_price(data, day, last_quote),
                bid=Decimal(str(last_quote.get("bid", 0) or 0)),
                ask=Decimal(str(last_quote.get("ask", 0) or 0)),
                volume=int(day.get("volume", 0) or 0),
                open_interest=int(data.get("open_interest", 0) or 0),
                delta=float(greeks.get("delta", 0) or 0),
                gamma=float(greeks.get("gamma", 0) or 0),
                theta=float(greeks.get("theta", 0) or 0),
                vega=float(greeks.get("vega", 0) or 0),
                implied_volatility=float(data.get("implied_volatility", 0) or 0),
                provider="polygon",
            )
        except ProviderNotEntitledError:
            raise
        except Exception as e:
            logger.error(f"Polygon Snapshot error for specific quote: {e}")
            raise _wrap_error("Polygon Snapshot error", e, symbol) from e

    async def get_market_status(self) -> MarketStatus:
        """Fetch current market status from Polygon."""
        api_key = await self._get_api_key()
        url = "/v1/marketstatus/now"
        params = {"apiKey": api_key}

        try:
            resp = await self._client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()

            return MarketStatus(
                market=data.get("market", "unknown"),
                exchanges=data.get("exchanges"),
                server_time=datetime.fromisoformat(
                    data.get("serverTime").replace("Z", "+00:00")
                ),
                provider="polygon",
            )
        except Exception as e:
            logger.error(f"Polygon Market Status error: {e}")
            raise ProviderError(f"Polygon Market Status error: {e}")

    async def get_company_profile(self, symbol: str) -> CompanyProfile:
        """Fetch company profile using Polygon Ticker Details v3."""
        api_key = await self._get_api_key()
        url = f"/v3/reference/tickers/{symbol.upper()}"
        params = {"apiKey": api_key}

        try:
            resp = await self._client.get(url, params=params)
            if resp.status_code == 404:
                raise DataNotFoundError("Company", symbol)
            resp.raise_for_status()

            results = resp.json().get("results", {})

            return CompanyProfile(
                symbol=results.get("ticker"),
                name=results.get("name"),
                description=results.get("description"),
                exchange=results.get("primary_exchange", "UNKNOWN"),
                currency=results.get("currency_name", "USD").upper(),
                website=results.get("homepage_url"),
                sector=results.get("sic_description"),
                industry=results.get("sic_description"),
                employees=results.get("total_employees"),
                provider="polygon",
            )
        except DataNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Polygon Ticker Details error: {e}")
            raise ProviderError(f"Polygon Ticker Details error: {e}")

    async def search_companies(self, query: str) -> list[CompanySummary]:
        """Search for companies using Polygon Tickers v3."""
        api_key = await self._get_api_key()
        url = "/v3/reference/tickers"
        params: dict[str, str | int] = {
            "apiKey": api_key,
            "search": query,
            "active": "true",
            "limit": 10,
        }

        try:
            resp = await self._client.get(url, params=params)
            resp.raise_for_status()

            results = resp.json().get("results", [])
            summaries = []
            for r in results:
                summaries.append(
                    CompanySummary(
                        symbol=r.get("ticker"),
                        name=r.get("name"),
                        exchange=r.get("primary_exchange", "UNKNOWN"),
                        provider="polygon",
                    )
                )
            return summaries
        except Exception as e:
            logger.error(f"Polygon Ticker Search error: {e}")
            raise ProviderError(f"Polygon Ticker Search error: {e}")
