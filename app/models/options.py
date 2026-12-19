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

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field

from app.utils.errors import AppError


class OptionQuote(BaseModel):
    symbol: str
    underlying_symbol: str
    strike: Decimal
    expiry: date
    type: Literal["call", "put"]
    price: Decimal
    bid: Decimal | None = None
    ask: Decimal | None = None
    volume: int | None = None
    open_interest: int | None = None
    implied_volatility: float | None = None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    provider: str
    option_root: str | None = None


class OptionChain(BaseModel):
    underlying_symbol: str
    expiry: date
    options: list[OptionQuote]
    provider: str
    underlying_contract: str | None = None
    underlying_price: Decimal | None = None
    multiplier: Decimal | None = None
    trading_class: str | None = None
    exchange: str | None = None


ExpirationType = Literal[
    "daily", "weekly", "monthly", "quarterly", "end_of_month", "unknown"
]


class ExpirationInfo(BaseModel):
    """Complete provider listing identity and verified actual series, not a calendar guess."""

    expiry: date
    option_root: str | None = None
    expiration_type: ExpirationType = "unknown"


class ExpirationEntry(ExpirationInfo):
    dte: int


class ExpiryError(BaseModel):
    code: str
    message: str


class ExpiryChain(OptionChain):
    dte: int
    expiration_type: ExpirationType = "unknown"
    option_root: str | None = None
    status: Literal["ok", "unavailable"] = "ok"
    error: ExpiryError | None = None


class OptionChainRange(BaseModel):
    mode: Literal["range"] = "range"
    underlying_symbol: str
    provider: str
    from_date: date = Field(
        validation_alias=AliasChoices("from_date", "from"), serialization_alias="from"
    )
    to_date: date = Field(
        validation_alias=AliasChoices("to_date", "to"), serialization_alias="to"
    )
    partial: bool = False
    expirations: list[ExpiryChain]


@dataclass(frozen=True, slots=True)
class ExpiryResult:
    """One provider fetch: a complete chain or an expiry-scoped AppError."""

    info: ExpirationInfo
    chain: OptionChain | None = None
    error: AppError | None = None

    def __post_init__(self) -> None:
        if (self.chain is None) == (self.error is None):
            raise ValueError("An expiry result must have exactly one chain or error")
