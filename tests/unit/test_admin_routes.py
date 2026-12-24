import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin.crypto import CryptoService
from app.admin.key_repository import KeyRepository
from app.admin.provider_config_repository import ProviderConfigRepository
from app.admin.runtime import (
    get_key_repository,
    get_provider_config_repository,
    set_admin_runtime,
)
from app.admin.settings_repository import SettingsRepository
from app.api import routes_admin
from app.api.routes_admin import router
from app.config import settings
from app.main import app as main_app
from app.providers.financialdatasets import FinancialDatasetsProvider
from app.providers.finnhub import FinnhubProvider
from app.providers.polygon import PolygonProvider
from app.providers.prixe import PrixeProvider
from app.providers.schwab import SchwabProvider


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ADMIN_AUTH_ENABLED", False)
    key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    db_path = str(tmp_path / "keys.db")
    key_repo = KeyRepository(db_path, CryptoService(key))
    config_repo = ProviderConfigRepository(db_path)
    settings_repo = SettingsRepository(db_path)
    set_admin_runtime(key_repository=key_repo, provider_config_repository=config_repo, settings_repository=settings_repo)
    from app.api import routes_admin as routes_admin_module

    routes_admin_module._credential_reveal_calls.clear()

    async def noop_reload(*args):
        return None

    monkeypatch.setattr("app.api.routes_admin.registry.reload_from_config", noop_reload)
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)
    set_admin_runtime()
    routes_admin_module._credential_reveal_calls.clear()


def test_keys_and_credentials_metadata_only(client) -> None:
    response = client.post(
        "/api/admin/keys",
        json={"provider_name": "finnhub", "credential_name": "api_key", "value": "secret-key"},
    )
    assert response.status_code == 200

    credentials = client.get("/api/admin/credentials")

    assert credentials.status_code == 200
    body = credentials.json()
    slot = next(item for item in body if item["provider"] == "finnhub" and item["credential_name"] == "api_key")
    assert slot["set"] is True
    assert "value" not in slot


@pytest.mark.parametrize("provider", ["alphavantage", "financialdatasets"])
@pytest.mark.parametrize("budget", ["request_budget_per_day", "request_budget_per_month"])
def test_metered_budget_settings_validate(client, provider, budget):
    path = f"/api/admin/providers/{provider}/config"
    response = client.put(path, json={"connection_config": {budget: -1}})
    assert response.status_code == 422
    assert "non-negative integer" in response.json()["detail"]
    response = client.put(path, json={"connection_config": {budget: 0}})
    assert response.status_code == 200
    assert response.json()["connection_config"][budget] == 0


def test_metered_provider_usage_and_defaults(client, monkeypatch):
    from app.providers import request_budget

    request_budget._local.clear()
    monkeypatch.setattr(request_budget, "budget_redis", lambda: None)
    response = client.get("/api/admin/providers/alphavantage/usage")
    assert response.status_code == 200
    assert response.json()["day"]["budget"] == 25
    assert response.json()["shared"] is False
    response = client.get("/api/admin/providers/financialdatasets/usage")
    assert response.json()["month"]["budget"] == 1000
    assert client.get("/api/admin/providers/ibkr/usage").status_code == 404


def test_metered_usage_requires_auth(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_AUTH_ENABLED", True)
    assert client.get("/api/admin/providers/alphavantage/usage").status_code == 401


@pytest.mark.parametrize(
    ("name", "provider_class", "read_key"),
    [
        ("prixe", PrixeProvider, "_get_api_key"),
        ("polygon", PolygonProvider, "_get_api_key"),
        ("finnhub", FinnhubProvider, "_ensure_api_key"),
    ],
)
def test_rotated_api_key_is_used_without_restart(
    client, monkeypatch, name, provider_class, read_key
) -> None:
    provider = provider_class()
    monkeypatch.setitem(routes_admin.registry._providers, name, provider)

    for value in ("old-key", "new-key"):
        response = client.put(f"/api/admin/credentials/{name}", json={"api_key": value})
        assert response.status_code == 200
        assert asyncio.run(getattr(provider, read_key)()) == value


def test_reveal_admin_credential_returns_plaintext_value(client) -> None:
    response = client.post(
        "/api/admin/keys",
        json={"provider_name": "finnhub", "credential_name": "api_key", "value": "secret-key"},
    )
    assert response.status_code == 200

    revealed = client.get("/api/admin/credentials/finnhub/api_key/reveal")

    assert revealed.status_code == 200
    assert revealed.json() == {
        "provider": "finnhub",
        "credential_name": "api_key",
        "value": "secret-key",
        "set": True,
    }


def test_reveal_admin_credential_returns_set_false_when_missing(client) -> None:
    revealed = client.get("/api/admin/credentials/finnhub/api_key/reveal")

    assert revealed.status_code == 200
    assert revealed.json() == {
        "provider": "finnhub",
        "credential_name": "api_key",
        "value": None,
        "set": False,
    }


def test_reveal_admin_credential_rejects_unknown_provider(client) -> None:
    revealed = client.get("/api/admin/credentials/not-a-provider/api_key/reveal")

    assert revealed.status_code == 400
    assert revealed.json()["detail"] == "Unknown provider: not-a-provider"


def test_reveal_admin_credential_rejects_unknown_credential(client) -> None:
    revealed = client.get("/api/admin/credentials/finnhub/not-a-credential/reveal")

    assert revealed.status_code == 400
    assert (
        revealed.json()["detail"]
        == "Unknown credential: not-a-credential for provider finnhub"
    )


def test_reveal_admin_credential_rate_limit(client) -> None:
    client.post(
        "/api/admin/keys",
        json={"provider_name": "finnhub", "credential_name": "api_key", "value": "secret-key"},
    )

    for _ in range(10):
        response = client.get("/api/admin/credentials/finnhub/api_key/reveal")
        assert response.status_code == 200

    limited = client.get("/api/admin/credentials/finnhub/api_key/reveal")
    assert limited.status_code == 429
    assert limited.json()["detail"] == "Credential reveal rate limit exceeded"


def test_unknown_credential_rejected(client) -> None:
    response = client.put("/api/admin/credentials/finnhub", json={"unknown_key": "value"})

    assert response.status_code == 400
    assert response.json()["detail"] == "Unknown credential: unknown_key for provider finnhub"


def test_provider_config_update_and_ibkr_gateway(client) -> None:
    response = client.put("/api/admin/providers/finnhub/config", json={"timeout_seconds": 10, "retry_count": 3})
    assert response.status_code == 200
    assert response.json()["timeout_seconds"] == 10
    assert response.json()["retry_count"] == 3

    gateway = client.put("/api/admin/providers/ibkr/gateway", json={"host": "192.168.1.10", "port": 4001})
    assert gateway.status_code == 200
    cc = gateway.json()["connection_config"]
    assert cc["host"] == "192.168.1.10"
    assert cc["port"] == 4001


@pytest.mark.parametrize("key", ["request_budget_per_day", "request_budget_per_month"])
@pytest.mark.parametrize("value", [-1, 1.5, True, "25"])
def test_metered_budget_validation(client, key, value):
    response = client.put("/api/admin/providers/alphavantage/config", json={
        "connection_config": {key: value},
    })
    assert response.status_code == 422


def test_metered_budget_defaults_usage_and_credentials(client):
    for provider, day, month in (("alphavantage", 25, 0), ("financialdatasets", 0, 1000)):
        config = client.get(f"/api/admin/providers/{provider}/config").json()
        assert config["enabled"] is False
        assert config["connection_config"] == {"request_budget_per_day": day, "request_budget_per_month": month}
        usage = client.get(f"/api/admin/providers/{provider}/usage")
        assert usage.status_code == 200
        assert usage.json()["day"]["budget"] == day
        assert usage.json()["month"]["budget"] == month
        assert "resets_at" in usage.json()["day"]
        saved = client.put(f"/api/admin/credentials/{provider}", json={"api_key": "fixture-key"})
        assert saved.status_code == 200
    assert client.get("/api/admin/providers/ibkr/usage").status_code == 404


def test_metered_usage_requires_admin_auth(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_AUTH_ENABLED", True)
    assert client.get("/api/admin/providers/alphavantage/usage").status_code == 401


def test_provider_config_validation(client) -> None:
    response = client.put("/api/admin/providers/schwab/config", json={"timeout_seconds": -1})

    assert response.status_code == 422


def test_admin_settings_defaults_get_and_update(client, monkeypatch) -> None:
    registry = __import__("app.api.routes_admin", fromlist=["registry"]).registry
    monkeypatch.setattr(registry, "default_price_provider", None)
    monkeypatch.setattr(registry, "default_company_provider", None)
    monkeypatch.setattr(registry, "default_options_provider", None)
    monkeypatch.setattr(registry, "default_news_provider", None)
    monkeypatch.setattr(registry, "default_volatility_provider", None)
    monkeypatch.setattr(registry, "default_earnings_provider", None)

    response = client.get("/api/admin/settings/defaults")

    assert response.status_code == 200
    assert response.json() == {
        "default_price_provider": "",
        "default_company_provider": "",
        "default_options_provider": "",
        "default_news_provider": "",
        "default_volatility_provider": "",
        "default_earnings_provider": "",
        "default_earnings_upcoming_provider": "",
        "default_earnings_history_provider": "",
    }

    async def fake_reload(config_repo, settings_repo):
        assert await settings_repo.get("default_price_provider") == "lseg"
        registry.default_price_provider = "lseg"

    monkeypatch.setattr(registry, "reload_from_config", fake_reload)

    update = client.put("/api/admin/settings/defaults", json={"default_price_provider": "LSEG"})

    assert update.status_code == 200
    assert update.json()["default_price_provider"] == "lseg"


def test_admin_settings_capabilities(client) -> None:
    config_repo = get_provider_config_repository()
    asyncio.run(config_repo.save("ibkr", {"enabled": True}))
    asyncio.run(config_repo.save("lseg", {"enabled": True}))
    asyncio.run(config_repo.save("finnhub", {"enabled": True}))
    asyncio.run(config_repo.save("schwab", {"enabled": False}))
    asyncio.run(config_repo.save("mock", {"enabled": False}))
    asyncio.run(config_repo.save("polygon", {"enabled": False}))
    asyncio.run(config_repo.save("prixe", {"enabled": False}))

    response = client.get("/api/admin/settings/capabilities")

    assert response.status_code == 200
    assert response.json() == {
        "prices": ["ibkr", "lseg"],
        "options": ["ibkr"],
        "companies": ["ibkr", "lseg"],
        "news": ["finnhub"],
        "volatility": ["ibkr", "lseg"],
        "earnings_upcoming": [],
        "earnings_history": [],
        "earnings": [],
    }


def test_admin_earnings_capability_and_default(client, monkeypatch) -> None:
    config_repo = get_provider_config_repository()
    asyncio.run(config_repo.save("alphavantage", {"enabled": True}))
    asyncio.run(config_repo.save("financialdatasets", {"enabled": True}))
    capabilities = client.get("/api/admin/settings/capabilities").json()
    assert capabilities["earnings"] == ["alphavantage", "financialdatasets"]
    assert capabilities["earnings_upcoming"] == ["alphavantage"]
    assert capabilities["earnings_history"] == ["alphavantage", "financialdatasets"]

    from app.api.routes_admin import registry

    async def fake_reload(config_repo, settings_repo):
        registry.default_earnings_upcoming_provider = await settings_repo.get(
            "default_earnings_upcoming_provider"
        )
        registry.default_earnings_history_provider = await settings_repo.get(
            "default_earnings_history_provider"
        )

    monkeypatch.setattr(registry, "default_earnings_provider", None)
    monkeypatch.setattr(registry, "reload_from_config", fake_reload)
    response = client.put(
        "/api/admin/settings/defaults",
        json={"default_earnings_provider": "AlphaVantage"},
    )
    body = response.json()
    assert body["default_earnings_provider"] == "alphavantage"
    assert body["default_earnings_upcoming_provider"] == "alphavantage"
    assert body["default_earnings_history_provider"] == "alphavantage"

    # A history-only provider as shorthand sets only the history role.
    response = client.put(
        "/api/admin/settings/defaults",
        json={"default_earnings_provider": "financialdatasets"},
    )
    body = response.json()
    assert body["default_earnings_upcoming_provider"] == "alphavantage"
    assert body["default_earnings_history_provider"] == "financialdatasets"


def test_admin_volatility_default_round_trip(client, monkeypatch) -> None:
    from app.api.routes_admin import registry

    monkeypatch.setattr(registry, "default_volatility_provider", None)

    async def fake_reload(config_repo, settings_repo):
        registry.default_volatility_provider = await settings_repo.get(
            "default_volatility_provider"
        )

    monkeypatch.setattr(registry, "reload_from_config", fake_reload)
    response = client.put(
        "/api/admin/settings/defaults", json={"default_volatility_provider": "LSEG"}
    )
    assert response.status_code == 200
    assert response.json()["default_volatility_provider"] == "lseg"
    assert client.get("/api/admin/settings/defaults").json()[
        "default_volatility_provider"
    ] == "lseg"


def test_schwab_auth_callback_saves_token_and_unpauses(client, monkeypatch) -> None:
    client.put("/api/admin/credentials/schwab", json={"api_key": "key", "app_secret": "secret"})
    saved = {}

    def fake_client_from_received_url(*args, **kwargs):
        if len(args) >= 1:
            saved["api_key"] = args[0]
        if len(args) >= 2:
            saved["app_secret"] = args[1]
        saved.update(kwargs)
        return SimpleNamespace(token={"access_token": "token"})

    provider = SchwabProvider()
    provider._paused = True
    monkeypatch.setattr("app.api.routes_admin.client_from_received_url", fake_client_from_received_url)
    monkeypatch.setitem(__import__("app.api.routes_admin", fromlist=["registry"]).registry._providers, "schwab", provider)

    from app.api.routes_admin import _schwab_pending_states, _utcnow
    mock_auth_context = SimpleNamespace(state="test_state")
    _schwab_pending_states["test_state"] = (mock_auth_context, _utcnow())

    response = client.post("/api/admin/schwab/auth/callback", json={"received_url": "https://callback?code=abc&state=test_state"})

    print(response.json())
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert saved["received_url"] == "https://callback?code=abc&state=test_state"
    assert provider._paused is False
    status = client.get("/api/admin/schwab/auth/status")
    assert status.json()["storage"] == "sqlite"


def test_schwab_auth_url_returns_503_when_stored_credentials_fail_decryption(
    client, tmp_path
) -> None:
    db_path = str(tmp_path / "keys.db")
    other_key = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB="
    stale_repo = KeyRepository(db_path, CryptoService(other_key))
    asyncio.run(stale_repo.save("schwab", "api_key", "stale-key"))
    asyncio.run(stale_repo.save("schwab", "app_secret", "stale-secret"))
    asyncio.run(stale_repo.save("schwab", "token_json", '{"access_token": "stale"}'))

    url_response = client.get("/api/admin/schwab/auth/url")
    assert url_response.status_code == 503
    assert url_response.json()["detail"] == "Schwab credentials not configured"

    status_response = client.get("/api/admin/schwab/auth/status")
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "not_configured"

    creds_response = client.get("/api/admin/credentials")
    assert creds_response.status_code == 200
    schwab_api_key = next(
        item
        for item in creds_response.json()
        if item["provider"] == "schwab" and item["credential_name"] == "api_key"
    )
    assert schwab_api_key["set"] is False



def test_alert_webhook_update_and_test(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.utils.webhooks.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    response = client.put(
        "/api/admin/alerts/webhook",
        json={"webhook_url": "https://hooks.example/test", "format": "slack"},
    )
    assert response.status_code == 200

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json):
            assert url == "https://hooks.example/test"
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr("app.api.routes_admin.httpx.AsyncClient", FakeAsyncClient)

    test_response = client.post("/api/admin/alerts/test")
    assert test_response.status_code == 200
    assert test_response.json() == {"status": "sent"}


def test_alert_webhook_discord_format(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.utils.webhooks.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    response = client.put(
        "/api/admin/alerts/webhook",
        json={"webhook_url": "https://hooks.example/discord-test", "format": "discord"},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "configured", "format": "discord"}

    class FakeDiscordAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, json):
            assert url == "https://hooks.example/discord-test"
            assert "content" in json
            assert json["content"] == "Market Data Hub test alert"
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr("app.api.routes_admin.httpx.AsyncClient", FakeDiscordAsyncClient)

    test_response = client.post("/api/admin/alerts/test")
    assert test_response.status_code == 200
    assert test_response.json() == {"status": "sent"}


def test_alert_webhook_rejects_non_https_url(client) -> None:
    response = client.put("/api/admin/alerts/webhook", json={"webhook_url": "http://hooks.example/test"})

    assert response.status_code == 422
    assert response.json()["detail"] == "webhook_url must use https://"


def test_alert_webhook_rejects_private_resolved_address(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.utils.webhooks.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("10.0.0.5", 443))],
    )

    response = client.put("/api/admin/alerts/webhook", json={"webhook_url": "https://hooks.example/test"})

    assert response.status_code == 422
    assert response.json()["detail"] == "webhook_url must resolve to a public internet address"


def test_alert_webhook_rejects_loopback_literal(client) -> None:
    response = client.put("/api/admin/alerts/webhook", json={"webhook_url": "https://127.0.0.1/test"})

    assert response.status_code == 422
    assert response.json()["detail"] == "webhook_url must resolve to a public internet address"


def test_admin_test_connection_success(client, monkeypatch) -> None:
    class FakeProvider:
        async def test_connection(self):
            return {
                "status_code": 200,
                "success": True,
                "message": "Connected to IBKR",
                "details": {"host": "127.0.0.1", "port": 4001},
            }

    registry = __import__("app.api.routes_admin", fromlist=["registry"]).registry
    monkeypatch.setattr(registry, "get_provider_instance", lambda _: FakeProvider())

    response = client.post("/api/admin/test-connection/ibkr")

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["status_code"] == 200


def test_admin_test_connection_invalid_provider_returns_404(client) -> None:
    response = client.post("/api/admin/test-connection/not-a-provider")

    assert response.status_code == 404
    assert response.json()["detail"] == "Provider not found"


def test_admin_test_connection_requires_auth_when_enabled(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "ADMIN_AUTH_ENABLED", True)

    response = client.post("/api/admin/test-connection/ibkr")

    assert response.status_code == 401


def test_admin_test_connection_timeout_returns_503_payload(client, monkeypatch) -> None:
    class SlowProvider:
        async def test_connection(self):
            await asyncio.sleep(11)
            return {
                "status_code": 200,
                "success": True,
                "message": "late",
                "details": {},
            }

    registry = __import__("app.api.routes_admin", fromlist=["registry"]).registry
    monkeypatch.setattr(registry, "get_provider_instance", lambda _: SlowProvider())

    response = client.post("/api/admin/test-connection/ibkr")

    assert response.status_code == 200
    body = response.json()
    assert body["status_code"] == 503
    assert body["success"] is False
    assert body["message"] == "Connection test timeout"


def test_admin_test_connection_propagates_apperror(client, monkeypatch) -> None:
    from app.utils.errors import ProviderConnectionError

    class BrokenProvider:
        async def test_connection(self):
            raise ProviderConnectionError("service unavailable")

    registry = __import__("app.api.routes_admin", fromlist=["registry"]).registry
    monkeypatch.setattr(registry, "get_provider_instance", lambda _: BrokenProvider())

    with pytest.raises(ProviderConnectionError):
        client.post("/api/admin/test-connection/ibkr")


def test_admin_test_connection_propagates_apperror_in_real_app(monkeypatch, tmp_path) -> None:
    from app.utils.errors import ProviderConnectionError

    key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    db_path = str(tmp_path / "keys.db")
    key_repo = KeyRepository(db_path, CryptoService(key))
    config_repo = ProviderConfigRepository(db_path)
    settings_repo = SettingsRepository(db_path)
    set_admin_runtime(
        key_repository=key_repo,
        provider_config_repository=config_repo,
        settings_repository=settings_repo,
    )

    class BrokenProvider:
        async def test_connection(self):
            raise ProviderConnectionError("service unavailable")

    registry = __import__("app.api.routes_admin", fromlist=["registry"]).registry

    async def noop_reload(*args):
        return None

    monkeypatch.setattr("app.api.routes_admin.registry.reload_from_config", noop_reload)
    monkeypatch.setattr(registry, "get_provider_instance", lambda _: BrokenProvider())
    monkeypatch.setattr(settings, "ADMIN_AUTH_ENABLED", False)

    client = TestClient(main_app, raise_server_exceptions=False)
    response = client.post("/api/admin/test-connection/ibkr")

    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "PROVIDER_CONNECTION_ERROR"
    assert body["error"]["message"] == "service unavailable"

    set_admin_runtime()


def test_list_admin_providers(client) -> None:
    response = client.get("/api/admin/providers")
    assert response.status_code == 200
    providers = response.json()
    assert len(providers) > 0
    for p in providers:
        assert "name" in p
        assert "enabled" in p
        assert "status" in p
        assert "config" in p
        assert "config_summary" in p
        assert "timeout_seconds" in p["config_summary"]
        assert "retry_count" in p["config_summary"]
        assert "rate_limit_per_sec" in p["config_summary"]


def test_provider_details_state_price_adjustment_and_earnings_capability(client) -> None:
    providers = {item["name"]: item for item in client.get("/api/admin/providers").json()}
    assert providers["alphavantage"]["price_adjustment"] == "none"
    assert providers["financialdatasets"]["price_adjustment"] == "unknown"
    assert providers["ibkr"]["price_adjustment"] is None
    assert providers["alphavantage"]["capabilities"] == ["prices", "earnings_upcoming", "earnings_history"]
    assert providers["financialdatasets"]["capabilities"] == ["prices", "companies", "earnings_history", "news"]
    assert providers["alphavantage"]["price_support"]["native_intervals"] == ["1d", "1w"]
    assert providers["alphavantage"]["enabled"] is False


def test_admin_financialdatasets_news_capability_when_enabled(client, monkeypatch) -> None:
    from app.api.routes_admin import registry

    provider = FinancialDatasetsProvider()
    assert provider.name not in client.get("/api/admin/settings/capabilities").json()["news"]
    assert client.post(f"/api/admin/providers/{provider.name}/enable").status_code == 200
    monkeypatch.setitem(registry._providers, provider.name, provider)

    response = client.get("/api/admin/providers")
    assert response.status_code == 200
    entry = next(item for item in response.json() if item["name"] == provider.name)
    assert entry["enabled"] is True
    assert entry["capabilities"] == ["prices", "companies", "earnings_history", "news"]
    assert provider.name in client.get("/api/admin/settings/capabilities").json()["news"]


def test_schwab_pacing_settings_default_save_and_validate(client) -> None:
    defaults = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert defaults["rate_limit_per_min"] == settings.SCHWAB_RATE_LIMIT_PER_MIN
    assert defaults["rate_limit_max_wait_seconds"] == settings.SCHWAB_RATE_LIMIT_MAX_WAIT_SECONDS

    saved = client.put(
        "/api/admin/schwab/config",
        json={"rate_limit_per_min": 90, "rate_limit_max_wait_seconds": 1.5},
    )
    assert saved.status_code == 200
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["rate_limit_per_min"] == 90
    assert cc["rate_limit_max_wait_seconds"] == 1.5
    assert cc["force_refresh_token"] is True  # untouched fields keep their value

    for payload in ({"rate_limit_per_min": 121}, {"rate_limit_max_wait_seconds": -1}):
        assert client.put("/api/admin/schwab/config", json=payload).status_code == 422


def test_schwab_pacing_settings_rejected_when_not_numbers(client) -> None:
    path = "/api/admin/providers/schwab/config"
    response = client.put(path, json={"connection_config": {"rate_limit_per_min": True}})
    assert response.status_code == 422
    assert "non-negative number" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Schwab auth status: real expiry from the token creation time
# ---------------------------------------------------------------------------


def _save_schwab_token(token: dict) -> None:
    import json

    asyncio.run(
        get_key_repository().save("schwab", "token_json", json.dumps(token))
    )


_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _NOW.astimezone(tz) if tz else _NOW.replace(tzinfo=None)


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr("app.api.routes_admin.datetime", _FrozenDatetime)
    monkeypatch.setattr("app.providers.schwab.datetime", _FrozenDatetime)
    return _NOW


def _aged_token(age: timedelta, *, nested: bool = False) -> dict:
    created = (_NOW - age).timestamp()
    if nested:
        return {"token": {"access_token": "t", "creation_timestamp": created}}
    return {"creation_timestamp": created, "token": {"access_token": "t"}}


@pytest.fixture
def schwab_not_paused(monkeypatch):
    monkeypatch.setattr(
        "app.api.routes_admin.registry.is_provider_paused", lambda name: False
    )


def test_schwab_status_fresh_token_has_seven_days(client, schwab_not_paused, frozen_now) -> None:
    _save_schwab_token(_aged_token(timedelta(0)))
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "active"
    assert body["days_remaining"] == 7
    assert body["paused"] is False


def test_schwab_status_two_days_old_token(client, schwab_not_paused, frozen_now) -> None:
    created = frozen_now - timedelta(days=2)
    _save_schwab_token({"creation_timestamp": created.timestamp()})
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "active"
    assert body["days_remaining"] == 5
    assert body["expires_at"] == (created + timedelta(days=7)).isoformat()


def test_schwab_status_five_days_old_token(client, schwab_not_paused, frozen_now) -> None:
    _save_schwab_token(_aged_token(timedelta(days=5)))
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "active"
    assert body["days_remaining"] == 2


def test_schwab_status_partial_days_round_down(client, schwab_not_paused, frozen_now) -> None:
    _save_schwab_token(_aged_token(timedelta(days=2, minutes=1)))
    assert client.get("/api/admin/schwab/auth/status").json()["days_remaining"] == 4


def test_schwab_status_close_to_expiry_is_zero_days(client, schwab_not_paused, frozen_now) -> None:
    _save_schwab_token(_aged_token(timedelta(days=6, hours=2)))
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "active"
    assert body["days_remaining"] == 0


def test_schwab_status_exactly_at_expiry_is_expired(client, schwab_not_paused, frozen_now) -> None:
    _save_schwab_token(_aged_token(timedelta(days=7)))
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "expired"
    assert body["days_remaining"] == 0


def test_schwab_status_eight_days_old_token_is_expired(client, schwab_not_paused, frozen_now) -> None:
    _save_schwab_token(_aged_token(timedelta(days=8)))
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "expired"
    assert body["days_remaining"] == 0
    assert datetime.fromisoformat(body["expires_at"]) < frozen_now


def test_schwab_status_nested_creation_timestamp(client, schwab_not_paused, frozen_now) -> None:
    _save_schwab_token(_aged_token(timedelta(days=5), nested=True))
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "active"
    assert body["days_remaining"] == 2


def test_schwab_status_without_creation_time(client, schwab_not_paused) -> None:
    _save_schwab_token({"token": {"access_token": "t"}})
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "active"
    assert body["expires_at"] is None
    assert "days_remaining" not in body


def test_schwab_status_paused(client, monkeypatch) -> None:
    _save_schwab_token(_aged_token(timedelta(days=1)))
    monkeypatch.setattr(
        "app.api.routes_admin.registry.is_provider_paused", lambda name: True
    )
    assert client.get("/api/admin/schwab/auth/status").json() == {
        "token_source": "local",
        "status": "expired",
        "paused": True,
        "token_configured": True,
        "storage": "sqlite",
        "expires_at": None,
        "days_remaining": 0,
    }


def test_schwab_status_not_configured(client, schwab_not_paused) -> None:
    assert client.get("/api/admin/schwab/auth/status").json() == {
        "token_source": "local",
        "status": "not_configured",
        "paused": False,
        "token_configured": False,
    }


# ---------------------------------------------------------------------------
# Token source configuration and the token_service_api_key credential
# ---------------------------------------------------------------------------


def test_schwab_token_source_defaults_to_local(client) -> None:
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["token_source"] == "local"
    assert cc["token_service_url"] == ""


def test_schwab_token_source_save_and_validate(client) -> None:
    saved = client.put(
        "/api/admin/schwab/config",
        json={
            "token_source": "remote",
            "token_service_url": "http://token-service.ns.svc.cluster.local/",
        },
    )
    assert saved.status_code == 200
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["token_source"] == "remote"
    assert cc["token_service_url"] == "http://token-service.ns.svc.cluster.local"

    for payload in (
        {"token_source": "both"},
        {"token_service_url": "http://tokens.example.com"},
        {"token_service_url": "not a url"},
    ):
        assert client.put("/api/admin/schwab/config", json=payload).status_code == 422
    after = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert after["token_source"] == "remote"


def test_schwab_token_source_validated_via_generic_provider_config(client) -> None:
    response = client.put(
        "/api/admin/providers/schwab/config",
        json={"connection_config": {"token_source": "both"}},
    )
    assert response.status_code in (400, 422)


def test_token_service_api_key_is_a_normal_credential(client, monkeypatch) -> None:
    reloads = []

    async def fake_reload(*args):
        reloads.append(args)

    monkeypatch.setattr("app.api.routes_admin.registry.reload_from_config", fake_reload)
    secret = "fake-service-key-123"
    response = client.put(
        "/api/admin/credentials/schwab", json={"token_service_api_key": secret}
    )
    assert response.status_code == 200
    assert response.json()["updated"] == ["token_service_api_key"]
    assert len(reloads) == 1  # storing the key reloads the provider

    listing = client.get("/api/admin/credentials")
    assert secret not in listing.text
    entry = next(
        i
        for i in listing.json()
        if i["provider"] == "schwab" and i["credential_name"] == "token_service_api_key"
    )
    assert entry["set"] is True and "value" not in entry

    reveal = client.get(
        "/api/admin/credentials/schwab/token_service_api_key/reveal"
    )
    assert reveal.status_code == 200
    assert reveal.json()["value"] == secret
    keys = client.get("/api/admin/keys")
    assert secret not in keys.text


def test_token_service_api_key_not_logged_or_audited(client, caplog) -> None:
    from app.observability.middleware import ObservabilityMiddleware

    secret = "fake-service-key-456"
    with caplog.at_level("DEBUG"):
        client.put("/api/admin/credentials/schwab", json={"token_service_api_key": secret})
        client.get("/api/admin/credentials/schwab/token_service_api_key/reveal")
    assert secret not in caplog.text
    redacted = ObservabilityMiddleware._redact_params({"token_service_api_key": secret})
    assert redacted["token_service_api_key"] == "[REDACTED]"


# ---------------------------------------------------------------------------
# Remote token source: 409 guard and status
# ---------------------------------------------------------------------------

_SERVICE = "https://tokens.example.test"


def _switch_to_remote(client, url: str = _SERVICE) -> None:
    response = client.put(
        "/api/admin/schwab/config",
        json={"token_source": "remote", "token_service_url": url},
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/api/admin/schwab/auth/url", {}),
        ("get", "/api/admin/schwab/callback?code=c&state=s", {}),
        ("post", "/api/admin/schwab/auth/callback", {"json": {"received_url": "https://x/?code=c"}}),
        ("post", "/api/admin/schwab/auth/token/manual", {"json": {"token_json": "{}"}}),
    ],
)
def test_oauth_routes_return_409_in_remote_mode(client, method, path, kwargs) -> None:
    _switch_to_remote(client)
    response = getattr(client, method)(path, **kwargs)
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "SCHWAB_TOKEN_SOURCE_REMOTE"
    assert body["status"] == 409
    assert "token service" in body["detail"]


def test_remote_guard_keeps_stored_local_credentials(client) -> None:
    _save_schwab_token(_aged_token(timedelta(days=1)))
    _switch_to_remote(client)
    client.get("/api/admin/schwab/auth/url")
    token = asyncio.run(get_key_repository().get("schwab", "token_json"))
    assert token is not None
    client.put("/api/admin/schwab/config", json={"token_source": "local"})
    assert client.post(
        "/api/admin/schwab/auth/token/manual", json={"token_json": "not json"}
    ).status_code == 422  # reachable again in local mode


def _service_key(client) -> None:
    client.put("/api/admin/credentials/schwab", json={"token_service_api_key": "fake-key"})


@respx.mock
def test_remote_status_connected(client, schwab_not_paused) -> None:
    _switch_to_remote(client)
    _service_key(client)
    refresh_expiry = datetime.now(UTC) + timedelta(days=3, hours=2)
    route = respx.get(f"{_SERVICE}/v1/schwab/apps/default/status").mock(
        return_value=httpx.Response(
            200,
            json={
                "state": "connected",
                "expires_at": "2026-12-21T10:30:00Z",
                "refresh_token_expires_at": refresh_expiry.isoformat(),
                "last_refresh_at": "2026-12-21T10:00:00Z",
            },
        )
    )
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["token_source"] == "remote"
    assert body["status"] == "active"
    assert body["days_remaining"] == 3
    assert body["expires_at"] == refresh_expiry.isoformat()
    assert body["last_refresh_at"] == "2026-12-21T10:00:00+00:00"
    assert body["storage"] == "token-service"
    assert route.calls[0].request.headers["authorization"] == "Bearer fake-key"
    assert "fake-key" not in json.dumps(body)
    assert "access_token" not in body


@respx.mock
def test_remote_status_reauth_required_is_expired(client, schwab_not_paused) -> None:
    _switch_to_remote(client)
    _service_key(client)
    respx.get(f"{_SERVICE}/v1/schwab/apps/default/status").mock(
        return_value=httpx.Response(200, json={"state": "reauth_required"})
    )
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "expired"
    assert body["days_remaining"] == 0
    assert body["expires_at"] is None


@respx.mock
def test_remote_status_not_configured_at_service(client, schwab_not_paused) -> None:
    _switch_to_remote(client)
    _service_key(client)
    respx.get(f"{_SERVICE}/v1/schwab/apps/default/status").mock(
        return_value=httpx.Response(200, json={"state": "not_configured"})
    )
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "not_configured"
    assert body["token_configured"] is False


@respx.mock
def test_remote_status_unreachable(client, schwab_not_paused) -> None:
    _switch_to_remote(client)
    _service_key(client)
    respx.get(f"{_SERVICE}/v1/schwab/apps/default/status").mock(
        side_effect=httpx.ConnectError("down")
    )
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["token_source"] == "remote"
    assert body["status"] == "unreachable"


@respx.mock
def test_remote_status_without_url_or_key_makes_no_call(client, schwab_not_paused) -> None:
    client.put("/api/admin/schwab/config", json={"token_source": "remote"})
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "not_configured"
    assert len(respx.calls) == 0


def test_local_status_reports_local_source(client, schwab_not_paused) -> None:
    _save_schwab_token(_aged_token(timedelta(days=1)))
    assert client.get("/api/admin/schwab/auth/status").json()["token_source"] == "local"


def test_empty_stored_url_falls_back_to_environment(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_URL", "https://env.example.test")
    _switch_to_remote(client, url="https://db.example.test")
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["token_service_url"] == "https://db.example.test"
    # An empty value clears the stored URL: the environment applies again.
    assert client.put("/api/admin/schwab/config", json={"token_service_url": ""}).status_code == 200
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["token_service_url"] == "https://env.example.test"


@respx.mock
def test_remote_status_uses_environment_url_when_stored_one_is_empty(
    client, monkeypatch, schwab_not_paused
) -> None:
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_URL", "https://env.example.test")
    client.put("/api/admin/schwab/config", json={"token_source": "remote", "token_service_url": ""})
    _service_key(client)
    route = respx.get("https://env.example.test/v1/schwab/apps/default/status").mock(
        return_value=httpx.Response(200, json={"state": "connected"})
    )
    assert client.get("/api/admin/schwab/auth/status").json()["status"] == "active"
    assert route.called


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.Response(401, json={"code": "INVALID_SERVICE_KEY"}), "invalid_key"),
        (httpx.Response(403, json={"code": "APP_NOT_ALLOWED"}), "app_not_allowed"),
        (httpx.Response(403, json={"code": "SERVICE_KEY_DISABLED"}), "invalid_key"),
        (httpx.Response(503, json={"code": "UPSTREAM_UNAVAILABLE"}), "unreachable"),
    ],
)
@respx.mock
def test_remote_status_distinguishes_key_problems(client, schwab_not_paused, answer, expected) -> None:
    _switch_to_remote(client)
    _service_key(client)
    respx.get(f"{_SERVICE}/v1/schwab/apps/default/status").mock(return_value=answer)
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == expected
    assert body["token_source"] == "remote"


@respx.mock
def test_remote_status_uses_app_id_from_client_url(client, schwab_not_paused) -> None:
    _switch_to_remote(client, url=f"{_SERVICE}/v1/schwab/apps/market-data/")
    _service_key(client)
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["token_service_url"] == f"{_SERVICE}/v1/schwab/apps/market-data"
    route = respx.get(f"{_SERVICE}/v1/schwab/apps/market-data/status").mock(
        return_value=httpx.Response(200, json={"state": "connected"})
    )
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "active"
    assert body["app_id"] == "market-data"
    assert route.called


@respx.mock
def test_remote_status_app_not_allowed_reports_effective_app_id(client, schwab_not_paused) -> None:
    _switch_to_remote(client, url=f"{_SERVICE}/v1/schwab/apps/market-data")
    _service_key(client)
    respx.get(f"{_SERVICE}/v1/schwab/apps/market-data/status").mock(
        return_value=httpx.Response(403, json={"code": "APP_NOT_ALLOWED"})
    )
    body = client.get("/api/admin/schwab/auth/status").json()
    assert body["status"] == "app_not_allowed"
    assert body["app_id"] == "market-data"


@pytest.mark.parametrize(
    "url",
    [
        f"{_SERVICE}/v1/schwab/apps/default/access-token",
        f"{_SERVICE}/v1/schwab/apps/default/status",
        f"{_SERVICE}/v1/schwab/apps",
    ],
)
def test_token_service_endpoint_url_rejected(client, url) -> None:
    assert client.put("/api/admin/schwab/config", json={"token_service_url": url}).status_code == 422
    response = client.put(
        "/api/admin/providers/schwab/config",
        json={"connection_config": {"token_service_url": url}},
    )
    assert response.status_code in (400, 422)


def test_saving_service_key_in_local_mode_keeps_local_provider_state(client, monkeypatch) -> None:
    from app.api.routes_admin import registry

    provider = SchwabProvider()
    provider._paused = True
    sentinel = object()
    provider._client = sentinel
    monkeypatch.setitem(registry._providers, "schwab", provider)
    _service_key(client)
    assert provider._paused is True
    assert provider._client is sentinel


def test_post_keys_for_service_key_resets_the_provider(client, monkeypatch) -> None:
    from app.api.routes_admin import registry

    provider = SchwabProvider()
    provider.token_source = "remote"
    provider._client = object()
    monkeypatch.setitem(registry._providers, "schwab", provider)
    response = client.post(
        "/api/admin/keys",
        json={"provider_name": "schwab", "credential_name": "token_service_api_key", "value": "fake-key"},
    )
    assert response.status_code == 200
    assert provider._client is None


def test_blank_token_service_url_is_not_stored(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_URL", "https://env.example.test")
    response = client.put(
        "/api/admin/providers/schwab/config",
        json={"connection_config": {"token_source": "remote", "token_service_url": "   "}},
    )
    assert response.status_code == 200
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["token_service_url"] == "https://env.example.test"


def test_token_service_url_is_stored_trimmed(client) -> None:
    response = client.put(
        "/api/admin/providers/schwab/config",
        json={"connection_config": {"token_service_url": "  https://tokens.example.test  "}},
    )
    assert response.status_code == 200
    cc = client.get("/api/admin/schwab/config").json()["connection_config"]
    assert cc["token_service_url"] == "https://tokens.example.test"


@respx.mock
def test_remote_status_reports_access_token_expiry(client, schwab_not_paused) -> None:
    _switch_to_remote(client)
    _service_key(client)
    respx.get(f"{_SERVICE}/v1/schwab/apps/default/status").mock(
        return_value=httpx.Response(200, json={"state": "connected"})
    )
    assert client.get("/api/admin/schwab/auth/status").json()["access_token_expires_at"] is None
    from app.api.routes_admin import registry
    from app.providers.schwab_token_client import AccessToken

    expiry = datetime(2026, 12, 21, 10, 30, tzinfo=UTC)
    provider = SchwabProvider()
    provider._remote_session()._token = AccessToken(
        access_token="fake", expires_at=expiry, app_key="k"
    )
    registry._providers["schwab"] = provider
    try:
        body = client.get("/api/admin/schwab/auth/status").json()
    finally:
        registry._providers.pop("schwab", None)
    assert body["access_token_expires_at"] == expiry.isoformat()
