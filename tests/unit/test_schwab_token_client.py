"""Contract tests for the Schwab token-service client (respx, no network)."""

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.providers.schwab_token_client import (
    AccessToken,
    AppNotAllowed,
    InvalidServiceKey,
    InvalidTokenServiceResponse,
    ReauthRequired,
    RefreshRateLimited,
    SchwabTokenServiceClient,
    ServiceKeyDisabled,
    TokenServiceError,
    TokenServiceUnavailable,
    redact_headers,
)

BASE = "https://tokens.example.test"
KEY = "fake-service-key-abc"
TOKEN_URL = f"{BASE}/v1/schwab/apps/default/access-token"
REFRESH_URL = f"{TOKEN_URL}/refresh"
STATUS_URL = f"{BASE}/v1/schwab/apps/default/status"

TOKEN_BODY = {
    "access_token": "fake-access-token-xyz",
    "token_type": "Bearer",
    "expires_at": "2026-12-21T10:30:00Z",
    "refresh_token_expires_at": "2026-12-27T09:00:00Z",
    "app_key": "fake-app-key",
}


def _problem(status: int, code: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        json={"type": "about:blank", "title": code, "status": status, "code": code},
        headers={"content-type": "application/problem+json", **(headers or {})},
    )


@pytest.fixture
async def client():
    async with SchwabTokenServiceClient(BASE, KEY) as c:
        yield c


@respx.mock
async def test_fetch_access_token_ok(client):
    route = respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=TOKEN_BODY))
    token = await client.fetch_access_token()
    assert token.access_token == "fake-access-token-xyz"
    assert token.app_key == "fake-app-key"
    assert token.expires_at == datetime(2026, 12, 21, 10, 30, tzinfo=UTC)
    assert token.refresh_token_expires_at == datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    assert token.expires_at_raw == "2026-12-21T10:30:00Z"
    assert route.calls[0].request.headers["authorization"] == f"Bearer {KEY}"
    assert "fake-access-token-xyz" not in repr(token)


@respx.mock
async def test_app_id_is_a_constructor_parameter_and_path_segment():
    route = respx.get(f"{BASE}/v1/schwab/apps/market-data/access-token").mock(
        return_value=httpx.Response(200, json=TOKEN_BODY)
    )
    async with SchwabTokenServiceClient(BASE + "/", KEY, app_id="market-data") as c:
        await c.fetch_access_token()
    assert route.called


@pytest.mark.parametrize("suffix", ["", "/"])
@respx.mock
async def test_client_url_carries_the_app_id_and_is_not_doubled(suffix):
    app_base = f"{BASE}/v1/schwab/apps/market-data"
    token = respx.get(f"{app_base}/access-token").mock(
        return_value=httpx.Response(200, json=TOKEN_BODY)
    )
    refresh = respx.post(f"{app_base}/access-token/refresh").mock(
        return_value=httpx.Response(200, json=TOKEN_BODY)
    )
    status = respx.get(f"{app_base}/status").mock(
        return_value=httpx.Response(200, json={"state": "connected"})
    )
    # The app id in the URL wins over the app_id argument.
    async with SchwabTokenServiceClient(app_base + suffix, KEY, app_id="default") as c:
        assert c.app_id == "market-data"
        await c.fetch_access_token()
        await c.force_refresh("2026-12-21T10:30:00Z")
        await c.status()
    assert token.called and refresh.called and status.called


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/v1/schwab/apps/default/access-token",
        f"{BASE}/v1/schwab/apps",
        f"{BASE}/v1/schwab",
    ],
)
def test_client_rejects_endpoint_urls(url):
    with pytest.raises(ValueError, match="client URL"):
        SchwabTokenServiceClient(url, KEY)


@respx.mock
async def test_force_refresh_sends_rejected_expires_at(client):
    route = respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(200, json={**TOKEN_BODY, "expires_at": "2026-12-21T11:00:00Z"})
    )
    token = await client.force_refresh("2026-12-21T10:30:00Z")
    request = route.calls[0].request
    assert json.loads(request.content) == {"rejected_expires_at": "2026-12-21T10:30:00Z"}
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert token.expires_at == datetime(2026, 12, 21, 11, 0, tzinfo=UTC)


@respx.mock
async def test_force_refresh_accepts_token_and_datetime(client):
    route = respx.post(REFRESH_URL).mock(return_value=httpx.Response(200, json=TOKEN_BODY))
    previous = AccessToken(
        access_token="x",
        expires_at=datetime(2026, 12, 21, 10, 30, tzinfo=UTC),
        expires_at_raw="2026-12-21T10:30:00.000Z",
        app_key="k",
    )
    await client.force_refresh(previous)
    await client.force_refresh(datetime(2026, 12, 21, 10, 30, tzinfo=UTC))
    bodies = [json.loads(c.request.content)["rejected_expires_at"] for c in route.calls]
    assert bodies == ["2026-12-21T10:30:00.000Z", "2026-12-21T10:30:00Z"]


@respx.mock
async def test_status_ok(client):
    respx.get(STATUS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "state": "connected",
                "expires_at": "2026-12-21T10:30:00Z",
                "refresh_token_expires_at": "2026-12-27T09:00:00Z",
                "last_refresh_at": "2026-12-21T10:00:00Z",
            },
        )
    )
    status = await client.status()
    assert status.state == "connected"
    assert status.refresh_token_expires_at == datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    assert status.last_refresh_at == datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


@respx.mock
async def test_status_minimal_body(client):
    respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={"state": "not_configured"}))
    status = await client.status()
    assert status.state == "not_configured"
    assert status.expires_at is None


# --- error table: one test per row -----------------------------------------


@respx.mock
async def test_401_invalid_service_key(client):
    respx.get(TOKEN_URL).mock(return_value=_problem(401, "INVALID_SERVICE_KEY"))
    with pytest.raises(InvalidServiceKey) as exc:
        await client.fetch_access_token()
    assert not isinstance(exc.value, ServiceKeyDisabled)
    assert exc.value.status_code == 401
    assert exc.value.code == "INVALID_SERVICE_KEY"


@respx.mock
async def test_403_service_key_disabled(client):
    respx.get(TOKEN_URL).mock(return_value=_problem(403, "SERVICE_KEY_DISABLED"))
    with pytest.raises(ServiceKeyDisabled) as exc:
        await client.fetch_access_token()
    assert exc.value.code == "SERVICE_KEY_DISABLED"


@respx.mock
async def test_403_app_not_allowed_names_app(client):
    respx.get(TOKEN_URL).mock(return_value=_problem(403, "APP_NOT_ALLOWED"))
    with pytest.raises(AppNotAllowed) as exc:
        await client.fetch_access_token()
    assert exc.value.app_id == "default"
    assert "default" in str(exc.value)


@respx.mock
async def test_503_reauth_required(client):
    respx.get(TOKEN_URL).mock(return_value=_problem(503, "REAUTH_REQUIRED"))
    with pytest.raises(ReauthRequired) as exc:
        await client.fetch_access_token()
    assert not isinstance(exc.value, TokenServiceUnavailable)
    assert exc.value.status_code == 503


@respx.mock
async def test_503_upstream_unavailable_is_transient(client):
    respx.get(TOKEN_URL).mock(return_value=_problem(503, "UPSTREAM_UNAVAILABLE"))
    with pytest.raises(TokenServiceUnavailable) as exc:
        await client.fetch_access_token()
    assert not isinstance(exc.value, ReauthRequired)
    assert exc.value.code == "UPSTREAM_UNAVAILABLE"


@respx.mock
async def test_429_refresh_rate_limited_with_retry_after(client):
    respx.post(REFRESH_URL).mock(
        return_value=_problem(429, "REFRESH_RATE_LIMITED", headers={"Retry-After": "17"})
    )
    with pytest.raises(RefreshRateLimited) as exc:
        await client.force_refresh("2026-12-21T10:30:00Z")
    assert exc.value.retry_after == 17.0


@respx.mock
async def test_429_without_retry_after(client):
    respx.post(REFRESH_URL).mock(return_value=_problem(429, "REFRESH_RATE_LIMITED"))
    with pytest.raises(RefreshRateLimited) as exc:
        await client.force_refresh("2026-12-21T10:30:00Z")
    assert exc.value.retry_after is None


@respx.mock
async def test_other_5xx_is_transient(client):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(502, text="bad gateway"))
    with pytest.raises(TokenServiceUnavailable):
        await client.fetch_access_token()


@respx.mock
async def test_timeout_is_transient(client):
    respx.get(TOKEN_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(TokenServiceUnavailable):
        await client.fetch_access_token()


@respx.mock
async def test_connection_error_is_transient(client):
    respx.get(TOKEN_URL).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(TokenServiceUnavailable) as exc:
        await client.fetch_access_token()
    assert exc.value.status_code is None


@respx.mock
async def test_unknown_4xx_is_generic_error(client):
    respx.get(STATUS_URL).mock(return_value=httpx.Response(404, json={"code": "NOT_FOUND"}))
    with pytest.raises(TokenServiceError) as exc:
        await client.status()
    assert type(exc.value) is TokenServiceError


@respx.mock
async def test_redirect_is_not_followed(client):
    route = respx.get(TOKEN_URL).mock(
        return_value=httpx.Response(302, headers={"location": "https://elsewhere.test/"})
    )
    with pytest.raises(TokenServiceError):
        await client.fetch_access_token()
    assert route.call_count == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {**TOKEN_BODY, "access_token": ""},
        {**TOKEN_BODY, "app_key": None},
        {**TOKEN_BODY, "expires_at": "yesterday"},
        {k: v for k, v in TOKEN_BODY.items() if k != "expires_at"},
    ],
)
@respx.mock
async def test_malformed_token_body(client, body):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(InvalidTokenServiceResponse):
        await client.fetch_access_token()


@respx.mock
async def test_non_json_success_body(client):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(InvalidTokenServiceResponse):
        await client.fetch_access_token()


# --- redaction ---------------------------------------------------------------


def test_redact_headers():
    redacted = redact_headers({"Authorization": f"Bearer {KEY}", "Accept": "x"})
    assert redacted == {"Authorization": "[REDACTED]", "Accept": "x"}


def test_repr_hides_api_key(client):
    assert KEY not in repr(client)


@respx.mock
async def test_key_not_in_errors_or_logs(client, caplog):
    caplog.set_level(logging.DEBUG)
    respx.get(TOKEN_URL).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(TokenServiceUnavailable) as exc:
        await client.fetch_access_token()
    respx.get(TOKEN_URL).mock(return_value=_problem(401, "INVALID_SERVICE_KEY"))
    with pytest.raises(InvalidServiceKey) as exc2:
        await client.fetch_access_token()
    for err in (exc.value, exc2.value):
        assert KEY not in str(err)
        assert KEY not in repr(err)
        assert KEY not in repr(vars(err))
        assert err.__cause__ is None
    assert KEY not in caplog.text


@pytest.mark.parametrize("kwargs", [{"base_url": ""}, {"api_key": ""}, {"app_id": " "}])
def test_constructor_validates(kwargs):
    args = {"base_url": BASE, "api_key": KEY, "app_id": "default", **kwargs}
    with pytest.raises(ValueError):
        SchwabTokenServiceClient(**args)


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "abc"])
@respx.mock
async def test_retry_after_ignores_non_finite_values(client, raw):
    respx.post(REFRESH_URL).mock(
        return_value=_problem(429, "REFRESH_RATE_LIMITED", headers={"Retry-After": raw})
    )
    with pytest.raises(RefreshRateLimited) as exc:
        await client.force_refresh("2026-12-21T10:30:00Z")
    assert exc.value.retry_after is None


@respx.mock
async def test_503_encryption_unavailable_is_transient(client):
    respx.get(TOKEN_URL).mock(return_value=_problem(503, "ENCRYPTION_UNAVAILABLE"))
    with pytest.raises(TokenServiceUnavailable) as exc:
        await client.fetch_access_token()
    assert exc.value.code == "ENCRYPTION_UNAVAILABLE"
    assert not isinstance(exc.value, ReauthRequired)


@respx.mock
async def test_422_validation_error_is_a_plain_error_without_retry_class(client):
    respx.post(REFRESH_URL).mock(return_value=_problem(422, "VALIDATION_ERROR"))
    with pytest.raises(TokenServiceError) as exc:
        await client.force_refresh("not-a-date")
    assert type(exc.value) is TokenServiceError
    assert exc.value.code == "VALIDATION_ERROR"
