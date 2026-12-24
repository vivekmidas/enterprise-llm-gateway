"""Focused unit tests for Argon2id password hashing policy (backend/app/core/security/hash.py)."""

from argon2 import PasswordHasher

from app.core.security.hash import argon2_ph, get_password_hash, verify_password


def test_argon2_meets_owasp_minimum_and_repo_default() -> None:
    assert argon2_ph.memory_cost >= 19456
    assert argon2_ph.memory_cost == 65536
    assert argon2_ph.time_cost >= 2
    assert argon2_ph.parallelism >= 1


def test_hash_and_verify_roundtrip() -> None:
    hashed = get_password_hash("StrongPass!12345")
    assert "$argon2id$" in hashed
    assert "m=65536" in hashed
    assert verify_password("StrongPass!12345", hashed) is True
    assert verify_password("WrongPass!12345", hashed) is False
    assert verify_password("StrongPass!12345", "not-a-valid-hash") is False


def test_legacy_low_memory_hash_still_verifies_and_flags_rehash() -> None:
    legacy_ph = PasswordHasher(time_cost=2, memory_cost=1024, parallelism=8, hash_len=32, salt_len=16)
    legacy_hash = legacy_ph.hash("LegacyPass!123")
    assert verify_password("LegacyPass!123", legacy_hash) is True
    assert argon2_ph.check_needs_rehash(legacy_hash) is True
