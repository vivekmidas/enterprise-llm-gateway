"""
Gateway-Hosted MCP Servers Service (EPIC-MCP-HOSTED-001).

Reuses `mcp_servers` (with `server_kind == "hosted"`), `mcp_oauth_apps`, and
`mcp_server_audit_logs`. Adds many-to-many internal tool bindings via
`mcp_server_tool_bindings` so a single tool can be exposed on multiple hosted
MCP servers with different `required_scopes`.

External outbound MCP servers (`server_kind == "external"`) and `#16` OAuth
flows are completely unaffected.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import httpx
import structlog
from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.mcp_server_schemas import (
    McpServerToolBindingCreateRequest,
    McpServerToolBindingListResponse,
    McpServerToolBindingSummary,
    McpServerToolBindingUpdateRequest,
)
from app.api.studio.mcp_servers_service import (
    _is_sys_admin,
    _now_iso,
    _require_admin,
    _require_viewer,
    _resolve_tenant_id,
    _write_audit,
)
from app.core.types.users import User
from app.models.db_models import (
    CustomerDB,
    McpOAuthAppDB,
    McpServerDB,
    McpServerToolBindingDB,
    TenantToolDB,
)

logger = structlog.get_logger(__name__)


def _normalize_scopes(raw: Optional[List[str]]) -> List[str]:
    if not raw:
        return []
    return sorted({s.strip() for s in raw if isinstance(s, str) and s.strip()})


def extract_scopes_from_claims(claims: Dict[str, Any]) -> List[str]:
    """Extract normalized scope list from JWT / introspection response."""
    raw = claims.get("scope")
    if isinstance(raw, str) and raw.strip():
        return sorted({t.strip() for t in raw.replace(",", " ").split() if t.strip()})
    scp = claims.get("scp")
    if isinstance(scp, list):
        return _normalize_scopes(scp)
    if isinstance(scp, str) and scp.strip():
        return sorted({t.strip() for t in scp.replace(",", " ").split() if t.strip()})
    scopes = claims.get("scopes")
    if isinstance(scopes, list):
        return _normalize_scopes(scopes)
    return []


def check_required_scopes(required_scopes: List[str], caller_scopes: List[str]) -> Tuple[bool, List[str]]:
    """Order-independent exact subset check. Zero implicit wildcard expansion."""
    req = set(_normalize_scopes(required_scopes))
    if not req:
        return True, []
    granted = set(_normalize_scopes(caller_scopes))
    missing = sorted(req - granted)
    return (len(missing) == 0), missing


async def _load_hosted_server(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    *,
    require_write: bool = False,
) -> McpServerDB:
    if require_write:
        _require_admin(current_user)
    else:
        _require_viewer(current_user)

    srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == server_id))).scalar_one_or_none()
    if srv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")
    if getattr(srv, "server_kind", "external") != "hosted":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tool bindings are only supported on hosted MCP servers",
        )
    if not _is_sys_admin(current_user):
        _resolve_tenant_id(current_user, srv.customer_id)
    return srv


async def _hydrate_binding_summary(
    db: AsyncSession,
    binding: McpServerToolBindingDB,
) -> McpServerToolBindingSummary:
    tool_name: Optional[str] = None
    description: Optional[str] = None
    if binding.target_type == "TIER2_TOOL":
        row = (
            await db.execute(
                select(TenantToolDB.slug, TenantToolDB.name, TenantToolDB.description).where(
                    TenantToolDB.id == binding.target_id
                )
            )
        ).first()
        if row:
            tool_name = row[0] or row[1]
            description = row[2]
    return McpServerToolBindingSummary(
        id=binding.id,
        server_id=binding.server_id,
        target_type=binding.target_type,  # type: ignore[arg-type]
        target_id=binding.target_id,
        tool_name=tool_name,
        tool_name_override=binding.tool_name_override,
        description=description,
        required_scopes=_normalize_scopes(binding.required_scopes),
        is_enabled=bool(binding.is_enabled),
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


async def list_server_tool_bindings(
    db: AsyncSession,
    current_user: User,
    server_id: str,
) -> McpServerToolBindingListResponse:
    srv = await _load_hosted_server(db, current_user, server_id, require_write=False)
    rows = list(
        (
            await db.execute(
                select(McpServerToolBindingDB)
                .where(McpServerToolBindingDB.server_id == srv.id)
                .order_by(McpServerToolBindingDB.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    items = [await _hydrate_binding_summary(db, r) for r in rows]
    return McpServerToolBindingListResponse(items=items, total=len(items))


async def create_server_tool_binding(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    payload: McpServerToolBindingCreateRequest,
) -> McpServerToolBindingSummary:
    srv = await _load_hosted_server(db, current_user, server_id, require_write=True)

    # Verify target tool exists inside the same tenant (fail closed against IDOR)
    if payload.target_type == "TIER2_TOOL":
        t_row = (
            await db.execute(
                select(TenantToolDB.id, TenantToolDB.customer_id).where(TenantToolDB.id == payload.target_id)
            )
        ).first()
        if not t_row:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Internal tool not found")
        if srv.customer_id and str(t_row[1]) != str(srv.customer_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tool belongs to another tenant")

    dup = (
        await db.execute(
            select(McpServerToolBindingDB.id).where(
                McpServerToolBindingDB.server_id == srv.id,
                McpServerToolBindingDB.target_type == payload.target_type,
                McpServerToolBindingDB.target_id == payload.target_id,
            )
        )
    ).scalar_one_or_none()
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This tool is already attached to this hosted MCP server",
        )

    scopes = _normalize_scopes(payload.required_scopes)
    now = _now_iso()
    binding = McpServerToolBindingDB(
        server_id=srv.id,
        target_type=payload.target_type,
        target_id=payload.target_id,
        tool_name_override=(payload.tool_name_override or "").strip() or None,
        required_scopes=scopes,
        is_enabled=bool(payload.is_enabled),
        created_at=now,
        updated_at=now,
    )
    db.add(binding)
    await db.flush()
    _write_audit(
        db,
        server_id=srv.id,
        server_slug=srv.slug,
        server_scope=srv.scope,
        customer_id=srv.customer_id,
        actor=current_user,
        action="hosted.tool_attached",
        diff={
            "binding_id": binding.id,
            "target_type": binding.target_type,
            "target_id": binding.target_id,
            "required_scopes": scopes,
        },
    )
    await db.commit()
    await db.refresh(binding)
    return await _hydrate_binding_summary(db, binding)


async def update_server_tool_binding(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    binding_id: str,
    payload: McpServerToolBindingUpdateRequest,
) -> McpServerToolBindingSummary:
    srv = await _load_hosted_server(db, current_user, server_id, require_write=True)
    binding = (
        await db.execute(
            select(McpServerToolBindingDB).where(
                McpServerToolBindingDB.id == binding_id,
                McpServerToolBindingDB.server_id == srv.id,
            )
        )
    ).scalar_one_or_none()
    if not binding:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tool binding not found")

    diff: Dict[str, Any] = {"binding_id": binding.id}
    if payload.tool_name_override is not None:
        binding.tool_name_override = payload.tool_name_override.strip() or None
        diff["tool_name_override"] = binding.tool_name_override
    if payload.required_scopes is not None:
        binding.required_scopes = _normalize_scopes(payload.required_scopes)
        diff["required_scopes"] = binding.required_scopes
    if payload.is_enabled is not None:
        binding.is_enabled = bool(payload.is_enabled)
        diff["is_enabled"] = binding.is_enabled
    binding.updated_at = _now_iso()

    _write_audit(
        db,
        server_id=srv.id,
        server_slug=srv.slug,
        server_scope=srv.scope,
        customer_id=srv.customer_id,
        actor=current_user,
        action="hosted.tool_binding_updated",
        diff=diff,
    )
    await db.commit()
    await db.refresh(binding)
    return await _hydrate_binding_summary(db, binding)


async def delete_server_tool_binding(
    db: AsyncSession,
    current_user: User,
    server_id: str,
    binding_id: str,
) -> Dict[str, Any]:
    srv = await _load_hosted_server(db, current_user, server_id, require_write=True)
    binding = (
        await db.execute(
            select(McpServerToolBindingDB).where(
                McpServerToolBindingDB.id == binding_id,
                McpServerToolBindingDB.server_id == srv.id,
            )
        )
    ).scalar_one_or_none()
    if not binding:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tool binding not found")

    _write_audit(
        db,
        server_id=srv.id,
        server_slug=srv.slug,
        server_scope=srv.scope,
        customer_id=srv.customer_id,
        actor=current_user,
        action="hosted.tool_detached",
        diff={"binding_id": binding.id, "target_id": binding.target_id},
    )
    await db.delete(binding)
    await db.commit()
    return {"id": binding_id, "deleted": True}


# ==============================================================================
# Runtime Inbound Resolution, OAuth Bearer Validation & MCP Tool Dispatch
# ==============================================================================

async def resolve_hosted_server_by_slugs(
    db: AsyncSession,
    tenant_slug: str,
    server_slug: str,
) -> Tuple[CustomerDB, McpServerDB]:
    cust = (
        await db.execute(
            select(CustomerDB).where(or_(CustomerDB.domain == tenant_slug, CustomerDB.id == tenant_slug))
        )
    ).scalar_one_or_none()
    if cust is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hosted MCP server not found")

    srv = (
        await db.execute(
            select(McpServerDB).where(
                McpServerDB.customer_id == cust.id,
                McpServerDB.slug == server_slug,
                McpServerDB.server_kind == "hosted",
            )
        )
    ).scalar_one_or_none()
    if srv is None or not srv.is_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hosted MCP server not found or disabled")
    return cust, srv


async def validate_inbound_oauth_token(
    app: McpOAuthAppDB,
    bearer_token: str,
) -> Dict[str, Any]:
    """
    Validate an incoming Bearer token against the hosted server's OAuth app config:
    - If `jwks_url` is configured: verify JWT signature, exp, issuer, audience.
    - Else if `introspection_url` is configured: call RFC 7662 introspection endpoint.
    - Otherwise fail closed (401/403).
    """
    token = (bearer_token or "").strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing Bearer token")

    jwks_url = (getattr(app, "jwks_url", None) or "").strip()
    introspection_url = (getattr(app, "introspection_url", None) or "").strip()

    if jwks_url:
        try:
            import jwt
            from jwt import PyJWKClient

            jwks_client = PyJWKClient(jwks_url)
            signing_key = jwks_client.get_signing_key_from_jwt(token)
            decode_kwargs: Dict[str, Any] = {
                "algorithms": ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512"],
                "options": {"verify_aud": bool(getattr(app, "audience", None))},
            }
            if getattr(app, "issuer", None):
                decode_kwargs["issuer"] = app.issuer
            if getattr(app, "audience", None):
                decode_kwargs["audience"] = app.audience
            claims = jwt.decode(token, signing_key.key, **decode_kwargs)
            return dict(claims)
        except Exception as exc:
            logger.warning("hosted_mcp_jwt_validation_failed", error=str(exc))
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired OAuth token")

    if introspection_url:
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                resp = await client.post(
                    introspection_url,
                    data={"token": token},
                    headers={"Accept": "application/json"},
                )
        except Exception as exc:
            logger.warning("hosted_mcp_introspection_failed", error=str(exc))
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth token introspection unavailable")
        if resp.status_code != 200:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth token introspection rejected")
        data = resp.json()
        if not data.get("active"):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="OAuth token is inactive or revoked")
        return dict(data)

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Hosted OAuth server has no inbound validation endpoint (jwks_url or introspection_url) configured",
    )


async def list_hosted_mcp_tools(
    db: AsyncSession,
    server: McpServerDB,
) -> List[Dict[str, Any]]:
    """Return MCP `tools/list` specs including per-binding `_meta.required_scopes`."""
    rows = list(
        (
            await db.execute(
                select(McpServerToolBindingDB).where(
                    McpServerToolBindingDB.server_id == server.id,
                    McpServerToolBindingDB.is_enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    specs: List[Dict[str, Any]] = []
    for b in rows:
        if b.target_type != "TIER2_TOOL":
            continue
        t_row = (
            await db.execute(
                select(
                    TenantToolDB.slug,
                    TenantToolDB.name,
                    TenantToolDB.description,
                    TenantToolDB.is_enabled,
                ).where(TenantToolDB.id == b.target_id)
            )
        ).first()
        if not t_row or not bool(t_row[3]):
            continue
        tool_name = b.tool_name_override or t_row[0] or t_row[1]
        scopes = _normalize_scopes(b.required_scopes)
        specs.append(
            {
                "name": tool_name,
                "description": t_row[2] or "",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": {"required_scopes": scopes},
            }
        )
    return specs


async def list_public_hosted_mcp_tools_for_tenant(
    db: AsyncSession,
    tenant_slug: str,
) -> Tuple[CustomerDB, List[Dict[str, Any]]]:
    """Return tools from all enabled hosted MCP servers for a tenant where require_auth_for_list is False."""
    cust = (
        await db.execute(
            select(CustomerDB).where(or_(CustomerDB.domain == tenant_slug, CustomerDB.id == tenant_slug))
        )
    ).scalar_one_or_none()
    if cust is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    servers = list(
        (
            await db.execute(
                select(McpServerDB).where(
                    McpServerDB.customer_id == cust.id,
                    McpServerDB.server_kind == "hosted",
                    McpServerDB.is_enabled.is_(True),
                    McpServerDB.require_auth_for_list.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )

    tools: List[Dict[str, Any]] = []
    for srv in servers:
        srv_tools = await list_hosted_mcp_tools(db, srv)
        for spec in srv_tools:
            meta = dict(spec.get("_meta") or {})
            meta["server_slug"] = srv.slug
            tools.append({**spec, "_meta": meta})
    return cust, tools


async def find_hosted_tool_binding_by_name(
    db: AsyncSession,
    server: McpServerDB,
    tool_name: str,
) -> Optional[Tuple[McpServerToolBindingDB, TenantToolDB]]:
    rows = list(
        (
            await db.execute(
                select(McpServerToolBindingDB).where(
                    McpServerToolBindingDB.server_id == server.id,
                    McpServerToolBindingDB.is_enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    for b in rows:
        if b.target_type != "TIER2_TOOL":
            continue
        tool = (
            await db.execute(select(TenantToolDB).where(TenantToolDB.id == b.target_id))
        ).scalar_one_or_none()
        if not tool or not tool.is_enabled:
            continue
        effective_name = b.tool_name_override or tool.slug or tool.name
        if effective_name == tool_name:
            return b, tool
    return None
