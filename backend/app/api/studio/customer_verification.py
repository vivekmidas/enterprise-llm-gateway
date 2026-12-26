"""
Minimal PII-free Email OTP Verification for External End-Users.

Design invariants:
- Data isolation: OTP records and verified sessions are strictly keyed by `(tenant_id, session_id)`.
- Account enumeration protection: `issue` always returns the same generic response regardless
  of whether the identifier matched an account.
- PII hygiene: Plaintext email/mobile and OTP codes are NEVER stored in Redis, logs, or responses.
  Only HMAC-SHA256 digests (`lookup_hash`, `otp_hash`) are kept.
- OTP hygiene: CSPRNG 6-digit code, 5-minute TTL, single-use deletion on success, max 5 attempts,
  constant-time comparison (`hmac.compare_digest`).
- Session lifecycle: No re-verification complexity — if a verified session expires or drops,
  the user simply starts a new session.
- Delivery: Uses `EmailNotificationNode` (defaults to `dry_run=True` for local/demo safety).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.auth.dependencies import get_current_user
from app.core.config import get_redis_client, get_settings
from app.core.types.common import NodeInput
from app.core.types.users import User
from app.nodes.built_in.notifications.email_notification_node import EmailNotificationNode

OTP_TTL_SECONDS = 300
OTP_MAX_ATTEMPTS = 5
VERIFIED_SESSION_TTL_SECONDS = 1800
GENERIC_ISSUE_MESSAGE = (
    "If an account matches those details, a verification code has been sent."
)

router = APIRouter(
    prefix="/api/studio/verification",
    tags=["Customer Verification"],
)


# ---------------------------------------------------------------------------
# DTOs (strict extra="forbid")
# ---------------------------------------------------------------------------

class IssueOtpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(..., min_length=4, max_length=128)
    identifier: str = Field(
        ...,
        min_length=3,
        max_length=255,
        description="Email address or mobile number (hashed immediately, never persisted in plaintext).",
    )
    end_user_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional opaque tenant-internal end-user ID resolved by the caller's lookup step.",
    )
    dry_run: bool = Field(
        default=True,
        description="When true, validates and formats the OTP email via EmailNotificationNode without SMTP.",
    )


class IssueOtpResponse(BaseModel):
    status: str = "SENT_IF_MATCHED"
    message: str = GENERIC_ISSUE_MESSAGE
    session_id: str
    expires_in_seconds: int = OTP_TTL_SECONDS
    delivery_mode: str = "dry_run"


class VerifyOtpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(..., min_length=4, max_length=128)
    code: str = Field(..., min_length=4, max_length=12)


class VerifyOtpResponse(BaseModel):
    verified: bool
    session_id: str
    tenant_id: str
    end_user_id: str
    expires_at: str


# ---------------------------------------------------------------------------
# Crypto & Redis key helpers
# ---------------------------------------------------------------------------

def _secret_bytes() -> bytes:
    return get_settings().SECRET_KEY.encode("utf-8")


def _hmac_hex(message: str) -> str:
    return hmac.new(_secret_bytes(), message.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_identifier(tenant_id: str, identifier: str) -> str:
    normalized = identifier.strip().lower()
    return _hmac_hex(f"id:{tenant_id}:{normalized}")


def hash_otp(tenant_id: str, session_id: str, code: str) -> str:
    return _hmac_hex(f"otp:{tenant_id}:{session_id}:{code.strip()}")


def _otp_redis_key(tenant_id: str, session_id: str) -> str:
    return f"cust_otp:{tenant_id}:{session_id}"


def _verified_redis_key(tenant_id: str, session_id: str) -> str:
    return f"cust_verified:{tenant_id}:{session_id}"


def _generate_otp_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _get_redis() -> Any:
    return get_redis_client()


def _resolve_tenant_id(current_user: User) -> str:
    tenant_id = getattr(current_user, "customer_id", None)
    if not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context is required for customer verification.",
        )
    return str(tenant_id)


# ---------------------------------------------------------------------------
# Email delivery (zero PII / zero ticket data)
# ---------------------------------------------------------------------------

async def _deliver_otp_email(
    recipient_email: str,
    otp_code: str,
    dry_run: bool = True,
) -> str:
    """Send OTP using the existing EmailNotificationNode with no PII or ticket details."""
    node = EmailNotificationNode(
        name="customer_otp_email",
        config={
            "user_properties": {"dry_run": dry_run, "is_html": False},
            "system_properties": {},
        },
    )
    await node.init()
    out = await node.execute(
        NodeInput(
            trace_id=f"otp_{secrets.token_hex(6)}",
            data=json.dumps(
                {
                    "to": [recipient_email],
                    "subject": "Your verification code",
                    "body": (
                        f"Your one-time verification code is: {otp_code}\n\n"
                        f"This code expires in {OTP_TTL_SECONDS // 60} minutes. "
                        "If you did not request it, you can safely ignore this message."
                    ),
                }
            ),
            context={},
        )
    )
    raw_out = out.data
    if isinstance(raw_out, str):
        try:
            raw_out = json.loads(raw_out)
        except Exception:
            raw_out = {}
    data = raw_out if isinstance(raw_out, dict) else {}
    return str(data.get("mode") or ("dry_run" if dry_run else "smtp"))


# ---------------------------------------------------------------------------
# Core service functions
# ---------------------------------------------------------------------------

async def issue_customer_otp(
    *,
    tenant_id: str,
    payload: IssueOtpRequest,
    redis_client: Optional[Any] = None,
    deliver_fn: Optional[Callable[..., Any]] = None,
) -> IssueOtpResponse:
    """
    Generate and store a hashed OTP bound to `(tenant_id, session_id)`.
    Always returns `GENERIC_ISSUE_MESSAGE` to prevent account enumeration.
    """
    r = redis_client if redis_client is not None else _get_redis()
    sender = deliver_fn if deliver_fn is not None else _deliver_otp_email

    lookup_hash = hash_identifier(tenant_id, payload.identifier)
    # Opaque end_user_id defaults to a tenant-scoped deterministic hash when not supplied
    # so no raw PII (email/mobile) ever becomes the user_id in downstream ticket tools.
    opaque_end_user_id = (
        payload.end_user_id.strip()
        if payload.end_user_id
        else f"ext_{lookup_hash[:16]}"
    )

    code = _generate_otp_code()
    record = {
        "otp_hash": hash_otp(tenant_id, payload.session_id, code),
        "lookup_hash": lookup_hash,
        "end_user_id": opaque_end_user_id,
        "attempts": 0,
    }
    try:
        await r.set(
            _otp_redis_key(tenant_id, payload.session_id),
            json.dumps(record),
            ex=OTP_TTL_SECONDS,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification store is currently unavailable.",
        ) from exc

    delivery_mode = "dry_run" if payload.dry_run else "smtp"
    if "@" in payload.identifier:
        delivery_mode = await sender(
            recipient_email=payload.identifier.strip(),
            otp_code=code,
            dry_run=payload.dry_run,
        )

    return IssueOtpResponse(
        session_id=payload.session_id,
        expires_in_seconds=OTP_TTL_SECONDS,
        delivery_mode=delivery_mode,
    )


async def verify_customer_otp(
    *,
    tenant_id: str,
    payload: VerifyOtpRequest,
    redis_client: Optional[Any] = None,
) -> VerifyOtpResponse:
    """
    Verify OTP in constant time, enforce attempt cap and single-use deletion,
    and mint a short-lived server-verified session record in Redis.
    """
    r = redis_client if redis_client is not None else _get_redis()
    otp_key = _otp_redis_key(tenant_id, payload.session_id)

    try:
        raw = await r.get(otp_key)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification store is currently unavailable.",
        ) from exc

    if not raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired verification code.",
        )

    record = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    attempts = int(record.get("attempts", 0))
    if attempts >= OTP_MAX_ATTEMPTS:
        await r.delete(otp_key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Please start a new session.",
        )

    expected_hash = str(record.get("otp_hash") or "")
    candidate_hash = hash_otp(tenant_id, payload.session_id, payload.code)
    if not hmac.compare_digest(expected_hash, candidate_hash):
        attempts += 1
        if attempts >= OTP_MAX_ATTEMPTS:
            await r.delete(otp_key)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed attempts. Please start a new session.",
            )
        record["attempts"] = attempts
        await r.set(otp_key, json.dumps(record), ex=OTP_TTL_SECONDS)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired verification code.",
        )

    # Single-use: delete OTP record immediately on success.
    await r.delete(otp_key)

    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(seconds=VERIFIED_SESSION_TTL_SECONDS)).isoformat()
    end_user_id = str(record["end_user_id"])
    verified_payload: Dict[str, str] = {
        "tenant_id": tenant_id,
        "end_user_id": end_user_id,
        "verified_at": now.isoformat(),
        "expires_at": expires_at,
    }
    await r.set(
        _verified_redis_key(tenant_id, payload.session_id),
        json.dumps(verified_payload),
        ex=VERIFIED_SESSION_TTL_SECONDS,
    )

    return VerifyOtpResponse(
        verified=True,
        session_id=payload.session_id,
        tenant_id=tenant_id,
        end_user_id=end_user_id,
        expires_at=expires_at,
    )


async def get_verified_end_user(
    tenant_id: str,
    session_id: Optional[str],
    redis_client: Optional[Any] = None,
) -> Optional[str]:
    """
    Return the server-verified `end_user_id` for `(tenant_id, session_id)`,
    or `None` if unverified, expired, or Redis is unavailable (fail closed).
    """
    if not session_id:
        return None
    try:
        r = redis_client if redis_client is not None else _get_redis()
        raw = await r.get(_verified_redis_key(tenant_id, session_id))
    except Exception:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    except Exception:
        return None
    if data.get("tenant_id") != tenant_id:
        return None
    end_user_id = data.get("end_user_id")
    return str(end_user_id) if end_user_id else None


# ---------------------------------------------------------------------------
# FastAPI Routes
# ---------------------------------------------------------------------------

@router.post("/otp/issue", response_model=IssueOtpResponse)
async def issue_otp_endpoint(
    body: IssueOtpRequest,
    current_user: User = Depends(get_current_user),
):
    tenant_id = _resolve_tenant_id(current_user)
    return await issue_customer_otp(tenant_id=tenant_id, payload=body)


@router.post("/otp/verify", response_model=VerifyOtpResponse)
async def verify_otp_endpoint(
    body: VerifyOtpRequest,
    current_user: User = Depends(get_current_user),
):
    tenant_id = _resolve_tenant_id(current_user)
    return await verify_customer_otp(tenant_id=tenant_id, payload=body)
