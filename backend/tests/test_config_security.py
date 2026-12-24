"""Focused unit tests for JWT TTL and SECRET_KEY security invariants."""

import pytest

from app.core.config import Settings


def test_default_access_token_ttl_is_short_lived() -> None:
    s = Settings(_env_file=None)
    assert s.ACCESS_TOKEN_EXPIRE_MINUTES <= 15


def test_production_rejects_default_secret_key() -> None:
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(_env_file=None, ENVIRONMENT="production")


def test_production_rejects_short_secret_key() -> None:
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(_env_file=None, ENVIRONMENT="production", SECRET_KEY="too-short-key")


def test_production_accepts_strong_secret_key() -> None:
    s = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        SECRET_KEY="a" * 32,
    )
    assert s.ENVIRONMENT == "production"
    assert s.ACCESS_TOKEN_EXPIRE_MINUTES == 15
