"""CORS allowlist resolution — single source of truth checks.

Guards the Phase-2.10 contract: ALLOWED_ORIGINS env overrides the built-in
list, production defaults contain no localhost origins, and localhost is only
added when ENVIRONMENT/APP_ENV marks a dev environment.
"""
import pytest

from bill_service.config import (
    LOCAL_DEV_CORS_ORIGINS,
    PRODUCTION_CORS_ORIGINS,
    Settings,
)

_ENV_VARS = ("ALLOWED_ORIGINS", "CORS_ORIGINS", "ENVIRONMENT", "APP_ENV", "DEBUG")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _settings() -> Settings:
    return Settings(_env_file=None)


def test_default_is_production_origins_only():
    origins = _settings().resolved_cors_origins()
    assert origins == PRODUCTION_CORS_ORIGINS
    assert not any(o.startswith("http://localhost") for o in origins)


def test_allowed_origins_env_overrides_defaults(monkeypatch):
    monkeypatch.setenv(
        "ALLOWED_ORIGINS", "https://example.com, https://two.example.com ,*"
    )
    assert _settings().resolved_cors_origins() == [
        "https://example.com",
        "https://two.example.com",
    ]


def test_cors_origins_json_env_is_accepted(monkeypatch):
    # pydantic-settings parses complex env values as JSON; ALLOWED_ORIGINS is
    # the CSV-friendly override read directly by resolved_cors_origins().
    monkeypatch.setenv(
        "CORS_ORIGINS", '["https://a.example.com","https://b.example.com"]'
    )
    assert _settings().resolved_cors_origins() == [
        "https://a.example.com",
        "https://b.example.com",
    ]


def test_dev_environment_adds_localhost(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "development")
    origins = _settings().resolved_cors_origins()
    for origin in LOCAL_DEV_CORS_ORIGINS:
        assert origin in origins
    assert "https://system-lovelaundry-lk.vercel.app" in origins


def test_production_environment_excludes_localhost(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    origins = _settings().resolved_cors_origins()
    assert not any(o in LOCAL_DEV_CORS_ORIGINS for o in origins)
