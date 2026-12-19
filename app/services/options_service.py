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

from datetime import date
from decimal import Decimal
from typing import Literal

from app import response_meta
from app.config import settings
from app.models.options import (
    ExpirationEntry,
    ExpiryChain,
    ExpiryError,
    OptionChain,
    OptionChainRange,
    OptionQuote,
)
from app.observability.metrics import (
    OPTION_RANGE_EXPIRATIONS,
    OPTION_RANGE_EXPIRY_FAILURES,
)
from app.observability.telemetry import bind_data_provider
from app.providers.base import BaseOptionsProvider
from app.providers.registry import ProviderRegistry, get_registry
from app.services.option_windows import resolve_option_window, validate_range_strikes
from app.utils.errors import (
    CapabilityNotSupportedError,
    DataValidationError,
    ProviderConnectionError,
    ProviderError,
    ProviderNotAvailableError,
    ProviderNotEntitledError,
)
from app.utils.symbols import ParsedSymbol


def _check_support(
    provider: BaseOptionsProvider, operation: str, symbol: ParsedSymbol
) -> None:
    """501 before any provider call when the underlying type has no mapping."""
    supported = provider.option_underlying_sec_types
    if symbol.sec_type not in supported:
        raise CapabilityNotSupportedError(
            provider.name,
            operation,
            sec_type=symbol.sec_type,
            supported=sorted(supported),
        )


def _type_kwargs(symbol: ParsedSymbol) -> dict[str, str]:
    """Stocks and ETFs use the provider default; only other types are passed."""
    return {} if symbol.sec_type in ("stock", "etf") else {"sec_type": symbol.sec_type}


class OptionsService:
    def __init__(self, registry: ProviderRegistry | None = None) -> None:
        self.registry = registry or get_registry()

    @staticmethod
    def _range_supported(symbol: ParsedSymbol, operation: str) -> None:
        if symbol.sec_type == "future":
            raise CapabilityNotSupportedError(
                "options", operation, sec_type="future", supported=["stock", "etf", "index"]
            )

    async def get_option_expirations(
        self,
        symbol: ParsedSymbol,
        from_date: date | None = None,
        to_date: date | None = None,
        dte_min: int | None = None,
        dte_max: int | None = None,
        provider_name: str | None = None,
    ) -> list[ExpirationEntry]:
        window = resolve_option_window(from_date, to_date, dte_min, dte_max)
        self._range_supported(symbol, "option_expirations")
        async with self.registry.use_options_provider(provider_name) as provider:
            bind_data_provider(provider.name)
            _check_support(provider, "option_expirations", symbol)
            listing = await provider.get_option_expirations(
                symbol.root, window.start, window.end, sec_type=symbol.sec_type
            )
            response_meta.current().record_fetch()
            return [
                ExpirationEntry(**info.model_dump(), dte=(info.expiry - window.today).days)
                for info in sorted(listing, key=lambda row: (row.expiry, row.option_root or ""))
            ]

    async def get_option_chain_range(
        self,
        symbol: ParsedSymbol,
        from_date: date | None = None,
        to_date: date | None = None,
        dte_min: int | None = None,
        dte_max: int | None = None,
        min_strike: Decimal | None = None,
        max_strike: Decimal | None = None,
        right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None,
        provider_name: str | None = None,
        allow_partial: bool = False,
    ) -> OptionChainRange:
        window = resolve_option_window(from_date, to_date, dte_min, dte_max)
        lower, upper = validate_range_strikes(min_strike, max_strike)
        self._range_supported(symbol, "option_chains")
        async with self.registry.use_options_provider(provider_name) as provider:
            bind_data_provider(provider.name)
            _check_support(provider, "option_chains", symbol)
            self_listed = getattr(provider, "range_fetch_includes_listing", False) is True
            if self_listed:
                results = await provider.get_option_chains(
                    symbol.root, window.start, window.end, lower, upper, right,
                    market_data_type, sec_type=symbol.sec_type,
                )
                listing = [result.info for result in results]
            else:
                listing = await provider.get_option_expirations(
                    symbol.root, window.start, window.end, sec_type=symbol.sec_type
                )
            OPTION_RANGE_EXPIRATIONS.labels(provider.name).observe(len(listing))
            if len(listing) > settings.OPTION_RANGE_MAX_EXPIRATIONS:
                raise DataValidationError(
                    "Too many option expiry/root entries",
                    {"expirations": len(listing), "limit": settings.OPTION_RANGE_MAX_EXPIRATIONS},
                )
            ordered = sorted(listing, key=lambda info: (info.expiry, info.option_root or ""))
            if len({(info.expiry, info.option_root) for info in ordered}) != len(ordered):
                raise ProviderError("Duplicate option expiry/root in provider listing")
            if not ordered:
                response_meta.current().record_fetch()
                return OptionChainRange(
                    underlying_symbol=symbol.canonical, provider=provider.name,
                    from_date=window.start, to_date=window.end, expirations=[],
                )
            if not self_listed:
                results = await provider.get_option_chains(
                    symbol.root, window.start, window.end, lower, upper, right,
                    market_data_type, sec_type=symbol.sec_type, expirations=ordered,
                )
            by_key = {(result.info.expiry, result.info.option_root): result for result in results}
            if len(by_key) != len(results) or set(by_key) != {
                (info.expiry, info.option_root) for info in ordered
            }:
                raise ProviderError("Incomplete option expiry/root range from provider")
            entries: list[ExpiryChain] = []
            first_error = None
            selected = 0
            succeeded = 0
            for info in ordered:
                result = by_key[info.expiry, info.option_root]
                dte = (info.expiry - window.today).days
                if result.error is not None:
                    OPTION_RANGE_EXPIRY_FAILURES.labels(
                        provider.name, result.error.code
                    ).inc()
                    if isinstance(result.error, (
                        ProviderNotEntitledError, ProviderConnectionError,
                        ProviderNotAvailableError, CapabilityNotSupportedError,
                    )):
                        raise result.error
                    first_error = first_error or result.error
                    entries.append(ExpiryChain(
                        underlying_symbol=symbol.canonical, expiry=info.expiry,
                        options=[], provider=provider.name, dte=dte,
                        expiration_type=info.expiration_type,
                        option_root=info.option_root, status="unavailable",
                        error=ExpiryError(code=result.error.code, message=result.error.message),
                    ))
                    continue
                chain = result.chain
                if chain is None:
                    raise ProviderError("Provider returned no option chain or expiry error")
                succeeded += 1
                if chain.expiry != info.expiry:
                    raise ProviderError("Option chain expiry does not match listing")
                for option in chain.options:
                    if option.option_root != info.option_root or option.expiry != info.expiry:
                        raise ProviderError("Option contract root/expiry does not match listing")
                options = [
                    option.model_copy(update={"underlying_symbol": symbol.canonical})
                    for option in chain.options
                    if lower <= option.strike <= upper and (right is None or option.type == right)
                ]
                selected += len(options)
                entries.append(ExpiryChain(
                    **chain.model_dump(exclude={"underlying_symbol", "expiry", "provider", "options"}),
                    underlying_symbol=symbol.canonical, expiry=info.expiry,
                    provider=provider.name, options=options, dte=dte,
                    expiration_type=info.expiration_type, option_root=info.option_root,
                ))
            if selected > settings.OPTION_RANGE_MAX_CONTRACTS:
                raise DataValidationError(
                    "Too many selected option contracts",
                    {"contracts": selected, "limit": settings.OPTION_RANGE_MAX_CONTRACTS},
                )
            if first_error is not None and (not allow_partial or not succeeded):
                raise first_error
            if first_error is not None:
                response_meta.current().skip_cache = True
            response_meta.current().record_fetch()
            return OptionChainRange(
                underlying_symbol=symbol.canonical, provider=provider.name,
                from_date=window.start, to_date=window.end,
                partial=first_error is not None, expirations=entries,
            )

    async def get_option_chain(
        self,
        symbol: ParsedSymbol,
        expiry: date,
        provider_name: str | None = None,
        min_strike: Decimal | None = None,
        max_strike: Decimal | None = None,
        right: Literal["call", "put"] | None = None,
        market_data_type: int | None = None,
        trading_class: str | None = None,
    ) -> OptionChain:
        async with self.registry.use_options_provider(provider_name) as provider:
            bind_data_provider(provider.name)
            _check_support(provider, "option_chain", symbol)
            provider_args = _type_kwargs(symbol)
            if symbol.sec_type == "future" and trading_class:
                provider_args["trading_class"] = trading_class.upper()
            chain = await provider.get_option_chain(
                symbol.root,
                expiry,
                min_strike=min_strike,
                max_strike=max_strike,
                right=right,
                market_data_type=market_data_type,
                **provider_args,
            )
            response_meta.current().record_fetch()
            return chain.model_copy(
                update={
                    "underlying_symbol": symbol.canonical,
                    "options": [
                        option.model_copy(
                            update={"underlying_symbol": symbol.canonical}
                        )
                        for option in chain.options
                    ],
                }
            )

    async def get_option_quote(
        self,
        symbol: ParsedSymbol,
        option_id: str,
        provider_name: str | None = None,
        market_data_type: int | None = None,
    ) -> OptionQuote:
        async with self.registry.use_options_provider(provider_name) as provider:
            bind_data_provider(provider.name)
            _check_support(provider, "option_quote", symbol)
            quote = await provider.get_option_quote(
                symbol.root,
                option_id,
                market_data_type=market_data_type,
                **_type_kwargs(symbol),
            )
            return quote.model_copy(update={"underlying_symbol": symbol.canonical})


options_service = OptionsService()
