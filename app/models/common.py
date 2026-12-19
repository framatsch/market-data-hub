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
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, model_serializer

T = TypeVar("T")


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class EnvelopeMeta(BaseModel):
    """Metadata of market data responses (see `response-data-timestamp`)."""

    data_as_of: datetime | None = None
    stale: bool | None = None
    stale_reason: str | None = None
    source_provider: str | None = None

    model_config = ConfigDict(extra="allow")

    @model_serializer(mode="wrap")
    def _drop_unset(self, handler: Any) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if v is not None}


class ResponseEnvelope(BaseModel, Generic[T]):
    """Standard API response envelope."""

    data: T | None = None
    meta: EnvelopeMeta | dict[str, Any] | None = None

    model_config = ConfigDict(arbitrary_types_allowed=True)


class HealthResponse(BaseModel):
    status: str
    uptime_seconds: float
    version: str


class MarketStatus(BaseModel):
    market: str  # e.g. "open", "closed", "extended-hours"
    exchanges: dict[str, str] | None = None
    server_time: datetime
    provider: str


class ProviderDefaults(BaseModel):
    """Configured default provider per capability (`null` when none is set)."""

    price: str | None = None
    company: str | None = None
    options: str | None = None
    news: str | None = None
    volatility: str | None = None
    earnings_upcoming: str | None = None
    earnings_history: str | None = None
    earnings: str | None = None


class AvailableProviders(BaseModel):
    """Enabled provider names per capability."""

    price: list[str] = []
    company: list[str] = []
    options: list[str] = []
    news: list[str] = []
    volatility: list[str] = []
    earnings_upcoming: list[str] = []
    earnings_history: list[str] = []
    earnings: list[str] = []


class ProvidersResponse(BaseModel):
    defaults: ProviderDefaults
    available: AvailableProviders
