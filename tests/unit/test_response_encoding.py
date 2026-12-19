"""Single encoding of cached JSON answers (change optimize-store-answer-path, S1)."""

import asyncio
import base64
import json
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import Response
from fastapi.encoders import jsonable_encoder
from fastapi.routing import APIRoute, serialize_response
from test_data_observability import CHAIN, HISTORY, http_data  # noqa: F401

from app import cache
from app.main import app
from app.models.common import EnvelopeMeta, MarketStatus, ResponseEnvelope
from app.models.company import CompanyProfile, CompanySummary
from app.models.earnings import (
    EarningsEvent,
    EarningsSymbolStatus,
    NextEarnings,
)
from app.models.news import NewsArticle, NewsMetadata, NewsResponse
from app.models.options import (
    ExpirationEntry,
    ExpiryChain,
    OptionChain,
    OptionChainRange,
    OptionQuote,
)
from app.models.price import PriceBar
from app.models.volatility import (
    ImpliedVolatilityTenor,
    VolatilityHistory,
    VolatilityPoint,
    VolatilitySnapshot,
    VolatilityStats,
)

AS_OF = datetime(2026, 12, 3, 21, 0, 0, 123456, tzinfo=UTC)


def bars(count: int) -> list[PriceBar]:
    first = datetime(2025, 3, 3, 6, tzinfo=UTC)
    return [
        PriceBar(
            symbol="SPY", start=first + timedelta(days=i), end=first + timedelta(days=i),
            open=Decimal("603.2"), high=Decimal("604.50"), low=Decimal("1E+1"),
            close=Decimal("603.45"), volume=73461190 + i, provider="schwab",
        )
        for i in range(count)
    ]


def envelope(data, meta=None) -> ResponseEnvelope:
    return ResponseEnvelope(data=data, meta=meta or EnvelopeMeta(data_as_of=AS_OF))


SAMPLES = {
    "/prices/{symbol}/history": envelope(bars(3)),
    "/prices/{symbol}/history stale": envelope(
        bars(1), EnvelopeMeta(data_as_of=AS_OF, stale=True, stale_reason="PROVIDER_TIMEOUT",
                              source_provider="ibkr"),
    ),
    "/options/{symbol}/chain": envelope(OptionChain(
        underlying_symbol="SPY", expiry=date(2026, 12, 4), provider="schwab",
        underlying_price=Decimal("739.18"), multiplier=Decimal(100),
        options=[OptionQuote(
            symbol="SPY   261204C00500000", underlying_symbol="SPY", strike=Decimal("500.0"),
            expiry=date(2026, 12, 4), type="call", price=Decimal("238.78"), bid=Decimal("238.11"),
            ask=None, volume=0, open_interest=23, implied_volatility=3.27865, delta=1.012,
            gamma=0.0, theta=-9.107, vega=None, provider="schwab",
        )],
    )),
    "/options/{symbol}/chains": envelope(OptionChainRange(
        underlying_symbol="I:SPX", provider="schwab", from_date=date(2027, 1, 15),
        to_date=date(2027, 1, 15), expirations=[ExpiryChain(
            underlying_symbol="I:SPX", expiry=date(2027, 1, 15), provider="schwab",
            dte=28, option_root="SPXW", options=[],
        )],
    )),
    "/options/{symbol}/expirations": envelope([
        ExpirationEntry(expiry=date(2027, 1, 15), dte=28, option_root="SPXW"),
    ]),
    "/companies/{symbol}": envelope(CompanyProfile(
        symbol="AAPL", name="Apple Inc", exchange="NASDAQ", currency="USD",
        website="https://www.apple.com", employees=164000, provider="lseg",
    )),
    "/volatility/{symbol}/stats": envelope(VolatilityStats(
        symbol="SPY", sec_type="etf", source_instrument="SPYATMIV.U", tenor_days=30, provider="lseg",
        window=252, window_points=252, window_start=date(2025, 11, 25), window_end=date(2026, 12, 3),
        current=Decimal("0.1420"), min=Decimal("0.1021"), max=Decimal("0.2944"),
        iv_rank=Decimal("20.75"), iv_percentile=Decimal("61.75"),
    )),
    "/volatility/{symbol}/history": envelope(VolatilityHistory(
        symbol="SPY", sec_type="etf", source_instrument="SPYATMIV.U", tenor_days=30, provider="lseg",
        points=[VolatilityPoint(date=date(2026, 12, 2), iv=Decimal("0.1420"), iv_call=None)],
    )),
    "/earnings/next": ResponseEnvelope(
        data=[NextEarnings(
            symbol="AAPL", status="ok", days_until=40,
            event=EarningsEvent(symbol="AAPL", report_date=date(2027, 1, 29), provider="earningsapi",
                                eps_estimate=Decimal("2.35"), updated_at=AS_OF),
        )],
        meta=EnvelopeMeta(data_as_of=AS_OF, stale=False, provider="earningsapi"),
    ),
}

EVENT = EarningsEvent(symbol="AAPL", report_date=date(2027, 1, 29), provider="earningsapi",
                      eps_estimate=Decimal("2.35"), updated_at=AS_OF)
EARNINGS_META = EnvelopeMeta(
    data_as_of=AS_OF,
    stale=True,
    provider="earningsapi",
    providers={"upcoming": "earningsapi", "history": "earningsapi"},
    symbols=[
        EarningsSymbolStatus(symbol="AAPL").model_dump(mode="json", exclude_none=True)
    ],
)
SAMPLES |= {
    "/earnings/calendar": ResponseEnvelope(data=[EVENT], meta=EARNINGS_META),
    "/companies/{symbol}/earnings": ResponseEnvelope(data=[EVENT], meta=EARNINGS_META),
    "/companies/search": envelope([
        CompanySummary(symbol="AAPL", name="Apple Inc", exchange="NASDAQ", provider="lseg"),
    ]),
    "/companies/{symbol}/news": NewsResponse(
        data=[NewsArticle(
            article_id="finnhub:1", title="t", summary="s", published_at=AS_OF, source="x",
            url="https://example.com/a", sentiment={"positive": 0.5},
        )],
        meta=NewsMetadata(total=1, limit=10, offset=0, has_more=False, provider="finnhub",
                          from_date=date(2026, 12, 1), to_date=date(2026, 12, 3)),
    ),
    "/volatility/{symbol}": envelope(VolatilitySnapshot(
        symbol="SPY", sec_type="etf", method="provider_atm_index", source_instrument="SPYATMIV.U",
        as_of=date(2026, 12, 3), provider="lseg",
        implied=[ImpliedVolatilityTenor(tenor_days=30, iv=Decimal("0.14201"))],
    )),
    "/market-status": envelope(MarketStatus(
        market="closed", exchanges={"NYSE": "closed"}, server_time=AS_OF, provider="schwab",
    )),
}
ROUTES = {route.path: route for route in app.routes if isinstance(route, APIRoute)}


def old_path(value) -> bytes:
    return json.dumps(jsonable_encoder(value)).encode()


def previous_http_body(path: str, value) -> bytes:
    """Body of the previous release: FastAPI's `response_model` path, else jsonable_encoder."""
    field = ROUTES[path.split(" ")[0]].response_field
    content = asyncio.run(serialize_response(field=field, response_content=value))
    return json.dumps(jsonable_encoder(content)).encode()


def new_path(value) -> bytes:
    return value.__pydantic_serializer__.to_json(value, by_alias=True)


@pytest.mark.parametrize("path", sorted(SAMPLES))
def test_parsed_json_equals_the_previous_http_body(path):
    value = SAMPLES[path]
    assert json.loads(new_path(value)) == json.loads(previous_http_body(path, value))


def test_every_cached_route_has_a_contract_case():
    cached = {path for path, route in ROUTES.items() if route.endpoint in cache.cached_endpoints}
    assert cached, "no cached routes found"
    assert cached <= {path.split(" ")[0] for path in SAMPLES}, cached - set(SAMPLES)


def test_decimals_stay_strings_and_timestamps_keep_z():
    data = json.loads(new_path(SAMPLES["/prices/{symbol}/history"]))
    assert data["data"][0]["close"] == "603.45"
    assert data["data"][0]["start"] == "2025-03-03T06:00:00Z"
    assert data["meta"] == {"data_as_of": "2026-12-03T21:00:00.123456Z"}


def test_earnings_extra_meta_fields_are_preserved():
    sample = SAMPLES["/earnings/calendar"]
    meta = json.loads(new_path(sample))["meta"]
    assert meta["provider"] == "earningsapi"
    assert meta["providers"] == {"upcoming": "earningsapi", "history": "earningsapi"}
    assert meta["symbols"] == [
        {"symbol": "AAPL", "status": "ok", "history": "not_requested"}
    ]
    assert meta["stale"] is True
    assert meta == json.loads(previous_http_body("/earnings/calendar", sample))["meta"]


def test_coder_stores_the_raw_body_and_reads_every_format():
    body = new_path(SAMPLES["/prices/{symbol}/history"])
    stored = cache.MdhJsonCoder.encode(Response(body, media_type="application/json"))
    assert stored.startswith(b"MDHR1") and stored.endswith(body)
    restored = cache.MdhJsonCoder.decode(stored)
    assert isinstance(restored, Response)
    assert (restored.body, restored.media_type, restored.status_code) == (body, "application/json", 200)
    # Entries written by 1.10.0 and older.
    legacy = json.dumps({
        "_mdh_response": True, "body": base64.b64encode(b"a,b\n1,2\n").decode(), "status": 200,
        "media_type": "text/csv", "headers": {"content-type": "text/csv"},
    }).encode()
    assert cache.MdhJsonCoder.decode(legacy).body == b"a,b\n1,2\n"
    assert cache.MdhJsonCoder.decode(old_path(SAMPLES["/volatility/{symbol}/stats"]))["data"]["current"] == "0.1420"


@pytest.fixture
def no_jsonable_encoder(monkeypatch):
    calls = []

    def spy(value, *args, **kwargs):
        calls.append(type(value).__name__)
        return jsonable_encoder(value, *args, **kwargs)

    monkeypatch.setattr("fastapi.routing.jsonable_encoder", spy)
    monkeypatch.setattr(cache, "jsonable_encoder", spy)
    return calls


@pytest.mark.parametrize("url", [CHAIN, HISTORY])
def test_miss_encodes_once_and_hit_returns_the_stored_bytes(http_data, cache_redis, no_jsonable_encoder, url):  # noqa: F811
    client, _ = http_data
    miss = client.get(url)
    assert miss.status_code == 200
    assert miss.headers["X-FastAPI-Cache"] == "MISS"
    assert miss.headers["content-type"] == "application/json"
    [stored] = cache_redis.entries.values()
    assert stored.startswith(b"MDHR1") and stored.endswith(miss.content)
    hit = client.get(url)
    assert hit.headers["X-FastAPI-Cache"] == "HIT"
    assert hit.content == miss.content
    assert no_jsonable_encoder == []


def test_entry_of_the_previous_release_is_served(http_data, cache_redis, no_jsonable_encoder):  # noqa: F811
    client, provider = http_data
    client.get(CHAIN)
    [key] = cache_redis.entries
    fresh = json.loads(client.get(CHAIN).content)
    cache_redis.entries[key] = json.dumps(fresh).encode()  # plain JSON as written by 1.10.0
    old = client.get(CHAIN)
    assert old.headers["X-FastAPI-Cache"] == "HIT"
    assert json.loads(old.content) == fresh
    assert provider.chain_calls == 1


def test_430_bars_encode_in_less_than_3_ms():
    value = envelope(bars(430))
    best = min(_timed(new_path, value) for _ in range(5))
    assert best < 0.003, f"{best * 1000:.2f} ms"


def _timed(fn, value) -> float:
    started = time.perf_counter()
    fn(value)
    return time.perf_counter() - started
