"""SchwabProvider with the remote token source (respx, no network)."""

import asyncio
import json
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

    remote.token_source = "local"
    remote.reset_remote_state()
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
    await remote.close()


def test_module_exports_leeway_constant():
    assert remote_mod.SCHWAB_PY_LEEWAY_SECONDS == 300
