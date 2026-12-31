"""
External MCP Discovery, Sync, Optional Auto-Sync & In-UI Tool Testing
(EPIC-MCP-001 / STORY-MCP-003 / Issue #12).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.mcp_http_client import (
    MAX_SCHEMA_BYTES,
    McpClientError,
    SYNC_READ_TIMEOUT_S,
    SafeMcpHttpClient,
    TOOL_CALL_TIMEOUT_S,
    scrub_secret,
)
from app.api.studio.mcp_server_schemas import (
    AvailableMcpToolsResponse,
    AvailableMcpToolSummary,
    BulkToggleMcpToolsRequest,
    BulkToggleMcpToolsResponse,
    DeleteMcpToolResponse,
    McpServerResourceListResponse,
    McpServerResourceSummary,
    McpServerToolListResponse,
    McpServerToolSummary,
    SyncMcpServerResponse,
    TestMcpConnectionResponse,
    TestMcpToolResponse,
    ToggleMcpToolRequest,
    UpdateMcpScheduleRequest,
)
from app.api.studio.mcp_servers_service import (
    _is_sys_admin,
    _is_tenant_admin,
    _now_iso,
    _require_admin,
    _require_viewer,
    _resolve_tenant_id,
    _write_audit,
    decrypt_secret,
)
from app.core.types.users import User
from app.models.db_models import (
    CustomerDB,
    McpServerAuditLogDB,
    McpServerDB,
    McpServerResourceDB,
    McpServerTenantOverrideDB,
    McpServerToolDB,
    McpServerToolTenantOverrideDB,
)

logger = logging.getLogger(__name__)

# Bounded in-process concurrency guard & simple rate limiter for Test/Sync/Tool Call
_active_syncs: set[str] = set()
_rate_buckets: Dict[str, List[float]] = {}
_RATE_WINDOW_S = 60.0
_RATE_MAX_CALLS = 20
_RATE_MAX_KEYS = 2048


def compute_schema_hash(input_schema: Optional[Dict[str, Any]]) -> str:
    canonical = json.dumps(input_schema or {}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sha256_json(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _next_run_iso(interval_hours: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=interval_hours)).isoformat()


def _enforce_rate_limit(key: str, max_calls: int = _RATE_MAX_CALLS) -> None:
    now = time.monotonic()
    if len(_rate_buckets) > _RATE_MAX_KEYS:
        cutoff = now - _RATE_WINDOW_S
        for k in list(_rate_buckets.keys()):
            if not _rate_buckets[k] or _rate_buckets[k][-1] < cutoff:
                _rate_buckets.pop(k, None)
    hits = [t for t in _rate_buckets.get(key, []) if now - t < _RATE_WINDOW_S]
    if len(hits) >= max_calls:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded for MCP operations. Please wait a moment and retry.",
        )
    hits.append(now)
    _rate_buckets[key] = hits


async def _load_server_and_context(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    requested_customer_id: Optional[str],
    *,
    allow_designer: bool = False,
) -> Tuple[McpServerDB, Optional[str], Optional[McpServerTenantOverrideDB]]:
    if allow_designer:
        _require_viewer(current_user)
    else:
        _require_admin(current_user)

    rec = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    if rec.scope == "tenant":
        if tenant_id is not None and rec.customer_id != tenant_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")
        if not _is_sys_admin(current_user) and rec.customer_id != current_user.customer_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")
        return rec, rec.customer_id, None

    # Generic server
    ov: Optional[McpServerTenantOverrideDB] = None
    if tenant_id is not None:
        ov = (
            await db.execute(
                select(McpServerTenantOverrideDB).where(
                    McpServerTenantOverrideDB.server_id == rec.id,
                    McpServerTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
    return rec, tenant_id, ov


def _resolve_effective_auth(
    rec: McpServerDB,
    ov: Optional[McpServerTenantOverrideDB],
) -> Tuple[str, Optional[str], Optional[str], bool]:
    """
    Returns (auth_type, auth_header_name, plaintext_secret, is_tenant_override_auth).
    """
    if rec.scope == "generic" and ov is not None and ov.auth_mode == "override":
        auth_type = ov.auth_type or "none"
        secret = decrypt_secret(ov.auth_secret_encrypted) if auth_type != "none" else None
        if auth_type != "none" and not secret:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Tenant auth override requires a valid secret before connecting",
            )
        return auth_type, ov.auth_header_name, secret, True

    auth_type = rec.auth_type or "none"
    secret = decrypt_secret(rec.auth_secret_encrypted) if auth_type != "none" else None
    if auth_type != "none" and not secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Auth secret is required before connecting to this MCP server",
        )
    return auth_type, rec.auth_header_name, secret, False


async def _resolve_effective_auth_async(
    db: AsyncSession,
    rec: McpServerDB,
    ov: Optional[McpServerTenantOverrideDB],
    tenant_id: Optional[str],
    user_id: Optional[str] = None,
) -> Tuple[str, Optional[str], Optional[str], bool]:
    """
    Async wrapper over `_resolve_effective_auth` that also resolves `oauth2`
    bearer tokens strictly scoped to (server, tenant_id, user_id).
    Returns (client_auth_type, auth_header_name, plaintext_secret, is_tenant_override_auth).
    """
    is_override = rec.scope == "generic" and ov is not None and ov.auth_mode == "override"
    raw_auth_type = (ov.auth_type if is_override else rec.auth_type) or "none"
    if raw_auth_type == "oauth2":
        eff_tenant = str(tenant_id or rec.customer_id or "")
        if not eff_tenant:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Select a tenant from the dropdown to resolve OAuth2 token for this generic MCP server",
            )
        eff_app_id = ov.oauth_app_id if is_override else rec.oauth_app_id
        from app.api.studio.mcp_oauth_service import resolve_oauth_bearer_token

        token = await resolve_oauth_bearer_token(
            db,
            server=rec,
            customer_id=eff_tenant,
            oauth_app_id=eff_app_id,
            user_id=user_id,
        )
        return "bearer", None, token, is_override
    return _resolve_effective_auth(rec, ov)


def _enforce_tenant_generic_allowed(
    current_user: User,
    rec: McpServerDB,
    tenant_id: Optional[str],
    ov: Optional[McpServerTenantOverrideDB],
) -> None:
    """Fail-closed: tenant_admin cannot Test/Sync/Call when generic server is globally disabled."""
    if _is_sys_admin(current_user):
        return
    if rec.scope == "generic" and not rec.is_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This generic MCP server is disabled globally by System Admin",
        )


def _write_scheduler_audit(
    db: AsyncSession,
    *,
    rec: McpServerDB,
    action: str,
    diff: Dict[str, Any],
) -> None:
    db.add(
        McpServerAuditLogDB(
            server_id=rec.id,
            server_slug=rec.slug,
            server_scope=rec.scope,
            customer_id=rec.customer_id,
            actor_user_id=None,
            actor_role="system_scheduler",
            action=action,
            reason="Scheduled auto-sync",
            diff_json=diff,
            created_at=_now_iso(),
        )
    )


async def test_mcp_server_connection(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    requested_customer_id: Optional[str] = None,
) -> TestMcpConnectionResponse:
    rec, tenant_id, ov = await _load_server_and_context(db, current_user, server_id, requested_customer_id)
    if getattr(rec, "server_kind", "external") == "hosted":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Outbound connection test is only available for external MCP servers",
        )
    _enforce_tenant_generic_allowed(current_user, rec, tenant_id, ov)
    _enforce_rate_limit(f"test:{current_user.id}:{rec.id}")

    auth_type, auth_header, secret, using_override = await _resolve_effective_auth_async(
        db,
        rec,
        ov,
        tenant_id,
        user_id=str(current_user.id) if (current_user is not None and current_user.id is not None) else None,
    )
    client = SafeMcpHttpClient(
        endpoint_url=rec.endpoint_url,
        allowed_hosts=list(rec.allowed_hosts or []),
        auth_type=auth_type,
        auth_header_name=auth_header,
        secret=secret,
        read_timeout_s=SYNC_READ_TIMEOUT_S,
    )

    now_ts = _now_iso()
    stages: List[Dict[str, Any]] = []
    try:
        res = await client.test_connection()
        health = "healthy"
        err_msg = None
        err_code = None
        proto = res.protocol_version
        caps = res.capabilities
        latency = res.latency_ms
        stages = list(res.stages or [])
    except McpClientError as exc:
        health = "error"
        err_msg = scrub_secret(str(exc), secret)
        err_code = exc.code
        proto = None
        caps = {}
        latency = 0
        stages = list(exc.stages or [])

    # Persist health on appropriate layer (never mutate global health for tenant override test)
    if rec.scope == "generic" and tenant_id is not None and (using_override or not _is_sys_admin(current_user)):
        if ov is None:
            ov = McpServerTenantOverrideDB(server_id=rec.id, customer_id=tenant_id, is_enabled=False, auth_mode="inherit")
            db.add(ov)
        ov.health_status = health
        ov.last_error = err_msg
        ov.last_tested_at = now_ts
        ov.updated_at = now_ts
    else:
        rec.health_status = health
        rec.last_error = err_msg
        rec.last_tested_at = now_ts
        rec.updated_at = now_ts

    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=tenant_id,
        actor=current_user,
        action="server.connection_tested",
        diff={"health_status": health, "error_code": err_code, "latency_ms": latency, "using_override": using_override},
    )
    await db.commit()

    return TestMcpConnectionResponse(
        server_id=rec.id,
        health_status=health,
        latency_ms=latency,
        protocol_version=proto,
        capabilities=caps,
        last_tested_at=now_ts,
        error=err_msg,
        error_code=err_code,
        stages=stages,  # type: ignore[arg-type]
    )


def _extract_mcp_tool_category(item: Dict[str, Any]) -> Optional[str]:
    """Extract optional category/tag metadata sent by upstream MCP servers without affecting schema_hash."""
    raw: Any = item.get("category")
    if not raw and isinstance(item.get("annotations"), dict):
        raw = item["annotations"].get("category")
    if not raw and isinstance(item.get("_meta"), dict):
        raw = item["_meta"].get("category")
    if not raw and isinstance(item.get("tags"), list) and item["tags"]:
        raw = item["tags"][0]
    if not raw and isinstance(item.get("annotations"), dict):
        ann_tags = item["annotations"].get("tags")
        if isinstance(ann_tags, list) and ann_tags:
            raw = ann_tags[0]
    if not isinstance(raw, str):
        return None
    cleaned = sanitize_mcp_text(raw.strip(), max_len=128).strip()
    return cleaned or None


async def _apply_sync_results(
    db: AsyncSession,
    rec: McpServerDB,
    tools_payload: List[Dict[str, Any]],
    resources_payload: List[Dict[str, Any]],
    now_ts: str,
) -> Tuple[int, int, int, int, int]:
    """Upsert discovered tools/resources atomically, auto-pause on schema drift, soft-mark missing stale."""
    existing_tools = {
        t.name: t
        for t in (await db.execute(select(McpServerToolDB).where(McpServerToolDB.server_id == rec.id))).scalars().all()
    }
    seen_tool_names: set[str] = set()
    added = 0
    updated = 0
    schema_changed = 0

    for item in tools_payload:
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 255 or name in seen_tool_names:
            continue
        seen_tool_names.add(name)
        desc = str(item.get("description") or "")[:4000] or None
        raw_schema = item.get("inputSchema") if isinstance(item.get("inputSchema"), dict) else {}
        if len(json.dumps(raw_schema, separators=(",", ":")).encode("utf-8")) > MAX_SCHEMA_BYTES:
            raw_schema = {"type": "object", "_truncated": True}
        new_hash = compute_schema_hash(raw_schema)
        category = _extract_mcp_tool_category(item)

        existing = existing_tools.get(name)
        if existing is None:
            db.add(
                McpServerToolDB(
                    server_id=rec.id,
                    name=name,
                    category=category,
                    description=desc,
                    input_schema=raw_schema,
                    schema_hash=new_hash,
                    # Default OFF (fail-closed)
                    enabled_for_agent=False,
                    exposed_via_gateway=False,
                    is_stale=False,
                    created_at=now_ts,
                    updated_at=now_ts,
                )
            )
            added += 1
        else:
            was_stale = existing.is_stale
            hash_changed = existing.schema_hash != new_hash
            existing.category = category
            existing.description = desc
            existing.input_schema = raw_schema
            existing.is_stale = False
            existing.removed_at = None
            existing.updated_at = now_ts
            if hash_changed:
                existing.schema_hash = new_hash
                existing.schema_changed_at = now_ts
                # Q3: Fail-closed — auto-pause toggles on schema drift
                existing.enabled_for_agent = False
                existing.exposed_via_gateway = False
                schema_changed += 1
            elif was_stale:
                # Reappearing tool stays OFF until admin explicitly re-enables
                existing.enabled_for_agent = False
                existing.exposed_via_gateway = False
                updated += 1
            else:
                updated += 1

    # Q2: Soft-mark missing tools stale (fail-closed)
    marked_stale = 0
    for name, existing in existing_tools.items():
        if name not in seen_tool_names and not existing.is_stale:
            existing.is_stale = True
            existing.enabled_for_agent = False
            existing.exposed_via_gateway = False
            existing.removed_at = now_ts
            existing.updated_at = now_ts
            marked_stale += 1

    # Resources upsert + stale marking
    existing_res = {
        r.uri: r
        for r in (
            await db.execute(select(McpServerResourceDB).where(McpServerResourceDB.server_id == rec.id))
        ).scalars().all()
    }
    seen_uris: set[str] = set()
    for item in resources_payload:
        uri = str(item.get("uri") or "").strip()
        if not uri or len(uri) > 1024 or uri in seen_uris:
            continue
        seen_uris.add(uri)
        r_name = str(item.get("name") or uri)[:255]
        mime = str(item.get("mimeType") or "")[:255] or None
        desc = str(item.get("description") or "")[:4000] or None
        ex_r = existing_res.get(uri)
        if ex_r is None:
            db.add(
                McpServerResourceDB(
                    server_id=rec.id,
                    uri=uri,
                    uri_hash=hashlib.sha256(uri.encode("utf-8")).hexdigest(),
                    name=r_name,
                    mime_type=mime,
                    description=desc,
                    is_stale=False,
                    created_at=now_ts,
                    updated_at=now_ts,
                )
            )
        else:
            ex_r.name = r_name
            ex_r.mime_type = mime
            ex_r.description = desc
            ex_r.is_stale = False
            ex_r.updated_at = now_ts

    for uri, ex_r in existing_res.items():
        if uri not in seen_uris and not ex_r.is_stale:
            ex_r.is_stale = True
            ex_r.updated_at = now_ts

    return added, updated, schema_changed, marked_stale, len(seen_uris)


async def sync_mcp_server(
    db: AsyncSession,
    current_user: Optional[User],
    server_id: str,
    requested_customer_id: Optional[str] = None,
    *,
    is_scheduler: bool = False,
) -> SyncMcpServerResponse:
    if is_scheduler:
        # P1-13: Auto-sync may run metadata-only for disabled servers when opted in,
        # never auto-enabling the server or its tools. Skip servers needing re-auth.
        rec = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
        if not rec or getattr(rec, "server_kind", "external") != "external" or not rec.auto_sync_enabled or rec.health_status == "needs_reauth":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not available for auto-sync")
        tenant_id = rec.customer_id
        ov = None
    else:
        assert current_user is not None
        rec, tenant_id, ov = await _load_server_and_context(db, current_user, server_id, requested_customer_id)
        if getattr(rec, "server_kind", "external") == "hosted":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Outbound sync is only available for external MCP servers",
            )
        _enforce_tenant_generic_allowed(current_user, rec, tenant_id, ov)
        _enforce_rate_limit(f"sync:{current_user.id}:{rec.id}")

    if rec.id in _active_syncs:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A sync is already in progress for this MCP server",
        )

    auth_type, auth_header, secret, using_override = await _resolve_effective_auth_async(
        db,
        rec,
        ov,
        tenant_id,
        user_id=str(current_user.id) if (current_user is not None and current_user.id is not None) else None,
    )
    # Q1: Generic server with tenant auth override verifies connectivity/health only (no catalog mutation)
    connectivity_only = (
        rec.scope == "generic"
        and not is_scheduler
        and tenant_id is not None
        and (using_override or not _is_sys_admin(current_user))  # type: ignore[arg-type]
    )
    scope_mode = "tenant_connectivity_only" if connectivity_only else ("global" if rec.scope == "generic" else "tenant")

    # Race-safety snapshot
    snapshot_url = rec.endpoint_url
    snapshot_updated_at = rec.updated_at

    _active_syncs.add(rec.id)
    now_ts = _now_iso()
    try:
        client = SafeMcpHttpClient(
            endpoint_url=rec.endpoint_url,
            allowed_hosts=list(rec.allowed_hosts or []),
            auth_type=auth_type,
            auth_header_name=auth_header,
            secret=secret,
            read_timeout_s=SYNC_READ_TIMEOUT_S,
        )
        stages: List[Dict[str, Any]] = []
        sync_truncated = False
        try:
            res = await client.discover()
            health = "degraded" if res.degraded else "healthy"
            err_msg = None
            err_code = None
            warnings = res.warnings
            sync_truncated = bool(res.truncated)
            tools_payload = res.tools
            resources_payload = res.resources
            stages = list(res.stages or [])
        except McpClientError as exc:
            health = "error"
            err_msg = scrub_secret(str(exc), secret)
            err_code = exc.code
            warnings = []
            tools_payload = []
            resources_payload = []
            stages = list(exc.stages or [])

        # Re-read server to guard against concurrent URL change / delete
        fresh = (await db.execute(select(McpServerDB).where(McpServerDB.id == rec.id))).scalar_one_or_none()
        if not fresh or fresh.endpoint_url != snapshot_url or fresh.updated_at != snapshot_updated_at:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="MCP server changed or was deleted during sync; please retry",
            )

        added = updated = schema_changed = marked_stale = resources_count = 0
        last_synced_out: Optional[str] = None

        if connectivity_only:
            fresh_ov = (
                await db.execute(
                    select(McpServerTenantOverrideDB).where(
                        McpServerTenantOverrideDB.server_id == fresh.id,
                        McpServerTenantOverrideDB.customer_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if fresh_ov is None:
                fresh_ov = McpServerTenantOverrideDB(
                    server_id=fresh.id,
                    customer_id=tenant_id,
                    is_enabled=False,
                    auth_mode="inherit",
                )
                db.add(fresh_ov)
            fresh_ov.health_status = health
            fresh_ov.last_error = err_msg
            fresh_ov.last_tested_at = now_ts
            if health in ("healthy", "degraded"):
                fresh_ov.last_synced_at = now_ts
                last_synced_out = now_ts
            fresh_ov.updated_at = now_ts
        else:
            if health in ("healthy", "degraded"):
                added, updated, schema_changed, marked_stale, resources_count = await _apply_sync_results(
                    db, fresh, tools_payload, resources_payload, now_ts
                )
                fresh.last_synced_at = now_ts
                last_synced_out = now_ts
            fresh.health_status = health
            fresh.last_error = err_msg
            fresh.last_tested_at = now_ts
            if fresh.auto_sync_enabled:
                fresh.next_sync_at = _next_run_iso(int(fresh.auto_sync_interval_hours or 24))
            fresh.updated_at = now_ts

        diff = {
            "scope_mode": scope_mode,
            "health_status": health,
            "added": added,
            "updated": updated,
            "schema_changed": schema_changed,
            "marked_stale": marked_stale,
            "resources_count": resources_count,
            "sync_truncated": sync_truncated,
            "error_code": err_code,
        }
        if is_scheduler:
            _write_scheduler_audit(db, rec=fresh, action="server.auto_synced", diff=diff)
        else:
            assert current_user is not None
            _write_audit(
                db,
                server_id=fresh.id,
                server_slug=fresh.slug,
                server_scope=fresh.scope,
                customer_id=tenant_id,
                actor=current_user,
                action="server.synced",
                diff=diff,
            )
        await db.commit()

        return SyncMcpServerResponse(
            server_id=fresh.id,
            scope_mode=scope_mode,  # type: ignore[arg-type]
            health_status=health,
            added=added,
            updated=updated,
            schema_changed=schema_changed,
            marked_stale=marked_stale,
            resources_count=resources_count,
            last_synced_at=last_synced_out,
            last_tested_at=now_ts,
            warnings=warnings,
            sync_truncated=sync_truncated,
            error=err_msg,
            error_code=err_code,
            stages=stages,  # type: ignore[arg-type]
        )
    finally:
        _active_syncs.discard(rec.id)


async def update_mcp_schedule(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: UpdateMcpScheduleRequest,
) -> Dict[str, Any]:
    _require_admin(current_user)
    rec = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    if rec.scope == "generic" and not _is_sys_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only System Admin can configure auto-sync schedule for generic MCP servers",
        )
    if rec.scope == "tenant" and not _is_sys_admin(current_user) and rec.customer_id != current_user.customer_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")

    rec.auto_sync_enabled = bool(payload.auto_sync_enabled)
    rec.auto_sync_interval_hours = int(payload.auto_sync_interval_hours)
    rec.next_sync_at = _next_run_iso(rec.auto_sync_interval_hours) if rec.auto_sync_enabled else None
    rec.updated_at = _now_iso()

    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=rec.customer_id,
        actor=current_user,
        action="server.schedule_updated",
        diff={
            "auto_sync_enabled": rec.auto_sync_enabled,
            "auto_sync_interval_hours": rec.auto_sync_interval_hours,
            "next_sync_at": rec.next_sync_at,
        },
    )
    await db.commit()
    return {
        "server_id": rec.id,
        "auto_sync_enabled": rec.auto_sync_enabled,
        "auto_sync_interval_hours": rec.auto_sync_interval_hours,
        "next_sync_at": rec.next_sync_at,
    }


async def list_mcp_server_tools(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    requested_customer_id: Optional[str] = None,
) -> McpServerToolListResponse:
    rec, tenant_id, ov = await _load_server_and_context(
        db, current_user, server_id, requested_customer_id, allow_designer=True
    )
    is_sys = _is_sys_admin(current_user)
    is_designer = not is_sys and not _is_tenant_admin(current_user)

    # workflow_designer can only inspect effectively enabled servers
    server_effective_on = rec.is_enabled and (
        rec.scope == "tenant" or (ov is not None and ov.is_enabled)
    )
    if is_designer and not server_effective_on:
        return McpServerToolListResponse(items=[], total=0, context_mode="tenant", customer_id=tenant_id)

    rows = (
        await db.execute(
            select(McpServerToolDB)
            .where(McpServerToolDB.server_id == rec.id)
            .order_by(McpServerToolDB.is_stale.asc(), McpServerToolDB.name.asc())
        )
    ).scalars().all()

    overrides_by_tool: Dict[str, McpServerToolTenantOverrideDB] = {}
    if rec.scope == "generic" and tenant_id is not None and rows:
        t_ovs = (
            await db.execute(
                select(McpServerToolTenantOverrideDB).where(
                    McpServerToolTenantOverrideDB.tool_id.in_([r.id for r in rows]),
                    McpServerToolTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).scalars().all()
        overrides_by_tool = {o.tool_id: o for o in t_ovs}

    customer_name: Optional[str] = None
    if tenant_id is not None:
        customer_name = (
            await db.execute(select(CustomerDB.name).where(CustomerDB.id == tenant_id))
        ).scalar_one_or_none()

    context_mode = "global" if (rec.scope == "generic" and tenant_id is None) else "tenant"
    items: List[McpServerToolSummary] = []

    for t in rows:
        t_ov = overrides_by_tool.get(t.id)
        if rec.scope == "generic" and context_mode == "tenant":
            t_agent = bool(t_ov.enabled_for_agent) if t_ov else False
            t_gw = bool(t_ov.exposed_via_gateway) if t_ov else False
            eff_agent = (not t.is_stale) and bool(t.enabled_for_agent) and t_agent
            eff_gw = (not t.is_stale) and bool(t.exposed_via_gateway) and t_gw
        else:
            t_agent = None
            t_gw = None
            eff_agent = (not t.is_stale) and bool(t.enabled_for_agent)
            eff_gw = (not t.is_stale) and bool(t.exposed_via_gateway)

        # workflow_designer sees ONLY effectively enabled, non-stale tools
        if is_designer and (t.is_stale or not eff_agent):
            continue

        items.append(
            McpServerToolSummary(
                id=t.id,
                server_id=t.server_id,
                name=t.name,
                category=t.category,
                description=t.description,
                input_schema=dict(t.input_schema or {}),
                schema_hash=t.schema_hash,
                global_enabled_for_agent=bool(t.enabled_for_agent),
                global_exposed_via_gateway=bool(t.exposed_via_gateway),
                tenant_enabled_for_agent=t_agent,
                tenant_exposed_via_gateway=t_gw,
                enabled_for_agent=eff_agent,
                exposed_via_gateway=eff_gw,
                is_stale=bool(t.is_stale),
                schema_changed_at=t.schema_changed_at,
                removed_at=t.removed_at,
                created_at=t.created_at,
                updated_at=t.updated_at,
            )
        )

    return McpServerToolListResponse(
        items=items,
        total=len(items),
        context_mode=context_mode,  # type: ignore[arg-type]
        customer_id=tenant_id,
        customer_name="All Tenants" if context_mode == "global" else customer_name,
    )


async def toggle_mcp_server_tool(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    tool_id: str,
    payload: ToggleMcpToolRequest,
) -> McpServerToolSummary:
    rec, tenant_id, _ = await _load_server_and_context(db, current_user, server_id, payload.customer_id)
    tool = (
        await db.execute(
            select(McpServerToolDB).where(McpServerToolDB.id == tool_id, McpServerToolDB.server_id == rec.id)
        )
    ).scalar_one_or_none()
    if not tool:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP tool not found")

    if tool.is_stale and (payload.enabled_for_agent is True or payload.exposed_via_gateway is True):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot enable a tool that is missing from the upstream MCP server",
        )

    diff: Dict[str, Any] = {"tool_name": tool.name}
    t_ov: Optional[McpServerToolTenantOverrideDB] = None

    if rec.scope == "generic" and tenant_id is not None:
        # Fail-closed: tenant_admin cannot enable a generic tool when global allow is OFF
        if payload.enabled_for_agent is True and not tool.enabled_for_agent:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This tool is disabled globally for Agents by System Admin",
            )
        if payload.exposed_via_gateway is True and not tool.exposed_via_gateway:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This tool is disabled globally for Gateway MCP by System Admin",
            )

        t_ov = (
            await db.execute(
                select(McpServerToolTenantOverrideDB).where(
                    McpServerToolTenantOverrideDB.tool_id == tool.id,
                    McpServerToolTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if t_ov is None:
            t_ov = McpServerToolTenantOverrideDB(
                tool_id=tool.id,
                customer_id=tenant_id,
                enabled_for_agent=False,
                exposed_via_gateway=False,
            )
            db.add(t_ov)

        if payload.enabled_for_agent is not None:
            diff["tenant_enabled_for_agent"] = payload.enabled_for_agent
            t_ov.enabled_for_agent = payload.enabled_for_agent
        if payload.exposed_via_gateway is not None:
            diff["tenant_exposed_via_gateway"] = payload.exposed_via_gateway
            t_ov.exposed_via_gateway = payload.exposed_via_gateway
        t_ov.updated_by = str(current_user.id)
        t_ov.updated_at = _now_iso()
    else:
        if payload.enabled_for_agent is not None:
            diff["enabled_for_agent"] = payload.enabled_for_agent
            tool.enabled_for_agent = payload.enabled_for_agent
        if payload.exposed_via_gateway is not None:
            diff["exposed_via_gateway"] = payload.exposed_via_gateway
            tool.exposed_via_gateway = payload.exposed_via_gateway
        tool.updated_at = _now_iso()

    action = "tool.toggled_agent" if payload.enabled_for_agent is not None else "tool.toggled_gateway"
    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=tenant_id,
        actor=current_user,
        action=action,
        diff=diff,
    )
    await db.commit()
    await db.refresh(tool)

    if rec.scope == "generic" and tenant_id is not None and t_ov is not None:
        eff_agent = (not tool.is_stale) and bool(tool.enabled_for_agent) and bool(t_ov.enabled_for_agent)
        eff_gw = (not tool.is_stale) and bool(tool.exposed_via_gateway) and bool(t_ov.exposed_via_gateway)
        t_agent: Optional[bool] = bool(t_ov.enabled_for_agent)
        t_gw: Optional[bool] = bool(t_ov.exposed_via_gateway)
    else:
        eff_agent = (not tool.is_stale) and bool(tool.enabled_for_agent)
        eff_gw = (not tool.is_stale) and bool(tool.exposed_via_gateway)
        t_agent = None
        t_gw = None

    return McpServerToolSummary(
        id=tool.id,
        server_id=tool.server_id,
        name=tool.name,
        category=tool.category,
        description=tool.description,
        input_schema=dict(tool.input_schema or {}),
        schema_hash=tool.schema_hash,
        global_enabled_for_agent=bool(tool.enabled_for_agent),
        global_exposed_via_gateway=bool(tool.exposed_via_gateway),
        tenant_enabled_for_agent=t_agent,
        tenant_exposed_via_gateway=t_gw,
        enabled_for_agent=eff_agent,
        exposed_via_gateway=eff_gw,
        is_stale=bool(tool.is_stale),
        schema_changed_at=tool.schema_changed_at,
        removed_at=tool.removed_at,
        created_at=tool.created_at,
        updated_at=tool.updated_at,
    )


async def bulk_toggle_mcp_server_tools(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: BulkToggleMcpToolsRequest,
) -> BulkToggleMcpToolsResponse:
    """Bulk enable/disable MCP tools atomically, respecting stale & generic dual-gate checks."""
    rec, tenant_id, _ = await _load_server_and_context(db, current_user, server_id, payload.customer_id)
    if payload.enabled_for_agent is None and payload.exposed_via_gateway is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide enabled_for_agent and/or exposed_via_gateway",
        )

    target_ids = list(dict.fromkeys(payload.tool_ids))
    tools = (
        await db.execute(
            select(McpServerToolDB).where(
                McpServerToolDB.server_id == rec.id,
                McpServerToolDB.id.in_(target_ids),
            )
        )
    ).scalars().all()
    tools_by_id = {str(t.id): t for t in tools}

    is_tenant_on_generic = rec.scope == "generic" and tenant_id is not None
    existing_ovs: Dict[str, McpServerToolTenantOverrideDB] = {}
    if is_tenant_on_generic and tools_by_id:
        ov_rows = (
            await db.execute(
                select(McpServerToolTenantOverrideDB).where(
                    McpServerToolTenantOverrideDB.tool_id.in_(list(tools_by_id.keys())),
                    McpServerToolTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).scalars().all()
        existing_ovs = {str(o.tool_id): o for o in ov_rows}

    now = _now_iso()
    updated = 0
    skipped = 0

    for tid in target_ids:
        tool = tools_by_id.get(tid)
        if not tool:
            skipped += 1
            continue
        if tool.is_stale and (payload.enabled_for_agent is True or payload.exposed_via_gateway is True):
            skipped += 1
            continue

        if is_tenant_on_generic:
            assert tenant_id is not None
            if payload.enabled_for_agent is True and not tool.enabled_for_agent:
                skipped += 1
                continue
            if payload.exposed_via_gateway is True and not tool.exposed_via_gateway:
                skipped += 1
                continue
            t_ov = existing_ovs.get(tid)
            if t_ov is None:
                t_ov = McpServerToolTenantOverrideDB(
                    tool_id=tool.id,
                    customer_id=tenant_id,
                    enabled_for_agent=False,
                    exposed_via_gateway=False,
                )
                db.add(t_ov)
                existing_ovs[tid] = t_ov
            if payload.enabled_for_agent is not None:
                t_ov.enabled_for_agent = payload.enabled_for_agent
            if payload.exposed_via_gateway is not None:
                t_ov.exposed_via_gateway = payload.exposed_via_gateway
            t_ov.updated_by = str(current_user.id)
            t_ov.updated_at = now
        else:
            if payload.enabled_for_agent is not None:
                tool.enabled_for_agent = payload.enabled_for_agent
            if payload.exposed_via_gateway is not None:
                tool.exposed_via_gateway = payload.exposed_via_gateway
            tool.updated_at = now
        updated += 1

    if updated > 0:
        _write_audit(
            db,
            server_id=rec.id,
            server_slug=rec.slug,
            server_scope=rec.scope,
            customer_id=tenant_id,
            actor=current_user,
            action="tools.bulk_toggled",
            diff={
                "updated": updated,
                "skipped": skipped,
                "enabled_for_agent": payload.enabled_for_agent,
                "exposed_via_gateway": payload.exposed_via_gateway,
            },
        )
        await db.commit()

    return BulkToggleMcpToolsResponse(server_id=rec.id, updated=updated, skipped=skipped)


async def delete_stale_mcp_tool(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    tool_id: str,
) -> DeleteMcpToolResponse:
    _require_admin(current_user)
    rec = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")
    if rec.scope == "generic" and not _is_sys_admin(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only System Admin can remove generic tools")
    if rec.scope == "tenant" and not _is_sys_admin(current_user) and rec.customer_id != current_user.customer_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")

    tool = (
        await db.execute(
            select(McpServerToolDB).where(McpServerToolDB.id == tool_id, McpServerToolDB.server_id == rec.id)
        )
    ).scalar_one_or_none()
    if not tool:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP tool not found")
    if not tool.is_stale:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only missing/stale tools can be manually removed",
        )

    t_name = tool.name
    await db.delete(tool)
    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=rec.customer_id,
        actor=current_user,
        action="tool.removed",
        diff={"tool_name": t_name},
    )
    await db.commit()
    return DeleteMcpToolResponse(id=tool_id, deleted=True)


async def list_mcp_server_resources(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    requested_customer_id: Optional[str] = None,
) -> McpServerResourceListResponse:
    rec, _, _ = await _load_server_and_context(
        db, current_user, server_id, requested_customer_id, allow_designer=True
    )
    rows = (
        await db.execute(
            select(McpServerResourceDB)
            .where(McpServerResourceDB.server_id == rec.id)
            .order_by(McpServerResourceDB.is_stale.asc(), McpServerResourceDB.name.asc())
        )
    ).scalars().all()
    items = [
        McpServerResourceSummary(
            id=r.id,
            server_id=r.server_id,
            uri=r.uri,
            name=r.name,
            mime_type=r.mime_type,
            description=r.description,
            is_stale=bool(r.is_stale),
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]
    return McpServerResourceListResponse(items=items, total=len(items))


async def test_mcp_server_tool(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    tool_id: str,
    arguments: Dict[str, Any],
    requested_customer_id: Optional[str] = None,
    reason: Optional[str] = None,
) -> TestMcpToolResponse:
    rec, tenant_id, ov = await _load_server_and_context(db, current_user, server_id, requested_customer_id)
    is_sys = _is_sys_admin(current_user)
    _enforce_rate_limit(f"call:{current_user.id}:{rec.id}")

    tool = (
        await db.execute(
            select(McpServerToolDB).where(McpServerToolDB.id == tool_id, McpServerToolDB.server_id == rec.id)
        )
    ).scalar_one_or_none()
    if not tool:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP tool not found")
    if tool.is_stale:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot run a tool that is missing from the upstream MCP server",
        )

    server_effective_on = rec.is_enabled and (rec.scope == "tenant" or (ov is not None and ov.is_enabled))
    if not server_effective_on:
        if not is_sys:
            _enforce_tenant_generic_allowed(current_user, rec, tenant_id, ov)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Enable this MCP server before running live tool calls",
            )
        if not reason or not reason.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Audit reason is required when System Admin tests a tool on a disabled server",
            )

    auth_type, auth_header, secret, _ = await _resolve_effective_auth_async(
        db, rec, ov, tenant_id, user_id=str(current_user.id) if current_user.id is not None else None
    )
    trace_id = str(uuid.uuid4())
    client = SafeMcpHttpClient(
        endpoint_url=rec.endpoint_url,
        allowed_hosts=list(rec.allowed_hosts or []),
        auth_type=auth_type,
        auth_header_name=auth_header,
        secret=secret,
        read_timeout_s=TOOL_CALL_TIMEOUT_S,
        correlation_headers={
            "X-Correlation-Id": trace_id,
            "X-Gateway-Hop-Count": "1",
        },
    )

    try:
        res = await client.call_tool(tool.name, arguments or {})
    except McpClientError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=scrub_secret(str(exc), secret)) from exc

    # Re-verify server still exists (in-flight delete guard)
    still_exists = (await db.execute(select(McpServerDB.id).where(McpServerDB.id == rec.id))).scalar_one_or_none()
    if not still_exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server was deleted during tool call")

    input_sha256 = _sha256_json(arguments or {})
    output_sha256 = _sha256_json(res.content or res.protocol_error or "")
    provenance = "external_grounded" if not res.is_error and not res.protocol_error else "unknown"

    # Structured runtime telemetry (no raw secrets or sensitive payloads)
    logger.info(
        "mcp_tool_call_telemetry",
        extra={
            "trace_id": trace_id,
            "correlation_id": trace_id,
            "parent_span": None,
            "hop_count": 1,
            "call_chain": ["ui_test", rec.slug, tool.name],
            "retry_count": 0,
            "origin": "ui_test",
            "server_id": rec.id,
            "server_slug": rec.slug,
            "server_scope": rec.scope,
            "tool_name": tool.name,
            "customer_id": tenant_id,
            "input_sha256": input_sha256,
            "output_sha256": output_sha256,
            "latency_ms": res.latency_ms,
            "status": "error" if (res.is_error or res.protocol_error) else "ok",
            "error_code": res.error_code,
            "provenance": provenance,
        },
    )

    _write_audit(
        db,
        server_id=rec.id,
        server_slug=rec.slug,
        server_scope=rec.scope,
        customer_id=tenant_id,
        actor=current_user,
        action="tool.test_called",
        reason=reason,
        diff={
            "tool_name": tool.name,
            "trace_id": trace_id,
            "is_error": res.is_error,
            "error_code": res.error_code,
            "latency_ms": res.latency_ms,
        },
    )
    await db.commit()

    return TestMcpToolResponse(
        tool_id=tool.id,
        tool_name=tool.name,
        content=res.content,
        is_error=res.is_error,
        protocol_error=res.protocol_error,
        error_code=res.error_code,
        latency_ms=res.latency_ms,
        trace_id=trace_id,
        truncated=res.truncated,
    )


async def run_due_auto_syncs(session_factory) -> int:
    """
    Atomically claim and sync MCP servers with `auto_sync_enabled=True` whose
    next_sync_at <= now (P1-13: runs metadata-only even if server is disabled;
    never auto-enables servers or tools).
    """
    now_iso = _now_iso()
    due_ids: List[str] = []
    async with session_factory() as db:
        rows = (
            await db.execute(
                select(McpServerDB.id, McpServerDB.auto_sync_interval_hours).where(
                    McpServerDB.server_kind == "external",
                    McpServerDB.auto_sync_enabled.is_(True),
                    McpServerDB.health_status != "needs_reauth",
                    or_(McpServerDB.next_sync_at.is_(None), McpServerDB.next_sync_at <= now_iso),
                )
            )
        ).all()
        for srv_id, interval_h in rows:
            # Advance next_sync_at first so sibling workers don't pick up the same server
            srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == srv_id))).scalar_one_or_none()
            if srv and srv.auto_sync_enabled and srv.health_status != "needs_reauth":
                srv.next_sync_at = _next_run_iso(int(interval_h or 24))
                due_ids.append(str(srv.id))
        if due_ids:
            await db.commit()

    synced = 0
    for srv_id in due_ids:
        try:
            async with session_factory() as db:
                await sync_mcp_server(db, None, srv_id, is_scheduler=True)
                synced += 1
        except Exception as exc:
            logger.warning("mcp_auto_sync_failed server_id=%s err=%s", srv_id, exc)
    return synced


async def start_mcp_auto_sync_loop(session_factory, poll_interval_s: int = 300) -> None:
    """Lightweight periodic loop for optional per-server MCP auto-sync (default poll: 5 min)."""
    while True:
        await asyncio.sleep(poll_interval_s)
        try:
            await run_due_auto_syncs(session_factory)
        except Exception as exc:
            logger.warning("mcp_auto_sync_loop_error err=%s", exc)


# ==============================================================================
# STORY-MCP-004 (Issue #13): Agent MCP Tool Naming, Live Gate, Picker & Exec
# ==============================================================================

MCP_DESCRIPTION_MAX_CHARS = 1000
MCP_OBSERVATION_MAX_CHARS = 2000
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_NON_LLM_TOOL_CHAR_RE = re.compile(r"[^a-zA-Z0-9_-]")


def build_mcp_llm_tool_name(scope: str, server_slug: str, tool_name: str) -> str:
    """
    Canonical collision-free MCP tool name helper shared by Agents (#13) and
    Gateway MCP federation (#15). Matches `^[a-zA-Z0-9_-]{1,64}$`.
    Uses `mcp_g_<server_slug>__<tool_name>` / `mcp_t_<server_slug>__<tool_name>`,
    appending a deterministic 6-char SHA-256 suffix when normalized or > 64 chars.
    """
    prefix = "mcp_g_" if scope == "generic" else "mcp_t_"
    raw = f"{prefix}{server_slug}__{tool_name}"
    normalized = _NON_LLM_TOOL_CHAR_RE.sub("_", raw)
    if normalized == raw and 1 <= len(normalized) <= 64:
        return normalized
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]
    stem = (normalized or prefix)[:57]
    return f"{stem}_{digest}"


# P1-10: Shared alias for future Gateway MCP federation (#15).
build_canonical_mcp_tool_name = build_mcp_llm_tool_name


def sanitize_mcp_text(
    text: Optional[str],
    *,
    max_len: int,
    secret: Optional[str] = None,
) -> str:
    """Scrub secrets, strip control characters, and enforce prompt-injection length caps."""
    if not text:
        return ""
    cleaned = scrub_secret(str(text), secret) if secret else str(text)
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def sanitize_mcp_value(value: Any, *, secret: Optional[str] = None, _depth: int = 0) -> Any:
    """Recursively scrub secrets and control chars from MCP JSON payloads."""
    if _depth > 8 or value is None:
        return value
    if isinstance(value, str):
        cleaned = scrub_secret(value, secret) if secret else value
        return _CONTROL_CHARS_RE.sub("", cleaned)
    if isinstance(value, list):
        return [sanitize_mcp_value(v, secret=secret, _depth=_depth + 1) for v in value]
    if isinstance(value, dict):
        return {k: sanitize_mcp_value(v, secret=secret, _depth=_depth + 1) for k, v in value.items()}
    return value


def sanitize_mcp_input_schema(schema: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Return a clean copy of an MCP JSON schema with property descriptions capped/sanitized."""
    base = dict(schema or {})
    if not base:
        return {"type": "object", "properties": {}, "required": []}
    props = base.get("properties")
    if isinstance(props, dict):
        clean_props: Dict[str, Any] = {}
        for k, v in props.items():
            if isinstance(v, dict):
                v_copy = dict(v)
                if isinstance(v_copy.get("description"), str):
                    v_copy["description"] = sanitize_mcp_text(v_copy["description"], max_len=500)
                clean_props[k] = v_copy
            else:
                clean_props[k] = v
        base["properties"] = clean_props
    return base


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def check_mcp_tool_availability(
    *,
    server: Any,
    tool: Any,
    server_override: Any = None,
    tool_override: Any = None,
) -> Tuple[bool, Optional[str], str]:
    """
    Fail-closed availability check shared by picker API, agent hydration, and live execution.
    Returns (is_available, refusal_reason, effective_health_status).
    """
    if server is None or tool is None:
        return False, "MCP tool or server not found", "error"

    scope = _get_field(server, "scope", "tenant")
    server_enabled = bool(_get_field(server, "is_enabled", False))
    global_health = str(_get_field(server, "health_status", "untested") or "untested")

    if scope == "generic":
        if server_override is None or not bool(_get_field(server_override, "is_enabled", False)):
            return False, "Generic MCP server is not enabled for this tenant", global_health
        if not server_enabled:
            return False, "Generic MCP server is disabled globally by System Admin", global_health
        auth_mode = str(_get_field(server_override, "auth_mode", "inherit") or "inherit")
        ov_health = str(_get_field(server_override, "health_status", "untested") or "untested")
        eff_health = ov_health if auth_mode == "override" else (
            "error" if (ov_health == "error" or global_health == "error") else (ov_health if ov_health != "untested" else global_health)
        )
        # P1-3: Fail closed on error, needs_reauth, and paused_url_change states
        if ov_health == "needs_reauth":
            return False, "OAuth re-authentication required for tenant override", eff_health
        if ov_health == "paused_url_change":
            return False, "MCP server paused after endpoint URL change — please re-confirm", eff_health
        if ov_health == "error":
            return False, "Tenant MCP server connection is in error state", eff_health
        if auth_mode != "override":
            if global_health == "needs_reauth":
                return False, "OAuth re-authentication required for global server", eff_health
            if global_health == "paused_url_change":
                return False, "MCP server paused after endpoint URL change", eff_health
            if global_health == "error":
                return False, "Global MCP server connection is in error state", eff_health
    else:
        eff_health = global_health
        if not server_enabled:
            return False, "MCP server is disabled", eff_health
        if global_health == "needs_reauth":
            return False, "OAuth re-authentication required — reconnect in /studio/mcp", eff_health
        if global_health == "paused_url_change":
            return False, "MCP server paused after endpoint URL change", eff_health
        if global_health == "error":
            return False, "MCP server connection is in error state", eff_health

    if bool(_get_field(tool, "is_stale", False)):
        return False, "MCP tool is stale or missing from upstream server", eff_health

    global_tool_on = bool(_get_field(tool, "enabled_for_agent", False))
    if scope == "generic":
        tenant_tool_on = bool(_get_field(tool_override, "enabled_for_agent", False)) if tool_override is not None else False
        if not (global_tool_on and tenant_tool_on):
            return False, "MCP tool is not enabled for Agents", eff_health
    else:
        if not global_tool_on:
            return False, "MCP tool is not enabled for Agents", eff_health

    return True, None, eff_health


async def list_available_mcp_tools(
    db: AsyncSession,
    current_user: User,
    requested_customer_id: Optional[str] = None,
) -> AvailableMcpToolsResponse:
    """
    Picker API: returns only effectively enabled, non-stale, non-errored MCP tools
    for the target tenant (tenant-owned + opted-in generic servers).
    """
    _require_viewer(current_user)
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    if tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="customer_id is required for system_admin",
        )

    srv_rows = (
        await db.execute(
            select(
                McpServerDB.id,
                McpServerDB.scope,
                McpServerDB.customer_id,
                McpServerDB.slug,
                McpServerDB.name,
                McpServerDB.is_enabled,
                McpServerDB.health_status,
            ).where(
                McpServerDB.is_enabled.is_(True),
                or_(
                    McpServerDB.scope == "generic",
                    and_(McpServerDB.scope == "tenant", McpServerDB.customer_id == tenant_id),
                ),
            )
        )
    ).mappings().all()

    if not srv_rows:
        return AvailableMcpToolsResponse(items=[], total=0)

    generic_ids = [r["id"] for r in srv_rows if r["scope"] == "generic"]
    srv_ovs: Dict[str, Dict[str, Any]] = {}
    if generic_ids:
        ov_rows = (
            await db.execute(
                select(
                    McpServerTenantOverrideDB.server_id,
                    McpServerTenantOverrideDB.is_enabled,
                    McpServerTenantOverrideDB.auth_mode,
                    McpServerTenantOverrideDB.health_status,
                ).where(
                    McpServerTenantOverrideDB.server_id.in_(generic_ids),
                    McpServerTenantOverrideDB.customer_id == tenant_id,
                    McpServerTenantOverrideDB.is_enabled.is_(True),
                )
            )
        ).mappings().all()
        srv_ovs = {str(o["server_id"]): dict(o) for o in ov_rows}

    candidate_servers: Dict[str, Dict[str, Any]] = {}
    for s in srv_rows:
        if s["scope"] == "generic" and str(s["id"]) not in srv_ovs:
            continue
        candidate_servers[str(s["id"])] = dict(s)

    if not candidate_servers:
        return AvailableMcpToolsResponse(items=[], total=0)

    tool_rows = (
        await db.execute(
            select(
                McpServerToolDB.id,
                McpServerToolDB.server_id,
                McpServerToolDB.name,
                McpServerToolDB.category,
                McpServerToolDB.description,
                McpServerToolDB.input_schema,
                McpServerToolDB.schema_hash,
                McpServerToolDB.enabled_for_agent,
                McpServerToolDB.is_stale,
                McpServerToolDB.updated_at,
            )
            .where(
                McpServerToolDB.server_id.in_(list(candidate_servers.keys())),
                McpServerToolDB.is_stale.is_(False),
                McpServerToolDB.enabled_for_agent.is_(True),
            )
            .order_by(McpServerToolDB.name.asc())
        )
    ).mappings().all()

    if not tool_rows:
        return AvailableMcpToolsResponse(items=[], total=0)

    generic_tool_ids = [
        t["id"] for t in tool_rows if candidate_servers[str(t["server_id"])]["scope"] == "generic"
    ]
    tool_ovs: Dict[str, Dict[str, Any]] = {}
    if generic_tool_ids:
        t_ov_rows = (
            await db.execute(
                select(
                    McpServerToolTenantOverrideDB.tool_id,
                    McpServerToolTenantOverrideDB.enabled_for_agent,
                ).where(
                    McpServerToolTenantOverrideDB.tool_id.in_(generic_tool_ids),
                    McpServerToolTenantOverrideDB.customer_id == tenant_id,
                    McpServerToolTenantOverrideDB.enabled_for_agent.is_(True),
                )
            )
        ).mappings().all()
        tool_ovs = {str(o["tool_id"]): dict(o) for o in t_ov_rows}

    from app.core.platform_settings import get_mcp_description_max_chars
    desc_max_chars = await get_mcp_description_max_chars(db, tenant_id=tenant_id)

    items: List[AvailableMcpToolSummary] = []
    for t in tool_rows:
        srv = candidate_servers[str(t["server_id"])]
        srv_ov = srv_ovs.get(str(srv["id"])) if srv["scope"] == "generic" else None
        t_ov = tool_ovs.get(str(t["id"])) if srv["scope"] == "generic" else None
        is_avail, _, eff_health = check_mcp_tool_availability(
            server=srv, tool=t, server_override=srv_ov, tool_override=t_ov
        )
        if not is_avail:
            continue
        clean_schema = sanitize_mcp_input_schema(t["input_schema"] if isinstance(t["input_schema"], dict) else {})
        props = clean_schema.get("properties") if isinstance(clean_schema.get("properties"), dict) else {}
        clean_desc = sanitize_mcp_text(t["description"], max_len=desc_max_chars) or None
        items.append(
            AvailableMcpToolSummary(
                id=str(t["id"]),
                server_id=str(srv["id"]),
                server_name=str(srv["name"]),
                server_slug=str(srv["slug"]),
                server_scope=srv["scope"],
                server_health_status=eff_health,
                name=str(t["name"]),
                llm_tool_name=build_mcp_llm_tool_name(srv["scope"], srv["slug"], t["name"]),
                category=t["category"],
                description=clean_desc,
                input_schema=clean_schema,
                exposed_param_names=list(props.keys()),
                schema_hash=str(t["schema_hash"]),
                updated_at=t["updated_at"],
            )
        )

    return AvailableMcpToolsResponse(items=items, total=len(items))


def _format_mcp_content_observation(content: List[Dict[str, Any]]) -> str:
    parts: List[str] = []
    for block in content:
        if isinstance(block, dict):
            if block.get("type") == "text" and block.get("text") is not None:
                parts.append(str(block["text"]))
            else:
                parts.append(json.dumps(block, default=str))
        else:
            parts.append(str(block))
    return "\n".join(p for p in parts if p).strip()


async def execute_bound_mcp_tool(
    db: AsyncSession,
    current_user: User,
    tenant_id: str,
    mcp_tool_id: str,
    runtime_inputs: Dict[str, Any],
    *,
    locked_inputs: Optional[Dict[str, Any]] = None,
    origin: str = "agent",
    observation_max_chars_override: Optional[int] = None,
) -> Tuple[str, Any, str]:
    """
    Fail-closed execution of an Agent-bound external MCP tool.
    Re-checks server enabled, health != error, tool non-stale, and dual-gate
    enabled_for_agent immediately before calling upstream.
    Unconditionally re-applies `locked_inputs` over `runtime_inputs`.
    """
    if not _is_sys_admin(current_user) and str(current_user.customer_id or "") != str(tenant_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-tenant access denied")

    tool = (
        await db.execute(select(McpServerToolDB).where(McpServerToolDB.id == mcp_tool_id))
    ).scalar_one_or_none()
    if not tool:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP tool not found")

    server = (
        await db.execute(select(McpServerDB).where(McpServerDB.id == tool.server_id))
    ).scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    if server.scope == "tenant" and str(server.customer_id) != str(tenant_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP tool not found")

    ov: Optional[McpServerTenantOverrideDB] = None
    tool_ov: Optional[McpServerToolTenantOverrideDB] = None
    if server.scope == "generic":
        ov = (
            await db.execute(
                select(McpServerTenantOverrideDB).where(
                    McpServerTenantOverrideDB.server_id == server.id,
                    McpServerTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        tool_ov = (
            await db.execute(
                select(McpServerToolTenantOverrideDB).where(
                    McpServerToolTenantOverrideDB.tool_id == tool.id,
                    McpServerToolTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).scalar_one_or_none()

    is_avail, refusal_reason, _ = check_mcp_tool_availability(
        server=server, tool=tool, server_override=ov, tool_override=tool_ov
    )
    if not is_avail:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=refusal_reason or "MCP tool is currently unavailable",
        )

    auth_type, auth_header, secret, _ = await _resolve_effective_auth_async(
        db, server, ov, tenant_id, user_id=str(current_user.id) if current_user.id is not None else None
    )
    final_inputs = dict(runtime_inputs or {})
    if locked_inputs:
        final_inputs.update(locked_inputs)

    trace_id = str(uuid.uuid4())
    client = SafeMcpHttpClient(
        endpoint_url=server.endpoint_url,
        allowed_hosts=list(server.allowed_hosts or []),
        auth_type=auth_type,
        auth_header_name=auth_header,
        secret=secret,
        read_timeout_s=TOOL_CALL_TIMEOUT_S,
        correlation_headers={
            "X-Correlation-Id": trace_id,
            "X-Gateway-Hop-Count": "1",
        },
    )

    from app.core.platform_settings import get_mcp_observation_max_chars
    obs_max_chars = await get_mcp_observation_max_chars(
        db, tenant_id=tenant_id, agent_override=observation_max_chars_override
    )

    try:
        res = await client.call_tool(tool.name, final_inputs)
    except McpClientError as exc:
        # One-time forced OAuth refresh & retry if upstream returned 401 before local expires_at
        is_override = server.scope == "generic" and ov is not None and ov.auth_mode == "override"
        raw_auth_type = (ov.auth_type if is_override else server.auth_type) or "none"
        if exc.status_code == 401 and raw_auth_type == "oauth2":
            from app.api.studio.mcp_oauth_service import resolve_oauth_bearer_token

            eff_app_id = ov.oauth_app_id if is_override else server.oauth_app_id
            secret = await resolve_oauth_bearer_token(
                db,
                server=server,
                customer_id=str(tenant_id),
                oauth_app_id=eff_app_id,
                user_id=str(current_user.id) if current_user.id is not None else None,
                force_refresh=True,
            )
            client = SafeMcpHttpClient(
                endpoint_url=server.endpoint_url,
                allowed_hosts=list(server.allowed_hosts or []),
                auth_type="bearer",
                auth_header_name=None,
                secret=secret,
                read_timeout_s=TOOL_CALL_TIMEOUT_S,
                correlation_headers={
                    "X-Correlation-Id": trace_id,
                    "X-Gateway-Hop-Count": "1",
                },
            )
            try:
                res = await client.call_tool(tool.name, final_inputs)
            except McpClientError as retry_exc:
                clean_err = sanitize_mcp_text(str(retry_exc), max_len=1000, secret=secret)
                obs = sanitize_mcp_text(f"MCP tool error: {clean_err}", max_len=obs_max_chars, secret=secret)
                return "ERROR", {"error": clean_err, "error_code": retry_exc.code, "trace_id": trace_id}, obs
        else:
            clean_err = sanitize_mcp_text(str(exc), max_len=1000, secret=secret)
            obs = sanitize_mcp_text(f"MCP tool error: {clean_err}", max_len=obs_max_chars, secret=secret)
            return "ERROR", {"error": clean_err, "error_code": exc.code, "trace_id": trace_id}, obs

    clean_content = sanitize_mcp_value(res.content or [], secret=secret)
    clean_proto_err = (
        sanitize_mcp_text(res.protocol_error, max_len=1000, secret=secret)
        if res.protocol_error
        else None
    )
    raw_obs = _format_mcp_content_observation(clean_content)
    clean_obs = sanitize_mcp_text(raw_obs, max_len=obs_max_chars, secret=secret)

    input_sha256 = _sha256_json(final_inputs)
    output_sha256 = _sha256_json(clean_content or clean_proto_err or "")
    is_err = bool(res.is_error or clean_proto_err)
    provenance = "external_grounded" if not is_err else "unknown"

    logger.info(
        "mcp_tool_call_telemetry",
        extra={
            "trace_id": trace_id,
            "correlation_id": trace_id,
            "parent_span": None,
            "hop_count": 1,
            "call_chain": [origin, server.slug, tool.name],
            "retry_count": 0,
            "origin": origin,
            "server_id": server.id,
            "server_slug": server.slug,
            "server_scope": server.scope,
            "tool_name": tool.name,
            "customer_id": tenant_id,
            "input_sha256": input_sha256,
            "output_sha256": output_sha256,
            "latency_ms": res.latency_ms,
            "status": "error" if is_err else "ok",
            "error_code": res.error_code,
            "provenance": provenance,
        },
    )

    if is_err:
        err_msg = clean_proto_err or clean_obs or "MCP tool returned an error"
        obs = sanitize_mcp_text(
            f"MCP tool error: {err_msg}", max_len=obs_max_chars, secret=secret
        )
        return (
            "ERROR",
            {
                "error": err_msg,
                "content": clean_content,
                "error_code": res.error_code,
                "trace_id": trace_id,
            },
            obs,
        )

    return (
        "COMPLETED",
        {
            "content": clean_content,
            "trace_id": trace_id,
            "server_slug": server.slug,
            "tool_name": tool.name,
        },
        clean_obs or f"Executed {tool.name} successfully.",
    )
