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

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field


class PriceQuote(BaseModel):
    symbol: str
    price: Decimal
    currency: str
    timestamp: datetime | None = Field(
        description=(
            "Time of `price` as reported by the provider: the last trade, or the start "
            "of the daily bar the price comes from. `null` when the provider reports "
            "no time: the age of the price is unknown."
        )
    )
    provider: str
    bid: Decimal | None = None
    ask: Decimal | None = None
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    volume: int | None = None
    is_market_open: bool | None = None
    source_instrument: str | None = None

    @property
    def last_price(self) -> Decimal:
        return self.price


class PriceBar(BaseModel):
    symbol: str
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    provider: str
    source_instrument: str | None = None
    source_interval: str | None = None
