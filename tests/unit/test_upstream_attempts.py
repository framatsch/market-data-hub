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

"""Upstream attempt counting for LSEG and IBKR."""

from unittest.mock import AsyncMock, patch

from ib_async import IB, Stock

from app.observability.metrics import REGISTRY
from app.providers import ibkr
from app.providers.lseg import LSEGProvider


def attempts(provider: str) -> float:
    return REGISTRY.get_sample_value(
        "mdh_provider_upstream_requests_total", {"provider": provider}
    ) or 0.0


def test_lseg_counts_one_attempt_per_sdk_request():
    provider = LSEGProvider()
    before = attempts("lseg")
    provider._throttle()
    provider._throttle()
    assert attempts("lseg") == before + 2


async def test_ibkr_counts_requests_of_a_real_ib_object():
    ib = IB()
    ib.reqHistoricalDataAsync = AsyncMock(return_value=[])  # type: ignore[method-assign]
    ib.reqContractDetailsAsync = AsyncMock(return_value=[])  # type: ignore[method-assign]
    ib.reqMktData = lambda *args, **kwargs: None  # type: ignore[method-assign, assignment]
    metered = ibkr._meter_ib(ib)
    before = attempts("ibkr")

    await metered.reqHistoricalDataAsync("contract")
    # The real qualifyContractsAsync sends one contract-details request per contract
    # through the wrapped instance attribute: counted exactly once each.
    await metered.qualifyContractsAsync(Stock("A"), Stock("B"), Stock("C"))
    metered.reqMktData("contract")

    assert attempts("ibkr") == before + 1 + 3 + 1


def test_ibkr_leaves_mocked_ib_untouched():
    with patch("app.providers.ibkr.IB") as mock_ib:
        provider = ibkr.IBKRProvider()
    assert provider.ib is mock_ib.return_value
