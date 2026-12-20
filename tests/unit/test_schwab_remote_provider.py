"""SchwabProvider with the remote token source (respx, no network)."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.config import settings
from app.observability.metrics import SCHWAB_TOKEN_FETCH
from app.providers import schwab_remote_session as remote_mod
from app.providers.schwab import SchwabProvider
from app.providers.schwab_remote_session import build_token_dict
from app.providers.schwab_token_client import AccessToken
from app.utils.errors import ProviderConnectionError, ProviderNotEntitledError

SERVICE = "https://tokens.example.test"
TOKEN_URL = f"{SERVICE}/v1/schwab/apps/default/access-token"
REFRESH_URL = f"{TOKEN_URL}/refresh"
STATUS_URL = f"{SERVICE}/v1/schwab/apps/default/status"
QUOTES_URL = "https://api.schwabapi.com/marketdata/v1/quotes"
QUOTE_BODY = {"AAPL": {"quote": {"lastPrice": 101.5}}}


def _iso(seconds_from_now: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds_from_now)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _token(access: str, expires_in: float = 1800) -> dict:
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_at": _iso(expires_in),
        "refresh_token_expires_at": _iso(86400 * 5),
        "app_key": "fake-app-key",
    }


def _problem(status: int, code: str) -> httpx.Response:
    return httpx.Response(
        status,
        json={"status": status, "code": code, "title": code},
        headers={"content-type": "application/problem+json"},
    )


@pytest.fixture
def remote(monkeypatch) -> SchwabProvider:
    monkeypatch.setattr(settings, "SCHWAB_ASYNCIO", True)
    monkeypatch.setattr(settings, "SCHWAB_RATE_LIMIT_PER_SEC", 100)
    monkeypatch.setattr(settings, "SCHWAB_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_API_KEY", SecretStr("fake-service-key"))
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_PROBE_SECONDS", 0.01)
    provider = SchwabProvider()
    provider.token_source = "remote"
    provider.token_service_url = SERVICE
    return provider


def _fetch_count(result: str) -> float:
    return SCHWAB_TOKEN_FETCH.labels(result)._value.get()


def _auth(call) -> str:
    return call.request.headers["authorization"]


# --- token dict -------------------------------------------------------------


def test_token_dict_has_int_expiry_shifted_by_leeway_and_no_refresh_token():
    real = datetime.now(UTC) + timedelta(seconds=1000, milliseconds=500)
    token = AccessToken(access_token="fake", expires_at=real, app_key="k")
    data = build_token_dict(token)
    inner = data["token"]
    assert isinstance(inner["expires_at"], int)
    assert inner["expires_at"] == int(real.timestamp()) + 300
    assert "refresh_token" not in inner
    assert isinstance(data["creation_timestamp"], int)


# --- local mode unchanged ------------------------------------------------------


@respx.mock
async def test_default_is_local_and_never_calls_token_service(monkeypatch):
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SOURCE", "local")
    provider = SchwabProvider()
    assert provider.is_remote is False
    fake_client = Mock()
    provider._load_repository_credential = AsyncMock(return_value="x")
    provider._resolve_token_path = AsyncMock(return_value="/nonexistent")
    provider._resolve_callback_url = AsyncMock(return_value="https://127.0.0.1")
    provider._resolve_force_refresh_token = AsyncMock(return_value=False)
    provider._persist_token_if_changed = AsyncMock()
    provider._start_token_watcher = Mock()
    with patch("app.providers.schwab.easy_client", return_value=fake_client) as easy:
        assert await provider._get_client() is fake_client
    easy.assert_called_once()
    assert len(respx.calls) == 0


# --- remote: fetch, reuse, concurrency, renewal ---------------------------------


@respx.mock
async def test_remote_first_fetch_then_quote(remote):
    token_route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    before = _fetch_count("ok")

    quote = await remote.get_last_price("AAPL")

    assert str(quote.price) == "101.5"
    assert _auth(token_route.calls[0]) == "Bearer fake-service-key"
    assert _auth(quotes.calls[0]) == "Bearer tok-1"
    assert _fetch_count("ok") == before + 1
    await remote.close()


@respx.mock
async def test_remote_token_reused_while_valid(remote):
    token_route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    for _ in range(3):
        await remote.get_last_price("AAPL")
    assert token_route.call_count == 1
    await remote.close()


@respx.mock
async def test_remote_ten_concurrent_requests_one_fetch(remote):
    async def slow(request):
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=_token("tok-1"))

    token_route = respx.get(TOKEN_URL).mock(side_effect=slow)
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await asyncio.gather(*(remote.get_last_price("AAPL") for _ in range(10)))
    assert token_route.call_count == 1
    await remote.close()


@respx.mock
async def test_remote_renews_before_expiry(remote):
    # 60 s left is inside the 120 s margin: the next request fetches again.
    tokens = iter([_token("tok-1", 60), _token("tok-2", 1800)])
    token_route = respx.get(TOKEN_URL).mock(
        side_effect=lambda request: httpx.Response(200, json=next(tokens))
    )
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))

    await remote.get_last_price("AAPL")
    await remote.get_last_price("AAPL")

    assert token_route.call_count == 2
    assert [_auth(c) for c in quotes.calls] == ["Bearer tok-1", "Bearer tok-2"]
    await remote.close()


@respx.mock
async def test_remote_token_with_little_life_left_still_works(remote):
    """100 s left is rejected by schwab-py's own 300 s leeway unless shifted."""
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1", 100)))
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    assert quotes.call_count == 1
    await remote.close()


# --- remote: 401 handling --------------------------------------------------------


@respx.mock
async def test_remote_401_forces_refresh_and_retries(remote):
    first = _token("tok-1")
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=first))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-2", 3600))
    )
    quotes = respx.get(QUOTES_URL).mock(
        side_effect=[httpx.Response(401, json={}), httpx.Response(200, json=QUOTE_BODY)]
    )
    before = _fetch_count("refresh_ok")

    quote = await remote.get_last_price("AAPL")

    assert str(quote.price) == "101.5"
    assert json.loads(refresh.calls[0].request.content) == {
        "rejected_expires_at": first["expires_at"]
    }
    assert [_auth(c) for c in quotes.calls] == ["Bearer tok-1", "Bearer tok-2"]
    assert _fetch_count("refresh_ok") == before + 1
    assert remote.is_paused is False
    await remote.close()


@respx.mock
async def test_remote_invalid_token_error_is_handled_like_401(remote):
    """A token that is already past its real expiry makes authlib raise InvalidTokenError."""
    expired = _token("tok-old", -10)
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=expired))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-new", 1800))
    )
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))

    quote = await remote.get_last_price("AAPL")

    assert str(quote.price) == "101.5"
    assert quotes.call_count == 1  # the rejected token never reached Schwab
    assert _auth(quotes.calls[0]) == "Bearer tok-new"
    assert json.loads(refresh.calls[0].request.content) == {
        "rejected_expires_at": expired["expires_at"]
    }
    await remote.close()


@respx.mock
async def test_remote_second_401_raises_without_pause_or_webhook(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-2", 3600))
    )
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(401, json={}))
    remote._fire_webhook = AsyncMock()

    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")

    assert quotes.call_count == 2  # original + exactly one retry
    assert refresh.call_count == 1
    assert remote.is_paused is False
    remote._fire_webhook.assert_not_called()
    await remote.close()


@respx.mock
async def test_remote_forced_refresh_rate_limited_does_not_retry_schwab(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.post(REFRESH_URL).mock(return_value=_problem(429, "REFRESH_RATE_LIMITED"))
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(401, json={}))

    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")

    assert quotes.call_count == 1
    assert remote.is_paused is False
    await remote.close()


@respx.mock
async def test_remote_concurrent_401s_cause_one_forced_refresh(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-2", 3600))
    )

    def quote(request):
        if _auth_header(request) == "Bearer tok-1":
            return httpx.Response(401, json={})
        return httpx.Response(200, json=QUOTE_BODY)

    respx.get(QUOTES_URL).mock(side_effect=quote)
    await asyncio.gather(*(remote.get_last_price("AAPL") for _ in range(5)))
    assert refresh.call_count == 1
    await remote.close()


def _auth_header(request) -> str:
    return request.headers["authorization"]


@respx.mock
async def test_remote_entitlement_403_keeps_not_entitled_mapping(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(
        return_value=httpx.Response(403, text="Not permitted to access this market data")
    )
    with pytest.raises(ProviderNotEntitledError):
        await remote.get_last_price("AAPL")
    assert remote.is_paused is False
    await remote.close()


@respx.mock
async def test_remote_other_403_does_not_pause(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(403, text="forbidden"))
    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")
    assert remote.is_paused is False
    await remote.close()


# --- remote: re-authorization and probe ---------------------------------------------


@respx.mock
async def test_remote_reauth_required_pauses_without_webhook_then_recovers(remote):
    token_route = respx.get(TOKEN_URL).mock(return_value=_problem(503, "REAUTH_REQUIRED"))
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    remote._fire_webhook = AsyncMock()
    before = _fetch_count("reauth_required")

    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")
    assert remote.is_paused is True
    assert remote._pause_reason == "reauth_required_remote"
    assert _fetch_count("reauth_required") == before + 1

    calls = token_route.call_count
    with pytest.raises(ProviderConnectionError) as exc:
        await remote.get_last_price("AAPL")
    assert "token service" in str(exc.value)
    assert token_route.call_count == calls  # fails fast, no token retrieval
    assert quotes.call_count == 0
    remote._fire_webhook.assert_not_called()

    # Still reauth_required: stays paused. Then re-login: recovers by itself.
    state = {"value": "reauth_required"}
    respx.get(STATUS_URL).mock(
        side_effect=lambda request: httpx.Response(200, json={"state": state["value"]})
    )
    await asyncio.sleep(0.05)
    assert remote.is_paused is True
    state["value"] = "connected"
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-9")))
    for _ in range(100):
        if not remote.is_paused:
            break
        await asyncio.sleep(0.02)
    assert remote.is_paused is False

    await remote.get_last_price("AAPL")
    assert _auth(quotes.calls[0]) == "Bearer tok-9"
    await remote.close()


@respx.mock
async def test_remote_close_cancels_probe(remote):
    respx.get(TOKEN_URL).mock(return_value=_problem(503, "REAUTH_REQUIRED"))
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"state": "reauth_required"}))
    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")
    task = remote._remote._probe_task
    assert task is not None and not task.done()
    await remote.close()
    assert task.done()


@respx.mock
async def test_switching_token_source_drops_state_and_probe(remote):
    respx.get(TOKEN_URL).mock(return_value=_problem(503, "REAUTH_REQUIRED"))
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"state": "reauth_required"}))
    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")
    task = remote._remote._probe_task

    remote.configure(_runtime_config({"token_source": "local"}))
    await asyncio.sleep(0.05)

    assert remote.is_paused is False
    assert remote._remote is None
    assert task.done()


# --- remote: transient failures and configuration -----------------------------------


@respx.mock
async def test_remote_transient_error_with_valid_cache_keeps_serving(remote):
    first = respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1", 100)))
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")  # 100 s left: inside the margin, still valid

    first.mock(return_value=_problem(503, "UPSTREAM_UNAVAILABLE"))
    await remote.get_last_price("AAPL")
    calls = first.call_count
    await remote.get_last_price("AAPL")  # backoff: the service is not hit again

    assert quotes.call_count == 3
    assert first.call_count == calls
    assert remote.is_paused is False
    await remote.close()


@respx.mock
async def test_remote_timeout_with_valid_cache_keeps_serving(remote):
    route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1", 100)))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    route.mock(side_effect=httpx.ReadTimeout("slow"))
    assert str((await remote.get_last_price("AAPL")).price) == "101.5"
    await remote.close()


@respx.mock
async def test_remote_service_down_without_token_fails_without_pause(remote):
    respx.get(TOKEN_URL).mock(side_effect=httpx.ConnectError("down"))
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    before = _fetch_count("unavailable")
    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")
    assert remote.is_paused is False
    assert quotes.call_count == 0
    assert _fetch_count("unavailable") == before + 1
    await remote.close()


@respx.mock
async def test_remote_invalid_key_fails_without_retry_or_pause(remote):
    route = respx.get(TOKEN_URL).mock(return_value=_problem(401, "INVALID_SERVICE_KEY"))
    before = _fetch_count("invalid_key")
    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")
    assert route.call_count == 1
    assert remote.is_paused is False
    assert _fetch_count("invalid_key") == before + 1
    await remote.close()


@respx.mock
async def test_remote_app_not_allowed_names_app(remote):
    respx.get(TOKEN_URL).mock(return_value=_problem(403, "APP_NOT_ALLOWED"))
    before = _fetch_count("app_not_allowed")
    with pytest.raises(ProviderConnectionError) as exc:
        await remote.get_last_price("AAPL")
    assert "'default'" in str(exc.value)
    assert remote.is_paused is False
    assert _fetch_count("app_not_allowed") == before + 1
    await remote.close()


@respx.mock
async def test_remote_client_url_app_id_wins_over_setting(remote, monkeypatch):
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_APP_ID", "default")
    remote.token_service_url = f"{SERVICE}/v1/schwab/apps/market-data"
    token_route = respx.get(f"{SERVICE}/v1/schwab/apps/market-data/access-token").mock(
        return_value=httpx.Response(200, json=_token("tok-1"))
    )
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    assert token_route.called
    await remote.close()


@respx.mock
async def test_remote_app_not_allowed_names_app_from_client_url(remote):
    remote.token_service_url = f"{SERVICE}/v1/schwab/apps/market-data/"
    respx.get(f"{SERVICE}/v1/schwab/apps/market-data/access-token").mock(
        return_value=_problem(403, "APP_NOT_ALLOWED")
    )
    with pytest.raises(ProviderConnectionError) as exc:
        await remote.get_last_price("AAPL")
    assert "'market-data'" in str(exc.value)
    assert exc.value.details["app_id"] == "market-data"
    await remote.close()


@respx.mock
async def test_remote_invalid_url_fails_without_calling_service(remote):
    remote.token_service_url = f"{SERVICE}/v1/schwab/apps/default/access-token"
    with pytest.raises(ProviderConnectionError) as exc:
        await remote.get_last_price("AAPL")
    assert exc.value.details["reason"] == "invalid_url"
    assert len(respx.calls) == 0
    await remote.close()


@respx.mock
async def test_remote_missing_api_key_does_not_call_service(remote, monkeypatch):
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_API_KEY", None)
    with pytest.raises(ProviderConnectionError) as exc:
        await remote.get_last_price("AAPL")
    assert "token_service_api_key" in str(exc.value)
    assert len(respx.calls) == 0


@respx.mock
async def test_remote_missing_url_does_not_call_service(remote):
    remote.token_service_url = ""
    with pytest.raises(ProviderConnectionError) as exc:
        await remote.get_last_price("AAPL")
    assert "URL" in str(exc.value)
    assert len(respx.calls) == 0


@respx.mock
async def test_stored_key_wins_over_environment(remote):
    remote._load_repository_credential = AsyncMock(return_value="stored-key")
    route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    assert _auth(route.calls[0]) == "Bearer stored-key"
    await remote.close()


@respx.mock
async def test_remote_never_touches_local_token_machinery(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    remote._resolve_token_path = AsyncMock()
    remote._persist_token_if_changed = AsyncMock()
    remote._start_token_watcher = Mock()
    remote._get_credentials = AsyncMock()
    await remote.get_last_price("AAPL")
    remote._resolve_token_path.assert_not_called()
    remote._persist_token_if_changed.assert_not_called()
    remote._start_token_watcher.assert_not_called()
    remote._get_credentials.assert_not_called()
    assert remote._token_watcher_task is None
    await remote.close()


@respx.mock
async def test_remote_test_connection_401_does_not_pause(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.post(REFRESH_URL).mock(return_value=httpx.Response(200, json=_token("tok-2")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(401, json={}))
    result = await remote.test_connection()
    assert result["status_code"] == 401
    assert remote.is_paused is False
    assert result["message"].startswith(
        "Schwab rejected the request (HTTP 401) with the token from the token service"
    )
    assert "Market Data API product" in result["message"]
    assert "expired or invalid" not in result["message"]
    assert result["details"]["source"] == "schwab"
    assert result["details"]["endpoint"] == "get_quotes"
    assert result["details"]["app_id"] == remote._remote_session().app_id
    await remote.close()


@respx.mock
async def test_remote_test_connection_403_names_schwab_as_source(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(403, json={}))
    result = await remote.test_connection()
    assert result["status_code"] == 401
    assert result["success"] is False
    assert "(HTTP 403)" in result["message"]
    assert result["details"]["status_code"] == 403
    assert result["details"]["source"] == "schwab"
    assert remote.is_paused is False
    await remote.close()


def test_module_exports_leeway_constant():
    assert remote_mod.SCHWAB_PY_LEEWAY_SECONDS == 300


# --- review follow-ups ---------------------------------------------------------------


def _runtime_config(connection: dict):
    from types import SimpleNamespace

    return SimpleNamespace(
        enabled=True,
        timeout_seconds=10,
        retry_count=1,
        retry_backoff_seconds=0.1,
        rate_limit_per_sec=100,
        circuit_breaker_enabled=False,
        circuit_breaker_failure_threshold=5,
        circuit_breaker_reset_seconds=30,
        connection_config=connection,
    )


def test_source_change_clears_a_local_pause(monkeypatch):
    provider = SchwabProvider()
    provider._paused = True  # local pause (expired login)
    provider.configure(_runtime_config({"token_source": "remote", "token_service_url": SERVICE}))
    assert provider.token_source == "remote"
    assert provider.is_paused is False
    assert provider._pause_reason is None


def test_url_change_clears_pause_and_drops_session(monkeypatch):
    provider = SchwabProvider()
    provider.configure(_runtime_config({"token_source": "remote", "token_service_url": SERVICE}))
    provider._paused = True
    provider._pause_reason = "reauth_required_remote"
    provider.configure(
        _runtime_config({"token_source": "remote", "token_service_url": "https://other.example.test"})
    )
    assert provider.is_paused is False
    assert provider._remote is None


async def test_key_change_in_local_mode_keeps_local_pause_and_client():
    provider = SchwabProvider()
    provider.token_source = "local"
    provider._paused = True
    sentinel = object()
    provider._client = sentinel
    provider.reset_remote_state()
    assert provider.is_paused is True
    assert provider._client is sentinel


@respx.mock
async def test_key_change_in_remote_mode_drops_client_and_token(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    old = remote._remote
    remote.reset_remote_state()
    assert remote._client is None and remote._remote is None
    await asyncio.sleep(0.01)
    assert old is not None and old.token is None
    await remote.close()


@respx.mock
async def test_parallel_requests_after_transient_failure_make_one_service_call(remote):
    route = respx.get(TOKEN_URL).mock(side_effect=httpx.ConnectError("down"))
    results = await asyncio.gather(
        *(remote.get_last_price("AAPL") for _ in range(8)), return_exceptions=True
    )
    assert all(isinstance(r, ProviderConnectionError) for r in results)
    assert route.call_count == 1
    assert remote.is_paused is False
    await remote.close()


@respx.mock
async def test_failure_backoff_ends_and_service_is_called_again(remote, monkeypatch):
    monkeypatch.setattr(remote_mod, "TRANSIENT_BACKOFF_SECONDS", 0.05)
    route = respx.get(TOKEN_URL).mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")
    await asyncio.sleep(0.08)
    route.mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    assert str((await remote.get_last_price("AAPL")).price) == "101.5"
    await remote.close()


@respx.mock
async def test_replaced_client_is_closed_after_grace_and_at_close(remote, monkeypatch):
    monkeypatch.setattr(remote_mod, "CLIENT_CLOSE_GRACE_SECONDS", 0.05)
    closed: list[object] = []

    async def fake_close(inner):
        closed.append(inner)

    monkeypatch.setattr(remote_mod.RemoteTokenSession, "_close_inner", staticmethod(fake_close))
    tokens = iter([_token("tok-1", 60), _token("tok-2", 60), _token("tok-3", 1800)])
    respx.get(TOKEN_URL).mock(side_effect=lambda request: httpx.Response(200, json=next(tokens)))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    await remote.get_last_price("AAPL")  # replaces the first inner client
    assert closed == []
    await asyncio.sleep(0.15)
    assert len(closed) == 1
    await remote.get_last_price("AAPL")  # replaces the second one; closed at once on close()
    await remote.close()
    assert len(closed) == 3  # retired second + active third


@respx.mock
async def test_callbacks_of_a_discarded_session_are_ignored(remote):
    respx.get(TOKEN_URL).mock(return_value=_problem(503, "REAUTH_REQUIRED"))
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"state": "connected"}))
    session = remote._remote_session()
    remote._apply_token_config_change()  # session is discarded
    assert remote._remote is None
    remote._on_remote_reauth_required(session)
    assert remote.is_paused is False
    remote._paused = True
    remote._on_remote_recovered(session)
    assert remote.is_paused is True  # unchanged by the stale session
    await asyncio.sleep(0.01)


@respx.mock
async def test_429_retry_after_blocks_further_forced_refresh(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(
            429,
            json={"code": "REFRESH_RATE_LIMITED"},
            headers={"Retry-After": "30", "content-type": "application/problem+json"},
        )
    )
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(401, json={}))
    for _ in range(3):
        with pytest.raises(ProviderConnectionError):
            await remote.get_last_price("AAPL")
    assert refresh.call_count == 1  # blocked until Retry-After passed
    assert quotes.call_count == 3
    await remote.close()


@respx.mock
async def test_unexpected_4xx_has_its_own_message(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(422, json={"code": "BAD_REQUEST"}))
    with pytest.raises(ProviderConnectionError) as exc:
        await remote.get_last_price("AAPL")
    assert "unavailable" not in str(exc.value)
    assert "422" in str(exc.value)
    await remote.close()


async def test_service_client_is_created_once_under_concurrency(remote):
    async def slow_key():
        await asyncio.sleep(0.01)
        return "fake-service-key"

    remote._load_service_api_key = slow_key
    session = remote._remote_session()
    clients = await asyncio.gather(*(session._svc() for _ in range(5)))
    assert len({id(c) for c in clients}) == 1
    await session.aclose()


@respx.mock
async def test_recover_uses_the_current_client_when_already_refreshed(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    session = remote._remote
    stale = session.token
    session._install(AccessToken(
        access_token="tok-2",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        app_key="fake-app-key",
        expires_at_raw="2099-01-01T00:00:00Z",
    ))
    refreshed = await session.recover(stale)
    assert refreshed is session._client
    assert refreshed._state[1].access_token == "tok-2"
    await remote.close()


# --- option endpoints with a real schwab-py client behind the wrapper -----------------

CHAINS_URL = "https://api.schwabapi.com/marketdata/v1/chains"
EXPIRATIONS_URL = "https://api.schwabapi.com/marketdata/v1/expirationchain"


def _fixture() -> dict:
    from pathlib import Path

    path = Path(__file__).parents[1] / "fixtures/schwab/option_chain_spx_2027-01-15.json"
    return json.loads(path.read_text())


def _token_and_quotes(quotes_body=None):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    return respx.get(QUOTES_URL).mock(
        return_value=httpx.Response(200, json=quotes_body or QUOTE_BODY)
    )


@pytest.mark.parametrize(("right", "expected"), [(None, "ALL"), ("call", "CALL"), ("put", "PUT")])
@respx.mock
async def test_remote_option_chain_sends_enum_contract_type(remote, right, expected):
    from datetime import date

    _token_and_quotes()
    chains = respx.get(CHAINS_URL).mock(
        return_value=httpx.Response(200, json=_fixture()["chain"])
    )
    chain = await remote.get_option_chain("SPX", date(2027, 1, 15), right=right, sec_type="index")
    assert chain.options
    assert chains.calls[0].request.url.params["contractType"] == expected
    assert _auth(chains.calls[0]) == "Bearer tok-1"
    if right is not None:
        assert {o.type for o in chain.options} == {right}
    await remote.close()


@respx.mock
async def test_remote_option_chains_range(remote):
    from datetime import date

    from app.models.options import ExpirationInfo

    _token_and_quotes()
    chains = respx.get(CHAINS_URL).mock(
        return_value=httpx.Response(200, json=_fixture()["chain"])
    )
    listing = [
        ExpirationInfo(expiry=date(2027, 1, 15), option_root="SPX", expiration_type="monthly"),
        ExpirationInfo(expiry=date(2027, 1, 15), option_root="SPXW", expiration_type="unknown"),
    ]
    from decimal import Decimal

    results = await remote.get_option_chains(
        "SPX", date(2027, 1, 15), date(2027, 1, 15), Decimal("0"), Decimal("99999"),
        right="put", sec_type="index", expirations=listing,
    )
    assert results and all(r.chain is not None for r in results)
    assert chains.calls[0].request.url.params["contractType"] == "PUT"
    await remote.close()


@respx.mock
async def test_remote_option_expirations(remote):
    from datetime import date

    _token_and_quotes()
    respx.get(EXPIRATIONS_URL).mock(
        return_value=httpx.Response(200, json=_fixture()["expirationchain"])
    )
    entries = await remote.get_option_expirations(
        "SPX", date(2020, 1, 1), date(2030, 1, 1), sec_type="index"
    )
    assert entries
    await remote.close()


@respx.mock
async def test_remote_option_quote_falls_back_to_chain_without_greeks(remote):
    from datetime import date

    option_id = "SPX   270115C07215000"
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(
        return_value=httpx.Response(200, json={option_id: {"quote": {"lastPrice": 1.0}}})
    )
    chains = respx.get(CHAINS_URL).mock(
        return_value=httpx.Response(200, json=_fixture()["chain"])
    )
    quote = await remote.get_option_quote("SPX", option_id, sec_type="index")
    assert quote.strike == 7215
    assert chains.calls[0].request.url.params["contractType"] == "CALL"
    assert date(2027, 1, 15) == quote.expiry
    await remote.close()


# --- gemini review follow-ups ---------------------------------------------------------


@respx.mock
async def test_revoked_key_is_not_masked_by_the_cached_token(remote):
    """Within the back-off a recorded key failure wins over the cached token."""
    route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1", 100)))
    quotes = respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")  # cached, inside the renewal window
    route.mock(return_value=_problem(403, "SERVICE_KEY_DISABLED"))
    for _ in range(3):
        with pytest.raises(ProviderConnectionError):
            await remote.get_last_price("AAPL")
    assert route.call_count == 2  # one failing fetch, then the back-off
    assert quotes.call_count == 1  # the revoked key never served another request
    assert remote.is_paused is False
    await remote.close()


@respx.mock
async def test_key_error_is_logged_at_error_level(remote, caplog):
    respx.get(TOKEN_URL).mock(return_value=_problem(403, "SERVICE_KEY_DISABLED"))
    with caplog.at_level("ERROR"):
        with pytest.raises(ProviderConnectionError):
            await remote.get_last_price("AAPL")
    assert any(r.levelname == "ERROR" for r in caplog.records)
    assert "fake-service-key" not in caplog.text
    await remote.close()


@respx.mock
async def test_parallel_requests_after_reauth_required_make_one_service_call(remote):
    async def slow(request):
        await asyncio.sleep(0.05)
        return _problem(503, "REAUTH_REQUIRED")

    route = respx.get(TOKEN_URL).mock(side_effect=slow)
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"state": "reauth_required"}))
    before = _fetch_count("reauth_required")
    results = await asyncio.gather(
        *(remote.get_last_price("AAPL") for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, ProviderConnectionError) for r in results)
    assert route.call_count == 1
    assert _fetch_count("reauth_required") == before + 1
    await remote.close()


@respx.mock
async def test_dropped_client_is_closed(remote, monkeypatch):
    closed: list[object] = []

    async def fake_close(inner):
        closed.append(inner)

    monkeypatch.setattr(remote_mod.RemoteTokenSession, "_close_inner", staticmethod(fake_close))
    monkeypatch.setattr(remote_mod, "CLIENT_CLOSE_GRACE_SECONDS", 0.01)
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    remote.unpause()  # drops the token and the client
    await asyncio.sleep(0.05)
    assert len(closed) == 1
    await remote.close()


@respx.mock
async def test_close_waits_for_discard_tasks(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.get(QUOTES_URL).mock(return_value=httpx.Response(200, json=QUOTE_BODY))
    await remote.get_last_price("AAPL")
    remote.reset_remote_state()
    await remote.close()
    assert not remote._close_tasks


# test_connection mapping in remote mode


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (httpx.ConnectError("down"), 503),
        (_problem(503, "UPSTREAM_UNAVAILABLE"), 503),
        (_problem(503, "ENCRYPTION_UNAVAILABLE"), 503),
        (_problem(401, "INVALID_SERVICE_KEY"), 401),
        (_problem(403, "APP_NOT_ALLOWED"), 401),
        (_problem(503, "REAUTH_REQUIRED"), 401),
    ],
)
@respx.mock
async def test_remote_test_connection_maps_service_failures(remote, answer, status):
    route = respx.get(TOKEN_URL)
    if isinstance(answer, Exception):
        route.mock(side_effect=answer)
    else:
        route.mock(return_value=answer)
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"state": "reauth_required"}))
    result = await remote.test_connection()
    assert result["status_code"] == status
    assert result["success"] is False
    if status == 503:
        assert result["message"] == "Schwab service unavailable"
    else:
        assert result["message"].startswith("Token service: ")
        assert result["details"]["source"] == "token_service"
        assert "expired or invalid" not in result["message"]
    await remote.close()


async def test_remote_test_connection_missing_config_is_503(remote):
    remote.token_service_url = ""
    result = await remote.test_connection()
    assert result["status_code"] == 503


async def test_switch_from_local_to_remote_stops_local_leftovers(tmp_path):
    provider = SchwabProvider()
    provider.token_source = "local"
    token_file = tmp_path / "token.json"
    token_file.write_text("{}")
    provider._temp_token_path = str(token_file)
    watcher = asyncio.create_task(asyncio.sleep(60))
    provider._token_watcher_task = watcher
    local_client = Mock()
    local_client.close_async_session = AsyncMock()
    provider._client = local_client

    provider.configure(_runtime_config({"token_source": "remote", "token_service_url": SERVICE}))
    await asyncio.sleep(0.01)

    assert not token_file.exists()
    assert watcher.cancelled() or watcher.cancelling()
    local_client.close_async_session.assert_awaited_once()
    assert provider._client is None
    await provider._persist_token_if_changed()  # a no-op in remote mode
    provider._start_token_watcher()
    assert provider._token_watcher_task is None


def test_token_days_remaining_is_shared_and_never_negative():
    from app.providers.schwab import token_days_remaining

    now = datetime(2026, 12, 20, tzinfo=UTC)
    assert token_days_remaining(now, now) == 7
    assert token_days_remaining(now - timedelta(days=3, hours=12), now) == 3
    assert token_days_remaining(now - timedelta(days=9), now) == 0


# --- forced-refresh breaker ----------------------------------------------------------

_LOGGER = "app.providers.schwab_remote_session"


def _by_token(rejected: set[str]):
    def answer(request):
        if _auth_header(request).removeprefix("Bearer ") in rejected:
            return httpx.Response(401, json={})
        return httpx.Response(200, json=QUOTE_BODY)

    return answer


def _warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER and r.levelno == logging.WARNING]


def _infos(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _LOGGER and r.levelno == logging.INFO and "breaker reset" in r.getMessage()
    ]


async def _open_breaker(provider: SchwabProvider) -> None:
    with pytest.raises(ProviderConnectionError):
        await provider.get_last_price("AAPL")
    assert provider._remote is not None and provider._remote.rejection_active()


@respx.mock
async def test_breaker_opens_and_next_401_fails_fast_without_refresh(remote, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-2", 3600))
    )
    quotes = respx.get(QUOTES_URL).mock(side_effect=_by_token({"tok-1", "tok-2"}))
    remote._fire_webhook = AsyncMock()

    with pytest.raises(ProviderConnectionError) as first:
        await remote.get_last_price("AAPL")
    assert first.value.details["reason"] == "schwab_rejected"
    assert first.value.details["source"] == "schwab"
    assert refresh.call_count == 1
    assert quotes.call_count == 2

    for _ in range(3):
        with pytest.raises(ProviderConnectionError) as again:
            await remote.get_last_price("AAPL")
        assert again.value.details == {
            "reason": "schwab_rejected",
            "status_code": 401,
            "source": "schwab",
            "app_id": "default",
        }
        assert again.value.message.startswith(
            "Schwab rejected the request (HTTP 401) with the token from the token service"
        )
        assert "Market Data API product" in again.value.message

    assert refresh.call_count == 1  # no further forced refresh
    assert quotes.call_count == 5  # one call each, no retry
    assert len(_warnings(caplog)) == 1
    assert remote.is_paused is False
    remote._fire_webhook.assert_not_called()
    await remote.close()


@respx.mock
async def test_concurrent_401s_cause_at_most_one_forced_refresh(remote):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-2", 3600))
    )
    respx.get(QUOTES_URL).mock(side_effect=_by_token({"tok-1", "tok-2"}))

    results = await asyncio.gather(
        *(remote.get_last_price("AAPL") for _ in range(10)), return_exceptions=True
    )
    assert all(isinstance(r, ProviderConnectionError) for r in results)
    assert refresh.call_count == 1

    # A second burst against the rejected token forces no refresh at all.
    results = await asyncio.gather(
        *(remote.get_last_price("AAPL") for _ in range(10)), return_exceptions=True
    )
    assert all(isinstance(r, ProviderConnectionError) for r in results)
    assert refresh.call_count == 1
    await remote.close()


@respx.mock
async def test_401_on_refreshed_token_from_another_request_opens_breaker(remote):
    """A request rejected with the forced-refresh token must not refresh again."""
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-2", 3600))
    )
    respx.get(QUOTES_URL).mock(side_effect=_by_token({"tok-1", "tok-2"}))
    session = remote._remote_session()
    await session.get_client()
    stale = session.token
    await session.recover(stale)  # forced refresh -> tok-2, retry not done yet
    refreshed = session.token
    assert refresh.call_count == 1

    with pytest.raises(ProviderConnectionError) as exc:
        await session.recover(refreshed)
    assert exc.value.details["reason"] == "schwab_rejected"
    assert refresh.call_count == 1
    assert session.rejection_active()
    await remote.close()


@respx.mock
async def test_breaker_resets_when_service_hands_out_a_new_token(remote, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    respx.get(TOKEN_URL).mock(
        side_effect=[
            httpx.Response(200, json=_token("tok-1")),
            httpx.Response(200, json=_token("tok-3", 2400)),
        ]
    )
    refresh = respx.post(REFRESH_URL).mock(
        side_effect=[
            # Little life left: the next request fetches a token from the service again.
            httpx.Response(200, json=_token("tok-2", 60)),
            httpx.Response(200, json=_token("tok-4", 3600)),
        ]
    )
    respx.get(QUOTES_URL).mock(side_effect=_by_token({"tok-1", "tok-2", "tok-3"}))
    await _open_breaker(remote)

    quote = await remote.get_last_price("AAPL")  # tok-3 rejected -> one refresh -> tok-4

    assert str(quote.price) == "101.5"
    assert refresh.call_count == 2
    assert any("new token" in r.getMessage() for r in _infos(caplog))
    await remote.close()


@respx.mock
async def test_breaker_resets_after_a_successful_schwab_call(remote, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        side_effect=[
            httpx.Response(200, json=_token("tok-2", 3600)),
            httpx.Response(200, json=_token("tok-3", 3000)),
        ]
    )
    respx.get(QUOTES_URL).mock(
        side_effect=[
            httpx.Response(401, json={}),
            httpx.Response(401, json={}),
            httpx.Response(200, json=QUOTE_BODY),  # tok-2 works now
            httpx.Response(401, json={}),  # tok-2 revoked later
            httpx.Response(200, json=QUOTE_BODY),
        ]
    )
    await _open_breaker(remote)

    await remote.get_last_price("AAPL")
    assert remote._remote is not None and not remote._remote.rejection_active()
    assert any("succeeded" in r.getMessage() for r in _infos(caplog))

    quote = await remote.get_last_price("AAPL")  # one forced refresh is allowed again
    assert str(quote.price) == "101.5"
    assert refresh.call_count == 2
    await remote.close()


@respx.mock
async def test_breaker_resets_after_cool_down(remote, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    monkeypatch.setattr(settings, "SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS", 0.05)
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    refresh = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json=_token("tok-2", 3600))
    )
    respx.get(QUOTES_URL).mock(side_effect=_by_token({"tok-1", "tok-2"}))
    await _open_breaker(remote)

    await asyncio.sleep(0.1)
    with pytest.raises(ProviderConnectionError):
        await remote.get_last_price("AAPL")

    assert refresh.call_count == 2  # exactly one more forced refresh
    assert any("cool-down" in r.getMessage() for r in _infos(caplog))
    assert remote._remote is not None and remote._remote.rejection_active()
    await remote.close()


@respx.mock
async def test_breaker_resets_on_token_config_change(remote, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=_token("tok-1")))
    respx.post(REFRESH_URL).mock(return_value=httpx.Response(200, json=_token("tok-2", 3600)))
    respx.get(QUOTES_URL).mock(side_effect=_by_token({"tok-1", "tok-2"}))
    await _open_breaker(remote)
    old = remote._remote

    remote.configure(
        _runtime_config({"token_source": "remote", "token_service_url": "https://other.example.test"})
    )

    assert remote._remote is None
    assert old is not None and not old.rejection_active()
    assert any("configuration changed" in r.getMessage() for r in _infos(caplog))
    assert not remote._remote_session().rejection_active()
    await remote.close()


async def test_local_mode_401_keeps_pause_and_creates_no_remote_session():
    provider = SchwabProvider()
    provider.token_source = "local"
    provider._client = Mock()
    provider._fire_webhook = AsyncMock()

    with pytest.raises(ProviderConnectionError) as exc:
        await provider._handle_error_status(401, "AAPL", "quote")

    assert "Re-authorize through the admin UI" in exc.value.message
    assert provider.is_paused is True
    assert provider._remote is None
    provider._fire_webhook.assert_awaited_once()


def test_cool_down_setting_must_be_positive():
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS=0)
    assert Settings().SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS == 1800
