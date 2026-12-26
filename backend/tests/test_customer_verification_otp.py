"""
Tests for minimal PII-free Email OTP Verification (`customer_verification.py`):
- Generic response on issue (enumeration protection)
- No plaintext email/mobile/OTP stored in Redis (HMAC hashes only)
- Single-use verification, attempt cap lockout, and cross-tenant isolation
- API negative cases: 401 unauthenticated, 422 extra="forbid"
- End-to-end handoff: `get_verified_end_user` resolves server-verified opaque ID
"""

from __future__ import annotations

from typing import Dict, Optional

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.studio import customer_verification as cv
from app.core.security.jwt import create_access_token
from app.main import app


class _FakeRedis:
    """Minimal async in-memory Redis stub for deterministic OTP tests."""

    def __init__(self) -> None:
        self.store: Dict[str, str] = {}
        self.ttls: Dict[str, Optional[int]] = {}

    async def set(self, key: str, value: str, ex: Optional[int] = None) -> None:
        self.store[key] = value
        self.ttls[key] = ex

    async def get(self, key: str) -> Optional[str]:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)
        self.ttls.pop(key, None)


@pytest.mark.asyncio
async def test_otp_issue_verify_pii_free_and_single_use():
    fake_redis = _FakeRedis()
    delivered = {}

    async def _fake_deliver(*, recipient_email: str, otp_code: str, dry_run: bool = True) -> str:
        delivered["to"] = recipient_email
        delivered["code"] = otp_code
        delivered["dry_run"] = dry_run
        return "dry_run"

    issue_resp = await cv.issue_customer_otp(
        tenant_id="tenant-a",
        payload=cv.IssueOtpRequest(
            session_id="sess_otp_1",
            identifier="Patient.Alice@Example.com",
            dry_run=True,
        ),
        redis_client=fake_redis,
        deliver_fn=_fake_deliver,
    )
    assert issue_resp.message == cv.GENERIC_ISSUE_MESSAGE
    assert issue_resp.delivery_mode == "dry_run"
    assert delivered["to"] == "Patient.Alice@Example.com"
    assert len(delivered["code"]) == 6

    # Security invariant: Redis holds NO plaintext email and NO plaintext OTP code.
    serialized_all = " ".join(fake_redis.store.values()).lower()
    assert "patient.alice@example.com" not in serialized_all
    assert delivered["code"] not in serialized_all

    # Cross-tenant isolation: tenant-b cannot verify tenant-a's OTP.
    with pytest.raises(Exception) as exc_cross:
        await cv.verify_customer_otp(
            tenant_id="tenant-b",
            payload=cv.VerifyOtpRequest(session_id="sess_otp_1", code=delivered["code"]),
            redis_client=fake_redis,
        )
    assert getattr(exc_cross.value, "status_code", None) == 401

    # Valid verify under tenant-a succeeds and mints opaque end_user_id.
    ver = await cv.verify_customer_otp(
        tenant_id="tenant-a",
        payload=cv.VerifyOtpRequest(session_id="sess_otp_1", code=delivered["code"]),
        redis_client=fake_redis,
    )
    assert ver.verified is True
    assert ver.tenant_id == "tenant-a"
    assert ver.end_user_id.startswith("ext_")
    assert "alice" not in ver.end_user_id.lower()

    # Single-use: replaying the same OTP code fails with 401.
    with pytest.raises(Exception) as exc_replay:
        await cv.verify_customer_otp(
            tenant_id="tenant-a",
            payload=cv.VerifyOtpRequest(session_id="sess_otp_1", code=delivered["code"]),
            redis_client=fake_redis,
        )
    assert getattr(exc_replay.value, "status_code", None) == 401

    # Server-verified lookup works only for the matching tenant.
    assert await cv.get_verified_end_user("tenant-a", "sess_otp_1", redis_client=fake_redis) == ver.end_user_id
    assert await cv.get_verified_end_user("tenant-b", "sess_otp_1", redis_client=fake_redis) is None


@pytest.mark.asyncio
async def test_otp_attempt_cap_locks_out():
    fake_redis = _FakeRedis()

    async def _noop_deliver(**_kwargs) -> str:
        return "dry_run"

    await cv.issue_customer_otp(
        tenant_id="tenant-a",
        payload=cv.IssueOtpRequest(session_id="sess_lock", identifier="user@example.com"),
        redis_client=fake_redis,
        deliver_fn=_noop_deliver,
    )

    for _ in range(cv.OTP_MAX_ATTEMPTS - 1):
        with pytest.raises(Exception) as exc:
            await cv.verify_customer_otp(
                tenant_id="tenant-a",
                payload=cv.VerifyOtpRequest(session_id="sess_lock", code="000000"),
                redis_client=fake_redis,
            )
        assert getattr(exc.value, "status_code", None) == 401

    with pytest.raises(Exception) as exc_lock:
        await cv.verify_customer_otp(
            tenant_id="tenant-a",
            payload=cv.VerifyOtpRequest(session_id="sess_lock", code="000000"),
            redis_client=fake_redis,
        )
    assert getattr(exc_lock.value, "status_code", None) == 429
    # Key deleted on lockout
    assert fake_redis.store == {}


@pytest.mark.asyncio
async def test_otp_endpoints_auth_and_validation(monkeypatch):
    from app.api.auth.dependencies import get_current_user
    from app.core.types.users import User

    fake_redis = _FakeRedis()
    monkeypatch.setattr(cv, "_get_redis", lambda: fake_redis)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 401 unauthenticated
        assert (
            await client.post(
                "/api/studio/verification/otp/issue",
                json={"session_id": "sess_api_1", "identifier": "a@example.com"},
            )
        ).status_code == 401

        fake_user = User(
            id="u-1",
            name="Agent A",
            email="agent@a.test",
            role="tenant_admin",
            customer_id="cust-a",
        )
        tok = create_access_token(
            {"sub": "agent@a.test", "user_id": "u-1", "role": "tenant_admin", "customer_id": "cust-a"}
        )
        headers = {"Authorization": f"Bearer {tok}"}
        app.dependency_overrides[get_current_user] = lambda: fake_user
        try:
            # 422 extra="forbid"
            assert (
                await client.post(
                    "/api/studio/verification/otp/issue",
                    headers=headers,
                    json={"session_id": "sess_api_1", "identifier": "a@example.com", "bogus": True},
                )
            ).status_code == 422

            # 200 issue in dry_run mode (uses real EmailNotificationNode dry_run path)
            r_issue = await client.post(
                "/api/studio/verification/otp/issue",
                headers=headers,
                json={"session_id": "sess_api_1", "identifier": "a@example.com", "dry_run": True},
            )
            assert r_issue.status_code == 200, r_issue.text
            assert r_issue.json()["message"] == cv.GENERIC_ISSUE_MESSAGE
            assert r_issue.json()["delivery_mode"] == "dry_run"
        finally:
            app.dependency_overrides.pop(get_current_user, None)
