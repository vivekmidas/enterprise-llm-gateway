"""
External MCP OAuth 2.0 Service (EPIC-MCP-001 / STORY-MCP-007 / Issue #16).

Supports:
- Multiple tenant-scoped named OAuth 2.0 app configs (`mcp_oauth_apps`), so the
  same tenant can use different client_id / client_secret pairs side by side.
- Optional provider URL presets (google, microsoft, github, custom) — NO
  platform-level client_id/client_secret required.
- Browser consent (authorization_code + optional PKCE S256) with one-time
  CSRF state nonce (Redis when available, process-local fallback).
- Encrypted access/refresh token storage per (server_id, customer_id).
- Proactive token refresh with per-(server, tenant) locking; marks
  `needs_reauth` and fails closed when expired/revoked or no refresh token.
- Rotating client_secret (same client_id) preserves tokens; changing client_id
  or switching oauth_app_id purges tokens and marks `needs_reauth`.
- Disconnect calls optional RFC 7009 revocation_url best-effort, purges tokens
  immediately, keeps named OAuth app intact, and writes masked audit entries.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.mcp_http_client import _resolve_and_pin_url, scrub_secret
from app.api.studio.mcp_servers_service import (
    _actor_role,
    _is_dev_mode,
    _is_sys_admin,
    _now_iso,
    _require_admin,
    _resolve_tenant_id,
    _write_audit,
    decrypt_secret,
    encrypt_secret,
)
from app.core.config import get_settings
from app.core.types.users import User
from app.db.migrations import DEFAULT_OAUTH_PROVIDER_PRESETS, seed_oauth_provider_presets
from app.models.db_models import (
    McpOAuthAppDB,
    McpOAuthConnectionDB,
    McpServerDB,
    McpServerTenantOverrideDB,
    OAuthProviderPresetDB,
)

# Free-form validated preset slug (DB-backed via oauth_provider_presets)
McpOAuthPreset = str
PRESET_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

OAUTH_STATE_TTL_SECONDS = 600  # 10 minutes
REFRESH_LEEWAY_SECONDS = 60
OAUTH_HTTP_TIMEOUT_S = 15.0

# Process-local fallback CSRF state store (used when Redis is unavailable).
_LOCAL_STATE_STORE: Dict[str, Dict[str, Any]] = {}
# Per-(server_id, customer_id, user_id) locks prevent concurrent token refresh races.
_REFRESH_LOCKS: Dict[Tuple[str, str, str], asyncio.Lock] = {}

# Backwards-compatible alias pointing to the single-source-of-truth seed list in migrations.py.
OAUTH_PROVIDER_PRESETS: List[Dict[str, Any]] = DEFAULT_OAUTH_PROVIDER_PRESETS


# ==============================================================================
# Pydantic v2 DTOs
# ==============================================================================

class McpOAuthPresetSummary(BaseModel):
    id: Optional[str] = None
    key: str
    label: str
    auth_url: str = ""
    token_url: str = ""
    revocation_url: str = ""
    default_scopes: str = ""
    use_pkce: bool = True
    hint: Optional[str] = None
    allowed_hosts: List[str] = Field(default_factory=list)
    is_enabled: bool = True
    sort_order: int = 100
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class McpOAuthPresetCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=64)
    label: str = Field(..., min_length=1, max_length=255)
    auth_url: str = Field(default="", max_length=1024)
    token_url: str = Field(default="", max_length=1024)
    revocation_url: str = Field(default="", max_length=1024)
    default_scopes: str = Field(default="", max_length=4096)
    use_pkce: bool = True
    hint: Optional[str] = Field(default=None, max_length=1000)
    allowed_hosts: List[str] = Field(default_factory=list)
    is_enabled: bool = True
    sort_order: int = Field(default=100, ge=0, le=9999)


class McpOAuthPresetUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: Optional[str] = Field(default=None, min_length=1, max_length=255)
    auth_url: Optional[str] = Field(default=None, max_length=1024)
    token_url: Optional[str] = Field(default=None, max_length=1024)
    revocation_url: Optional[str] = Field(default=None, max_length=1024)
    default_scopes: Optional[str] = Field(default=None, max_length=4096)
    use_pkce: Optional[bool] = None
    hint: Optional[str] = Field(default=None, max_length=1000)
    allowed_hosts: Optional[List[str]] = None
    is_enabled: Optional[bool] = None
    sort_order: Optional[int] = Field(default=None, ge=0, le=9999)


class McpOAuthPresetSeedResponse(BaseModel):
    seeded: int
    total: int


class McpOAuthAppCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)
    name: str = Field(..., min_length=1, max_length=255)
    provider_preset: McpOAuthPreset = "custom"
    auth_url: str = Field(..., min_length=1, max_length=1024)
    token_url: str = Field(..., min_length=1, max_length=1024)
    revocation_url: Optional[str] = Field(default=None, max_length=1024)
    scopes: Optional[str] = Field(default=None, max_length=4096)
    use_pkce: bool = True
    client_id: str = Field(..., min_length=1, max_length=2048)
    client_secret: Optional[str] = Field(default=None, max_length=4096)
    issuer: Optional[str] = Field(default=None, max_length=1024)
    audience: Optional[str] = Field(default=None, max_length=512)
    jwks_url: Optional[str] = Field(default=None, max_length=1024)
    introspection_url: Optional[str] = Field(default=None, max_length=1024)


class McpOAuthAppUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    provider_preset: Optional[McpOAuthPreset] = None
    auth_url: Optional[str] = Field(default=None, min_length=1, max_length=1024)
    token_url: Optional[str] = Field(default=None, min_length=1, max_length=1024)
    revocation_url: Optional[str] = Field(default=None, max_length=1024)
    scopes: Optional[str] = Field(default=None, max_length=4096)
    use_pkce: Optional[bool] = None
    # Replace-only: omitted/blank preserves existing encrypted value
    client_id: Optional[str] = Field(default=None, max_length=2048)
    client_secret: Optional[str] = Field(default=None, max_length=4096)
    issuer: Optional[str] = Field(default=None, max_length=1024)
    audience: Optional[str] = Field(default=None, max_length=512)
    jwks_url: Optional[str] = Field(default=None, max_length=1024)
    introspection_url: Optional[str] = Field(default=None, max_length=1024)


class McpOAuthAppSummary(BaseModel):
    id: str
    customer_id: str
    name: str
    provider_preset: McpOAuthPreset
    auth_url: str
    token_url: str
    revocation_url: Optional[str] = None
    scopes: Optional[str] = None
    use_pkce: bool = True
    client_id_hint: str
    has_client_secret: bool
    issuer: Optional[str] = None
    audience: Optional[str] = None
    jwks_url: Optional[str] = None
    introspection_url: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class McpOAuthTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auth_url: str = Field(..., min_length=1, max_length=1024)
    token_url: str = Field(..., min_length=1, max_length=1024)
    issuer: Optional[str] = Field(default=None, max_length=1024)
    jwks_url: Optional[str] = Field(default=None, max_length=1024)
    introspection_url: Optional[str] = Field(default=None, max_length=1024)
    provider_preset: McpOAuthPreset = "custom"


class McpOAuthTestResponse(BaseModel):
    ok: bool
    message: str
    discovery_url: Optional[str] = None
    discovered_issuer: Optional[str] = None
    discovered_jwks_url: Optional[str] = None
    scopes_supported: List[str] = Field(default_factory=list)


class McpOAuthAppListResponse(BaseModel):
    items: List[McpOAuthAppSummary] = Field(default_factory=list)
    total: int = 0


class McpOAuthAuthorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)
    oauth_app_id: Optional[str] = Field(default=None, max_length=36)
    reason: Optional[str] = Field(default=None, max_length=500)


class McpOAuthAuthorizeResponse(BaseModel):
    authorize_url: str
    redirect_uri: str
    state_ttl_seconds: int = OAUTH_STATE_TTL_SECONDS


class McpOAuthDisconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)
    reason: Optional[str] = Field(default=None, max_length=500)


class McpOAuthConnectionStatusResponse(BaseModel):
    server_id: str
    customer_id: str
    user_id: Optional[str] = None
    connected_email: Optional[str] = None
    oauth_app_id: Optional[str] = None
    status: Literal["connected", "needs_reauth", "disconnected"]
    expires_at: Optional[str] = None
    last_refreshed_at: Optional[str] = None
    has_refresh_token: bool = False
    revoked_upstream: bool = False
    last_error: Optional[str] = None


# ==============================================================================
# Helpers: Crypto, URL/SSRF, PKCE & Multi-worker CSRF State
# ==============================================================================

def _client_id_fingerprint(client_id: str) -> str:
    return hashlib.sha256(client_id.strip().encode("utf-8")).hexdigest()


def _client_id_hint(client_id: Optional[str]) -> str:
    if not client_id:
        return "••••"
    clean = client_id.strip()
    if len(clean) <= 6:
        return "••••"
    return f"••••{clean[-4:]}"


def _validate_oauth_url(raw_url: str, label: str) -> str:
    url = raw_url.strip()
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must be a valid http(s) URL",
        )
    if "*" in url or parsed.username or parsed.password or parsed.fragment:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must not contain wildcards, embedded credentials, or URL fragments",
        )
    if scheme != "https" and not _is_dev_mode():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must use HTTPS",
        )
    return url


def _require_sys_admin(current_user: User) -> None:
    if not _is_sys_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only system_admin can manage OAuth provider presets",
        )


def _normalize_preset_key(raw_key: str) -> str:
    key = (raw_key or "").strip().lower()
    if not PRESET_KEY_RE.match(key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Preset key must start with a letter and contain only lowercase letters, numbers, '-' or '_' (max 64 chars)",
        )
    return key


def _validate_preset_template_url(raw_url: str, label: str) -> str:
    """Validate optional template URLs (allows `<placeholder>` tokens for templates)."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    if "*" in url or "\r" in url or "\n" in url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must not contain wildcards or newline characters",
        )
    # Temporarily replace `<placeholder>` segments with a valid token so urlparse checks scheme/host cleanly.
    probe = re.sub(r"<[^>]+>", "placeholder", url)
    parsed = urlparse(probe)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must be a valid http(s) URL template",
        )
    if parsed.username or parsed.password or parsed.fragment:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must not contain embedded credentials or URL fragments",
        )
    if scheme != "https" and not _is_dev_mode():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must use HTTPS",
        )
    return url


def _normalize_preset_allowed_hosts(raw_hosts: Optional[List[str]]) -> List[str]:
    cleaned: List[str] = []
    seen: set[str] = set()
    for item in raw_hosts or []:
        host = str(item or "").strip().lower()
        if not host:
            continue
        if "/" in host or "*" in host or " " in host or "\r" in host or "\n" in host:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid allowed host '{host}': provide bare hostnames without scheme, path, or wildcards",
            )
        if host not in seen:
            seen.add(host)
            cleaned.append(host)
    return cleaned


def _validate_oauth_endpoint_tuple(
    *,
    auth_url: str,
    token_url: str,
    revocation_url: Optional[str],
    provider_preset: str,
    allowed_hosts: Optional[List[str]] = None,
) -> None:
    """
    P0-4: Guard against OAuth mix-up by checking that auth/token/revocation
    endpoints belong to a consistent provider/issuer host tuple.
    Uses DB preset `allowed_hosts` when configured; otherwise falls back to
    same-base-domain enforcement.
    """
    if _is_dev_mode():
        return
    auth_host = (urlparse(auth_url).hostname or "").lower()
    token_host = (urlparse(token_url).hostname or "").lower()
    rev_host = (urlparse(revocation_url).hostname or "").lower() if revocation_url else None

    explicit_allowed = {h.strip().lower() for h in (allowed_hosts or []) if h and h.strip()}
    if explicit_allowed:
        for lbl, h in [("Authorization URL", auth_host), ("Token URL", token_host), ("Revocation URL", rev_host)]:
            if h and h not in explicit_allowed:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{lbl} host '{h}' does not match preset '{provider_preset}' allowed hosts",
                )
        return

    # Custom or presets without explicit allowed_hosts: require same registrable domain (last 2 labels).
    def _base_domain(h: str) -> str:
        parts = h.split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else h

    auth_base = _base_domain(auth_host)
    if _base_domain(token_host) != auth_base:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Token URL host '{token_host}' must share the same domain as Authorization URL host '{auth_host}'",
        )
    if rev_host and _base_domain(rev_host) != auth_base:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Revocation URL host '{rev_host}' must share the same domain as Authorization URL host '{auth_host}'",
        )


async def _validate_backend_oauth_target(url: str, label: str) -> None:
    """Apply SSRF host/IP checks before making backend token/revoke POST calls."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid {label}")
    # Local dev/test URLs allowed only in explicit dev/test mode
    if _is_dev_mode() and host in {"localhost", "127.0.0.1", "::1"}:
        return
    try:
        await _resolve_and_pin_url(url, [host])
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} blocked by SSRF policy: {exc}",
        )


def _generate_pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _extract_email_from_id_token(id_token: Optional[str]) -> Optional[str]:
    """Decode OIDC id_token payload (received over TLS from token endpoint) to extract email."""
    if not id_token or "." not in id_token:
        return None
    parts = id_token.split(".")
    if len(parts) < 2:
        return None
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
        email = payload.get("email")
        if isinstance(email, str) and "@" in email:
            return email.strip()[:255]
    except Exception:
        return None
    return None


def _get_refresh_lock(server_id: str, customer_id: str, user_id: str = "") -> asyncio.Lock:
    key = (server_id, customer_id, user_id)
    lock = _REFRESH_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _REFRESH_LOCKS[key] = lock
    return lock


def _callback_url(request_base_url: Optional[str] = None) -> str:
    settings = get_settings()
    base = (
        getattr(settings, "MCP_OAUTH_CALLBACK_BASE_URL", None)
        or getattr(settings, "GATEWAY_PUBLIC_URL", None)
        or (request_base_url or "http://localhost:8000")
    ).rstrip("/")
    return f"{base}/api/studio/mcp-servers/oauth/callback"


async def _get_redis_if_available():
    try:
        from app.core.cache import redis_client
        if redis_client is not None:
            return redis_client
    except Exception:
        pass
    return None


def _purge_expired_local_states(now: float) -> None:
    expired = [k for k, v in _LOCAL_STATE_STORE.items() if v.get("expires_at", 0) <= now]
    for k in expired:
        _LOCAL_STATE_STORE.pop(k, None)


def _studio_postmessage_origin() -> str:
    """
    P0-2: Return the exact configured Studio origin for `window.opener.postMessage`
    targetOrigin (never `*`).
    """
    settings = get_settings()
    raw = (
        getattr(settings, "FRONTEND_URL", None)
        or getattr(settings, "MCP_OAUTH_CALLBACK_BASE_URL", None)
        or getattr(settings, "GATEWAY_PUBLIC_URL", None)
        or ""
    ).strip()
    if raw:
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return ""


async def _store_oauth_state(data: Dict[str, Any]) -> str:
    nonce = secrets.token_urlsafe(32)
    payload = {**data, "expires_at": time.time() + OAUTH_STATE_TTL_SECONDS}
    redis = await _get_redis_if_available()
    if redis is not None:
        try:
            await redis.set(f"mcp:oauth:state:{nonce}", json.dumps(payload), ex=OAUTH_STATE_TTL_SECONDS)
            return nonce
        except Exception:
            if not _is_dev_mode():
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="OAuth state storage (Redis) is temporarily unavailable. Please try again.",
                )
    elif not _is_dev_mode():
        # P0-1: Fail closed in non-dev environments — never rely on process-local RAM for CSRF state.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OAuth state storage (Redis) is required in this environment.",
        )
    _purge_expired_local_states(time.time())
    _LOCAL_STATE_STORE[nonce] = payload
    return nonce


async def _consume_oauth_state(nonce: str) -> Dict[str, Any]:
    if not nonce:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing OAuth state")
    redis = await _get_redis_if_available()
    if redis is not None:
        try:
            key = f"mcp:oauth:state:{nonce}"
            raw = await redis.getdel(key) if hasattr(redis, "getdel") else None
            if raw is None and not hasattr(redis, "getdel"):
                raw = await redis.get(key)
                if raw is not None:
                    await redis.delete(key)
            if raw is not None:
                return json.loads(raw)
            if not _is_dev_mode():
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OAuth state")
        except HTTPException:
            raise
        except Exception:
            if not _is_dev_mode():
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="OAuth state storage (Redis) is temporarily unavailable.",
                )
    elif not _is_dev_mode():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OAuth state storage (Redis) is required in this environment.",
        )
    _purge_expired_local_states(time.time())
    record = _LOCAL_STATE_STORE.pop(nonce, None)
    if not record:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OAuth state")
    return record


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _compute_expires_at(expires_in: Any) -> Optional[str]:
    try:
        secs = int(expires_in)
    except (TypeError, ValueError):
        return None
    if secs <= 0:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).isoformat()


def _to_app_summary(rec: McpOAuthAppDB) -> McpOAuthAppSummary:
    cid = decrypt_secret(rec.client_id_encrypted)
    return McpOAuthAppSummary(
        id=rec.id,
        customer_id=rec.customer_id,
        name=rec.name,
        provider_preset=rec.provider_preset,  # type: ignore[arg-type]
        auth_url=rec.auth_url,
        token_url=rec.token_url,
        revocation_url=rec.revocation_url,
        scopes=rec.scopes,
        use_pkce=bool(rec.use_pkce),
        client_id_hint=_client_id_hint(cid),
        has_client_secret=bool(rec.client_secret_encrypted),
        issuer=getattr(rec, "issuer", None),
        audience=getattr(rec, "audience", None),
        jwks_url=getattr(rec, "jwks_url", None),
        introspection_url=getattr(rec, "introspection_url", None),
        created_at=rec.created_at,
        updated_at=rec.updated_at,
    )


async def _mark_connections_needs_reauth(
    db: AsyncSession,
    *,
    conns: List[McpOAuthConnectionDB],
    reason: str,
) -> None:
    now = _now_iso()
    for conn in conns:
        conn.status = "needs_reauth"
        conn.access_token_encrypted = None
        conn.refresh_token_encrypted = None
        conn.expires_at = None
        conn.last_error = reason
        conn.updated_at = now
        # Sync health status on owning server or tenant override
        srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == conn.server_id))).scalar_one_or_none()
        if srv is None:
            continue
        if srv.scope == "generic":
            ov = (
                await db.execute(
                    select(McpServerTenantOverrideDB).where(
                        McpServerTenantOverrideDB.server_id == srv.id,
                        McpServerTenantOverrideDB.customer_id == conn.customer_id,
                    )
                )
            ).scalar_one_or_none()
            if ov is not None:
                ov.health_status = "needs_reauth"
                ov.last_error = reason
        else:
            srv.health_status = "needs_reauth"
            srv.last_error = reason


async def invalidate_connection_for_server_change(
    db: AsyncSession,
    *,
    server_id: str,
    customer_id: Optional[str],
    reason: str,
) -> None:
    """Purge OAuth tokens when a server/override switches oauth_app_id or leaves oauth2."""
    stmt = select(McpOAuthConnectionDB).where(McpOAuthConnectionDB.server_id == server_id)
    if customer_id is not None:
        stmt = stmt.where(McpOAuthConnectionDB.customer_id == customer_id)
    conns = list((await db.execute(stmt)).scalars().all())
    if conns:
        await _mark_connections_needs_reauth(db, conns=conns, reason=reason)


# ==============================================================================
# Named Tenant OAuth App CRUD
# ==============================================================================

# ==============================================================================
# Central OAuth Provider Presets (DB-backed templates)
# ==============================================================================

def _preset_row_to_summary(row: Any) -> McpOAuthPresetSummary:
    return McpOAuthPresetSummary(
        id=row["id"],
        key=row["key"],
        label=row["label"],
        auth_url=row["auth_url"] or "",
        token_url=row["token_url"] or "",
        revocation_url=row["revocation_url"] or "",
        default_scopes=row["default_scopes"] or "",
        use_pkce=bool(row["use_pkce"]),
        hint=row["hint"],
        allowed_hosts=list(row["allowed_hosts"] or []),
        is_enabled=bool(row["is_enabled"]),
        sort_order=int(row["sort_order"] if row["sort_order"] is not None else 100),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


async def _get_preset_allowed_hosts(db: AsyncSession, preset_key: str) -> List[str]:
    hosts = (
        await db.execute(
            select(OAuthProviderPresetDB.allowed_hosts).where(OAuthProviderPresetDB.key == preset_key)
        )
    ).scalar_one_or_none()
    return list(hosts or [])


async def list_oauth_presets(
    db: AsyncSession,
    current_user: User,
    *,
    include_disabled: bool = False,
) -> List[McpOAuthPresetSummary]:
    if include_disabled:
        _require_sys_admin(current_user)

    total = (await db.execute(select(func.count(OAuthProviderPresetDB.id)))).scalar_one() or 0
    if total == 0:
        await seed_oauth_provider_presets(db, force=False)

    stmt = select(
        OAuthProviderPresetDB.id,
        OAuthProviderPresetDB.key,
        OAuthProviderPresetDB.label,
        OAuthProviderPresetDB.auth_url,
        OAuthProviderPresetDB.token_url,
        OAuthProviderPresetDB.revocation_url,
        OAuthProviderPresetDB.default_scopes,
        OAuthProviderPresetDB.use_pkce,
        OAuthProviderPresetDB.hint,
        OAuthProviderPresetDB.allowed_hosts,
        OAuthProviderPresetDB.is_enabled,
        OAuthProviderPresetDB.sort_order,
        OAuthProviderPresetDB.created_at,
        OAuthProviderPresetDB.updated_at,
    )
    if not include_disabled:
        stmt = stmt.where(OAuthProviderPresetDB.is_enabled.is_(True))
    stmt = stmt.order_by(OAuthProviderPresetDB.sort_order.asc(), OAuthProviderPresetDB.label.asc())
    rows = (await db.execute(stmt)).mappings().all()
    return [_preset_row_to_summary(r) for r in rows]


async def create_oauth_preset(
    db: AsyncSession,
    current_user: User,
    payload: McpOAuthPresetCreateRequest,
) -> McpOAuthPresetSummary:
    _require_sys_admin(current_user)
    key = _normalize_preset_key(payload.key)
    dup = (
        await db.execute(select(OAuthProviderPresetDB.id).where(OAuthProviderPresetDB.key == key))
    ).scalar_one_or_none()
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"OAuth provider preset '{key}' already exists",
        )

    now = _now_iso()
    rec = OAuthProviderPresetDB(
        key=key,
        label=payload.label.strip(),
        auth_url=_validate_preset_template_url(payload.auth_url, "Authorization URL"),
        token_url=_validate_preset_template_url(payload.token_url, "Token URL"),
        revocation_url=_validate_preset_template_url(payload.revocation_url, "Revocation URL"),
        default_scopes=(payload.default_scopes or "").strip(),
        use_pkce=bool(payload.use_pkce),
        hint=(payload.hint or "").strip() or None,
        allowed_hosts=_normalize_preset_allowed_hosts(payload.allowed_hosts),
        is_enabled=bool(payload.is_enabled),
        sort_order=int(payload.sort_order),
        created_at=now,
        updated_at=now,
    )
    db.add(rec)
    _write_audit(
        db,
        server_id=None,
        server_slug=f"oauth_preset:{key}",
        server_scope="generic",
        customer_id=None,
        actor=current_user,
        action="oauth_preset_created",
        diff={"key": key, "label": rec.label, "is_enabled": rec.is_enabled},
    )
    await db.commit()
    await db.refresh(rec)
    return _preset_row_to_summary(
        {
            "id": rec.id,
            "key": rec.key,
            "label": rec.label,
            "auth_url": rec.auth_url,
            "token_url": rec.token_url,
            "revocation_url": rec.revocation_url,
            "default_scopes": rec.default_scopes,
            "use_pkce": rec.use_pkce,
            "hint": rec.hint,
            "allowed_hosts": rec.allowed_hosts,
            "is_enabled": rec.is_enabled,
            "sort_order": rec.sort_order,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
        }
    )


async def update_oauth_preset(
    db: AsyncSession,
    current_user: User,
    preset_key: str,
    payload: McpOAuthPresetUpdateRequest,
) -> McpOAuthPresetSummary:
    _require_sys_admin(current_user)
    key = _normalize_preset_key(preset_key)
    rec = (
        await db.execute(select(OAuthProviderPresetDB).where(OAuthProviderPresetDB.key == key))
    ).scalar_one_or_none()
    if rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"OAuth provider preset '{key}' not found",
        )

    diff: Dict[str, Any] = {}
    if payload.label is not None:
        rec.label = payload.label.strip()
        diff["label"] = rec.label
    if payload.auth_url is not None:
        rec.auth_url = _validate_preset_template_url(payload.auth_url, "Authorization URL")
        diff["auth_url_updated"] = True
    if payload.token_url is not None:
        rec.token_url = _validate_preset_template_url(payload.token_url, "Token URL")
        diff["token_url_updated"] = True
    if payload.revocation_url is not None:
        rec.revocation_url = _validate_preset_template_url(payload.revocation_url, "Revocation URL")
        diff["revocation_url_updated"] = True
    if payload.default_scopes is not None:
        rec.default_scopes = payload.default_scopes.strip()
        diff["default_scopes_updated"] = True
    if payload.use_pkce is not None:
        rec.use_pkce = bool(payload.use_pkce)
        diff["use_pkce"] = rec.use_pkce
    if payload.hint is not None:
        rec.hint = payload.hint.strip() or None
        diff["hint_updated"] = True
    if payload.allowed_hosts is not None:
        rec.allowed_hosts = _normalize_preset_allowed_hosts(payload.allowed_hosts)
        diff["allowed_hosts"] = rec.allowed_hosts
    if payload.is_enabled is not None:
        rec.is_enabled = bool(payload.is_enabled)
        diff["is_enabled"] = rec.is_enabled
    if payload.sort_order is not None:
        rec.sort_order = int(payload.sort_order)
        diff["sort_order"] = rec.sort_order

    rec.updated_at = _now_iso()
    _write_audit(
        db,
        server_id=None,
        server_slug=f"oauth_preset:{key}",
        server_scope="generic",
        customer_id=None,
        actor=current_user,
        action="oauth_preset_updated",
        diff=diff,
    )
    await db.commit()
    await db.refresh(rec)
    return _preset_row_to_summary(
        {
            "id": rec.id,
            "key": rec.key,
            "label": rec.label,
            "auth_url": rec.auth_url,
            "token_url": rec.token_url,
            "revocation_url": rec.revocation_url,
            "default_scopes": rec.default_scopes,
            "use_pkce": rec.use_pkce,
            "hint": rec.hint,
            "allowed_hosts": rec.allowed_hosts,
            "is_enabled": rec.is_enabled,
            "sort_order": rec.sort_order,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
        }
    )


async def delete_oauth_preset(
    db: AsyncSession,
    current_user: User,
    preset_key: str,
) -> Dict[str, Any]:
    _require_sys_admin(current_user)
    key = _normalize_preset_key(preset_key)
    rec = (
        await db.execute(select(OAuthProviderPresetDB).where(OAuthProviderPresetDB.key == key))
    ).scalar_one_or_none()
    if rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"OAuth provider preset '{key}' not found",
        )
    # Existing tenant mcp_oauth_apps rows keep their copied URLs/scopes/credentials untouched.
    _write_audit(
        db,
        server_id=None,
        server_slug=f"oauth_preset:{key}",
        server_scope="generic",
        customer_id=None,
        actor=current_user,
        action="oauth_preset_deleted",
        diff={"key": key, "label": rec.label},
    )
    await db.delete(rec)
    await db.commit()
    return {"key": key, "deleted": True}


async def seed_oauth_presets_action(
    db: AsyncSession,
    current_user: User,
) -> McpOAuthPresetSeedResponse:
    _require_sys_admin(current_user)
    seeded = await seed_oauth_provider_presets(db, force=False)
    total = (await db.execute(select(func.count(OAuthProviderPresetDB.id)))).scalar_one() or 0
    return McpOAuthPresetSeedResponse(seeded=seeded, total=int(total))


async def test_oauth_app_config(
    current_user: User,
    payload: McpOAuthTestRequest,
) -> McpOAuthTestResponse:
    """Validate OAuth URLs/SSRF and probe OIDC discovery for scopes/JWKS."""
    _require_admin(current_user)
    auth_url = _validate_oauth_url(payload.auth_url, "Authorization URL")
    token_url = _validate_oauth_url(payload.token_url, "Token URL")
    if payload.jwks_url and payload.jwks_url.strip():
        _validate_oauth_url(payload.jwks_url, "JWKS URL")
    if payload.introspection_url and payload.introspection_url.strip():
        _validate_oauth_url(payload.introspection_url, "Introspection URL")
    await _validate_backend_oauth_target(token_url, "Token URL")

    # Build OIDC discovery candidate URL from issuer or token_url origin
    base = (payload.issuer or "").strip().rstrip("/")
    if not base:
        parsed = urlparse(token_url)
        base = f"{parsed.scheme}://{parsed.netloc}"
    discovery_url = f"{base}/.well-known/openid-configuration"

    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            resp = await client.get(discovery_url, headers={"Accept": "application/json"})
        if resp.status_code == 200:
            data = resp.json()
            scopes = [str(s) for s in (data.get("scopes_supported") or []) if isinstance(s, str)]
            return McpOAuthTestResponse(
                ok=True,
                message=f"Endpoints valid. Discovered {len(scopes)} scope(s) via OIDC discovery.",
                discovery_url=discovery_url,
                discovered_issuer=data.get("issuer"),
                discovered_jwks_url=data.get("jwks_uri"),
                scopes_supported=scopes,
            )
    except Exception:
        pass

    return McpOAuthTestResponse(
        ok=True,
        message="URLs passed HTTPS & SSRF validation. Provider did not return OIDC discovery (you can enter scopes/JWKS manually).",
        discovery_url=discovery_url,
    )


async def list_oauth_apps(
    db: AsyncSession,
    current_user: User,
    requested_customer_id: Optional[str] = None,
) -> McpOAuthAppListResponse:
    _require_admin(current_user)
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    stmt = select(McpOAuthAppDB).order_by(McpOAuthAppDB.name.asc())
    if tenant_id is not None:
        stmt = stmt.where(McpOAuthAppDB.customer_id == tenant_id)
    rows = list((await db.execute(stmt)).scalars().all())
    return McpOAuthAppListResponse(items=[_to_app_summary(r) for r in rows], total=len(rows))


async def create_oauth_app(
    db: AsyncSession,
    current_user: User,
    payload: McpOAuthAppCreateRequest,
) -> McpOAuthAppSummary:
    _require_admin(current_user)
    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)
    if not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="customer_id is required to create an OAuth app",
        )

    name = payload.name.strip()
    dup = (
        await db.execute(
            select(McpOAuthAppDB.id).where(
                McpOAuthAppDB.customer_id == tenant_id,
                McpOAuthAppDB.name == name,
            )
        )
    ).scalar_one_or_none()
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"An OAuth app named '{name}' already exists in this tenant",
        )

    preset_key = _normalize_preset_key(payload.provider_preset)
    auth_url = _validate_oauth_url(payload.auth_url, "Authorization URL")
    token_url = _validate_oauth_url(payload.token_url, "Token URL")
    rev_url = _validate_oauth_url(payload.revocation_url, "Revocation URL") if (payload.revocation_url or "").strip() else None
    preset_allowed_hosts = await _get_preset_allowed_hosts(db, preset_key)
    _validate_oauth_endpoint_tuple(
        auth_url=auth_url,
        token_url=token_url,
        revocation_url=rev_url,
        provider_preset=preset_key,
        allowed_hosts=preset_allowed_hosts,
    )

    client_id_plain = payload.client_id.strip()
    rec = McpOAuthAppDB(
        customer_id=tenant_id,
        name=name,
        provider_preset=preset_key,
        auth_url=auth_url,
        token_url=token_url,
        revocation_url=rev_url,
        scopes=(payload.scopes or "").strip() or None,
        use_pkce=bool(payload.use_pkce),
        client_id_encrypted=encrypt_secret(client_id_plain) or "",
        client_id_fingerprint=_client_id_fingerprint(client_id_plain),
        client_secret_encrypted=encrypt_secret(payload.client_secret),
        issuer=(payload.issuer or "").strip() or None,
        audience=(payload.audience or "").strip() or None,
        jwks_url=_validate_oauth_url(payload.jwks_url, "JWKS URL") if (payload.jwks_url or "").strip() else None,
        introspection_url=_validate_oauth_url(payload.introspection_url, "Introspection URL") if (payload.introspection_url or "").strip() else None,
        created_by=str(current_user.id) if current_user.id is not None else None,
        created_at=_now_iso(),
        updated_at=_now_iso(),
    )
    db.add(rec)
    _write_audit(
        db,
        server_id=None,
        server_slug=f"oauth_app:{name}",
        server_scope="tenant",
        customer_id=tenant_id,
        actor=current_user,
        action="oauth_app_created",
        diff={"name": name, "provider_preset": preset_key, "use_pkce": bool(payload.use_pkce)},
    )
    await db.commit()
    await db.refresh(rec)
    return _to_app_summary(rec)


async def update_oauth_app(
    db: AsyncSession,
    current_user: User,
    app_id: str,
    payload: McpOAuthAppUpdateRequest,
) -> McpOAuthAppSummary:
    _require_admin(current_user)
    rec = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == app_id))).scalar_one_or_none()
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OAuth app not found")
    _resolve_tenant_id(current_user, rec.customer_id)

    diff: Dict[str, Any] = {}
    if payload.name is not None and payload.name.strip() != rec.name:
        new_name = payload.name.strip()
        dup = (
            await db.execute(
                select(McpOAuthAppDB.id).where(
                    McpOAuthAppDB.customer_id == rec.customer_id,
                    McpOAuthAppDB.name == new_name,
                    McpOAuthAppDB.id != rec.id,
                )
            )
        ).scalar_one_or_none()
        if dup:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"An OAuth app named '{new_name}' already exists")
        diff["name"] = new_name
        rec.name = new_name
    endpoint_changed = False
    if payload.provider_preset is not None:
        normalized_preset = _normalize_preset_key(payload.provider_preset)
        if normalized_preset != rec.provider_preset:
            rec.provider_preset = normalized_preset
            diff["provider_preset"] = normalized_preset
            endpoint_changed = True
    if payload.auth_url is not None:
        new_auth_url = _validate_oauth_url(payload.auth_url, "Authorization URL")
        if new_auth_url != rec.auth_url:
            rec.auth_url = new_auth_url
            diff["auth_url_updated"] = True
            endpoint_changed = True
    if payload.token_url is not None:
        new_token_url = _validate_oauth_url(payload.token_url, "Token URL")
        if new_token_url != rec.token_url:
            rec.token_url = new_token_url
            diff["token_url_updated"] = True
            endpoint_changed = True
    if payload.revocation_url is not None:
        new_rev_url = _validate_oauth_url(payload.revocation_url, "Revocation URL") if payload.revocation_url.strip() else None
        if new_rev_url != rec.revocation_url:
            rec.revocation_url = new_rev_url
            diff["revocation_url_updated"] = True
            endpoint_changed = True
    if endpoint_changed:
        preset_allowed_hosts = await _get_preset_allowed_hosts(db, rec.provider_preset)
        _validate_oauth_endpoint_tuple(
            auth_url=rec.auth_url,
            token_url=rec.token_url,
            revocation_url=rec.revocation_url,
            provider_preset=rec.provider_preset,
            allowed_hosts=preset_allowed_hosts,
        )
    if payload.scopes is not None:
        rec.scopes = payload.scopes.strip() or None
        diff["scopes_updated"] = True
    if payload.use_pkce is not None:
        rec.use_pkce = bool(payload.use_pkce)
        diff["use_pkce"] = bool(payload.use_pkce)

    client_id_changed = False
    if payload.client_id is not None and payload.client_id.strip():
        new_cid = payload.client_id.strip()
        new_fp = _client_id_fingerprint(new_cid)
        if new_fp != rec.client_id_fingerprint:
            rec.client_id_encrypted = encrypt_secret(new_cid) or ""
            rec.client_id_fingerprint = new_fp
            client_id_changed = True
            diff["client_id_changed"] = True

    if payload.client_secret is not None and payload.client_secret.strip():
        rec.client_secret_encrypted = encrypt_secret(payload.client_secret)
        diff["client_secret_rotated"] = True
    if payload.issuer is not None:
        rec.issuer = payload.issuer.strip() or None
    if payload.audience is not None:
        rec.audience = payload.audience.strip() or None
    if payload.jwks_url is not None:
        rec.jwks_url = _validate_oauth_url(payload.jwks_url, "JWKS URL") if payload.jwks_url.strip() else None
    if payload.introspection_url is not None:
        rec.introspection_url = _validate_oauth_url(payload.introspection_url, "Introspection URL") if payload.introspection_url.strip() else None

    if client_id_changed:
        # Changing client_id invalidates all tokens issued by the previous client_id.
        conns = list(
            (await db.execute(select(McpOAuthConnectionDB).where(McpOAuthConnectionDB.oauth_app_id == rec.id)))
            .scalars()
            .all()
        )
        await _mark_connections_needs_reauth(
            db,
            conns=conns,
            reason="OAuth client_id changed — please reconnect",
        )

    rec.updated_at = _now_iso()
    _write_audit(
        db,
        server_id=None,
        server_slug=f"oauth_app:{rec.name}",
        server_scope="tenant",
        customer_id=rec.customer_id,
        actor=current_user,
        action="oauth_app_updated",
        diff=diff,
    )
    await db.commit()
    await db.refresh(rec)
    return _to_app_summary(rec)


async def delete_oauth_app(
    db: AsyncSession,
    current_user: User,
    app_id: str,
) -> Dict[str, Any]:
    _require_admin(current_user)
    rec = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == app_id))).scalar_one_or_none()
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OAuth app not found")
    _resolve_tenant_id(current_user, rec.customer_id)

    conns = list(
        (await db.execute(select(McpOAuthConnectionDB).where(McpOAuthConnectionDB.oauth_app_id == rec.id)))
        .scalars()
        .all()
    )
    await _mark_connections_needs_reauth(
        db,
        conns=conns,
        reason="OAuth app deleted — select a new app and reconnect",
    )
    _write_audit(
        db,
        server_id=None,
        server_slug=f"oauth_app:{rec.name}",
        server_scope="tenant",
        customer_id=rec.customer_id,
        actor=current_user,
        action="oauth_app_deleted",
        diff={"name": rec.name, "invalidated_connections": len(conns)},
    )
    await db.delete(rec)
    await db.commit()
    return {"id": app_id, "deleted": True}


# ==============================================================================
# Authorize, Callback, Refresh, Resolve & Disconnect
# ==============================================================================

async def _resolve_server_and_app_for_tenant(
    db: AsyncSession,
    *,
    server_id: str,
    tenant_id: str,
    explicit_app_id: Optional[str] = None,
) -> Tuple[McpServerDB, Optional[McpServerTenantOverrideDB], McpOAuthAppDB]:
    srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if srv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    ov: Optional[McpServerTenantOverrideDB] = None
    if srv.scope == "tenant":
        if str(srv.customer_id) != str(tenant_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")
        app_id = explicit_app_id or srv.oauth_app_id
    else:
        ov = (
            await db.execute(
                select(McpServerTenantOverrideDB).where(
                    McpServerTenantOverrideDB.server_id == srv.id,
                    McpServerTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        app_id = explicit_app_id or (ov.oauth_app_id if ov and ov.auth_mode == "override" else srv.oauth_app_id)

    if not app_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select an OAuth app configuration before connecting",
        )
    app = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == app_id))).scalar_one_or_none()
    if app is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OAuth app configuration not found")
    if str(app.customer_id) != str(tenant_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="OAuth app belongs to another tenant")
    return srv, ov, app


async def start_oauth_authorize(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: McpOAuthAuthorizeRequest,
    request_base_url: Optional[str] = None,
    *,
    allow_end_user: bool = False,
) -> McpOAuthAuthorizeResponse:
    if not allow_end_user:
        _require_admin(current_user)
    srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if srv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    if allow_end_user and not _is_sys_admin(current_user):
        tenant_id = str(current_user.customer_id or "")
        if not tenant_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant association required")
        if srv.scope == "tenant" and str(srv.customer_id) != tenant_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")
        if not srv.is_enabled:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="MCP server is disabled")
    else:
        tenant_id = _resolve_tenant_id(current_user, payload.customer_id or srv.customer_id)
    if not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="customer_id is required to start OAuth authorization",
        )
    srv, _ov, app = await _resolve_server_and_app_for_tenant(
        db,
        server_id=server_id,
        tenant_id=tenant_id,
        explicit_app_id=payload.oauth_app_id,
    )
    client_id = decrypt_secret(app.client_id_encrypted)
    if not client_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OAuth app client_id cannot be decrypted")

    redirect_uri = _callback_url(request_base_url)
    code_verifier: Optional[str] = None
    code_challenge: Optional[str] = None
    if app.use_pkce:
        code_verifier, code_challenge = _generate_pkce_pair()

    state = await _store_oauth_state(
        {
            "server_id": srv.id,
            "customer_id": tenant_id,
            "oauth_app_id": app.id,
            "client_id_fingerprint": app.client_id_fingerprint,
            "expected_token_host": (urlparse(app.token_url).hostname or "").lower(),
            "user_id": str(current_user.id) if current_user.id is not None else None,
            "actor_role": _actor_role(current_user),
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
        }
    )

    params: Dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
    }
    if app.scopes:
        params["scope"] = app.scopes
    if app.provider_preset == "google":
        params["access_type"] = "offline"
        params["prompt"] = "consent"
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"

    separator = "&" if "?" in app.auth_url else "?"
    authorize_url = f"{app.auth_url}{separator}{urlencode(params)}"
    return McpOAuthAuthorizeResponse(
        authorize_url=authorize_url,
        redirect_uri=redirect_uri,
        state_ttl_seconds=OAUTH_STATE_TTL_SECONDS,
    )


async def handle_oauth_callback(
    db: AsyncSession,
    *,
    code: Optional[str],
    state: Optional[str],
    error: Optional[str] = None,
    error_description: Optional[str] = None,
) -> str:
    """Validate one-time state, exchange authorization code, store encrypted tokens, return safe HTML."""
    state_data = await _consume_oauth_state(state or "")
    server_id = str(state_data["server_id"])
    customer_id = str(state_data["customer_id"])
    oauth_app_id = str(state_data["oauth_app_id"])

    if error:
        desc = html.escape(error_description or error)
        return _render_callback_html(
            ok=False,
            message=f"Authorization failed: {desc}",
            server_id=server_id,
            customer_id=customer_id,
        )
    if not code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing authorization code")

    app = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == oauth_app_id))).scalar_one_or_none()
    srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if app is None or srv is None or str(app.customer_id) != customer_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OAuth app or MCP server not found")

    # P0-4: Verify expected issuer/token host matches what was stored when auth started.
    expected_token_host = str(state_data.get("expected_token_host") or "").lower()
    actual_token_host = (urlparse(app.token_url).hostname or "").lower()
    if expected_token_host and actual_token_host != expected_token_host:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth token endpoint changed during authorization; please retry.",
        )

    client_id = decrypt_secret(app.client_id_encrypted)
    client_secret = decrypt_secret(app.client_secret_encrypted)
    if not client_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OAuth client_id unavailable")

    await _validate_backend_oauth_target(app.token_url, "Token URL")

    form_data: Dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": str(state_data["redirect_uri"]),
    }
    if client_secret:
        form_data["client_secret"] = client_secret
    if state_data.get("code_verifier"):
        form_data["code_verifier"] = str(state_data["code_verifier"])

    async with httpx.AsyncClient(timeout=OAUTH_HTTP_TIMEOUT_S, follow_redirects=False) as client:
        try:
            resp = await client.post(
                app.token_url,
                data=form_data,
                headers={"Accept": "application/json"},
            )
        except Exception as exc:
            msg = scrub_secret(scrub_secret(str(exc), client_secret), client_id)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Token exchange error: {msg}")

    if resp.status_code >= 400 or 300 <= resp.status_code < 400:
        err_text = scrub_secret(scrub_secret(resp.text[:300], client_secret), client_id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"OAuth token exchange failed ({resp.status_code}): {err_text}",
        )

    token_data = resp.json()
    access_token = (token_data.get("access_token") or "").strip()
    if not access_token:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="OAuth response missing access_token")

    refresh_token = (token_data.get("refresh_token") or "").strip() or None
    connected_email = _extract_email_from_id_token(token_data.get("id_token"))
    state_user_id = str(state_data["user_id"]) if state_data.get("user_id") is not None else None
    now = _now_iso()
    expires_at = _compute_expires_at(token_data.get("expires_in"))

    conn_stmt = select(McpOAuthConnectionDB).where(
        McpOAuthConnectionDB.server_id == server_id,
        McpOAuthConnectionDB.customer_id == customer_id,
    )
    if state_user_id is not None:
        conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id == state_user_id)
    else:
        conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id.is_(None))
    conn = (await db.execute(conn_stmt)).scalar_one_or_none()
    if conn is None:
        conn = McpOAuthConnectionDB(
            server_id=server_id,
            customer_id=customer_id,
            user_id=state_user_id,
            oauth_app_id=app.id,
            client_id_fingerprint=app.client_id_fingerprint,
        )
        db.add(conn)

    conn.oauth_app_id = app.id
    conn.user_id = state_user_id
    if connected_email:
        conn.connected_email = connected_email
    conn.client_id_fingerprint = app.client_id_fingerprint
    conn.status = "connected"
    conn.access_token_encrypted = encrypt_secret(access_token)
    if refresh_token:
        conn.refresh_token_encrypted = encrypt_secret(refresh_token)
    conn.token_type = str(token_data.get("token_type") or "Bearer")
    conn.scope = str(token_data.get("scope") or app.scopes or "") or None
    conn.expires_at = expires_at
    conn.last_refreshed_at = now
    conn.last_error = None
    conn.connected_by = state_user_id
    conn.connected_at = now
    conn.updated_at = now

    # Clear any prior needs_reauth health state so admin can test/sync cleanly
    if srv.scope == "generic":
        ov = (
            await db.execute(
                select(McpServerTenantOverrideDB).where(
                    McpServerTenantOverrideDB.server_id == server_id,
                    McpServerTenantOverrideDB.customer_id == customer_id,
                )
            )
        ).scalar_one_or_none()
        if ov is not None and ov.health_status == "needs_reauth":
            ov.health_status = "untested"
            ov.last_error = None
    elif srv.health_status == "needs_reauth":
        srv.health_status = "untested"
        srv.last_error = None

    db.add(
        _build_audit_entry(
            server_id=srv.id,
            server_slug=srv.slug,
            server_scope=srv.scope,
            customer_id=customer_id,
            actor_user_id=state_data.get("user_id"),
            actor_role=str(state_data.get("actor_role") or "tenant_admin"),
            action="oauth_connected",
            diff={"oauth_app_id": app.id, "has_refresh_token": bool(refresh_token), "expires_at": expires_at},
        )
    )
    await db.commit()
    return _render_callback_html(
        ok=True,
        message=f"Connected {html.escape(srv.name)} via OAuth 2.0.",
        server_id=server_id,
        customer_id=customer_id,
    )


def _build_audit_entry(
    *,
    server_id: str,
    server_slug: str,
    server_scope: str,
    customer_id: Optional[str],
    actor_user_id: Optional[str],
    actor_role: str,
    action: str,
    diff: Dict[str, Any],
):
    from app.models.db_models import McpServerAuditLogDB
    return McpServerAuditLogDB(
        server_id=server_id,
        server_slug=server_slug,
        server_scope=server_scope,
        customer_id=customer_id,
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        action=action,
        diff_json=diff,
        created_at=_now_iso(),
    )


def _render_callback_html(*, ok: bool, message: str, server_id: str, customer_id: str) -> str:
    safe_server_id = json.dumps(server_id)
    safe_customer_id = json.dumps(customer_id)
    safe_status = json.dumps("connected" if ok else "error")
    safe_msg_js = json.dumps(message)
    # P0-2: Lock postMessage strictly to the configured Studio origin (never `*`).
    target_origin = _studio_postmessage_origin()
    safe_target_origin_js = json.dumps(target_origin)
    color = "#15803d" if ok else "#b91c1c"
    return f"""<!DOCTYPE html>
<html>
  <head><title>MCP OAuth</title></head>
  <body style="font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; flex-direction: column; gap: 12px; color: {color};">
    <p>{message}</p>
    <p style="font-size: 13px; color: #4b5563;">You can close this window and return to Studio MCP.</p>
    <script>
      try {{
        var targetOrigin = {safe_target_origin_js} || window.location.origin;
        if (window.opener && targetOrigin) {{
          window.opener.postMessage({{
            type: 'MCP_OAUTH_CONNECTED',
            serverId: {safe_server_id},
            customerId: {safe_customer_id},
            status: {safe_status},
            message: {safe_msg_js}
          }}, targetOrigin);
        }}
      }} catch (_err) {{
        // Cross-origin opener blocked — leave manual close page visible.
      }}
      setTimeout(function() {{ window.close(); }}, 400);
    </script>
  </body>
</html>"""


async def resolve_oauth_bearer_token(
    db: AsyncSession,
    *,
    server: McpServerDB,
    customer_id: str,
    oauth_app_id: Optional[str],
    user_id: Optional[str] = None,
    force_refresh: bool = False,
) -> str:
    """
    Return a valid plaintext OAuth bearer token strictly scoped to
    (server, customer_id, user_id). Fail closed — never falls back to
    another user's or admin's token.
    """
    eff_user_id = str(user_id) if user_id is not None else None
    conn_stmt = select(McpOAuthConnectionDB).where(
        McpOAuthConnectionDB.server_id == server.id,
        McpOAuthConnectionDB.customer_id == customer_id,
    )
    if eff_user_id is not None:
        conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id == eff_user_id)
    else:
        conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id.is_(None))
    conn = (await db.execute(conn_stmt)).scalar_one_or_none()
    if conn is None or conn.status != "connected" or not conn.access_token_encrypted:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"OAuth connection required for {server.name}. Please connect your account to continue.",
        )

    if oauth_app_id and conn.oauth_app_id != oauth_app_id:
        await _mark_connections_needs_reauth(
            db, conns=[conn], reason="OAuth app changed — please reconnect"
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="OAuth app changed. Re-authorize this MCP server in /home or /studio/mcp.",
        )

    exp = _parse_iso(conn.expires_at)
    needs_refresh = force_refresh or (
        exp is not None and exp <= datetime.now(timezone.utc) + timedelta(seconds=REFRESH_LEEWAY_SECONDS)
    )
    if not needs_refresh:
        token = decrypt_secret(conn.access_token_encrypted)
        if not token:
            await _mark_connections_needs_reauth(db, conns=[conn], reason="Stored OAuth token unreadable — please reconnect")
            await db.commit()
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth token invalid. Please reconnect.")
        return token

    # Acquire per-(server, tenant, user) lock to avoid duplicate refresh calls
    async with _get_refresh_lock(server.id, customer_id, eff_user_id or ""):
        await db.refresh(conn)
        exp = _parse_iso(conn.expires_at)
        still_needs = force_refresh or (
            exp is not None and exp <= datetime.now(timezone.utc) + timedelta(seconds=REFRESH_LEEWAY_SECONDS)
        )
        if not still_needs and conn.status == "connected" and conn.access_token_encrypted:
            tok = decrypt_secret(conn.access_token_encrypted)
            if tok:
                return tok

        refresh_token = decrypt_secret(conn.refresh_token_encrypted)
        if not refresh_token or not conn.oauth_app_id:
            await _mark_connections_needs_reauth(
                db,
                conns=[conn],
                reason="OAuth access token expired — please re-authorize in browser",
            )
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="OAuth token expired. Please reconnect in /studio/mcp.",
            )

        app = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == conn.oauth_app_id))).scalar_one_or_none()
        if app is None or app.client_id_fingerprint != conn.client_id_fingerprint:
            await _mark_connections_needs_reauth(
                db, conns=[conn], reason="OAuth app mismatch — please reconnect"
            )
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="OAuth app changed. Please reconnect in /studio/mcp.",
            )

        client_id = decrypt_secret(app.client_id_encrypted)
        client_secret = decrypt_secret(app.client_secret_encrypted)
        if not client_id:
            await _mark_connections_needs_reauth(db, conns=[conn], reason="OAuth client_id unavailable — please reconnect")
            await db.commit()
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth credentials unavailable. Please reconnect.")

        await _validate_backend_oauth_target(app.token_url, "Token URL")
        form_data: Dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
        if client_secret:
            form_data["client_secret"] = client_secret

        async with httpx.AsyncClient(timeout=OAUTH_HTTP_TIMEOUT_S, follow_redirects=False) as client:
            try:
                resp = await client.post(
                    app.token_url,
                    data=form_data,
                    headers={"Accept": "application/json"},
                )
            except Exception as exc:
                msg = scrub_secret(scrub_secret(str(exc), client_secret), refresh_token)
                await _mark_connections_needs_reauth(db, conns=[conn], reason=f"OAuth refresh failed: {msg}")
                await db.commit()
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="OAuth token refresh failed. Please reconnect in /studio/mcp.",
                )

        if resp.status_code >= 400 or 300 <= resp.status_code < 400:
            await _mark_connections_needs_reauth(
                db,
                conns=[conn],
                reason=f"OAuth refresh rejected ({resp.status_code}) — please reconnect",
            )
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="OAuth refresh token expired or revoked. Please reconnect in /studio/mcp.",
            )

        token_data = resp.json()
        new_access = (token_data.get("access_token") or "").strip()
        if not new_access:
            await _mark_connections_needs_reauth(db, conns=[conn], reason="OAuth refresh returned no access token")
            await db.commit()
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth refresh failed. Please reconnect.")

        conn.access_token_encrypted = encrypt_secret(new_access)
        new_refresh = (token_data.get("refresh_token") or "").strip()
        if new_refresh:
            conn.refresh_token_encrypted = encrypt_secret(new_refresh)
        conn.expires_at = _compute_expires_at(token_data.get("expires_in"))
        conn.last_refreshed_at = _now_iso()
        conn.last_error = None
        conn.status = "connected"
        conn.updated_at = _now_iso()
        await db.commit()
        return new_access


async def disconnect_mcp_server_oauth(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: McpOAuthDisconnectRequest,
    *,
    allow_end_user: bool = False,
) -> McpOAuthConnectionStatusResponse:
    if not allow_end_user:
        _require_admin(current_user)
    srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if srv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    if allow_end_user and not _is_sys_admin(current_user):
        tenant_id = str(current_user.customer_id or "")
        if not tenant_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant association required")
        if srv.scope == "tenant" and str(srv.customer_id) != tenant_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")
    else:
        tenant_id = _resolve_tenant_id(current_user, payload.customer_id or srv.customer_id)
    if not tenant_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="customer_id is required")

    eff_user_id = str(current_user.id) if current_user.id is not None else None
    conn_stmt = select(McpOAuthConnectionDB).where(
        McpOAuthConnectionDB.server_id == srv.id,
        McpOAuthConnectionDB.customer_id == tenant_id,
    )
    if eff_user_id is not None:
        conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id == eff_user_id)
    else:
        conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id.is_(None))
    conn = (await db.execute(conn_stmt)).scalar_one_or_none()

    revoked_upstream = False
    if conn is not None and conn.oauth_app_id:
        app = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == conn.oauth_app_id))).scalar_one_or_none()
        token_to_revoke = decrypt_secret(conn.refresh_token_encrypted) or decrypt_secret(conn.access_token_encrypted)
        if app and app.revocation_url and token_to_revoke:
            try:
                await _validate_backend_oauth_target(app.revocation_url, "Revocation URL")
                async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                    r = await client.post(
                        app.revocation_url,
                        data={"token": token_to_revoke},
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    revoked_upstream = 200 <= r.status_code < 300
            except Exception:
                revoked_upstream = False

    if conn is not None:
        conn.status = "disconnected"
        conn.access_token_encrypted = None
        conn.refresh_token_encrypted = None
        conn.connected_email = None
        conn.expires_at = None
        conn.last_error = None
        conn.updated_at = _now_iso()

    # Only mark server health needs_reauth when an admin disconnects, not when an individual user disconnects.
    if not allow_end_user:
        if srv.scope == "generic":
            ov = (
                await db.execute(
                    select(McpServerTenantOverrideDB).where(
                        McpServerTenantOverrideDB.server_id == srv.id,
                        McpServerTenantOverrideDB.customer_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if ov is not None:
                ov.health_status = "needs_reauth"
                ov.last_error = "OAuth disconnected"
        else:
            srv.health_status = "needs_reauth"
            srv.last_error = "OAuth disconnected"

    _write_audit(
        db,
        server_id=srv.id,
        server_slug=srv.slug,
        server_scope=srv.scope,
        customer_id=tenant_id,
        actor=current_user,
        action="oauth_disconnected",
        reason=payload.reason,
        diff={"revoked_upstream": revoked_upstream, "user_id": eff_user_id},
    )
    await db.commit()
    return McpOAuthConnectionStatusResponse(
        server_id=srv.id,
        customer_id=tenant_id,
        user_id=eff_user_id,
        connected_email=None,
        oauth_app_id=conn.oauth_app_id if conn else None,
        status="disconnected",
        has_refresh_token=False,
        revoked_upstream=revoked_upstream,
    )
