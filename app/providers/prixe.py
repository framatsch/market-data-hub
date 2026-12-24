import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import httpx

from app.config import settings
from app.models.price import PriceBar, PriceQuote
from app.providers.base import BasePriceProvider
from app.providers.credentials import get_provider_credential_sync
from app.utils.errors import AppError, ProviderError, map_httpx_http_error

# A 403 is only a missing entitlement when the body points at the plan and not at the
# API key; anything unclear stays a credential failure (PROVIDER_NOT_AVAILABLE).
_PLAN_TOKENS = ("plan", "upgrade", "subscription", "pro+", "entitle", "tier")
_CREDENTIAL_TOKENS = ("api key", "api_key", "invalid", "token", "unauthor", "expired")


def _is_plan_restriction(error: httpx.HTTPStatusError) -> bool:
    text = error.response.text.lower()
    if any(token in text for token in _CREDENTIAL_TOKENS):
        return False
    return any(token in text for token in _PLAN_TOKENS)


class PrixeProvider(BasePriceProvider):
    """Prixe provider for latest stock prices via POST /api/last_sold.

    Prixe's API documents stock tickers only (plus a separate crypto product), with
    no index or futures notation, so the default support sets ``{stock, etf}`` apply
    and ``I:``/``F:`` symbols are answered with 501 before any call is made.
    """

    native_intervals = frozenset(
        {"1m", "2m", "5m", "15m", "30m", "1h", "90m", "1d", "5d", "1w", "1mo", "3mo"}
    )

    def __init__(self) -> None:
        self._api_key: str | None = None

        self._base_url = settings.PRIXE_BASE_URL
        self._client: httpx.AsyncClient | None = None

    async def _get_api_key(self) -> str:
        if self._api_key:
            return self._api_key
        self._api_key = await asyncio.to_thread(
            get_provider_credential_sync, "prixe", "api_key"
        )
        return self._api_key

    def forget_api_key(self) -> None:
        """Drop the cached key so that the next request reads the stored one."""
        self._api_key = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=settings.PROVIDER_REQUEST_TIMEOUT,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def test_connection(self) -> dict[str, Any]:
        """Validate Prixe API key with a lightweight last_sold request."""
        client = await self._get_client()
        try:
            api_key = await self._get_api_key()
            response = await client.post(
                "/api/last_sold",
                json={"ticker": "AAPL"},
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if response.status_code == 200:
                return {
                    "status_code": 200,
                    "success": True,
                    "message": "Prixe API key valid",
                    "details": {"endpoint": "/api/last_sold", "ticker": "AAPL"},
                }
            if response.status_code in (401, 403):
                return {
                    "status_code": 401,
                    "success": False,
                    "message": "Invalid Prixe API key",
                    "details": {
                        "status_code": response.status_code,
                        "response": response.text[:500],
                    },
                }
            return {
                "status_code": 503,
                "success": False,
                "message": "Prixe service unavailable",
                "details": {
                    "status_code": response.status_code,
                    "response": response.text[:500],
                },
            }
        except httpx.TimeoutException as exc:
            return {
                "status_code": 503,
                "success": False,
                "message": "Prixe service unavailable",
                "details": {"error": str(exc), "reason": "timeout"},
            }
        except Exception as exc:
            return {
                "status_code": 503,
                "success": False,
                "message": "Prixe service unavailable",
                "details": {"error": str(exc)},
            }

    async def get_last_price(
        self,
        symbol: str,
        market_data_type: int | None = None,
        sec_type: str = "stock",
    ) -> PriceQuote:
        del market_data_type
        del sec_type

        normalized_symbol = symbol.upper()
        client = await self._get_client()
        api_key = await self._get_api_key()

        try:
            response = await client.post(
                "/api/last_sold",
                json={"ticker": normalized_symbol},
                headers={"Authorization": f"Bearer {api_key}"},
            )
            response.raise_for_status()
            payload = response.json()
            return self._map_last_sold_payload(normalized_symbol, payload)
        except httpx.HTTPStatusError as exc:
            raise map_httpx_http_error(
                provider="prixe",
                error=exc,
                entity="Ticker",
                identifier=normalized_symbol,
                classify_forbidden=_is_plan_restriction,
            ) from exc
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "Prixe request timed out.",
                code="PROVIDER_TIMEOUT",
                details={"provider": "prixe", "symbol": normalized_symbol},
            ) from exc
        except AppError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Unexpected Prixe provider error: {exc}",
                details={"provider": "prixe", "symbol": normalized_symbol},
            ) from exc

    async def get_historical_prices(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        extended_hours: bool = False,
        sec_type: str = "stock",
    ) -> list[PriceBar]:
        del sec_type

        normalized_symbol = symbol.upper()
        normalized_interval = {"1w": "1wk"}.get(interval.lower(), interval.lower())
        supported_intervals = {
            "1m",
            "2m",
            "5m",
            "15m",
            "30m",
            "60m",
            "90m",
            "1h",
            "1d",
            "5d",
            "1wk",
            "1mo",
            "3mo",
        }

        if normalized_interval not in supported_intervals:
            raise ProviderError(
                f"Unsupported Prixe interval '{interval}'.",
                details={
                    "provider": "prixe",
                    "interval": interval,
                    "supported_intervals": sorted(supported_intervals),
                },
            )

        client = await self._get_client()
        api_key = await self._get_api_key()

        request_payload = {
            "ticker": normalized_symbol,
            "start_date": start.date().isoformat(),
            "end_date": end.date().isoformat(),
            "interval": normalized_interval,
        }

        try:
            response = await client.post(
                "/api/price",
                json=request_payload,
                headers={"Authorization": f"Bearer {api_key}"},
            )
            response.raise_for_status()
            payload = response.json()
            bars = self._map_historical_payload(
                symbol=normalized_symbol,
                payload=payload,
                start=start,
                end=end,
            )
            if not extended_hours and normalized_interval in [
                "1m",
                "2m",
                "5m",
                "15m",
                "30m",
                "60m",
                "90m",
                "1h",
            ]:
                bars = self._filter_rth(bars)
            return bars
        except httpx.HTTPStatusError as exc:
            raise map_httpx_http_error(
                provider="prixe",
                error=exc,
                entity="Ticker",
                identifier=normalized_symbol,
                classify_forbidden=_is_plan_restriction,
            ) from exc
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "Prixe historical request timed out.",
                code="PROVIDER_TIMEOUT",
                details={"provider": "prixe", "symbol": normalized_symbol},
            ) from exc
        except AppError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Unexpected Prixe historical error: {exc}",
                details={"provider": "prixe", "symbol": normalized_symbol},
            ) from exc

    def _map_last_sold_payload(self, symbol: str, payload: object) -> PriceQuote:
        if not isinstance(payload, dict):
            raise ProviderError(
                "Invalid response payload from Prixe.",
                details={"provider": "prixe", "payload_type": type(payload).__name__},
            )

        result = (
            payload.get("data") if isinstance(payload.get("data"), dict) else payload
        )

        if not isinstance(result, dict):
            raise ProviderError(
                "Invalid result object from Prixe.",
                details={"provider": "prixe"},
            )

        symbol_value = str(result.get("symbol") or symbol).upper()
        price_value = result.get("last_sold")
        if price_value is None:
            price_value = result.get("price")

        if price_value is None:
            raise ProviderError(
                "Prixe response missing price field.",
                details={"provider": "prixe", "symbol": symbol_value},
            )

        bid_value = result.get("bid")
        ask_value = result.get("ask")

        timestamp = self._parse_timestamp(
            result.get("timestamp") or result.get("updated_at")
        )

        return PriceQuote(
            symbol=symbol_value,
            price=Decimal(str(price_value)),
            currency=str(result.get("currency") or "USD").upper(),
            timestamp=timestamp,
            provider="prixe",
            bid=Decimal(str(bid_value)) if bid_value is not None else None,
            ask=Decimal(str(ask_value)) if ask_value is not None else None,
        )

    def _map_historical_payload(
        self,
        *,
        symbol: str,
        payload: object,
        start: datetime,
        end: datetime,
    ) -> list[PriceBar]:
        if not isinstance(payload, dict):
            raise ProviderError(
                "Invalid historical payload from Prixe.",
                details={"provider": "prixe", "payload_type": type(payload).__name__},
            )

        data = payload.get("data")
        if not isinstance(data, dict):
            raise ProviderError(
                "Missing or invalid 'data' in Prixe historical payload.",
                details={"provider": "prixe", "symbol": symbol},
            )

        timestamps = data.get("timestamp")
        opens = data.get("open")
        highs = data.get("high")
        lows = data.get("low")
        closes = data.get("close")
        volumes = data.get("volume")

        arrays = {
            "timestamp": timestamps,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
        }
        if not all(isinstance(v, list) for v in arrays.values()):
            raise ProviderError(
                "Prixe historical response is missing OHLC/timestamp arrays.",
                details={"provider": "prixe", "symbol": symbol},
            )

        timestamps_list = cast(list[Any], timestamps)
        opens_list = cast(list[Any], opens)
        highs_list = cast(list[Any], highs)
        lows_list = cast(list[Any], lows)
        closes_list = cast(list[Any], closes)

        lengths = {
            "timestamp": len(timestamps_list),
            "open": len(opens_list),
            "high": len(highs_list),
            "low": len(lows_list),
            "close": len(closes_list),
        }
        if len(set(lengths.values())) != 1:
            raise ProviderError(
                "Prixe historical arrays have mismatched lengths.",
                details={"provider": "prixe", "symbol": symbol, "lengths": lengths},
            )

        if (
            volumes is not None
            and isinstance(volumes, list)
            and len(volumes) != lengths["timestamp"]
        ):
            raise ProviderError(
                "Prixe historical volume array length mismatch.",
                details={"provider": "prixe", "symbol": symbol},
            )

        bars: list[PriceBar] = []
        for idx, ts in enumerate(timestamps_list):
            bar_start = self._parse_timestamp(ts)
            if bar_start.tzinfo is None:
                bar_start = bar_start.replace(tzinfo=UTC)

            volume_value = 0
            if isinstance(volumes, list):
                volume_value = int(volumes[idx] or 0)

            bars.append(
                PriceBar(
                    symbol=str(data.get("ticker") or symbol).upper(),
                    start=bar_start,
                    end=bar_start,
                    open=Decimal(str(opens_list[idx])),
                    high=Decimal(str(highs_list[idx])),
                    low=Decimal(str(lows_list[idx])),
                    close=Decimal(str(closes_list[idx])),
                    volume=volume_value,
                    provider="prixe",
                )
            )

        start_utc = start if start.tzinfo else start.replace(tzinfo=UTC)
        end_utc = end if end.tzinfo else end.replace(tzinfo=UTC)
        return [bar for bar in bars if start_utc <= bar.start <= end_utc]

    def _parse_timestamp(self, value: object) -> datetime:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=UTC)
        if isinstance(value, str) and value:
            normalized = value.replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(normalized)
                if parsed.tzinfo is None:
                    return parsed.replace(tzinfo=UTC)
                return parsed
            except ValueError:
                return datetime.now(UTC)
        return datetime.now(UTC)

    def _filter_rth(self, bars: list[PriceBar]) -> list[PriceBar]:
        """Filter out extended trading hours. Keeps only 09:30-16:00 ET."""
        from datetime import time
        from zoneinfo import ZoneInfo

        filtered = []
        tz = ZoneInfo("America/New_York")
        market_open = time(9, 30)
        market_close = time(16, 0)

        for bar in bars:
            if bar.start.tzinfo is None:
                ny_time = bar.start.replace(tzinfo=UTC).astimezone(tz)
            else:
                ny_time = bar.start.astimezone(tz)

            if ny_time.weekday() < 5 and market_open <= ny_time.time() < market_close:
                filtered.append(bar)

        return filtered
