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

import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def validate_token_service_url(url: str) -> str:
    """Return the normalized token-service URL or raise ValueError.

    Accepts the client URL copied from the token service
    (``<base>/v1/schwab/apps/<app_id>``) or a plain base URL. Requires https,
    except for cluster-internal hosts (``.svc`` or ``.svc.cluster.local``),
    which may use http.
    """
    cleaned = url.strip().rstrip("/")
    split_token_service_url(cleaned)
    return cleaned


def split_token_service_url(url: str) -> tuple[str, str | None]:
    """Split a token-service URL into ``(base_url, app_id)``.

    ``<base>/v1/schwab/apps/<app_id>`` (optional trailing slash) yields the
    base and the app id; a plain base URL yields ``(base, None)``, so the
    caller falls back to ``SCHWAB_TOKEN_SERVICE_APP_ID``. Any other URL that
    contains ``/v1/schwab`` (for example one ending in ``/access-token``) is
    rejected, as are non-https URLs outside the cluster and URLs with
    credentials, a query or a fragment.
    """
    from urllib.parse import urlsplit

    cleaned = url.strip().rstrip("/")
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host:
        raise ValueError("token service URL must be an absolute http(s) URL")
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError(
            "token service URL must not contain credentials, a query or a fragment"
        )
    cluster_internal = host.endswith((".svc", ".svc.cluster.local"))
    if parts.scheme != "https" and not cluster_internal:
        raise ValueError(
            "token service URL must use https unless the host ends in "
            ".svc or .svc.cluster.local"
        )
    from app.providers.schwab_token_client import split_client_url

    return split_client_url(cleaned)


def resolve_token_service_target(url: str, fallback_app_id: str) -> tuple[str, str]:
    """Return ``(base_url, app_id)``; an app id in the URL wins over the fallback."""
    base, app_id = split_token_service_url(url)
    return base, app_id or fallback_app_id


def _get_app_version() -> str:
    try:
        pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
        with open(pyproject_path, "rb") as f:
            version = tomllib.load(f)["project"]["version"]
            return version if isinstance(version, str) else "0.0.0"
    except Exception:
        return "0.0.0"


APP_VERSION = _get_app_version()


class Settings(BaseSettings):
    # General
    APP_NAME: str = "Market Data Hub"
    APP_ENV: Literal["dev", "test", "prod"] = "dev"
    LOG_LEVEL: str = "INFO"
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    # Auto-reload (WatchFiles) is for local development ONLY. Never enable in prod:
    # it rebuilds/re-watches the source tree on every change and is not built for stability.
    # Only takes effect when APP_ENV == "dev" AND RELOAD is true.
    RELOAD: bool = False

    # Enabled Providers (comma-separated list, empty = all)
    ENABLED_PROVIDERS: str = ""

    # Admin runtime storage
    APP_ENCRYPTION_KEY: str = ""
    KEYS_DB_PATH: str = "./keys.db"

    # Provider Defaults are now managed via the database and Admin UI.

    # IBKR Provider
    IBKR_HOST: str = "127.0.0.1"
    IBKR_PORT: int = 4001
    IBKR_CLIENT_ID: int = 815
    IBKR_ACCOUNT_ID: str = "DU123456"
    IBKR_ENV: Literal["live", "paper"] = "paper"
    # 1=Live, 2=Frozen, 3=Delayed, 4=Delayed Frozen
    IBKR_MARKET_DATA_TYPE: int = 3  # 3=Delayed (free, no subscription required), 2=Frozen (OPRA subscription), 1=Live (Level 2 subscription)
    IBKR_CONNECT_ON_REQUEST: bool = False
    # Handle subscription errors gracefully
    IBKR_FALLBACK_ON_SUBSCRIPTION_ERROR: bool = True
    IBKR_IV_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0)

    # IBKR Web API (Client Portal Gateway; browser-managed login)
    IBKRWEB_BASE_URL: str = "https://127.0.0.1:5000"
    IBKRWEB_LOGIN_URL: str = (
        ""  # browser-facing gateway URL when base_url is not reachable from the browser
    )
    IBKRWEB_VERIFY_TLS: bool = False
    IBKRWEB_CA_BUNDLE: str = ""
    IBKRWEB_ACCOUNT_ID: str = ""
    IBKRWEB_COMPETE: bool = False
    IBKRWEB_MARKET_DATA_TYPE: int = Field(default=3, ge=1, le=4)
    IBKRWEB_MAX_STREAMS: int = Field(default=80, ge=1, le=100)
    IBKRWEB_TICKLE_INTERVAL_SECONDS: float = Field(default=60, ge=5)
    IBKRWEB_SESSION_INIT_TIMEOUT_SECONDS: float = Field(default=15, gt=2)
    IBKRWEB_PENALTY_SECONDS: float = Field(default=900, gt=0)
    IBKRWEB_SNAPSHOT_TIMEOUT_SECONDS: float = Field(default=4, gt=0)
    IBKRWEB_OPTION_SNAPSHOT_TIMEOUT_SECONDS: float = Field(default=10, gt=0)
    IBKRWEB_SNAPSHOT_BATCH_SIZE: int = Field(default=50, ge=1, le=50)
    IBKRWEB_IV_TIMEOUT_SECONDS: float = Field(default=10, gt=0)
    IBKRWEB_ALERT_WEBHOOK_URL: str = ""

    # LSEG Provider
    # Streaming pricing FIDs and historical_pricing are entitled (incl. ATM IV).
    # REST pricing snapshots ('trapi.data.pricing.read') and TR.* datagrid
    # ('trapi.data.get.data.read') are not entitled. Use IBKR for option Greeks.
    # Credentials are loaded from keys.db (provider=lseg).
    LSEG_BASE_URL: str = "https://api.lseg.com/v1"

    # LSEG Performance & Validation
    LSEG_RATE_LIMIT_PER_SEC: int = 10  # Max API requests per second to Refinitiv
    LSEG_CACHE_TTL_SECONDS: int = 5  # Cache quote data for X seconds (0 = disabled)
    LSEG_STRICT_VALIDATION: bool = (
        False  # If True, raise error on missing fields; if False, return None
    )

    # Finnhub Provider
    # Credentials are loaded from keys.db (provider=finnhub).
    FINNHUB_BASE_URL: str = "https://finnhub.io/api/v1"
    FINNHUB_RATE_LIMIT_PER_MIN: int = 60  # Free tier: 60 calls per minute
    FINNHUB_FALLBACK_ON_RATE_LIMIT: bool = (
        True  # Fallback to mock provider if rate limited
    )

    # Schwab Provider
    # Credentials are loaded from keys.db (provider=schwab).
    SCHWAB_CALLBACK_URL: str = "http://localhost:8000/api/admin/schwab/callback"  # OAuth2 redirect URI for backend callback flow
    SCHWAB_TIMEOUT_SECONDS: int = (
        30  # Per-request timeout (applied via asyncio.wait_for)
    )
    SCHWAB_RATE_LIMIT_PER_SEC: int = 5  # Pacer limit per second
    # Pacer limit per minute; 0 = off. Schwab documents ~120/min, but bursts of
    # 174/min went through without a 429, and a per-minute window turns every
    # The client burst into immediate rejections (acceptance 2026-12-01).
    SCHWAB_RATE_LIMIT_PER_MIN: int = 0
    # Max seconds a call waits for a free pacer slot; 0 = reject immediately
    SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS: float = 2.0
    SCHWAB_ASYNCIO: bool = True  # True = async httpx client from schwab-py
    # Optional external Schwab token service ("remote" token source). "local" keeps
    # the built-in OAuth flow and needs no token service.
    SCHWAB_TOKEN_SOURCE: Literal["local", "remote"] = "local"
    SCHWAB_TOKEN_SERVICE_URL: str = ""
    SCHWAB_TOKEN_SERVICE_APP_ID: str = "default"
    # Fallback only: a key stored in keys.db (credential token_service_api_key) wins.
    SCHWAB_TOKEN_SERVICE_API_KEY: SecretStr | None = None
    SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0)
    # Renew the cached token this many seconds before it expires. The token service
    # guarantees at least 300 s of remaining lifetime, so the margin stays below that.
    SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS: int = Field(default=120, ge=0, lt=300)
    SCHWAB_TOKEN_SERVICE_PROBE_SECONDS: float = Field(default=60.0, gt=0)
    # After Schwab rejected (401/403) a token even after a forced refresh, further
    # 401s fail fast without forcing another refresh until the token service hands
    # out a different token, a Schwab call succeeds, or this cool-down has passed.
    SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS: float = Field(default=1800.0, gt=0)
    OPTION_RANGE_MAX_EXPIRATIONS: int = Field(default=40, ge=1)
    OPTION_RANGE_MAX_DAYS: int = Field(default=400, ge=1)
    OPTION_RANGE_MAX_CONTRACTS: int = Field(default=2000, ge=1)
    OPTION_RANGE_CONCURRENCY: int = Field(default=4, ge=1)
    SCHWAB_OPTION_RANGE_CHUNK_DAYS: int = Field(default=14, ge=1)
    SCHWAB_ALERT_WEBHOOK_FORMAT: Literal["slack", "generic", "discord"] = "slack"

    # Admin Auth
    # Set ADMIN_AUTH_ENABLED=false only for local development.
    ADMIN_AUTH_ENABLED: bool = True
    ADMIN_OIDC_ISSUER: str = ""
    ADMIN_OIDC_CLIENT_ID: str = ""
    ADMIN_OIDC_CLIENT_SECRET: SecretStr = SecretStr("")
    ADMIN_OIDC_REDIRECT_URI: str = ""

    # Polygon.io Provider
    # Credentials are loaded from keys.db (provider=polygon).
    POLYGON_BASE_URL: str = "https://api.polygon.io"

    # Prixe Provider
    # Credentials are loaded from keys.db (provider=prixe).
    PRIXE_BASE_URL: str = "https://api.prixe.io"

    # MCP Integration
    MCP_ENABLED: bool = (
        False  # Set to True to expose MCP endpoints at /mcp/sse and /mcp/messages
    )

    # Response cache (Redis via fastapi-cache2). Fail-open: if Redis is unreachable,
    # requests are served live from the provider.
    CACHE_ENABLED: bool = True
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_TIMEOUT_SECONDS: float = 1.0  # connect + socket timeout per Redis call
    # Initial TTLs; overridable at runtime via Admin UI (system_settings). 0 = do not cache.
    CACHE_TTL_OPTION_CHAIN_SECONDS: int = 900  # during US session
    CACHE_TTL_OPTION_EXPIRATIONS_SECONDS: int = Field(default=3600, ge=0)
    CACHE_TTL_HISTORICAL_CLOSED_SECONDS: int = (
        604800  # range has only closed bars (7 d)
    )
    CACHE_TTL_HISTORICAL_OPEN_BAR_SECONDS: int = (
        300  # 1d/1w/1mo incl. forming bar, session; = intraday for consistency
    )
    CACHE_TTL_HISTORICAL_INTRADAY_SECONDS: int = (
        300  # 1m/5m/1h incl. forming bar, session; capped at bar length
    )
    CACHE_TTL_COMPANY_PROFILE_SECONDS: int = 86400
    CACHE_TTL_COMPANY_SEARCH_SECONDS: int = 3600
    CACHE_TTL_COMPANY_NEWS_SECONDS: int = 600
    CACHE_TTL_MARKET_STATUS_SECONDS: int = 60
    CACHE_TTL_VOLATILITY_SECONDS: int = (
        900  # no market-closed extension (IV publishes after close)
    )
    CACHE_TTL_EARNINGS_SECONDS: int = 21600  # no market-closed extension
    # Outside the US session (after close + settle grace, weekends) keep entries until next open.
    CACHE_EXTEND_WHEN_MARKET_CLOSED: bool = True

    # History store (optional PostgreSQL). Unset or empty = disabled; every endpoint
    # then behaves as without the store. Credentials/settings stay in SQLite.
    DATABASE_URL: str = ""
    HISTORY_STORE_RESYNC_SECONDS: int = Field(default=300, ge=0)
    # Answer closed-bar-complete daily/weekly/monthly price and IV series from the
    # store and load the forming period in the background (stale-while-revalidate)
    HISTORY_STORE_REVALIDATE_IN_BACKGROUND: bool = True
    # Background revalidations running at the same time (per process). They queue
    # here instead of in a provider's request pacer, so foreground calls never wait
    # behind more than this many background calls.
    HISTORY_STORE_REVALIDATE_CONCURRENCY: int = Field(default=2, ge=1, le=20)
    # After-close warm-up: once per weekday at this New York time, synchronise the tail of
    # daily/weekly/monthly price and IV series requested within the lookback, so the
    # first request of the next session needs no provider call.
    HISTORY_STORE_WARMUP_ENABLED: bool = True
    HISTORY_STORE_WARMUP_AT_ET: str = Field(
        default="17:15", pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$"
    )
    HISTORY_STORE_WARMUP_LOOKBACK_DAYS: int = Field(default=10, ge=1, le=30)
    STORE_POOL_SIZE: int = Field(default=10, ge=1)
    STORE_POOL_MAX_OVERFLOW: int = Field(default=10, ge=0)
    HISTORY_STORE_OVERLAP_BARS: int = Field(default=5, ge=2, le=30)
    HISTORY_STORE_MIGRATE_ON_STARTUP: bool = True

    # Earnings calendar refresh policy (request-driven; see add-earnings-calendar).
    EARNINGS_CALENDAR_RESYNC_HOURS: int = Field(default=24, ge=1)
    EARNINGS_ACTUALS_WINDOW_DAYS: int = Field(default=10, ge=1)
    EARNINGS_RETRY_MINUTES: int = Field(default=30, ge=0)
    EARNINGS_DAY_CALENDAR_WEEKDAYS: int = Field(default=7, ge=1, le=15)
    EARNINGS_SYMBOL_RESYNC_DAYS: int = Field(default=7, ge=1)

    # Timeouts & Retries
    PROVIDER_REQUEST_TIMEOUT: float = 10.0
    PROVIDER_MAX_RETRIES: int = 3

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _strip_database_url(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("SCHWAB_TOKEN_SERVICE_URL", mode="after")
    @classmethod
    def _validate_token_service_url(cls, value: str) -> str:
        return validate_token_service_url(value) if value.strip() else ""

    @field_validator("SCHWAB_TOKEN_SERVICE_APP_ID", mode="after")
    @classmethod
    def _validate_token_service_app_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not all(c.isalnum() or c in "._-" for c in cleaned):
            raise ValueError(
                "SCHWAB_TOKEN_SERVICE_APP_ID must contain only letters, digits, '.', '_' or '-'"
            )
        return cleaned

    @model_validator(mode="after")
    def _validate_production_admin_auth(self) -> "Settings":
        if self.APP_ENV == "prod" and not self.ADMIN_AUTH_ENABLED:
            raise ValueError(
                "ADMIN_AUTH_ENABLED=false is only allowed outside production"
            )
        if self.APP_ENV == "prod" and self.ADMIN_AUTH_ENABLED:
            if not self.ADMIN_OIDC_ISSUER or not self.ADMIN_OIDC_CLIENT_ID:
                raise ValueError(
                    "ADMIN_OIDC_ISSUER and ADMIN_OIDC_CLIENT_ID are required when admin auth is enabled in production"
                )
        return self


settings = Settings()
