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
from typing import Annotated, Any, Literal
from urllib.parse import quote as url_quote

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response, StreamingResponse

from app import response_meta
from app.cache import cache
from app.config import settings
from app.dependencies import OptionsServiceDep, symbol_param
from app.models.common import ResponseEnvelope
from app.models.options import (
    ExpirationEntry,
    OptionChain,
    OptionChainRange,
    OptionQuote,
)
from app.observability.headers import CSV_RESPONSE_HEADERS
from app.utils.csv_export import to_csv
from app.utils.errors import DataValidationError
from app.utils.symbols import (
    OPTION_CHAIN_TYPES,
    OPTION_UNDERLYING_TYPES,
    ParsedSymbol,
    strip_option_prefix,
)

router = APIRouter(prefix="/options", tags=["Options"])

ChainUnderlying = Annotated[ParsedSymbol, Depends(symbol_param(OPTION_CHAIN_TYPES))]
QuoteUnderlying = Annotated[
    ParsedSymbol, Depends(symbol_param(OPTION_UNDERLYING_TYPES))
]


@router.get(
    "/{symbol}/chains",
    response_model=ResponseEnvelope[OptionChainRange],
    responses={200: {"headers": CSV_RESPONSE_HEADERS}},
)
@cache(expire=settings.CACHE_TTL_OPTION_CHAIN_SECONDS)
async def get_option_chains(
    symbol: ChainUnderlying,
    service: OptionsServiceDep,
    from_date: date | None = Query(None, alias="from", description="Inclusive start date (ET; defaults to today)"),
    to_date: date | None = Query(None, alias="to", description="Inclusive end date, required for date windows"),
    dte_min: int | None = Query(None, description="Inclusive minimum calendar-day DTE in New York"),
    dte_max: int | None = Query(None, description="Inclusive maximum calendar-day DTE"),
    min_strike: Decimal = Query(..., description="Required inclusive minimum strike"),
    max_strike: Decimal = Query(..., description="Required inclusive maximum strike"),
    right: Literal["call", "put"] | None = Query(None, description="Option side, or both"),
    market_data_type: int | None = Query(None, description="IBKR market data type (1 live, 2 frozen, 3 delayed)"),
    provider: str | None = Query(None, description="Options provider override"),
    allow_partial: bool = Query(False, description="Opt in to marked unavailable expiries; default fails closed"),
    format: Literal["json", "csv"] = Query("json", description="Response format"),
) -> Any:
    """Fetch bounded option chains for every listed expiry/root in an ET date/DTE window."""
    result = await service.get_option_chain_range(
        symbol, from_date, to_date, dte_min, dte_max, min_strike, max_strike,
        right, market_data_type, provider.lower() if provider else None, allow_partial,
    )
    if result.partial:
        response_meta.current().skip_cache = True
    if format == "csv":
        rows: list[dict[str, Any]] = []
        for entry in result.expirations:
            metadata = {
                "expiry": entry.expiry.isoformat(), "dte": entry.dte,
                "expiration_type": entry.expiration_type,
                "option_root": entry.option_root, "status": entry.status,
                "error.code": entry.error.code if entry.error else None,
            }
            contracts: list[OptionQuote | None] = list(entry.options) or [None]
            for option in contracts:
                contract = (
                    option.model_dump(mode="json") if option is not None
                    else dict.fromkeys(OptionQuote.model_fields)
                )
                rows.append({**contract, **metadata})
        filename = f"{url_quote(symbol.canonical, safe='')}_options_chains.csv"
        media_type, data = to_csv(rows, filename)
        return Response(content=data, media_type=media_type,
                        headers={"Content-Disposition": f"attachment; filename={filename}",
                                 **response_meta.csv_headers()})
    return response_meta.envelope(result)


@router.get(
    "/{symbol}/expirations",
    response_model=ResponseEnvelope[list[ExpirationEntry]],
    responses={200: {"headers": CSV_RESPONSE_HEADERS}},
)
@cache(expire=settings.CACHE_TTL_OPTION_EXPIRATIONS_SECONDS)
async def get_option_expirations(
    symbol: ChainUnderlying,
    service: OptionsServiceDep,
    from_date: date | None = Query(None, alias="from", description="Inclusive start date (ET; defaults to today)"),
    to_date: date | None = Query(None, alias="to", description="Inclusive end date, required for date windows"),
    dte_min: int | None = Query(None, description="Inclusive minimum calendar-day DTE"),
    dte_max: int | None = Query(None, description="Inclusive maximum calendar-day DTE"),
    provider: str | None = Query(None, description="Options provider override"),
    format: Literal["json", "csv"] = Query("json", description="Response format"),
) -> Any:
    """List complete option expiry/root identities without fetching contracts."""
    entries = await service.get_option_expirations(
        symbol, from_date, to_date, dte_min, dte_max,
        provider.lower() if provider else None,
    )
    if format == "csv":
        filename = f"{url_quote(symbol.canonical, safe='')}_option_expirations.csv"
        media_type, data = to_csv([entry.model_dump(mode="json") for entry in entries], filename)
        return Response(content=data, media_type=media_type,
                        headers={"Content-Disposition": f"attachment; filename={filename}",
                                 **response_meta.csv_headers()})
    return response_meta.envelope(entries)


@router.get(
    "/{symbol}/chain",
    response_model=ResponseEnvelope[OptionChain],
    responses={200: {"headers": CSV_RESPONSE_HEADERS}},
)
@cache(expire=settings.CACHE_TTL_OPTION_CHAIN_SECONDS)
async def get_option_chain(
    symbol: ChainUnderlying,
    service: OptionsServiceDep,
    expiry: date | None = None,
    min_strike: Decimal | None = Query(
        None, description="Minimum strike price to include"
    ),
    max_strike: Decimal | None = Query(
        None, description="Maximum strike price to include"
    ),
    right: Literal["call", "put"] | None = Query(
        None, description="Filter by option type (call or put)"
    ),
    market_data_type: int | None = Query(
        None,
        description="Market data type: 1=Live (Level 2), 2=Frozen, 3=Delayed (default, free)",
    ),
    provider: str | None = Query(
        None, description="Options provider (e.g. ibkr, ibkrweb, schwab)."
    ),
    trading_class: str | None = Query(
        None,
        description="Futures option class (case-insensitive); ignored for other underlyings.",
    ),
    format: str = "json",
) -> Any:
    """Get option chain for a symbol and expiry.

    Use a stock/ETF (`AAPL`), index (`I:SPX`, `^SPX`), or futures root (`F:ES`).
    The response `underlying_symbol` is canonical. For futures, the expiry and
    trading class determine the underlying contract, not the front month.
    `ibkr` and `ibkrweb` support `F:ES` and `F:CL`. An unimplemented instrument
    or futures root returns 501. An ambiguous date returns 422 with the available classes.
    Every option includes `option_root` when known. On an index expiry such as
    SPX/SPXW, several contracts can share a strike and right; CSV has one row
    per contract, including its root.

    Query Parameters:
    - expiry: Required for futures; defaults to today for other underlyings
    - min_strike: Filter by minimum strike price
    - max_strike: Filter by maximum strike price
    - right: Filter by option type ("call" or "put")
    - market_data_type: 1=Live (requires Level 2 subscription), 2=Frozen (OPRA), 3=Delayed (default, free)
    - format: "json" (default) or "csv"

    Note:
    - If market_data_type is not specified, uses default from config (currently 3=Delayed)
    - Error 10091 warnings are normal if requesting data without proper subscription - system gracefully degrades
    """
    provider = provider.lower() if provider else None
    if expiry is None:
        if symbol.sec_type == "future":
            raise DataValidationError("expiry is required for a futures option chain")
        expiry = date.today()
    chain = await service.get_option_chain(
        symbol,
        expiry,
        provider_name=provider,
        min_strike=min_strike,
        max_strike=max_strike,
        right=right,
        market_data_type=market_data_type,
        trading_class=trading_class if symbol.sec_type == "future" else None,
    )

    if format.lower() == "csv":
        filename = f"{url_quote(symbol.canonical, safe='')}_options_chain_{expiry}.csv"
        if symbol.sec_type == "future":
            metadata = chain.model_dump(exclude={"options"})
            rows = [{**option.model_dump(), **metadata} for option in chain.options]
            content_type, csv_data = to_csv(rows, filename)
        else:
            content_type, csv_data = to_csv(
                [option.model_dump() for option in chain.options], filename
            )
        return Response(
            content=csv_data,
            media_type=content_type,
            headers={
                "Content-Disposition": f"attachment; filename={filename}",
                **response_meta.csv_headers(),
            },
        )

    return response_meta.envelope(chain)


@router.get(
    "/{symbol}/quote/{option_id}",
    response_model=ResponseEnvelope[OptionQuote],
    responses={200: {"headers": CSV_RESPONSE_HEADERS}},
)
async def get_option_quote(
    symbol: QuoteUnderlying,
    option_id: str,
    service: OptionsServiceDep,
    market_data_type: int | None = Query(
        None,
        description="Market data type: 1=Live (Level 2), 2=Frozen, 3=Delayed (default, free)",
    ),
    provider: str | None = Query(
        None, description="Options provider (e.g. ibkr, ibkrweb, schwab)."
    ),
    format: str = "json",
) -> Any:
    """Get a specific option quote.

    `option_id` may carry the `O:` prefix (`O:AAPL250117C00150000`), which is
    stripped before the provider call.
    The response includes `option_root` when known (e.g. SPXW rather than SPX).

    Query Parameters:
    - market_data_type: 1=Live (requires Level 2 subscription), 2=Frozen (OPRA), 3=Delayed (default, free)
    - format: "json" (default) or "csv"

    Note:
    - If market_data_type is not specified, uses default from config (currently 3=Delayed)
    - Error 10091 warnings are normal if requesting data without proper subscription - system gracefully degrades
    """
    option_id = strip_option_prefix(option_id)
    provider = provider.lower() if provider else None
    quote = await service.get_option_quote(
        symbol, option_id, provider, market_data_type=market_data_type
    )

    if format.lower() == "csv":
        content_type, csv_data = to_csv(quote, f"{option_id}_quote.csv")
        return StreamingResponse(
            iter([csv_data]),
            media_type=content_type,
            headers={
                "Content-Disposition": f"attachment; filename={option_id}_quote.csv"
            },
        )

    return ResponseEnvelope(data=quote)
