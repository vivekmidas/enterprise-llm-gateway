"""
External MCP Server Registry service (EPIC-MCP-001 / STORY-MCP-002 / Issue #11).

Simple, fail-closed CRUD + tenant opt-in + all-or-nothing credential override +
encrypted secret storage + masked audit logging.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.mcp_server_schemas import (
    BulkAssignMcpTenantsRequest,
    BulkAssignMcpTenantsResponse,
    CreateMcpServerRequest,
    DeleteMcpServerResponse,
    McpAuditLogListResponse,
    McpAuditLogSummary,
    McpServerListResponse,
    McpServerSummary,
    McpServerTenantAssignmentSummary,
    McpServerTenantAssignmentsResponse,
    TenantOverrideRequest,
    ToggleMcpServerRequest,
    UpdateMcpServerRequest,
)
from app.core.config import get_settings
from app.core.types.users import User
from app.models.db_models import (
    CustomerDB,
    McpOAuthAppDB,
    McpOAuthConnectionDB,
    McpServerAuditLogDB,
    McpServerDB,
    McpServerResourceDB,
    McpServerTenantOverrideDB,
    McpServerToolDB,
    McpServerToolTenantOverrideDB,
)

SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,127}$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
RESERVED_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "cookie",
    "authorization",
    "proxy-authorization",
    "origin",
    "referer",
}
RESERVED_HEADER_PREFIXES = ("x-forwarded-", "x-tenant-", "x-customer-", "x-user-", "x-gateway-")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(get_settings().SECRET_KEY.encode("utf-8")).digest())
    return Fernet(key)


def encrypt_secret(plain: Optional[str]) -> Optional[str]:
    if not plain or not plain.strip():
        return None
    if "\r" in plain or "\n" in plain:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Secret value must not contain CR/LF characters",
        )
    return _fernet().encrypt(plain.strip().encode("utf-8")).decode("utf-8")


def decrypt_secret(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def _is_sys_admin(user: User) -> bool:
    role = (getattr(user, "role_type", None) or "").lower()
    return role == "system_admin" or bool(getattr(user, "is_system_admin", False))


def _is_tenant_admin(user: User) -> bool:
    return (getattr(user, "role_type", None) or "").lower() == "tenant_admin"


def _is_designer(user: User) -> bool:
    role = (getattr(user, "role_type", None) or "").lower()
    return role in {"workflow_designer", "developer", "builder"} or (
        not _is_sys_admin(user)
        and not _is_tenant_admin(user)
        and user.has_permission("studio:hub:view", "GET")
    )


def _actor_role(user: User) -> str:
    return (getattr(user, "role_type", None) or "unknown").lower()


def _require_admin(user: User) -> None:
    if not (_is_sys_admin(user) or _is_tenant_admin(user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: System Admin or Tenant Admin role required",
        )


def _require_viewer(user: User) -> None:
    if not (_is_sys_admin(user) or _is_tenant_admin(user) or _is_designer(user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: Studio view permission required",
        )


def _resolve_tenant_id(user: User, requested: Optional[str]) -> Optional[str]:
    if _is_sys_admin(user):
        if requested and requested != "all":
            return str(requested)
        return None
    if user.customer_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tenant context required")
    if requested and requested != "all" and str(requested) != str(user.customer_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")
    return str(user.customer_id)


def _is_dev_mode() -> bool:
    return get_settings().ENVIRONMENT.strip().lower() in ("development", "dev", "test")


def _validate_endpoint_url(raw_url: str, auth_type: str) -> str:
    url = raw_url.strip()
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()

    if scheme not in {"http", "https"} or not host:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Endpoint URL must be a valid http(s) URL")

    if scheme == "http" and auth_type != "none" and not _is_dev_mode():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="HTTPS is required when authentication is enabled",
        )

    # Self-loop guard: block registering Gateway's own /api/mcp endpoint
    if (parsed.path or "").rstrip("/").endswith("/api/mcp"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot register the Gateway's own /api/mcp endpoint as an external server",
        )

    # Block localhost / private / link-local / metadata IPs (SSRF protection)
    if host in {"localhost", "localhost.localdomain"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Loopback hosts are not permitted")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Private, loopback, or metadata IP addresses are not permitted",
            )
    except ValueError:
        pass

    return url


def _normalize_allowed_hosts(raw_hosts: Optional[List[str]], endpoint_url: str) -> List[str]:
    endpoint_host = (urlparse(endpoint_url).hostname or "").lower()
    cleaned = sorted({h.strip().lower() for h in (raw_hosts or []) if h and h.strip()})
    if not cleaned:
        return [endpoint_host] if endpoint_host else []
    if endpoint_host and endpoint_host not in cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Allowed Hosts must include the Endpoint URL host '{endpoint_host}'",
        )
    return cleaned


def _validate_auth_header(auth_type: str, header_name: Optional[str]) -> Optional[str]:
    if auth_type != "api_key_header":
        return None
    raw = header_name if header_name is not None else "X-API-Key"
    # P1-8: Reject CR/LF or leading/trailing whitespace before trimming
    if "\r" in raw or "\n" in raw or raw != raw.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Auth header name must not contain CR/LF or leading/trailing whitespace",
        )
    name = raw
    if not HEADER_NAME_RE.match(name):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid auth header name format")
    low = name.lower()
    if low in RESERVED_HEADERS or any(low.startswith(p) for p in RESERVED_HEADER_PREFIXES):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Auth header '{name}' is reserved and cannot be used",
        )
    return low


def _write_audit(
    db: AsyncSession,
    *,
    server_id: Optional[str],
    server_slug: str,
    server_scope: str,
    customer_id: Optional[str],
    actor: User,
    action: str,
    reason: Optional[str] = None,
    diff: Optional[Dict[str, Any]] = None,
) -> None:
    db.add(
        McpServerAuditLogDB(
            server_id=server_id,
            server_slug=server_slug,
            server_scope=server_scope,
            customer_id=customer_id,
            actor_user_id=str(actor.id) if actor.id is not None else None,
            actor_role=_actor_role(actor),
            action=action,
            reason=reason,
            diff_json=diff or {},
            created_at=_now_iso(),
        )
    )


def _to_summary(
    row: Dict[str, Any],
    *,
    customer_name: Optional[str],
    override: Optional[Dict[str, Any]],
    opted_in_count: Optional[int],
    redact_sensitive: bool,
    oauth_conn: Optional[Dict[str, Any]] = None,
    oauth_app_names: Optional[Dict[str, str]] = None,
) -> McpServerSummary:
    is_generic = row["scope"] == "generic"
    global_on = bool(row["is_enabled"])
    tenant_on = bool(override["is_enabled"]) if override else False
    effective_on = (global_on and tenant_on) if (is_generic and override is not None or (is_generic and redact_sensitive)) else global_on
    if is_generic and override is None and not redact_sensitive:
        # Generic server with no tenant override row yet => OFF for tenant
        effective_on = False

    summary = McpServerSummary(
        id=row["id"],
        scope=row["scope"],
        server_kind=row.get("server_kind") or "external",
        require_auth_for_list=bool(row.get("require_auth_for_list", False)),
        customer_id=row["customer_id"],
        customer_name="All Tenants" if is_generic else customer_name,
        slug=row["slug"],
        name=row["name"],
        description=row["description"],
        endpoint_url=row["endpoint_url"],
        is_enabled=global_on,
        tenant_enabled=tenant_on if is_generic else global_on,
        effective_enabled=effective_on,
        disabled_globally=is_generic and not global_on,
        opted_in_tenants_count=opted_in_count if is_generic else None,
        health_status=row["health_status"],
        tenant_health_status=(override["health_status"] if override else "untested") if is_generic else row["health_status"],
        last_error=row.get("last_error"),
        tenant_last_error=(override.get("last_error") if override else None) if is_generic else row.get("last_error"),
        last_tested_at=row.get("last_tested_at"),
        tenant_last_tested_at=(override.get("last_tested_at") if override else None) if is_generic else row.get("last_tested_at"),
        last_synced_at=row["last_synced_at"],
        tenant_last_synced_at=(override["last_synced_at"] if override else None) if is_generic else row["last_synced_at"],
        auto_sync_enabled=bool(row.get("auto_sync_enabled", False)),
        auto_sync_interval_hours=int(row.get("auto_sync_interval_hours", 24) or 24),
        next_sync_at=row.get("next_sync_at"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )

    if not redact_sensitive:
        summary.allowed_hosts = list(row["allowed_hosts"] or [])
        summary.auth_type = row["auth_type"]
        summary.auth_header_name = row["auth_header_name"]
        summary.has_secret = bool(row["auth_secret_encrypted"])
        summary.oauth_app_id = row.get("oauth_app_id")
        eff_app_id = (
            override.get("oauth_app_id")
            if (is_generic and override and override.get("auth_mode") == "override")
            else row.get("oauth_app_id")
        )
        if eff_app_id and oauth_app_names:
            summary.oauth_app_name = oauth_app_names.get(str(eff_app_id))
        if oauth_conn is not None:
            summary.oauth_connection_status = oauth_conn.get("status")
            summary.oauth_expires_at = oauth_conn.get("expires_at")
            summary.oauth_has_refresh_token = bool(oauth_conn.get("refresh_token_encrypted"))
        elif (is_generic and override and override.get("auth_mode") == "override" and override.get("auth_type") == "oauth2") or row.get("auth_type") == "oauth2":
            summary.oauth_connection_status = "disconnected" if eff_app_id else "unconfigured"
            summary.oauth_has_refresh_token = False
        if is_generic:
            summary.auth_mode = override["auth_mode"] if override else "inherit"
            summary.override_auth_type = override["auth_type"] if override else None
            summary.override_auth_header_name = override["auth_header_name"] if override else None
            summary.override_has_secret = bool(override["auth_secret_encrypted"]) if override else False
            summary.override_oauth_app_id = override.get("oauth_app_id") if override else None
    return summary


async def list_mcp_servers(
    db: AsyncSession,
    current_user: User,
    *,
    scope: str = "all",
    requested_customer_id: Optional[str] = None,
) -> McpServerListResponse:
    _require_viewer(current_user)
    is_sys = _is_sys_admin(current_user)
    is_designer = not is_sys and not _is_tenant_admin(current_user)
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)

    stmt = select(
        McpServerDB.id,
        McpServerDB.scope,
        McpServerDB.server_kind,
        McpServerDB.require_auth_for_list,
        McpServerDB.customer_id,
        McpServerDB.slug,
        McpServerDB.name,
        McpServerDB.description,
        McpServerDB.endpoint_url,
        McpServerDB.allowed_hosts,
        McpServerDB.auth_type,
        McpServerDB.auth_header_name,
        McpServerDB.auth_secret_encrypted,
        McpServerDB.oauth_app_id,
        McpServerDB.is_enabled,
        McpServerDB.health_status,
        McpServerDB.last_error,
        McpServerDB.last_tested_at,
        McpServerDB.last_synced_at,
        McpServerDB.auto_sync_enabled,
        McpServerDB.auto_sync_interval_hours,
        McpServerDB.next_sync_at,
        McpServerDB.created_at,
        McpServerDB.updated_at,
    )
    if scope in {"generic", "tenant"}:
        stmt = stmt.where(McpServerDB.scope == scope)
    if tenant_id is not None:
        stmt = stmt.where(or_(McpServerDB.scope == "generic", McpServerDB.customer_id == tenant_id))
    rows = (await db.execute(stmt.order_by(McpServerDB.created_at.desc()))).mappings().all()

    if not rows:
        return McpServerListResponse(items=[], total=0)

    customer_ids = {r["customer_id"] for r in rows if r["customer_id"]}
    customer_names: Dict[str, str] = {}
    if customer_ids:
        c_rows = (
            await db.execute(select(CustomerDB.id, CustomerDB.name).where(CustomerDB.id.in_(customer_ids)))
        ).mappings().all()
        customer_names = {str(c["id"]): c["name"] for c in c_rows}

    generic_ids = [r["id"] for r in rows if r["scope"] == "generic"]
    overrides_by_server: Dict[str, Dict[str, Any]] = {}
    opted_in_counts: Dict[str, int] = {}

    if generic_ids:
        if tenant_id is not None:
            ov_rows = (
                await db.execute(
                    select(
                        McpServerTenantOverrideDB.server_id,
                        McpServerTenantOverrideDB.is_enabled,
                        McpServerTenantOverrideDB.auth_mode,
                        McpServerTenantOverrideDB.auth_type,
                        McpServerTenantOverrideDB.auth_header_name,
                        McpServerTenantOverrideDB.auth_secret_encrypted,
                        McpServerTenantOverrideDB.oauth_app_id,
                        McpServerTenantOverrideDB.health_status,
                        McpServerTenantOverrideDB.last_error,
                        McpServerTenantOverrideDB.last_tested_at,
                        McpServerTenantOverrideDB.last_synced_at,
                    ).where(
                        McpServerTenantOverrideDB.server_id.in_(generic_ids),
                        McpServerTenantOverrideDB.customer_id == tenant_id,
                    )
                )
            ).mappings().all()
            overrides_by_server = {str(o["server_id"]): dict(o) for o in ov_rows}

        if is_sys:
            cnt_rows = (
                await db.execute(
                    select(McpServerTenantOverrideDB.server_id, func.count(McpServerTenantOverrideDB.id))
                    .where(
                        McpServerTenantOverrideDB.server_id.in_(generic_ids),
                        McpServerTenantOverrideDB.is_enabled.is_(True),
                    )
                    .group_by(McpServerTenantOverrideDB.server_id)
                )
            ).all()
            opted_in_counts = {str(sid): int(cnt) for sid, cnt in cnt_rows}

    # Hydrate OAuth connection status & app names (projected columns only, no secrets)
    server_ids = [r["id"] for r in rows]
    oauth_conns_by_key: Dict[tuple, Dict[str, Any]] = {}
    oauth_app_names: Dict[str, str] = {}
    if not is_designer and server_ids:
        conn_stmt = select(
            McpOAuthConnectionDB.server_id,
            McpOAuthConnectionDB.customer_id,
            McpOAuthConnectionDB.oauth_app_id,
            McpOAuthConnectionDB.status,
            McpOAuthConnectionDB.expires_at,
            McpOAuthConnectionDB.refresh_token_encrypted,
        ).where(McpOAuthConnectionDB.server_id.in_(server_ids))
        # Scope to current user's OAuth row so status matches what Connect/Disconnect mutates
        # (prevents another user's or legacy row from showing "Connected" after disconnect).
        if current_user.id is not None:
            conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id == str(current_user.id))
        else:
            conn_stmt = conn_stmt.where(McpOAuthConnectionDB.user_id.is_(None))
        if tenant_id is not None:
            conn_stmt = conn_stmt.where(McpOAuthConnectionDB.customer_id == tenant_id)
        for c in (await db.execute(conn_stmt)).mappings().all():
            oauth_conns_by_key[(str(c["server_id"]), str(c["customer_id"]))] = dict(c)

        app_ids = set()
        for r in rows:
            if r.get("oauth_app_id"):
                app_ids.add(str(r["oauth_app_id"]))
        for ov in overrides_by_server.values():
            if ov.get("oauth_app_id"):
                app_ids.add(str(ov["oauth_app_id"]))
        if app_ids:
            for a in (await db.execute(select(McpOAuthAppDB.id, McpOAuthAppDB.name).where(McpOAuthAppDB.id.in_(app_ids)))).mappings().all():
                oauth_app_names[str(a["id"])] = a["name"]

    items: List[McpServerSummary] = []
    for r in rows:
        row_dict = dict(r)
        ov = overrides_by_server.get(row_dict["id"])
        conn_key = (str(row_dict["id"]), str(tenant_id or row_dict.get("customer_id") or ""))
        oauth_conn = oauth_conns_by_key.get(conn_key)
        # System admin viewing "all" tenants sees global enabled status
        if is_sys and tenant_id is None and row_dict["scope"] == "generic":
            item = _to_summary(
                row_dict,
                customer_name=None,
                override=None,
                opted_in_count=opted_in_counts.get(row_dict["id"], 0),
                redact_sensitive=False,
                oauth_conn=oauth_conn,
                oauth_app_names=oauth_app_names,
            )
            item.tenant_enabled = None
            item.effective_enabled = bool(row_dict["is_enabled"])
        else:
            item = _to_summary(
                row_dict,
                customer_name=customer_names.get(str(row_dict["customer_id"] or "")),
                override=ov,
                opted_in_count=opted_in_counts.get(row_dict["id"], 0) if is_sys else None,
                redact_sensitive=is_designer,
                oauth_conn=oauth_conn,
                oauth_app_names=oauth_app_names,
            )
        if is_designer and not item.effective_enabled:
            continue
        items.append(item)

    return McpServerListResponse(items=items, total=len(items))


async def count_effective_mcp_servers(
    db: AsyncSession,
    current_user: User,
    tenant_id: Optional[str],
) -> int:
    """Count effectively enabled MCP servers for Studio Overview KPI."""
    try:
        res = await list_mcp_servers(
            db,
            current_user,
            scope="all",
            requested_customer_id=tenant_id,
        )
        return sum(1 for item in res.items if item.effective_enabled)
    except HTTPException:
        return 0


async def _get_server_or_404(db: AsyncSession, server_id: str) -> McpServerDB:
    rec = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")
    return rec


async def create_mcp_server(
    db: AsyncSession,
    current_user: User,
    payload: CreateMcpServerRequest,
) -> McpServerSummary:
    _require_admin(current_user)
    is_sys = _is_sys_admin(current_user)

    slug = payload.slug.strip().lower()
    if not SLUG_RE.match(slug):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Slug must start with a letter and use lowercase letters, numbers, '-' or '_'",
        )

    if payload.scope == "generic":
        if not is_sys:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only System Admin can create generic MCP servers")
        target_customer_id = None
    else:
        target_customer_id = _resolve_tenant_id(current_user, payload.customer_id)
        if not target_customer_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="customer_id is required for tenant MCP servers")

    # Explicit uniqueness check (NULL != NULL in SQL unique indexes for generic scope)
    dup_stmt = select(McpServerDB.id).where(McpServerDB.scope == payload.scope, McpServerDB.slug == slug)
    dup_stmt = dup_stmt.where(McpServerDB.customer_id.is_(None) if target_customer_id is None else McpServerDB.customer_id == target_customer_id)
    if (await db.execute(dup_stmt)).scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"An MCP server with slug '{slug}' already exists in this scope",
        )

    is_hosted = getattr(payload, "server_kind", "external") == "hosted"
    if is_hosted:
        if payload.scope != "tenant":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Hosted MCP servers must be tenant-scoped",
            )
        cust_row = (
            await db.execute(
                select(CustomerDB.id, CustomerDB.domain).where(CustomerDB.id == target_customer_id)
            )
        ).first()
        tenant_slug = (cust_row[1] if cust_row and cust_row[1] else target_customer_id)
        url = f"/api/mcp/{tenant_slug}/{slug}"
        allowed_hosts = []
    else:
        if not payload.endpoint_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="endpoint_url is required for external MCP servers",
            )
        url = _validate_endpoint_url(payload.endpoint_url, payload.auth_type)
        allowed_hosts = _normalize_allowed_hosts(payload.allowed_hosts, url)
    header_name = _validate_auth_header(payload.auth_type, payload.auth_header_name)
    encrypted_secret = None if payload.auth_type in {"none", "oauth2"} else encrypt_secret(payload.auth_secret)
    oauth_app_id = payload.oauth_app_id if payload.auth_type == "oauth2" else None
    if payload.auth_type == "oauth2" and oauth_app_id:
        app_row = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == oauth_app_id))).scalar_one_or_none()
        if app_row is None or (target_customer_id and str(app_row.customer_id) != str(target_customer_id)):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected OAuth app does not belong to this tenant")

    # BYOC guard: external tenant servers with static auth cannot be enabled without a secret
    if not is_hosted and payload.scope == "tenant" and payload.auth_type in {"bearer", "api_key_header"} and payload.is_enabled and not encrypted_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Auth secret is required to enable a server with authentication",
        )

    now = _now_iso()
    rec = McpServerDB(
        scope=payload.scope,
        server_kind="hosted" if is_hosted else "external",
        require_auth_for_list=bool(payload.require_auth_for_list),
        customer_id=target_customer_id,
        slug=slug,
        name=payload.name.strip(),
        description=payload.description,
        endpoint_url=url,
        allowed_hosts=allowed_hosts,
        auth_type=payload.auth_type,
        auth_header_name=header_name,
        auth_secret_encrypted=encrypted_secret,
        oauth_app_id=oauth_app_id,
        is_enabled=payload.is_enabled,
        health_status="untested",
        created_by=str(current_user.id) if current_user.id is not None else None,
        created_at=now,
        updated_at=now,
    )
    db.add(rec)
    await db.flush()

    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=rec.customer_id,
        actor=current_user,
        action="server.created",
        diff={"name": rec.name, "endpoint_url": rec.endpoint_url, "auth_type": rec.auth_type, "has_secret": bool(encrypted_secret), "is_enabled": rec.is_enabled},
    )
    await db.commit()
    await db.refresh(rec)

    return _to_summary(
        {
            "id": rec.id, "scope": rec.scope, "server_kind": rec.server_kind,
            "require_auth_for_list": bool(rec.require_auth_for_list),
            "customer_id": rec.customer_id, "slug": rec.slug,
            "name": rec.name, "description": rec.description, "endpoint_url": rec.endpoint_url,
            "allowed_hosts": rec.allowed_hosts, "auth_type": rec.auth_type,
            "auth_header_name": rec.auth_header_name, "auth_secret_encrypted": rec.auth_secret_encrypted,
            "is_enabled": rec.is_enabled, "health_status": rec.health_status,
            "last_synced_at": rec.last_synced_at, "created_at": rec.created_at, "updated_at": rec.updated_at,
        },
        customer_name=None,
        override=None,
        opted_in_count=0 if rec.scope == "generic" else None,
        redact_sensitive=False,
    )


async def update_mcp_server(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: UpdateMcpServerRequest,
) -> McpServerSummary:
    _require_admin(current_user)
    is_sys = _is_sys_admin(current_user)
    rec = await _get_server_or_404(db, server_id)

    if rec.scope == "generic" and not is_sys:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only System Admin can edit generic MCP servers")
    if rec.scope == "tenant" and not is_sys and str(rec.customer_id) != str(current_user.customer_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")

    if payload.expected_updated_at and rec.updated_at and payload.expected_updated_at != rec.updated_at:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="MCP server was modified by another request. Refresh and retry.",
        )

    diff: Dict[str, Any] = {}
    url_changed = False
    next_auth_type = payload.auth_type if payload.auth_type is not None else rec.auth_type
    next_url = rec.endpoint_url

    is_hosted = getattr(rec, "server_kind", "external") == "hosted"
    if not is_hosted:
        if payload.endpoint_url is not None and payload.endpoint_url.strip() != rec.endpoint_url:
            next_url = _validate_endpoint_url(payload.endpoint_url, next_auth_type)
            diff["endpoint_url"] = {"from": rec.endpoint_url, "to": next_url}
            rec.endpoint_url = next_url
            url_changed = True
        elif payload.auth_type is not None:
            _validate_endpoint_url(rec.endpoint_url, next_auth_type)

    if payload.require_auth_for_list is not None:
        rec.require_auth_for_list = bool(payload.require_auth_for_list)
        diff["require_auth_for_list"] = rec.require_auth_for_list

    if payload.name is not None:
        rec.name = payload.name.strip()
        diff["name"] = rec.name
    if payload.description is not None:
        rec.description = payload.description
    if payload.allowed_hosts is not None or url_changed:
        if url_changed and payload.allowed_hosts is None:
            # STORY-MCP-003: Always re-scope allowed_hosts to the new host on URL change
            new_host = (urlparse(next_url).hostname or "").lower()
            raw_hosts = [new_host] if new_host else []
        else:
            raw_hosts = payload.allowed_hosts if payload.allowed_hosts is not None else (rec.allowed_hosts or [])
        rec.allowed_hosts = _normalize_allowed_hosts(raw_hosts, next_url)
        diff["allowed_hosts"] = rec.allowed_hosts

    if payload.auth_type is not None and payload.auth_type != rec.auth_type:
        diff["auth_type"] = {"from": rec.auth_type, "to": payload.auth_type}
        rec.auth_type = payload.auth_type

    if next_auth_type == "none":
        if rec.auth_secret_encrypted:
            diff["secret_purged"] = True
        rec.auth_secret_encrypted = None
        rec.auth_header_name = None
        rec.oauth_app_id = None
    elif next_auth_type == "oauth2":
        rec.auth_secret_encrypted = None
        rec.auth_header_name = None
        if payload.oauth_app_id is not None and payload.oauth_app_id != rec.oauth_app_id:
            if payload.oauth_app_id:
                app_row = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == payload.oauth_app_id))).scalar_one_or_none()
                if app_row is None or (rec.customer_id and str(app_row.customer_id) != str(rec.customer_id)):
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected OAuth app does not belong to this tenant")
            rec.oauth_app_id = payload.oauth_app_id or None
            diff["oauth_app_id"] = rec.oauth_app_id
            from app.api.studio.mcp_oauth_service import invalidate_connection_for_server_change
            await invalidate_connection_for_server_change(
                db, server_id=rec.id, customer_id=rec.customer_id, reason="OAuth app changed — please reconnect"
            )
    else:
        if rec.oauth_app_id is not None:
            from app.api.studio.mcp_oauth_service import invalidate_connection_for_server_change
            await invalidate_connection_for_server_change(
                db, server_id=rec.id, customer_id=rec.customer_id, reason="Auth type changed from OAuth 2.0"
            )
            rec.oauth_app_id = None
        if payload.auth_header_name is not None or payload.auth_type is not None:
            rec.auth_header_name = _validate_auth_header(next_auth_type, payload.auth_header_name or rec.auth_header_name)
        if payload.auth_secret and payload.auth_secret.strip():
            rec.auth_secret_encrypted = encrypt_secret(payload.auth_secret)
            diff["secret_rotated"] = True

    if payload.is_enabled is not None:
        is_hosted = getattr(rec, "server_kind", "external") == "hosted"
        if not is_hosted and rec.scope == "tenant" and next_auth_type in {"bearer", "api_key_header"} and payload.is_enabled and not rec.auth_secret_encrypted:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Auth secret is required to enable a server with authentication",
            )
        if payload.is_enabled != rec.is_enabled:
            diff["is_enabled"] = {"from": rec.is_enabled, "to": payload.is_enabled}
        rec.is_enabled = payload.is_enabled

    # STORY-MCP-003: URL change resets health/timestamps, pauses auto-sync, marks tools/resources stale
    if url_changed:
        now_ts = _now_iso()
        rec.health_status = "untested"
        rec.last_error = None
        rec.last_tested_at = None
        rec.last_synced_at = None
        rec.auto_sync_enabled = False
        rec.next_sync_at = None

        tool_rows = (
            await db.execute(select(McpServerToolDB).where(McpServerToolDB.server_id == rec.id))
        ).scalars().all()
        for t in tool_rows:
            t.is_stale = True
            t.enabled_for_agent = False
            t.exposed_via_gateway = False
            t.removed_at = now_ts
            t.updated_at = now_ts

        res_rows = (
            await db.execute(select(McpServerResourceDB).where(McpServerResourceDB.server_id == rec.id))
        ).scalars().all()
        for r_row in res_rows:
            r_row.is_stale = True
            r_row.updated_at = now_ts
        diff["marked_tools_stale"] = len(tool_rows)

    # P0: Changing a generic server's Endpoint URL pauses all tenant opt-ins & resets overrides
    if rec.scope == "generic" and url_changed:
        ov_rows = (
            await db.execute(select(McpServerTenantOverrideDB).where(McpServerTenantOverrideDB.server_id == rec.id))
        ).scalars().all()
        paused = 0
        reset_creds = 0
        for ov in ov_rows:
            if ov.is_enabled:
                ov.is_enabled = False
                paused += 1
            if ov.auth_mode == "override" or ov.auth_secret_encrypted:
                ov.auth_mode = "inherit"
                ov.auth_type = None
                ov.auth_header_name = None
                ov.auth_secret_encrypted = None
                reset_creds += 1
            ov.health_status = "untested"
            ov.last_error = None
            ov.last_tested_at = None
            ov.last_synced_at = None
            ov.updated_at = _now_iso()
        diff["paused_tenant_opt_ins"] = paused
        diff["reset_tenant_overrides"] = reset_creds

    rec.updated_at = _now_iso()
    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=rec.customer_id,
        actor=current_user,
        action="server.url_changed" if url_changed else "server.updated",
        reason=payload.reason,
        diff=diff,
    )
    await db.commit()
    await db.refresh(rec)

    return _to_summary(
        {
            "id": rec.id, "scope": rec.scope, "server_kind": rec.server_kind,
            "require_auth_for_list": bool(rec.require_auth_for_list),
            "customer_id": rec.customer_id, "slug": rec.slug,
            "name": rec.name, "description": rec.description, "endpoint_url": rec.endpoint_url,
            "allowed_hosts": rec.allowed_hosts, "auth_type": rec.auth_type,
            "auth_header_name": rec.auth_header_name, "auth_secret_encrypted": rec.auth_secret_encrypted,
            "is_enabled": rec.is_enabled, "health_status": rec.health_status,
            "last_synced_at": rec.last_synced_at, "created_at": rec.created_at, "updated_at": rec.updated_at,
        },
        customer_name=None,
        override=None,
        opted_in_count=None,
        redact_sensitive=False,
    )


async def toggle_mcp_server(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: ToggleMcpServerRequest,
) -> McpServerSummary:
    _require_admin(current_user)
    is_sys = _is_sys_admin(current_user)
    rec = await _get_server_or_404(db, server_id)

    if payload.expected_updated_at and rec.updated_at and payload.expected_updated_at != rec.updated_at:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="MCP server was modified by another request. Refresh and retry.",
        )

    if rec.scope == "tenant":
        is_hosted = getattr(rec, "server_kind", "external") == "hosted"
        if not is_sys and str(rec.customer_id) != str(current_user.customer_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")
        if not is_hosted and payload.is_enabled and rec.auth_type in {"bearer", "api_key_header"} and not rec.auth_secret_encrypted:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Auth secret is required to enable a server with authentication",
            )
        if payload.is_enabled and rec.health_status == "error":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot enable MCP server while health status is 'error'. Fix the issue and run Test Connection first.",
            )
        prev = rec.is_enabled
        rec.is_enabled = payload.is_enabled
        rec.updated_at = _now_iso()
        _write_audit(
            db,
            server_id=rec.id,
            server_slug=rec.slug,
            server_scope=rec.scope,
            customer_id=rec.customer_id,
            actor=current_user,
            action="server.toggled",
            reason=payload.reason,
            diff={"is_enabled": {"from": prev, "to": payload.is_enabled}},
        )
        await db.commit()
        return _to_summary(
            {
                "id": rec.id, "scope": rec.scope, "customer_id": rec.customer_id, "slug": rec.slug,
                "name": rec.name, "description": rec.description, "endpoint_url": rec.endpoint_url,
                "allowed_hosts": rec.allowed_hosts, "auth_type": rec.auth_type,
                "auth_header_name": rec.auth_header_name, "auth_secret_encrypted": rec.auth_secret_encrypted,
                "is_enabled": rec.is_enabled, "health_status": rec.health_status,
                "last_synced_at": rec.last_synced_at, "created_at": rec.created_at, "updated_at": rec.updated_at,
            },
            customer_name=None,
            override=None,
            opted_in_count=None,
            redact_sensitive=False,
        )

    # Generic server: if system_admin provides no customer_id -> global toggle (preserves tenant opt-ins!)
    if is_sys and (not payload.customer_id or payload.customer_id == "all"):
        if payload.is_enabled and rec.health_status == "error":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot enable MCP server globally while health status is 'error'. Fix the issue and run Test Connection first.",
            )
        prev = rec.is_enabled
        rec.is_enabled = payload.is_enabled
        rec.updated_at = _now_iso()
        _write_audit(
            db,
            server_id=rec.id,
            server_slug=rec.slug,
            server_scope=rec.scope,
            customer_id=None,
            actor=current_user,
            action="server.global_toggled",
            reason=payload.reason,
            diff={"is_enabled": {"from": prev, "to": payload.is_enabled}},
        )
        await db.commit()
        return _to_summary(
            {
                "id": rec.id, "scope": rec.scope, "customer_id": None, "slug": rec.slug,
                "name": rec.name, "description": rec.description, "endpoint_url": rec.endpoint_url,
                "allowed_hosts": rec.allowed_hosts, "auth_type": rec.auth_type,
                "auth_header_name": rec.auth_header_name, "auth_secret_encrypted": rec.auth_secret_encrypted,
                "is_enabled": rec.is_enabled, "health_status": rec.health_status,
                "last_synced_at": rec.last_synced_at, "created_at": rec.created_at, "updated_at": rec.updated_at,
            },
            customer_name=None,
            override=None,
            opted_in_count=None,
            redact_sensitive=False,
        )

    # Otherwise -> per-tenant opt-in toggle on generic server
    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)
    if not tenant_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    if is_sys and payload.is_enabled and not (payload.reason and payload.reason.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit reason is required when System Admin force-enables a generic server for a tenant",
        )

    ov = (
        await db.execute(
            select(McpServerTenantOverrideDB).where(
                McpServerTenantOverrideDB.server_id == rec.id,
                McpServerTenantOverrideDB.customer_id == tenant_id,
            )
        )
    ).scalar_one_or_none()

    # BYOC guard: enabling requires either global secret or tenant override secret when auth != none
    if payload.is_enabled:
        eff_health = ov.health_status if ov is not None else rec.health_status
        if eff_health == "error":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot enable MCP server while health status is 'error'. Fix credentials and run Test Connection first.",
            )
        eff_auth_type = (ov.auth_type if (ov and ov.auth_mode == "override" and ov.auth_type) else rec.auth_type)
        eff_has_secret = bool(ov.auth_secret_encrypted) if (ov and ov.auth_mode == "override") else bool(rec.auth_secret_encrypted)
        if eff_auth_type in {"bearer", "api_key_header"} and not eff_has_secret:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Configure a tenant credential override before enabling this server",
            )

    now = _now_iso()
    if ov is None:
        ov = McpServerTenantOverrideDB(
            server_id=rec.id,
            customer_id=tenant_id,
            is_enabled=payload.is_enabled,
            auth_mode="inherit",
            updated_by=str(current_user.id) if current_user.id is not None else None,
            created_at=now,
            updated_at=now,
        )
        db.add(ov)
        prev = False
    else:
        prev = ov.is_enabled
        ov.is_enabled = payload.is_enabled
        ov.updated_by = str(current_user.id) if current_user.id is not None else None
        ov.updated_at = now

    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=tenant_id,
        actor=current_user,
        action="override.toggled",
        reason=payload.reason,
        diff={"tenant_enabled": {"from": prev, "to": payload.is_enabled}},
    )
    await db.commit()
    await db.refresh(ov)

    return _to_summary(
        {
            "id": rec.id, "scope": rec.scope, "customer_id": None, "slug": rec.slug,
            "name": rec.name, "description": rec.description, "endpoint_url": rec.endpoint_url,
            "allowed_hosts": rec.allowed_hosts, "auth_type": rec.auth_type,
            "auth_header_name": rec.auth_header_name, "auth_secret_encrypted": rec.auth_secret_encrypted,
            "is_enabled": rec.is_enabled, "health_status": rec.health_status,
            "last_synced_at": rec.last_synced_at, "created_at": rec.created_at, "updated_at": rec.updated_at,
        },
        customer_name=None,
        override={
            "is_enabled": ov.is_enabled, "auth_mode": ov.auth_mode, "auth_type": ov.auth_type,
            "auth_header_name": ov.auth_header_name, "auth_secret_encrypted": ov.auth_secret_encrypted,
            "health_status": ov.health_status, "last_synced_at": ov.last_synced_at,
        },
        opted_in_count=None,
        redact_sensitive=False,
    )


async def list_mcp_server_tenants(
    db: AsyncSession,
    current_user: User,
    server_id: str,
) -> McpServerTenantAssignmentsResponse:
    """System Admin: list all tenants and their opt-in / tool-enablement status for a generic MCP server."""
    if not _is_sys_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only System Admin can manage tenant assignments for generic MCP servers",
        )
    rec = await _get_server_or_404(db, server_id)
    if rec.scope != "generic":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tenant assignments apply only to generic MCP servers",
        )

    customers = (
        await db.execute(
            select(CustomerDB.id, CustomerDB.name, CustomerDB.domain).order_by(CustomerDB.name.asc())
        )
    ).mappings().all()

    overrides = (
        await db.execute(
            select(
                McpServerTenantOverrideDB.customer_id,
                McpServerTenantOverrideDB.is_enabled,
                McpServerTenantOverrideDB.auth_mode,
                McpServerTenantOverrideDB.auth_secret_encrypted,
                McpServerTenantOverrideDB.health_status,
                McpServerTenantOverrideDB.last_error,
            ).where(McpServerTenantOverrideDB.server_id == rec.id)
        )
    ).mappings().all()
    ov_by_cid = {str(o["customer_id"]): dict(o) for o in overrides}

    non_stale_tools = (
        await db.execute(
            select(McpServerToolDB.id, McpServerToolDB.enabled_for_agent).where(
                McpServerToolDB.server_id == rec.id,
                McpServerToolDB.is_stale.is_(False),
            )
        )
    ).mappings().all()
    total_tools_count = len(non_stale_tools)
    globally_enabled_tool_ids = {
        str(t["id"]) for t in non_stale_tools if bool(t["enabled_for_agent"])
    }

    enabled_tool_counts: Dict[str, int] = {}
    if globally_enabled_tool_ids:
        t_ovs = (
            await db.execute(
                select(
                    McpServerToolTenantOverrideDB.customer_id,
                    func.count(McpServerToolTenantOverrideDB.id),
                )
                .where(
                    McpServerToolTenantOverrideDB.tool_id.in_(list(globally_enabled_tool_ids)),
                    McpServerToolTenantOverrideDB.enabled_for_agent.is_(True),
                )
                .group_by(McpServerToolTenantOverrideDB.customer_id)
            )
        ).all()
        enabled_tool_counts = {str(cid): int(cnt) for cid, cnt in t_ovs}

    items: List[McpServerTenantAssignmentSummary] = []
    for c in customers:
        cid = str(c["id"])
        ov = ov_by_cid.get(cid)
        items.append(
            McpServerTenantAssignmentSummary(
                customer_id=cid,
                customer_name=str(c["name"] or cid),
                customer_domain=c["domain"],
                is_enabled=bool(ov["is_enabled"]) if ov else False,
                auth_mode=ov["auth_mode"] if ov else "inherit",
                has_override_secret=bool(ov["auth_secret_encrypted"]) if ov else False,
                health_status=(ov["health_status"] if ov else rec.health_status) or "untested",
                last_error=(ov["last_error"] if ov else rec.last_error),
                enabled_tools_count=enabled_tool_counts.get(cid, 0),
                total_tools_count=total_tools_count,
            )
        )

    return McpServerTenantAssignmentsResponse(
        server_id=rec.id,
        server_name=rec.name,
        global_enabled=bool(rec.is_enabled),
        items=items,
        total=len(items),
    )


async def bulk_assign_mcp_server_tenants(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: BulkAssignMcpTenantsRequest,
) -> BulkAssignMcpTenantsResponse:
    """System Admin: attach/detach a generic MCP server across one or more tenants."""
    if not _is_sys_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only System Admin can manage tenant assignments for generic MCP servers",
        )
    rec = await _get_server_or_404(db, server_id)
    if rec.scope != "generic":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tenant assignments apply only to generic MCP servers",
        )

    enabling_any = any(item.is_enabled for item in payload.assignments)
    if enabling_any and not (payload.reason and payload.reason.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Audit reason is required when enabling a generic MCP server for tenant(s)",
        )

    target_cids = list({item.customer_id for item in payload.assignments})
    valid_cids = set(
        (
            await db.execute(select(CustomerDB.id).where(CustomerDB.id.in_(target_cids)))
        ).scalars().all()
    )
    existing_ovs = {
        str(o.customer_id): o
        for o in (
            await db.execute(
                select(McpServerTenantOverrideDB).where(
                    McpServerTenantOverrideDB.server_id == rec.id,
                    McpServerTenantOverrideDB.customer_id.in_(target_cids),
                )
            )
        ).scalars().all()
    }

    now = _now_iso()
    updated = 0
    skipped: List[Dict[str, str]] = []

    for item in payload.assignments:
        cid = str(item.customer_id)
        if cid not in valid_cids:
            skipped.append({"customer_id": cid, "reason": "Tenant not found"})
            continue

        ov = existing_ovs.get(cid)
        prev = bool(ov.is_enabled) if ov is not None else False
        if prev == item.is_enabled:
            continue

        if item.is_enabled:
            eff_health = ov.health_status if ov is not None else rec.health_status
            if eff_health == "error":
                skipped.append({
                    "customer_id": cid,
                    "reason": "Health status is 'error' — run Test Connection and pass before enabling",
                })
                continue
            eff_auth_type = (
                ov.auth_type if (ov and ov.auth_mode == "override" and ov.auth_type) else rec.auth_type
            )
            eff_has_secret = (
                bool(ov.auth_secret_encrypted)
                if (ov and ov.auth_mode == "override")
                else bool(rec.auth_secret_encrypted)
            )
            if eff_auth_type in {"bearer", "api_key_header"} and not eff_has_secret:
                skipped.append({
                    "customer_id": cid,
                    "reason": (
                        f"Missing {eff_auth_type} secret — add a global secret via Edit "
                        "or a tenant credential via Override Creds before enabling"
                    ),
                })
                continue

        if ov is None:
            ov = McpServerTenantOverrideDB(
                server_id=rec.id,
                customer_id=cid,
                is_enabled=item.is_enabled,
                auth_mode="inherit",
                updated_by=str(current_user.id) if current_user.id is not None else None,
                created_at=now,
                updated_at=now,
            )
            db.add(ov)
            existing_ovs[cid] = ov
        else:
            ov.is_enabled = item.is_enabled
            ov.updated_by = str(current_user.id) if current_user.id is not None else None
            ov.updated_at = now

        _write_audit(
            db,
            server_id=rec.id,
            server_slug=rec.slug,
            server_scope=rec.scope,
            customer_id=cid,
            actor=current_user,
            action="server.tenant_toggled",
            reason=payload.reason,
            diff={"is_enabled": {"from": prev, "to": item.is_enabled}},
        )
        updated += 1

    if updated > 0:
        await db.commit()

    return BulkAssignMcpTenantsResponse(server_id=rec.id, updated=updated, skipped=skipped)


async def upsert_tenant_override(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: TenantOverrideRequest,
) -> McpServerSummary:
    _require_admin(current_user)
    is_sys = _is_sys_admin(current_user)
    rec = await _get_server_or_404(db, server_id)
    if rec.scope != "generic":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tenant overrides apply only to generic MCP servers",
        )

    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)
    if not tenant_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")

    ov = (
        await db.execute(
            select(McpServerTenantOverrideDB).where(
                McpServerTenantOverrideDB.server_id == rec.id,
                McpServerTenantOverrideDB.customer_id == tenant_id,
            )
        )
    ).scalar_one_or_none()

    if is_sys and payload.is_enabled is True and (ov is None or not ov.is_enabled) and not (payload.reason and payload.reason.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit reason is required when System Admin force-enables a generic server for a tenant",
        )

    now = _now_iso()
    if ov is None:
        ov = McpServerTenantOverrideDB(
            server_id=rec.id,
            customer_id=tenant_id,
            is_enabled=False,
            auth_mode="inherit",
            created_at=now,
            updated_at=now,
        )
        db.add(ov)

    diff: Dict[str, Any] = {"auth_mode": payload.auth_mode}
    if payload.auth_mode == "inherit":
        if ov.auth_secret_encrypted:
            diff["override_secret_purged"] = True
        if ov.oauth_app_id:
            from app.api.studio.mcp_oauth_service import invalidate_connection_for_server_change
            await invalidate_connection_for_server_change(
                db, server_id=rec.id, customer_id=tenant_id, reason="Tenant override reset to inherit"
            )
        ov.auth_mode = "inherit"
        ov.auth_type = None
        ov.auth_header_name = None
        ov.auth_secret_encrypted = None
        ov.oauth_app_id = None
    else:
        if not payload.auth_type:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="auth_type is required when auth_mode is 'override'")
        # Reviewer note: Tenant Admin cannot downgrade required auth to 'none'
        if rec.auth_type != "none" and payload.auth_type == "none":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot downgrade authentication to 'none' on a generic server that requires auth",
            )
        _validate_endpoint_url(rec.endpoint_url, payload.auth_type)
        ov.auth_mode = "override"
        ov.auth_type = payload.auth_type
        ov.auth_header_name = _validate_auth_header(payload.auth_type, payload.auth_header_name or ov.auth_header_name)
        if payload.auth_type == "none":
            ov.auth_secret_encrypted = None
            ov.oauth_app_id = None
        elif payload.auth_type == "oauth2":
            ov.auth_secret_encrypted = None
            if payload.oauth_app_id is not None and payload.oauth_app_id != ov.oauth_app_id:
                if payload.oauth_app_id:
                    app_row = (await db.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == payload.oauth_app_id))).scalar_one_or_none()
                    if app_row is None or str(app_row.customer_id) != str(tenant_id):
                        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected OAuth app does not belong to this tenant")
                ov.oauth_app_id = payload.oauth_app_id or None
                from app.api.studio.mcp_oauth_service import invalidate_connection_for_server_change
                await invalidate_connection_for_server_change(
                    db, server_id=rec.id, customer_id=tenant_id, reason="OAuth app changed — please reconnect"
                )
        elif payload.auth_secret and payload.auth_secret.strip():
            ov.oauth_app_id = None
            ov.auth_secret_encrypted = encrypt_secret(payload.auth_secret)
            diff["override_secret_rotated"] = True
        diff["override_auth_type"] = payload.auth_type

    next_enabled = ov.is_enabled if payload.is_enabled is None else payload.is_enabled
    if next_enabled:
        eff_auth_type = ov.auth_type if ov.auth_mode == "override" and ov.auth_type else rec.auth_type
        eff_has_secret = bool(ov.auth_secret_encrypted) if ov.auth_mode == "override" else bool(rec.auth_secret_encrypted)
        if eff_auth_type in {"bearer", "api_key_header"} and not eff_has_secret:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Auth secret is required to enable this server",
            )
    ov.is_enabled = next_enabled
    ov.updated_by = str(current_user.id) if current_user.id is not None else None
    ov.updated_at = now
    diff["tenant_enabled"] = next_enabled

    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=tenant_id,
        actor=current_user,
        action="override.reset" if payload.auth_mode == "inherit" else "override.updated",
        reason=payload.reason,
        diff=diff,
    )
    await db.commit()
    await db.refresh(ov)

    return _to_summary(
        {
            "id": rec.id, "scope": rec.scope, "customer_id": None, "slug": rec.slug,
            "name": rec.name, "description": rec.description, "endpoint_url": rec.endpoint_url,
            "allowed_hosts": rec.allowed_hosts, "auth_type": rec.auth_type,
            "auth_header_name": rec.auth_header_name, "auth_secret_encrypted": rec.auth_secret_encrypted,
            "is_enabled": rec.is_enabled, "health_status": rec.health_status,
            "last_synced_at": rec.last_synced_at, "created_at": rec.created_at, "updated_at": rec.updated_at,
        },
        customer_name=None,
        override={
            "is_enabled": ov.is_enabled, "auth_mode": ov.auth_mode, "auth_type": ov.auth_type,
            "auth_header_name": ov.auth_header_name, "auth_secret_encrypted": ov.auth_secret_encrypted,
            "health_status": ov.health_status, "last_synced_at": ov.last_synced_at,
        },
        opted_in_count=None,
        redact_sensitive=False,
    )


async def delete_mcp_server(
    db: AsyncSession,
    current_user: User,
    server_id: str,
) -> DeleteMcpServerResponse:
    _require_admin(current_user)
    is_sys = _is_sys_admin(current_user)
    rec = await _get_server_or_404(db, server_id)

    if rec.scope == "generic" and not is_sys:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only System Admin can delete generic MCP servers")
    if rec.scope == "tenant" and not is_sys and str(rec.customer_id) != str(current_user.customer_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")

    # P1-12: Preserve denormalized tombstone snapshot in audit log before hard-deleting server/secrets
    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=rec.customer_id,
        actor=current_user,
        action="server.deleted",
        diff={
            "tombstone": True,
            "server_name": rec.name,
            "server_slug": rec.slug,
            "server_scope": rec.scope,
            "customer_id": rec.customer_id,
            "deleted_at": _now_iso(),
            "purged_secret": bool(rec.auth_secret_encrypted),
        },
    )
    await db.execute(delete(McpServerTenantOverrideDB).where(McpServerTenantOverrideDB.server_id == rec.id))
    await db.delete(rec)
    await db.commit()
    return DeleteMcpServerResponse(id=server_id, deleted=True)


async def list_mcp_audit_logs(
    db: AsyncSession,
    current_user: User,
    *,
    server_id: Optional[str] = None,
    requested_customer_id: Optional[str] = None,
    limit: int = 50,
) -> McpAuditLogListResponse:
    _require_admin(current_user)
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)

    stmt = select(
        McpServerAuditLogDB.id,
        McpServerAuditLogDB.server_id,
        McpServerAuditLogDB.server_slug,
        McpServerAuditLogDB.server_scope,
        McpServerAuditLogDB.customer_id,
        McpServerAuditLogDB.actor_user_id,
        McpServerAuditLogDB.actor_role,
        McpServerAuditLogDB.action,
        McpServerAuditLogDB.reason,
        McpServerAuditLogDB.diff_json,
        McpServerAuditLogDB.created_at,
    )
    if server_id:
        stmt = stmt.where(McpServerAuditLogDB.server_id == server_id)
    if tenant_id is not None:
        stmt = stmt.where(McpServerAuditLogDB.customer_id == tenant_id)

    rows = (
        await db.execute(stmt.order_by(McpServerAuditLogDB.created_at.desc()).limit(min(max(limit, 1), 200)))
    ).mappings().all()
    items = [McpAuditLogSummary(**dict(r)) for r in rows]
    return McpAuditLogListResponse(items=items, total=len(items))
