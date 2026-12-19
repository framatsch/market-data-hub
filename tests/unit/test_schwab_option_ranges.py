import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.models.options import ExpirationInfo
from app.providers.schwab import SchwabProvider, _chunks
from app.utils.errors import (
    DataValidationError,
    ProviderConnectionError,
    ProviderError,
    ProviderNotEntitledError,
    ProviderTimeoutError,
)

FIXTURES = Path(__file__).parents[1] / "fixtures/schwab"


class _Response:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


def _contract(expiry: str, root: str, strike: float, right: str, oi: int | None) -> dict[str, Any]:
    stamp = date.fromisoformat(expiry).strftime("%y%m%d")
    contract: dict[str, Any] = {
        "symbol": f"{root:<6}{stamp}{right}{int(strike * 1000):08d}",
        "optionRoot": root, "strikePrice": strike, "mark": 1.5, "bid": 1.4, "ask": 1.6,
    }
    if oi is not None:
        contract["openInterest"] = oi
    return contract


def _chain(*rows: tuple[str, str, float, str, int | None]) -> dict[str, Any]:
    data: dict[str, Any] = {"callExpDateMap": {}, "putExpDateMap": {}}
    for expiry, root, strike, right, oi in rows:
        side = data["callExpDateMap" if right == "C" else "putExpDateMap"]
        strikes = side.setdefault(f"{expiry}:30", {})
        strikes.setdefault(str(strike), []).append(_contract(expiry, root, strike, right, oi))
    return data


@pytest.fixture
def provider(monkeypatch) -> SchwabProvider:
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 50)
    instance = SchwabProvider()
    instance._check_rate_limit = AsyncMock()  # type: ignore[method-assign]
    instance.client = SimpleNamespace(
        get_option_expiration_chain=AsyncMock(), get_option_chain=AsyncMock()
    )
    instance._get_client = AsyncMock(return_value=instance.client)  # type: ignore[method-assign]
    return instance


def _probe_listing(symbol: str) -> dict[str, Any]:
    probe = json.loads((FIXTURES / "option_range_probe.json").read_text())
    return {"expirationList": probe["symbols"][symbol]["expirations"]}


def _info(expiry: str, root: str) -> ExpirationInfo:
    return ExpirationInfo(expiry=date.fromisoformat(expiry), option_root=root)


async def test_live_spx_listing_splits_roots_and_maps_only_verified_hints(provider):
    provider.client.get_option_expiration_chain.return_value = _Response(
        200, _probe_listing("$SPX")
    )
    listing = await provider.get_option_expirations(
        "SPX", date(2026, 12, 31), date(2027, 1, 15), sec_type="index"
    )
    provider.client.get_option_expiration_chain.assert_awaited_once_with("$SPX")
    by_key = {(info.expiry.isoformat(), info.option_root): info.expiration_type for info in listing}
    # S marks the date: SPX is the standard series, SPXW on the same date stays unknown.
    assert by_key["2027-01-15", "SPX"] == "monthly"
    assert by_key["2027-01-15", "SPXW"] == "unknown"
    # W lumps dailies, weeklies and the quarter/month end together.
    assert by_key["2026-12-31", "SPXW"] == "unknown"
    assert by_key["2027-01-04", "SPXW"] == "unknown"
    assert [key for key in by_key if key[0] == "2027-01-15"] == [
        ("2027-01-15", "SPX"), ("2027-01-15", "SPXW"),
    ]
    assert all(date(2026, 12, 31) <= info.expiry <= date(2027, 1, 15) for info in listing)


async def test_live_spy_listing_monthly_only_on_standard_date(provider):
    provider.client.get_option_expiration_chain.return_value = _Response(
        200, _probe_listing("SPY")
    )
    listing = await provider.get_option_expirations("SPY", date(2027, 1, 1), date(2027, 1, 31))
    assert [(info.expiry.day, info.expiration_type) for info in listing] == [
        (8, "unknown"), (15, "monthly"), (22, "unknown"), (29, "unknown"),
    ]


async def test_listing_without_roots_fails_instead_of_merging(provider):
    provider.client.get_option_expiration_chain.return_value = _Response(200, {
        "expirationList": [{"expirationDate": "2027-01-15", "expirationType": "S"}],
    })
    with pytest.raises(ProviderError, match="lacks option roots"):
        await provider.get_option_expirations("SPY", date(2027, 1, 1), date(2027, 1, 31))


@pytest.mark.parametrize(("text", "error"), [
    ("Market data subscription not entitled for this symbol", ProviderNotEntitledError),
    ("access token expired", ProviderConnectionError),
])
async def test_listing_403_maps_entitlement_and_token(provider, text, error):
    provider.client.get_option_expiration_chain.return_value = _Response(403, {}, text)
    with pytest.raises(error):
        await provider.get_option_expirations("SPY", date(2027, 1, 1), date(2027, 1, 31))


async def test_chain_range_keeps_spx_and_spxw_apart(provider):
    data = json.loads((FIXTURES / "option_chain_multi_root.json").read_text())
    provider.client.get_option_chain.return_value = _Response(200, data)
    listing = [_info("2027-01-15", "SPX"), _info("2027-01-15", "SPXW")]
    results = await provider.get_option_chains(
        "SPX", date(2027, 1, 15), date(2027, 1, 15), Decimal(0), Decimal(100000),
        sec_type="index", expirations=listing,
    )
    assert [(result.info.option_root, result.error) for result in results] == [
        ("SPX", None), ("SPXW", None),
    ]
    for result in results:
        assert result.chain is not None and result.chain.options
        assert {option.option_root for option in result.chain.options} == {result.info.option_root}
    spx, spxw = (result.chain for result in results)
    assert spx is not None and spxw is not None
    # Same strikes exist in both series; neither may swallow the other.
    assert {o.strike for o in spx.options} & {o.strike for o in spxw.options}


async def test_missing_open_interest_stays_null_and_empty_expiry_is_ok(provider):
    provider.client.get_option_chain.return_value = _Response(200, _chain(
        ("2027-01-22", "SPY", 550.0, "P", None),
        ("2027-01-22", "SPY", 555.0, "P", 12),
        ("2027-01-29", "SPY", 700.0, "P", 3),
    ))
    results = await provider.get_option_chains(
        "SPY", date(2027, 1, 22), date(2027, 1, 29), Decimal(550), Decimal(600), right="put",
        expirations=[_info("2027-01-22", "SPY"), _info("2027-01-29", "SPY")],
    )
    first, second = results
    assert first.chain is not None
    assert [(o.strike, o.open_interest) for o in first.chain.options] == [
        (Decimal("550.0"), None), (Decimal("555.0"), 12),
    ]
    # Listed and returned, but nothing inside the strike bounds: a genuine empty expiry.
    assert second.chain is not None and second.chain.options == []
    call = provider.client.get_option_chain.await_args
    assert call.kwargs["from_date"] == date(2027, 1, 22)
    assert call.kwargs["to_date"] == date(2027, 1, 29)
    assert call.kwargs["contract_type"] == "PUT"


async def test_omitted_listed_root_is_an_expiry_failure(provider):
    provider.client.get_option_chain.return_value = _Response(200, _chain(
        ("2027-01-15", "SPX", 6000.0, "P", 1),
    ))
    results = await provider.get_option_chains(
        "SPX", date(2027, 1, 15), date(2027, 1, 15), Decimal(5000), Decimal(7000), right="put",
        sec_type="index", expirations=[_info("2027-01-15", "SPX"), _info("2027-01-15", "SPXW")],
    )
    assert results[0].chain is not None
    assert isinstance(results[1].error, ProviderError)
    assert "omitted" in results[1].error.message


async def test_sequential_chunks_skip_windows_without_listing(provider, monkeypatch):
    monkeypatch.setattr(settings, "SCHWAB_OPTION_RANGE_CHUNK_DAYS", 14)
    provider.client.get_option_chain.side_effect = lambda *_a, **_k: _Response(200, _chain(
        ("2027-01-01", "SPY", 600.0, "P", 1), ("2027-01-14", "SPY", 600.0, "P", 1),
        ("2027-02-12", "SPY", 600.0, "P", 1),
    ))
    listing = [_info("2027-01-01", "SPY"), _info("2027-01-14", "SPY"), _info("2027-02-12", "SPY")]
    results = await provider.get_option_chains(
        "SPY", date(2027, 1, 1), date(2027, 2, 12), Decimal(500), Decimal(700),
        expirations=listing,
    )
    windows = [(c.kwargs["from_date"], c.kwargs["to_date"])
               for c in provider.client.get_option_chain.await_args_list]
    # The middle window (Jan 15-28) has no listed expiry and is never requested.
    assert windows == [
        (date(2027, 1, 1), date(2027, 1, 14)), (date(2027, 2, 12), date(2027, 2, 12)),
    ]
    assert all(result.chain is not None for result in results)


def test_chunks_are_inclusive_and_contiguous():
    assert _chunks(date(2027, 1, 1), date(2027, 1, 30), 14) == [
        (date(2027, 1, 1), date(2027, 1, 14)), (date(2027, 1, 15), date(2027, 1, 28)),
        (date(2027, 1, 29), date(2027, 1, 30)),
    ]


@pytest.mark.parametrize("failure", [_Response(502, {}), TimeoutError()])
async def test_failed_chunk_is_bisected_once_and_failed_half_is_marked(provider, failure):
    ok = _Response(200, _chain(
        ("2027-01-04", "SPY", 600.0, "P", 1), ("2027-01-05", "SPY", 600.0, "P", 1),
    ))
    provider.client.get_option_chain.side_effect = [
        failure if isinstance(failure, _Response) else TimeoutError(),
        ok,
        failure if isinstance(failure, _Response) else TimeoutError(),
    ]
    listing = [_info(day, "SPY") for day in ("2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07")]
    results = await provider.get_option_chains(
        "SPY", date(2027, 1, 4), date(2027, 1, 7), Decimal(500), Decimal(700),
        expirations=listing,
    )
    windows = [(c.kwargs["from_date"], c.kwargs["to_date"])
               for c in provider.client.get_option_chain.await_args_list]
    assert windows == [
        (date(2027, 1, 4), date(2027, 1, 7)),
        (date(2027, 1, 4), date(2027, 1, 5)),
        (date(2027, 1, 6), date(2027, 1, 7)),
    ]
    assert [result.chain is not None for result in results] == [True, True, False, False]
    expected = ProviderError if isinstance(failure, _Response) else ProviderTimeoutError
    assert all(isinstance(result.error, expected) for result in results[2:])


async def test_single_day_failure_is_not_bisected(provider):
    provider.client.get_option_chain.return_value = _Response(503, {})
    results = await provider.get_option_chains(
        "SPY", date(2027, 1, 4), date(2027, 1, 4), Decimal(500), Decimal(700),
        expirations=[_info("2027-01-04", "SPY")],
    )
    assert provider.client.get_option_chain.await_count == 1
    assert isinstance(results[0].error, ProviderError)


async def test_underlying_403_is_a_request_level_error(provider):
    provider.client.get_option_chain.return_value = _Response(
        403, {}, "Market data subscription not entitled for this symbol"
    )
    with pytest.raises(ProviderNotEntitledError):
        await provider.get_option_chains(
            "SPY", date(2027, 1, 4), date(2027, 1, 7), Decimal(500), Decimal(700),
            expirations=[_info("2027-01-04", "SPY"), _info("2027-01-07", "SPY")],
        )
    assert provider.client.get_option_chain.await_count == 1


async def test_contract_budget_raises_instead_of_truncating(provider, monkeypatch):
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_CONTRACTS", 1)
    monkeypatch.setattr(settings, "SCHWAB_OPTION_RANGE_CHUNK_DAYS", 1)
    provider.client.get_option_chain.return_value = _Response(200, _chain(
        ("2027-01-04", "SPY", 600.0, "P", 1), ("2027-01-04", "SPY", 605.0, "P", 1),
    ))
    with pytest.raises(DataValidationError) as error:
        await provider.get_option_chains(
            "SPY", date(2027, 1, 4), date(2027, 1, 5), Decimal(500), Decimal(700),
            expirations=[_info("2027-01-04", "SPY"), _info("2027-01-05", "SPY")],
        )
    assert error.value.details == {"contracts": 2, "limit": 1}
    # The budget stops paging after the first chunk.
    assert provider.client.get_option_chain.await_count == 1


async def test_listing_guard_runs_before_any_chain_request(provider, monkeypatch):
    monkeypatch.setattr(settings, "OPTION_RANGE_MAX_EXPIRATIONS", 1)
    with pytest.raises(DataValidationError):
        await provider.get_option_chains(
            "SPY", date(2027, 1, 4), date(2027, 1, 5), Decimal(500), Decimal(700),
            expirations=[_info("2027-01-04", "SPY"), _info("2027-01-05", "SPY")],
        )
    provider.client.get_option_chain.assert_not_awaited()


async def test_httpx_read_timeout_triggers_bisection_and_invalid_roots_fail(provider):
    import httpx

    half_one = _chain(("2027-01-04", "SPY", 600.0, "P", 1))
    half_two = _chain(("2027-01-05", "SPY", 600.0, "P", 2))
    provider.client.get_option_chain.side_effect = [
        httpx.ReadTimeout("slow chunk"),
        _Response(200, half_one),
        _Response(200, half_two),
    ]
    results = await provider.get_option_chains(
        "SPY", date(2027, 1, 4), date(2027, 1, 5), Decimal(500), Decimal(700),
        expirations=[_info("2027-01-04", "SPY"), _info("2027-01-05", "SPY")],
    )
    assert provider.client.get_option_chain.await_count == 3
    assert [result.chain.options[0].open_interest for result in results] == [1, 2]

    provider.client.get_option_expiration_chain.return_value = _Response(
        200, {"expirationList": [{"expirationDate": "2027-01-04", "optionRoots": ["SPY"]}]}
    )
    with pytest.raises(ProviderError, match="option roots"):
        await provider.get_option_expirations("SPY", date(2027, 1, 4), date(2027, 1, 5))
