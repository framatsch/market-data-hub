"""Contract lookup and caches for the Client Portal Gateway."""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from decimal import Decimal
from typing import Any, TypeVar

from pydantic import BaseModel, PositiveInt, TypeAdapter, ValidationError

from app.config import settings
from app.providers.futures_options import (
    FuturesOptionTerms,
    futures_option_exchange,
    select_trading_class,
)
from app.providers.ibkr_common import (
    FRONT_MONTH_BUFFER,
    FUTURES_EXCHANGES,
    INDEX_EXCHANGES,
    INDEX_ROOT_OVERRIDES,
    select_front_month,
)
from app.providers.ibkr_web_session import PROVIDER, IbkrWebSession
from app.utils.errors import (
    AppError,
    DataNotFoundError,
    DataValidationError,
    ProviderError,
)
from app.utils.option_symbols import option_root

_DAY = 86400
_WEB_INDEX_EXCHANGES = {**INDEX_EXCHANGES, "INDU": "CME"}
_MONTHS = (
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
)
_T = TypeVar("_T")
_Object = dict[str, Any]
_OptionKey = tuple[Decimal, str]


def _redis_backend() -> Any:
    # Import late: app.cache imports the provider registry.
    from app import cache

    return cache._backend


class _ContractCache:
    """Bounded local cache in front of the shared, fail-open Redis connection."""

    def __init__(self, backend: Callable[[], Any]) -> None:
        self._backend = backend
        self._local: OrderedDict[str, tuple[float, bytes]] = OrderedDict()

    def _remember(self, key: str, ttl: int, raw: bytes) -> None:
        if ttl > 0:
            self._local[key] = (time.monotonic() + ttl, raw)
            self._local.move_to_end(key)
            if len(self._local) > 4096:
                self._local.popitem(last=False)

    async def get(self, key: str, adapter: TypeAdapter[_T]) -> _T | None:
        if entry := self._local.get(key):
            if entry[0] > time.monotonic():
                self._local.move_to_end(key)
                return adapter.validate_json(entry[1])
            del self._local[key]
        if (backend := self._backend()) is not None:
            ttl, raw = await backend.get_with_ttl(key)
            if ttl > 0 and raw is not None:
                try:
                    result = adapter.validate_json(raw)
                except ValidationError:
                    return None
                self._remember(key, ttl, raw)
                return result
        return None

    async def put(
        self, key: str, adapter: TypeAdapter[_T], value: _T, ttl: int
    ) -> None:
        if ttl <= 0:
            return
        raw = adapter.dump_json(value)
        self._remember(key, ttl, raw)
        backend = self._backend()
        if backend is not None and time.monotonic() >= backend.retry_at:
            try:
                # Do not apply the public HTTP response cache TTL policy to conids.
                await backend.redis.set(key, raw, ex=ttl)
            except Exception:
                backend.failed()


class WebContract(BaseModel, frozen=True):
    conid: PositiveInt
    symbol: str
    exchange: str
    local_symbol: str | None = None
    name: str | None = None
    currency: str = "USD"

    @property
    def instrument(self) -> str:
        return self.local_symbol or self.symbol

    def source(self, root: str) -> str | None:
        return self.instrument if self.instrument != root else None


class WebFopListing(BaseModel, frozen=True):
    conid: PositiveInt
    expiry: str
    trading_class: str
    strike: Decimal
    right: str
    exchange: str
    multiplier: Decimal | None = None


class WebFopIdentity(BaseModel, frozen=True):
    conid: PositiveInt
    local_symbol: str
    underlying_conid: PositiveInt | None


class WebOptionListing(BaseModel, frozen=True):
    """One strike-scoped option contract from a complete month sweep."""

    conid: PositiveInt
    expiry: date
    trading_class: str
    strike: Decimal
    right: str
    local_symbol: str | None = None


_CONTRACT = TypeAdapter(WebContract)
_CONID = TypeAdapter(PositiveInt)
_ROOT = TypeAdapter(str)
_INFO = TypeAdapter(dict[str, Any])
_STRIKE = TypeAdapter(Decimal)
_STRIKES = TypeAdapter(dict[str, list[Decimal]])
_MISSING = TypeAdapter(bool)
_FOP_IDENTITY = TypeAdapter(WebFopIdentity)
_FOP_LISTINGS = TypeAdapter(list[WebFopListing])
_OPT_LISTINGS = TypeAdapter(list[WebOptionListing])
_FOP_LISTING_TTL = 3600
# Strikes without a contract for an expiry (e.g. outside the weekly strike range) are looked up again only after this.
_MISSING_TTL = 6 * 3600
_MISSING_EXPIRY_TTL = 3600
# Concurrent secdef/info lookups for a cold chain; the gateway pacer still bounds the request rate.
_INFO_CONCURRENCY = 4


def stock_root(root: str) -> str:
    """The gateway uses a space for share classes (e.g. BRK B, not BRK.B)."""
    return root.upper().replace(".", " ")


def _date(value: object) -> date | None:
    try:
        return (
            datetime.strptime(str(value), "%Y%m%d").date()
            if len(str(value)) == 8
            else None
        )
    except ValueError:
        return None


def _ttl(day: date) -> int:
    return max(
        0,
        int(
            (
                datetime.combine(day, day_time.min, UTC) - datetime.now(UTC)
            ).total_seconds()
        ),
    )


def _objects(raw: object, endpoint: str) -> list[_Object]:
    if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
        raise ProviderError(
            "Invalid IBKR Web API response shape", details={"endpoint": endpoint}
        )
    return raw


def _conid(row: _Object) -> int:
    try:
        return _CONID.validate_python(row.get("conid"))
    except ValidationError as exc:
        raise ProviderError("Invalid IBKR Web API contract identifier") from exc


def _section(row: _Object, sec_type: str) -> _Object | None:
    sections = row.get("sections") or []
    if not isinstance(sections, list) or any(
        not isinstance(item, dict) for item in sections
    ):
        raise ProviderError("Invalid IBKR Web API security definition sections")
    return next((item for item in sections if item.get("secType") == sec_type), None)


def _month(expiry: date) -> str:
    return f"{_MONTHS[expiry.month - 1]}{expiry.year % 100:02d}"


class IbkrWebContracts:
    def __init__(
        self,
        session: IbkrWebSession,
        *,
        redis_backend: Callable[[], Any] = _redis_backend,
    ) -> None:
        self._session = session
        self._cache = _ContractCache(redis_backend)
        self._search_lock = asyncio.Lock()
        self._option_search: dict[str, tuple[int, WebContract, frozenset[str]]] = {}
        self._fop_search: dict[str, tuple[int, WebContract, frozenset[str]]] = {}

    async def resolve(self, root: str, sec_type: str) -> WebContract:
        root = root.upper()
        if sec_type not in {"stock", "etf", "index", "future"}:
            raise DataValidationError(
                f"Unsupported IBKR Web API security type: {sec_type}"
            )
        key = f"mdh:ibkrweb:conid:{sec_type}:{root}"
        if cached := await self._cache.get(key, _CONTRACT):
            return cached
        ttl = 30 * _DAY
        if sec_type == "future":
            contract, last_trade = await self._resolve_future(root)
            ttl = _ttl(last_trade - FRONT_MONTH_BUFFER + timedelta(days=1))
        elif sec_type == "index":
            native = INDEX_ROOT_OVERRIDES.get(root, root)
            exchange = _WEB_INDEX_EXCHANGES.get(native, "CBOE")
            rows = await self._search(native, sec_type="IND")
            match = next(
                (
                    row
                    for row in rows
                    if row.get("symbol") == native
                    and row.get("description") == exchange
                    and _section(row, "IND") is not None
                ),
                None,
            )
            if match is None:
                raise DataNotFoundError("Contract", root)
            contract = WebContract(
                conid=_conid(match),
                symbol=native,
                exchange=exchange,
                name=match.get("companyName"),
            )
        else:
            contract = await self._resolve_stock(stock_root(root))
        await self._cache.put(key, _CONTRACT, contract, ttl)
        return contract

    async def _resolve_stock(self, symbol: str) -> WebContract:
        data = await self._session.request("trsrv/stocks", params={"symbols": symbol})
        if "error" in data:
            raise ProviderError("IBKR Web API stock lookup failed")
        candidates = [
            WebContract(
                conid=_conid(contract),
                symbol=symbol,
                exchange=contract["exchange"],
                name=row.get("name"),
            )
            for row in _objects(data.get(symbol, []), "trsrv/stocks")
            if row.get("assetClass") == "STK"
            for contract in _objects(row.get("contracts"), "trsrv/stocks")
            if contract.get("isUS") is True
        ]
        if not candidates:
            raise DataNotFoundError("Contract", symbol)
        if len(candidates) > 1:
            rows = await self._search(symbol, sec_type="STK")
            valid = {contract.conid: contract for contract in candidates}
            for row in rows:
                if (
                    row.get("symbol") == symbol
                    and _section(row, "STK") is not None
                    and _conid(row) in valid
                ):
                    return valid[_conid(row)]
        return candidates[0]

    async def _resolve_future(self, root: str) -> tuple[WebContract, date]:
        data = await self._session.request("trsrv/futures", params={"symbols": root})
        today = date.today()
        candidates = []
        for row in _objects(data.get(root, []), "trsrv/futures"):
            dates = [
                day
                for field in ("ltd", "expirationDate")
                if (day := _date(row.get(field))) is not None
            ]
            if dates and min(dates) >= today + FRONT_MONTH_BUFFER:
                candidates.append((min(dates), _conid(row)))
        exchange = FUTURES_EXCHANGES.get(root)
        verified = []
        exchanges = set()
        for last_trade, conid in sorted(candidates, key=lambda item: item[0]):
            info = await self.info(conid)
            actual = info.get("exchange")
            if not isinstance(actual, str) or not actual:
                raise ProviderError("Missing IBKR Web API futures exchange")
            if exchange is not None and actual != exchange:
                continue
            exchanges.add(actual)
            contract = WebContract(
                conid=conid,
                symbol=root,
                exchange=actual,
                local_symbol=info.get("local_symbol"),
                name=info.get("company_name"),
                currency=info.get("currency") or "USD",
            )
            verified.append((last_trade, (contract, last_trade)))
            if exchange is not None:
                break
            if len(exchanges) > 1:
                raise DataValidationError(
                    "Unknown futures root must resolve to exactly one exchange",
                    details={"symbol": root, "exchanges": sorted(exchanges)},
                )
        selected = select_front_month(verified, today)
        if selected is None:
            raise DataNotFoundError("Contract", root)
        return selected

    async def info(self, conid: int) -> _Object:
        key = f"mdh:ibkrweb:contract_info:{conid}"
        if cached := await self._cache.get(key, _INFO):
            return cached
        data: _Object = await self._session.request(f"iserver/contract/{conid}/info")
        if not data or "error" in data:
            raise ProviderError("Invalid IBKR Web API contract info")
        await self._cache.put(key, _INFO, data, _DAY)
        return data

    async def _search(
        self, symbol: str, *, sec_type: str | None = None, by_name: bool = False
    ) -> list[_Object]:
        path = "iserver/secdef/search"
        params = {"symbol": symbol}
        if sec_type:
            params["secType"] = sec_type
        if by_name:
            params["name"] = "true"
        try:
            data = await self._session.request(
                path, params=params, expected=(dict, list)
            )
        except DataNotFoundError:
            return []
        if isinstance(data, dict) and data.get("error") == "No symbol found":
            return []
        return _objects(data, path)

    async def search_companies(self, query: str) -> list[_Object]:
        async with self._search_lock:
            # name=true may invalidate the server's strike lookup for the same root.
            self._option_search.clear()
            self._fop_search.clear()
            return [
                row
                for row in await self._search(query, by_name=True)
                if row.get("secType") == "STK" or _section(row, "STK") is not None
            ]

    async def _option_underlying(self, root: str) -> tuple[WebContract, frozenset[str]]:
        root = stock_root(root)
        generation = self._session.generation
        cached = self._option_search.get(root)
        if cached is not None and cached[0] == generation:
            return cached[1:]
        # Non-name lookup must take place even if conids already came from Redis.
        rows = await self._search(root)
        candidates = [
            row
            for row in rows
            if row.get("symbol") == root and _section(row, "STK") is not None
        ]
        if not candidates:
            raise DataNotFoundError("Contract", root)
        match = candidates[0]
        if len(candidates) > 1:
            stock = await self.resolve(root, "stock")
            match = next(
                (row for row in candidates if _conid(row) == stock.conid), match
            )
        option = _section(match, "OPT") or {}
        contract = WebContract(
            conid=_conid(match),
            symbol=root,
            exchange=match.get("description") or "SMART",
        )
        months = frozenset(option.get("months", "").split(";")) - {""}
        if len(self._option_search) >= 1024:
            self._option_search.clear()
        self._option_search[root] = (generation, contract, months)
        return contract, months

    async def option_chain(
        self,
        root: str,
        expiry: date,
        lower: Decimal | None,
        upper: Decimal | None,
        rights: Iterable[str],
    ) -> dict[_OptionKey, int]:
        await self._session.ensure_ready()
        async with self._search_lock:
            underlying, months = await self._option_underlying(root)
            if _month(expiry) not in months:
                return {}
            rows = await self._option_strikes(underlying, _month(expiry))
            keys: list[_OptionKey] = []
            for right in rights:
                values = rows.get("call" if right == "C" else "put")
                if values is None:
                    raise ProviderError("Invalid IBKR Web API strikes payload")
                for strike in values:
                    if (lower is None or lower <= strike) and (
                        upper is None or strike <= upper
                    ):
                        keys.append((strike, right))
            return await self._option_ids(underlying, expiry, sorted(set(keys)))

    async def option_months(self, root: str) -> frozenset[str]:
        """Months advertised by the underlying's option section."""
        await self._session.ensure_ready()
        async with self._search_lock:
            _, months = await self._option_underlying(root)
            return months

    async def _option_strikes(
        self, underlying: WebContract, month: str
    ) -> dict[str, list[Decimal]]:
        key = f"mdh:ibkrweb:strikes:{underlying.conid}:{month}"
        rows = await self._cache.get(key, _STRIKES)
        if rows is not None:
            return rows
        raw = await self._session.request(
            "iserver/secdef/strikes",
            params={"conid": underlying.conid, "sectype": "OPT",
                    "month": month, "exchange": "SMART"},
        )
        try:
            rows = _STRIKES.validate_python(raw)
        except ValidationError as exc:
            raise ProviderError("Invalid IBKR Web API strikes payload") from exc
        if "call" not in rows or "put" not in rows:
            raise ProviderError("Incomplete IBKR Web API option strikes payload")
        await self._cache.put(key, _STRIKES, rows, 300)
        return rows

    async def option_month_listings(
        self, root: str, month: str
    ) -> list[WebOptionListing]:
        """Exhaust every listed strike; a failed lookup never becomes an empty month."""
        await self._session.ensure_ready()
        # Hold the search lock for the entire sweep so concurrent name searches
        # cannot invalidate the gateway's stateful secdef context mid-listing.
        async with self._search_lock:
            underlying, months = await self._option_underlying(root)
            if month not in months:
                return []
            key = f"mdh:ibkrweb:optmaturities:{underlying.conid}:{month}"
            cached = await self._cache.get(key, _OPT_LISTINGS)
            if cached is not None:
                return cached
            rows = await self._option_strikes(underlying, month)
            strikes = sorted(set(rows["call"]) | set(rows["put"]))
            if not strikes:
                # A listed month with no strikes cannot prove absence of maturities.
                raise ProviderError("IBKR Web API listed an option month without strikes")
            limit = asyncio.Semaphore(settings.OPTION_RANGE_CONCURRENCY)

            async def lookup(strike: Decimal) -> list[dict[str, Any]]:
                async with limit:
                    raw = await self._session.request(
                        "iserver/secdef/info",
                        params={"conid": underlying.conid, "sectype": "OPT",
                                "month": month, "strike": f"{strike:f}", "exchange": "SMART"},
                        expected=list,
                    )
                    return _objects(raw, "iserver/secdef/info")

            # TaskGroup cancels all remaining lookups if any one cannot be validated.
            try:
                async with asyncio.TaskGroup() as group:
                    pending = {strike: group.create_task(lookup(strike)) for strike in strikes}
            except ExceptionGroup as exc:
                first = exc.exceptions[0]
                if isinstance(first, AppError):
                    raise first from exc
                raise ProviderError("IBKR Web API month strike sweep failed") from exc
            listings: dict[int, WebOptionListing] = {}
            for strike in strikes:
                strike_rows = pending[strike].result()
                if not strike_rows:
                    raise ProviderError(
                        "IBKR Web API returned no option contracts for listed strike"
                    )
                for row in strike_rows:
                    if row.get("secType") != "OPT":
                        raise ProviderError("IBKR Web API returned a non-option contract")
                    expiry = _date(row.get("maturityDate"))
                    side = row.get("right")
                    root_name = option_root(row.get("tradingClass"), row.get("localSymbol"))
                    try:
                        actual_strike = _STRIKE.validate_python(row.get("strike"))
                    except ValidationError as exc:
                        raise ProviderError("Invalid IBKR Web API option strike") from exc
                    if (expiry is None or side not in {"C", "P"} or root_name is None
                        or actual_strike != strike or _month(expiry) != month):
                        raise ProviderError("Incomplete IBKR Web API option contract metadata")
                    conid = _conid(row)
                    listing = WebOptionListing(
                        conid=conid, expiry=expiry, trading_class=root_name,
                        strike=strike, right=side,
                        local_symbol=row.get("localSymbol") or None,
                    )
                    previous = listings.get(conid)
                    if previous is not None and previous != listing:
                        raise ProviderError("Inconsistent IBKR Web API option contract identity")
                    listings[conid] = listing
            if not listings:
                raise ProviderError(
                    "IBKR Web API returned no option contracts for listed month"
                )
            complete = sorted(listings.values(), key=lambda item: (
                item.expiry, item.trading_class, item.strike, item.right, item.conid
            ))
            await self._cache.put(key, _OPT_LISTINGS, complete, 3600)
            return complete

    async def _fop_underlying(
        self, root: str, exchange: str
    ) -> tuple[WebContract, frozenset[str]]:
        generation = self._session.generation
        cached = self._fop_search.get(root)
        if cached is not None and cached[0] == generation:
            return cached[1:]
        for row in await self._search(root):
            if row.get("symbol") != root or (section := _section(row, "FOP")) is None:
                continue
            if exchange not in (section.get("exchange") or "").split(";"):
                continue
            underlying = WebContract(conid=_conid(row), symbol=root, exchange=exchange)
            months = frozenset((section.get("months") or "").split(";")) - {""}
            self._fop_search[root] = (generation, underlying, months)
            return underlying, months
        raise DataNotFoundError("FuturesOptionRoot", root)

    async def _fop_listings(
        self, underlying: WebContract, month: str, right: str
    ) -> list[WebFopListing]:
        key = f"mdh:ibkrweb:foplist:{underlying.conid}:{month}:{right}"
        cached = await self._cache.get(key, _FOP_LISTINGS)
        if cached is not None:
            return cached
        path = "iserver/secdef/info"
        # The month-wide result must be scoped to one side; the gateway's
        # two-sided ES response can be malformed. No strike filter here, as it
        # would hide classes needed to choose the correct series for the date.
        try:
            raw = await self._session.request(
                path,
                params={
                    "conid": underlying.conid,
                    "sectype": "FOP",
                    "month": month,
                    "exchange": underlying.exchange,
                    "right": right,
                },
                expected=list,
            )
        except DataNotFoundError:
            raw = []
        try:
            listings = _FOP_LISTINGS.validate_python(
                [
                    {
                        "conid": row.get("conid"),
                        "expiry": row.get("maturityDate"),
                        "trading_class": row["tradingClass"].upper(),
                        "strike": row.get("strike"),
                        "right": right,
                        "exchange": row.get("listingExchange") or row.get("exchange"),
                        "multiplier": row.get("multiplier"),
                    }
                    for row in _objects(raw, path)
                    if row.get("secType") == "FOP" and row.get("right") == right
                ]
            )
        except (ValidationError, KeyError, AttributeError) as exc:
            raise ProviderError("Invalid IBKR Web API futures option listing") from exc
        await self._cache.put(key, _FOP_LISTINGS, listings, _FOP_LISTING_TTL)
        return listings

    async def _fop_identity(
        self, root: str, expiry: date, listing: WebFopListing
    ) -> WebFopIdentity:
        key = (
            f"mdh:ibkrweb:fopconid:{root}:{listing.trading_class}:{expiry:%Y%m%d}:"
            f"{listing.right}:{listing.strike.normalize():f}"
        )
        cached = await self._cache.get(key, _FOP_IDENTITY)
        if cached is not None and cached.conid == listing.conid:
            return cached
        info = await self.info(listing.conid)
        local_symbol = info.get("local_symbol")
        if not isinstance(local_symbol, str) or not local_symbol:
            raise ProviderError("Missing IBKR Web API futures option local symbol")
        try:
            identity = WebFopIdentity(
                conid=listing.conid,
                local_symbol=local_symbol,
                underlying_conid=info.get("underlying_con_id") or None,
            )
        except ValidationError as exc:
            raise ProviderError(
                "Invalid IBKR Web API futures option underlying"
            ) from exc
        await self._cache.put(
            key, _FOP_IDENTITY, identity, _ttl(expiry + timedelta(days=1))
        )
        return identity

    async def futures_option_chain(
        self,
        root: str,
        expiry: date,
        lower: Decimal | None,
        upper: Decimal | None,
        rights: tuple[str, ...],
        trading_class: str | None,
    ) -> tuple[FuturesOptionTerms | None, list[tuple[WebFopListing, WebFopIdentity]]]:
        exchange = futures_option_exchange(root, PROVIDER)
        await self._session.ensure_ready()
        exp_str = expiry.strftime("%Y%m%d")
        buckets = [_month(expiry)]
        if root == "CL":
            # For CL, the regular series may be filed in the next month's bucket.
            next_month = expiry.replace(day=28) + timedelta(days=4)
            buckets.append(_month(next_month))
        all_listings: list[WebFopListing] = []
        async with self._search_lock:
            underlying, available_months = await self._fop_underlying(root, exchange)
            for month in buckets:
                if month not in available_months:
                    continue
                # Parallel month-wide queries against one product returned malformed JSON.
                for side in ("C", "P"):
                    bucket = await self._fop_listings(underlying, month, side)
                    all_listings.extend(row for row in bucket if row.expiry == exp_str)

        selected = select_trading_class(
            root, expiry, (row.trading_class for row in all_listings), trading_class
        )
        if selected is None:
            return None, []  # Includes missing expiries and an unknown explicit class.
        chosen = [row for row in all_listings if row.trading_class == selected]
        terms = FuturesOptionTerms(selected, chosen[0].exchange, chosen[0].multiplier)
        if any(
            row.exchange != terms.exchange or row.multiplier != terms.multiplier
            for row in chosen
        ):
            raise ProviderError("Inconsistent IBKR Web API futures option terms")
        listings: dict[_OptionKey, WebFopListing] = {}
        for row in chosen:
            if (
                row.right not in rights
                or (lower is not None and row.strike < lower)
                or (upper is not None and row.strike > upper)
            ):
                continue
            quote_key = (row.strike, row.right)
            existing = listings.setdefault(quote_key, row)
            if existing.conid != row.conid:
                raise ProviderError(
                    "Multiple IBKR Web API futures options for one strike and right"
                )

        limit = asyncio.Semaphore(_INFO_CONCURRENCY)

        async def resolve(row: WebFopListing) -> tuple[WebFopListing, WebFopIdentity]:
            async with limit:
                return row, await self._fop_identity(root, expiry, row)

        resolved = await asyncio.gather(
            *(resolve(listings[key]) for key in sorted(listings)),
            return_exceptions=True,
        )
        contracts = []
        for item in resolved:
            if isinstance(item, BaseException):
                raise item
            contracts.append(item)
        return terms, contracts

    async def option_quote(
        self, root: str, expiry: date, strike: Decimal, right: str
    ) -> int | None:
        await self._session.ensure_ready()
        key = (strike, right)
        cached = await self._cache.get(
            self._option_key(stock_root(root), expiry, *key), _CONID
        )
        if cached is not None:
            return cached
        async with self._search_lock:
            underlying, months = await self._option_underlying(root)
            if _month(expiry) not in months:
                return None
            return (await self._option_ids(underlying, expiry, [key])).get(key)

    @staticmethod
    def _option_key(root: str, expiry: date, strike: Decimal, right: str) -> str:
        return f"mdh:ibkrweb:optconid:{root}:{expiry:%Y%m%d}:{right}:{strike.normalize():f}"

    @staticmethod
    def _option_root_key(root: str, expiry: date, strike: Decimal, right: str) -> str:
        return f"mdh:ibkrweb:optroot:{root}:{expiry:%Y%m%d}:{right}:{strike.normalize():f}"

    async def option_root(
        self, root: str, expiry: date, strike: Decimal, right: str
    ) -> str | None:
        """Return the trading class captured with a resolved option conid, if known."""
        return await self._cache.get(
            self._option_root_key(stock_root(root), expiry, strike, right), _ROOT
        )

    @staticmethod
    def _missing_key(
        root: str, expiry: date, strike: Decimal | None = None, right: str | None = None
    ) -> str:
        suffix = "" if strike is None else f":{right}:{strike.normalize():f}"
        return f"mdh:ibkrweb:optmissing:{root}:{expiry:%Y%m%d}{suffix}"

    async def _option_ids(
        self, underlying: WebContract, expiry: date, keys: list[_OptionKey]
    ) -> dict[_OptionKey, int]:
        root = underlying.symbol
        if keys:
            expiry_missing: bool | None = await self._cache.get(
                self._missing_key(root, expiry), _MISSING
            )
            if expiry_missing:
                return {}
        found: dict[_OptionKey, int] = {}
        missing: dict[Decimal, set[str]] = {}
        for strike, right in keys:
            if (
                conid := await self._cache.get(
                    self._option_key(root, expiry, strike, right), _CONID
                )
            ) is not None:
                found[strike, right] = conid
            elif not await self._cache.get(
                self._missing_key(root, expiry, strike, right), _MISSING
            ):
                missing.setdefault(strike, set()).add(right)
        ttl = _ttl(expiry + timedelta(days=1))
        path = "iserver/secdef/info"
        limit = asyncio.Semaphore(_INFO_CONCURRENCY)

        async def lookup(strike: Decimal, rights: set[str]) -> list[_Object]:
            params: dict[str, Any] = {
                "conid": underlying.conid,
                "sectype": "OPT",
                "month": _month(expiry),
                "strike": f"{strike:f}",
                "exchange": "SMART",
            }
            if len(rights) == 1:
                params["right"] = next(iter(rights))
            async with limit:
                try:
                    return _objects(
                        await self._session.request(path, params=params, expected=list),
                        path,
                    )
                except (DataNotFoundError, DataValidationError):
                    return []  # the gateway rejects strikes it does not list; skip only this strike

        # A TaskGroup cancels the remaining lookups as soon as one fails with a real error.
        async with asyncio.TaskGroup() as group:
            tasks = {
                strike: group.create_task(lookup(strike, rights))
                for strike, rights in missing.items()
            }
        for strike, rights in missing.items():
            rows = tasks[strike].result()
            # Prefer the standard trading class to adjusted contracts with the same strike.
            rows.sort(key=lambda row: row.get("tradingClass") != root)
            for row in rows:
                side = row.get("right")
                if (
                    not isinstance(side, str)
                    or side not in rights
                    or _date(row.get("maturityDate")) != expiry
                ):
                    continue
                try:
                    actual_strike = _STRIKE.validate_python(row.get("strike"))
                except ValidationError as exc:
                    raise ProviderError("Invalid IBKR Web API option strike") from exc
                if actual_strike == strike and (strike, side) not in found:
                    conid = _conid(row)
                    found[strike, side] = conid
                    await self._cache.put(
                        self._option_key(root, expiry, strike, side), _CONID, conid, ttl
                    )
                    trading_class = row.get("tradingClass")
                    if isinstance(trading_class, str) and trading_class.strip():
                        await self._cache.put(
                            self._option_root_key(root, expiry, strike, side),
                            _ROOT, trading_class.strip().upper(), ttl,
                        )
            for side in rights:
                if (strike, side) not in found:
                    await self._cache.put(
                        self._missing_key(root, expiry, strike, side),
                        _MISSING,
                        True,
                        _MISSING_TTL,
                    )
        if missing and not found:
            # The month is listed but this expiry is not: answer repeated requests without a strike walk.
            await self._cache.put(
                self._missing_key(root, expiry), _MISSING, True, _MISSING_EXPIRY_TTL
            )
        return {key: found[key] for key in keys if key in found}
