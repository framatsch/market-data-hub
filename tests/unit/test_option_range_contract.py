"""Cross-provider range contract (add-option-chain-ranges 6.2).

One upstream scenario is mocked at each provider's own wire format and run through
the real ``OptionsService``: AAPL on 2027-01-15 lists two roots (AAPL, AAPL1) with the
same call strike, 2027-01-22 lists AAPL only, and one strike lies outside the bounds.
Every provider must return the same complete (expiry, root) entries and contracts in
one response schema, keep same-strike contracts of distinct roots, and never turn a
missing open interest into zero. Series types may differ but must be valid.
"""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from ib_async import Ticker

from app.config import settings
from app.models.options import ExpirationType, OptionChainRange
from app.providers.base import BaseOptionsProvider
from app.providers.ibkr import IBKRProvider
from app.providers.ibkr_web import IbkrWebProvider
from app.providers.ibkr_web_config import IbkrWebConnectionConfig
from app.providers.ibkr_web_contracts import IbkrWebContracts
from app.providers.ibkr_web_session import GatewayPacer, IbkrWebSession
from app.providers.polygon import PolygonProvider
from app.providers.schwab import SchwabProvider
from app.services.options_service import OptionsService
from app.utils.symbols import parse_symbol

START, END = date(2027, 1, 15), date(2027, 1, 22)
# (expiry, root, right, strike, open_interest or None when the provider omits it)
CONTRACTS = [
    ("2027-01-15", "AAPL", "C", 100.0, 7),
    ("2027-01-15", "AAPL", "P", 100.0, None),
    ("2027-01-15", "AAPL1", "C", 100.0, None),
    ("2027-01-15", "AAPL", "C", 150.0, 3),  # outside the strike bounds
    ("2027-01-22", "AAPL", "C", 100.0, 0),
]
EXPECTED = {
    ("2027-01-15", "AAPL"): [("call", "100"), ("put", "100")],
    ("2027-01-15", "AAPL1"): [("call", "100")],
    ("2027-01-22", "AAPL"): [("call", "100")],
}
IBKR_WEB_DATA = json.loads(
    (Path(__file__).parents[1] / "fixtures/ibkrweb/gateway_responses.json").read_text()
)


def _occ(expiry: str, root: str, right: str, strike: float) -> str:
    return f"{root:<6}{expiry[2:4]}{expiry[5:7]}{expiry[8:10]}{right}{int(strike * 1000):08d}"


class _Response:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self) -> Any:
        return self._payload


def _schwab() -> SchwabProvider:
    provider = SchwabProvider()
    provider._check_rate_limit = AsyncMock()  # type: ignore[method-assign]
    chain: dict[str, Any] = {"callExpDateMap": {}, "putExpDateMap": {}}
    for expiry, root, right, strike, oi in CONTRACTS:
        side = chain["callExpDateMap" if right == "C" else "putExpDateMap"]
        row: dict[str, Any] = {
            "symbol": _occ(expiry, root, right, strike), "optionRoot": root,
            "strikePrice": strike, "mark": 2.5, "bid": 2.4, "ask": 2.6,
        }
        if oi is not None:
            row["openInterest"] = oi
        side.setdefault(f"{expiry}:30", {}).setdefault(str(strike), []).append(row)
    client = SimpleNamespace(
        get_option_expiration_chain=AsyncMock(return_value=_Response(200, {"expirationList": [
            {"expirationDate": "2027-01-15", "expirationType": "S", "optionRoots": "AAPL, AAPL1"},
            {"expirationDate": "2027-01-22", "expirationType": "W", "optionRoots": "AAPL"},
        ]})),
        get_option_chain=AsyncMock(return_value=_Response(200, chain)),
    )
    provider._get_client = AsyncMock(return_value=client)  # type: ignore[method-assign]
    return provider


def _polygon() -> PolygonProvider:
    def page(results: list[dict[str, Any]]) -> MagicMock:
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"results": results, "next_url": None}
        return response

    def reference(expiry: str, root: str, right: str, strike: float) -> dict[str, Any]:
        return {"ticker": f"O:{_occ(expiry, root, right, strike).replace(' ', '')}",
                "expiration_date": expiry, "strike_price": strike,
                "contract_type": "call" if right == "C" else "put"}

    def handle(url: str, params: dict[str, Any]) -> MagicMock:
        if "reference/options/contracts" in url:
            return page([reference(*row[:4]) for row in CONTRACTS])
        assert "snapshot/options" in url
        low, high = float(params["strike_price.gte"]), float(params["strike_price.lte"])
        rows = []
        for expiry, root, right, strike, oi in CONTRACTS:
            if low <= strike <= high:
                row: dict[str, Any] = {"details": reference(expiry, root, right, strike),
                                       "day": {"close": 2.5}}
                if oi is not None:
                    row["open_interest"] = oi
                rows.append(row)
        return page(rows)

    with patch("app.providers.polygon.httpx.AsyncClient") as client:
        client.return_value.get = AsyncMock(side_effect=handle)
        provider = PolygonProvider()
    provider.api_key = "test-polygon-key"
    return provider


def _ibkr_web() -> IbkrWebProvider:
    conids = {row: 700 + index for index, row in enumerate(CONTRACTS)}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/api/")
        params = dict(request.url.params)
        if path == "iserver/auth/status":
            return httpx.Response(200, json=IBKR_WEB_DATA["status_ready"])
        if path == "iserver/accounts":
            return httpx.Response(200, json=IBKR_WEB_DATA["accounts"])
        if path == "iserver/secdef/search":
            return httpx.Response(200, json=IBKR_WEB_DATA["search_AAPL"])
        if path == "iserver/secdef/strikes":
            assert params["month"] == "JAN27"
            return httpx.Response(200, json={"call": [100, 150], "put": [100]})
        if path == "iserver/secdef/info":
            strike = float(params["strike"])
            return httpx.Response(200, json=[
                {"conid": conids[row], "secType": "OPT", "maturityDate": row[0].replace("-", ""),
                 "strike": row[3], "right": row[2], "tradingClass": row[1]}
                for row in CONTRACTS if row[3] == strike
            ])
        assert path == "iserver/marketdata/snapshot"
        oi_by_conid = {conid: row[4] for row, conid in conids.items()}
        return httpx.Response(200, json=[
            {"conid": int(conid), "6509": "D", "31": "2.50",
             **({"7638": oi_by_conid[int(conid)]} if oi_by_conid[int(conid)] is not None else {})}
            for conid in params["conids"].split(",")
        ])

    clock = 0.0

    async def advance(delay: float) -> None:
        nonlocal clock
        clock += delay

    gateway = IbkrWebSession(
        IbkrWebConnectionConfig.from_settings({}), timeout=1,
        transport=httpx.MockTransport(handle),
        pacer=GatewayPacer(6, clock=lambda: clock, sleep=advance),
    )
    provider = IbkrWebProvider(session=gateway)
    provider._contract_resolver = IbkrWebContracts(gateway, redis_backend=lambda: None)
    return provider


def _ibkr_tws() -> IBKRProvider:
    listed = {(row[0].replace("-", ""), row[1], row[2], row[3]) for row in CONTRACTS}
    ib = MagicMock()
    ib.reqSecDefOptParamsAsync = AsyncMock(return_value=[
        SimpleNamespace(tradingClass="AAPL", expirations={"20270115", "20270122"},
                        strikes={100.0, 150.0}),
        SimpleNamespace(tradingClass="AAPL1", expirations={"20270115"}, strikes={100.0}),
    ])
    serial = 800

    async def qualify(*contracts: Any) -> list[Any]:
        nonlocal serial
        for contract in contracts:
            if contract.secType != "OPT":
                serial += 1
                contract.conId = serial
                continue
            key = (contract.lastTradeDateOrContractMonth, contract.tradingClass,
                   contract.right, contract.strike)
            if key in listed:  # The strike grid also yields contracts that do not exist.
                serial += 1
                contract.conId = serial
                contract.localSymbol = _occ(
                    f"20{key[0][2:4]}-{key[0][4:6]}-{key[0][6:]}", key[1], key[2], key[3]
                )
        return list(contracts)

    ib.qualifyContractsAsync = AsyncMock(side_effect=qualify)
    with patch("app.providers.ibkr.IB", return_value=ib):
        provider = IBKRProvider()
    provider._ensure_connection = AsyncMock()  # type: ignore[method-assign]
    provider._disconnect = AsyncMock()  # type: ignore[method-assign]
    provider._set_market_data_type = AsyncMock()  # type: ignore[method-assign]

    async def snapshots(contracts: list[Any], skip_on_error: bool = False,
                        min_option_fraction: float = 0.5) -> list[Ticker]:
        oi_lookup = {
            (row[0].replace("-", ""), row[1], row[2], row[3]): row[4] for row in CONTRACTS
        }
        tickers = []
        for contract in contracts:
            ticker = Ticker(contract=contract)
            ticker.last, ticker.bid, ticker.ask = 2.5, 2.4, 2.6
            oi = oi_lookup[(
                contract.lastTradeDateOrContractMonth,
                contract.tradingClass, contract.right, contract.strike,
            )]
            if oi is not None:
                if contract.right == "C":
                    ticker.callOpenInterest = oi
                else:
                    ticker.putOpenInterest = oi
            tickers.append(ticker)
        return tickers

    provider._get_tickers_snapshot = AsyncMock(side_effect=snapshots)  # type: ignore[method-assign]
    return provider


PROVIDERS: dict[str, Callable[[], BaseOptionsProvider]] = {
    "schwab": _schwab, "polygon": _polygon, "ibkrweb": _ibkr_web, "ibkr": _ibkr_tws,
}


async def _run(name: str, run: Callable[[OptionsService], Awaitable[Any]]) -> Any:
    provider = PROVIDERS[name]()

    @asynccontextmanager
    async def use_provider(_name: str | None) -> AsyncIterator[BaseOptionsProvider]:
        yield provider

    try:
        return await run(OptionsService(SimpleNamespace(use_options_provider=use_provider)))
    finally:
        if isinstance(provider, IbkrWebProvider):
            await provider.close()


async def _range(name: str) -> OptionChainRange:
    return await _run(name, lambda service: service.get_option_chain_range(
        parse_symbol("AAPL"), START, END, min_strike=Decimal(95), max_strike=Decimal(105),
    ))


@pytest.fixture(autouse=True)
def _fast_settings(monkeypatch):
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 50)
    monkeypatch.setattr(settings, "IBKRWEB_ALERT_WEBHOOK_URL", "")


@pytest.mark.parametrize("name", sorted(PROVIDERS))
async def test_provider_returns_the_shared_complete_range(name):
    result = await _range(name)
    assert result.partial is False
    entries = {(entry.expiry.isoformat(), entry.option_root): entry for entry in result.expirations}
    assert list(entries) == list(EXPECTED)
    for key, entry in entries.items():
        assert entry.status == "ok"
        assert entry.expiration_type in get_args(ExpirationType)
        assert sorted((option.type, f"{option.strike.normalize():f}") for option in entry.options) \
            == EXPECTED[key]
        # Same-strike contracts of AAPL and AAPL1 stay in their own entries.
        assert {option.option_root for option in entry.options} == {key[1]}


@pytest.mark.parametrize("name", sorted(PROVIDERS))
async def test_provider_never_turns_missing_open_interest_into_zero(name):
    result = await _range(name)
    supplied = {(row[0], row[1], "call" if row[2] == "C" else "put"): row[4] for row in CONTRACTS
                if row[3] == 100.0}
    for entry in result.expirations:
        for option in entry.options:
            source = supplied[entry.expiry.isoformat(), entry.option_root, option.type]
            # Every provider must preserve exact OI values (including explicit 0 and null).
            assert option.open_interest == source


async def test_providers_share_one_response_schema_and_listing():
    results = {name: await _range(name) for name in sorted(PROVIDERS)}
    shapes = {
        name: (
            sorted(result.model_dump(mode="json")),
            {tuple(sorted(entry)) for entry in result.model_dump(mode="json")["expirations"]},
        )
        for name, result in results.items()
    }
    assert len({json.dumps(shape, default=sorted) for shape in shapes.values()}) == 1
    listings = {
        name: [(entry.expiry, entry.option_root) for entry in await _run(
            name, lambda service: service.get_option_expirations(parse_symbol("AAPL"), START, END)
        )]
        for name in sorted(PROVIDERS)
    }
    assert len({tuple(listing) for listing in listings.values()}) == 1
    # Only Schwab has a verified hint here: S with the standard root.
    schwab = {(entry.expiry, entry.option_root): entry.expiration_type
              for entry in results["schwab"].expirations}
    assert schwab[START, "AAPL"] == "monthly"
    assert schwab[START, "AAPL1"] == schwab[END, "AAPL"] == "unknown"
