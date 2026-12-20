import pytest

from app import config
from app.config import Settings


def _base_overrides() -> dict[str, str | bool]:
    return {
        "APP_ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    }


def test_prod_rejects_admin_auth_disabled() -> None:
    with pytest.raises(ValueError, match="ADMIN_AUTH_ENABLED=false"):
        Settings(
            **_base_overrides(),
            APP_ENV="prod",
            ADMIN_AUTH_ENABLED=False,
        )


def test_prod_rejects_missing_oidc_when_auth_enabled() -> None:
    with pytest.raises(ValueError, match="ADMIN_OIDC_ISSUER and ADMIN_OIDC_CLIENT_ID"):
        Settings(
            **_base_overrides(),
            APP_ENV="prod",
            ADMIN_AUTH_ENABLED=True,
            ADMIN_OIDC_ISSUER="",
            ADMIN_OIDC_CLIENT_ID="",
        )


def test_prod_allows_auth_enabled_with_oidc() -> None:
    settings = Settings(
        **_base_overrides(),
        APP_ENV="prod",
        ADMIN_AUTH_ENABLED=True,
        ADMIN_OIDC_ISSUER="https://auth.example",
        ADMIN_OIDC_CLIENT_ID="mdh-admin",
    )

    assert settings.APP_ENV == "prod"
    assert settings.ADMIN_AUTH_ENABLED is True


def test_dev_allows_admin_auth_disabled() -> None:
    settings = Settings(
        **_base_overrides(),
        APP_ENV="dev",
        ADMIN_AUTH_ENABLED=False,
    )

    assert settings.APP_ENV == "dev"
    assert settings.ADMIN_AUTH_ENABLED is False


@pytest.mark.parametrize(
    "version,expected",
    [("1.2.3", "1.2.3"), (123, "0.0.0"), (None, "0.0.0")],
)
def test_app_version_requires_string(monkeypatch, version, expected):
    monkeypatch.setattr(
        config.tomllib, "load", lambda file: {"project": {"version": version}}
    )

    assert config._get_app_version() == expected


def test_history_store_settings_defaults_and_validation():
    from pydantic import ValidationError

    from app.config import Settings

    default = Settings(_env_file=None, DATABASE_URL="  ")
    assert default.DATABASE_URL == ""
    assert default.HISTORY_STORE_RESYNC_SECONDS == 300
    assert default.HISTORY_STORE_OVERLAP_BARS == 5
    assert default.HISTORY_STORE_MIGRATE_ON_STARTUP is True
    for bad in ({"HISTORY_STORE_OVERLAP_BARS": 1}, {"HISTORY_STORE_OVERLAP_BARS": 31},
                {"HISTORY_STORE_RESYNC_SECONDS": -1}):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **bad)


def test_token_service_defaults_keep_local_mode() -> None:
    s = Settings(**_base_overrides())
    assert s.SCHWAB_TOKEN_SOURCE == "local"
    assert s.SCHWAB_TOKEN_SERVICE_URL == ""
    assert s.SCHWAB_TOKEN_SERVICE_APP_ID == "default"
    assert s.SCHWAB_TOKEN_SERVICE_API_KEY is None
    assert s.SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS == 5
    assert s.SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS == 120
    assert s.SCHWAB_TOKEN_SERVICE_PROBE_SECONDS == 60


@pytest.mark.parametrize("margin", [300, 301, -1])
def test_token_refresh_margin_must_stay_below_guaranteed_lifetime(margin: int) -> None:
    with pytest.raises(ValueError):
        Settings(**_base_overrides(), SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS=margin)


def test_token_refresh_margin_below_300_accepted() -> None:
    assert (
        Settings(
            **_base_overrides(), SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS=299
        ).SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS
        == 299
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://tokens.example.com",
        "https://tokens.example.com/",
        "http://token-service.ns.svc",
        "http://token-service.ns.svc.cluster.local:8080",
    ],
)
def test_token_service_url_accepted(url: str) -> None:
    s = Settings(**_base_overrides(), SCHWAB_TOKEN_SERVICE_URL=url)
    assert s.SCHWAB_TOKEN_SERVICE_URL == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "http://tokens.example.com",
        "ftp://tokens.example.com",
        "tokens.example.com",
        "https://user:pw@tokens.example.com",
        "http://evil.svc.example.com",
    ],
)
def test_token_service_url_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        Settings(**_base_overrides(), SCHWAB_TOKEN_SERVICE_URL=url)


def test_token_source_rejects_unknown_value() -> None:
    with pytest.raises(ValueError):
        Settings(**_base_overrides(), SCHWAB_TOKEN_SOURCE="both")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://tokens.example.com", ("https://tokens.example.com", None)),
        ("https://tokens.example.com/", ("https://tokens.example.com", None)),
        (
            "https://tokens.example.com/v1/schwab/apps/default",
            ("https://tokens.example.com", "default"),
        ),
        (
            " https://tokens.example.com/v1/schwab/apps/market-data-2/ ",
            ("https://tokens.example.com", "market-data-2"),
        ),
        (
            "https://example.com/tokens/v1/schwab/apps/mdh",
            ("https://example.com/tokens", "mdh"),
        ),
        (
            "http://token-service.ns.svc.cluster.local:8080/v1/schwab/apps/a1",
            ("http://token-service.ns.svc.cluster.local:8080", "a1"),
        ),
    ],
)
def test_split_token_service_url(url: str, expected: tuple[str, str | None]) -> None:
    assert config.split_token_service_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://tokens.example.com/v1/schwab",
        "https://tokens.example.com/v1/schwab/",
        "https://tokens.example.com/v1/schwab/apps",
        "https://tokens.example.com/v1/schwab/apps/",
        "https://tokens.example.com/v1/schwab/apps/default/access-token",
        "https://tokens.example.com/v1/schwab/apps/default/access-token/refresh",
        "https://tokens.example.com/v1/schwab/apps/default/status",
        "https://tokens.example.com/v1/schwab/apps/Default",
        "https://tokens.example.com/v1/schwab/apps/-default",
        "https://tokens.example.com/v1/schwab/apps/my_app",
        "https://tokens.example.com/v1/schwab/apps/" + "a" * 64,
        "https://tokens.example.com/v1/schwabx",
        "https://tokens.example.com/v1/schwab/other/default",
        "http://tokens.example.com/v1/schwab/apps/default",
        "https://tokens.example.com/v1/schwab/apps/default?x=1",
    ],
)
def test_split_token_service_url_rejects(url: str) -> None:
    with pytest.raises(ValueError):
        config.split_token_service_url(url)


def test_token_service_url_endpoint_rejected_with_hint() -> None:
    with pytest.raises(ValueError, match=r"/v1/schwab/apps/<app_id>"):
        Settings(
            **_base_overrides(),
            SCHWAB_TOKEN_SERVICE_URL="https://tokens.example.com/v1/schwab/apps/default/access-token",
        )


def test_token_service_client_url_accepted_by_settings() -> None:
    url = "https://tokens.example.com/v1/schwab/apps/market-data/"
    s = Settings(**_base_overrides(), SCHWAB_TOKEN_SERVICE_URL=url)
    assert s.SCHWAB_TOKEN_SERVICE_URL == url.rstrip("/")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://tokens.example.com", ("https://tokens.example.com", "fallback")),
        (
            "https://tokens.example.com/v1/schwab/apps/from-url",
            ("https://tokens.example.com", "from-url"),
        ),
    ],
)
def test_resolve_token_service_target_url_app_id_wins(
    url: str, expected: tuple[str, str]
) -> None:
    assert config.resolve_token_service_target(url, "fallback") == expected
