"""
Anthropic Model Context Protocol (MCP) server endpoint (STORY-AGENT-002).

Implements the MCP Streamable HTTP transport (JSON response mode) over JSON-RPC 2.0:
  - initialize, notifications/initialized, ping, tools/list, tools/call

Security:
  - Authenticated via `Authorization: Bearer <JWT | gw_live_ API key>` (`get_current_user`).
  - Requires `studio:hub:mcp_call` (or system_admin) — fail closed.
  - Only tenant-entitled, enabled, `is_mcp_exposed=True` Configured Tools are listed/callable.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth.dependencies import get_current_user
from app.api.studio import context_resources_service, resources_service, tools_service
from app.core.database import get_db
from app.core.types.users import User

logger = structlog.get_logger(__name__)

MCP_PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "enterprise-llm-gateway", "version": "0.2.3"}


async def require_mcp_access(current_user: User = Depends(get_current_user)) -> User:
    if tools_service._is_sys_admin(current_user) or current_user.has_permission("studio:hub:mcp_call", "POST"):
        return current_user
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access Denied: MCP tool access permission required")


router = APIRouter(prefix="/api/mcp", tags=["MCP Server"])


def _rpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


async def _collect_mcp_tools(db: AsyncSession, current_user: User, tenant_id: Optional[str]) -> list[Dict[str, Any]]:
    """Single source of truth for MCP-exposed tools (Tier-2 v2 first, legacy fallback)."""
    seen: set[str] = set()
    mcp_tools: list[Dict[str, Any]] = []

    if tenant_id is not None:
        v2_specs = await resources_service.list_mcp_v2_tools(
            db=db, current_user=current_user, requested_customer_id=tenant_id
        )
        for spec in v2_specs:
            slug = spec.get("name")
            if slug and slug not in seen:
                seen.add(slug)
                mcp_tools.append(spec)

    tools = await tools_service.list_configured_tool_summaries(
        db=db, current_user=current_user, target_tenant_id=tenant_id, mcp_only=True
    )
    # Tenant tools first so they win duplicate slugs over system-wide tools
    for t in sorted(tools, key=lambda x: 0 if x.scope == "tenant" else 1):
        if not t.is_enabled or t.slug in seen:
            continue
        seen.add(t.slug)
        mcp_tools.append(t.mcp_tool_spec)
    return mcp_tools


async def _collect_mcp_resources(db: AsyncSession, current_user: User, tenant_id: Optional[str]) -> list[Dict[str, Any]]:
    """Single source of truth for MCP-exposed read-only context resources."""
    if tenant_id is None:
        return []
    return await context_resources_service.list_mcp_context_resources(
        db=db, current_user=current_user, requested_customer_id=tenant_id
    )


async def _handle_single(msg: Any, current_user: User, db: AsyncSession) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")

    method = msg["method"]
    req_id = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    is_notification = "id" not in msg

    try:
        if method == "initialize":
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": SERVER_INFO,
            }
        elif method == "resources/list":
            tenant_id = str(current_user.customer_id) if current_user.customer_id is not None else None
            result = {"resources": await _collect_mcp_resources(db, current_user, tenant_id)}
        elif method == "resources/templates/list":
            # Phase 2 will add dynamic URI templates (RECORD_TEMPLATE)
            result = {"resourceTemplates": []}
        elif method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri.strip():
                return _rpc_error(req_id, -32602, "Invalid params: 'uri' is required")
            tenant_id = str(current_user.customer_id) if current_user.customer_id is not None else None
            if tenant_id is None:
                return _rpc_error(req_id, -32002, f"Resource not found: {uri}")
            read_result = await context_resources_service.read_mcp_context_resource(
                db=db,
                current_user=current_user,
                uri=uri.strip(),
                requested_customer_id=tenant_id,
            )
            if read_result is None:
                return _rpc_error(req_id, -32002, f"Resource not found: {uri}")
            result = read_result
        elif method.startswith("notifications/"):
            return None
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            tenant_id = str(current_user.customer_id) if current_user.customer_id is not None else None
            result = {"tools": await _collect_mcp_tools(db, current_user, tenant_id)}
        elif method == "tools/call":
            from app.core.telemetry import telemetry_span

            name = params.get("name")
            if not isinstance(name, str) or not name:
                return _rpc_error(req_id, -32602, "Invalid params: 'name' is required")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            tenant_id = str(current_user.customer_id) if current_user.customer_id is not None else None
            auth_method = "api_key" if getattr(current_user, "api_key_id", None) else "jwt"

            async with telemetry_span(
                f"mcp.tools_call:{name}",
                span_type="mcp",
                customer_id=tenant_id,
                user_id=current_user.id,
                auth_method=auth_method,
                entity_type="mcp",
                entity_slug=name,
                entity_name=name,
                source="mcp",
                input_payload=args,
                metadata={"rpc_method": method, "rpc_id": req_id},
            ) as mcp_sp:
                # 1. Try Tier-2 Versioned Tool first (enforces kill-switch + HITL)
                v2_res = None
                if tenant_id is not None:
                    v2_res = await resources_service.execute_mcp_v2_tool(
                        db=db,
                        current_user=current_user,
                        tool_slug=name,
                        arguments=args,
                        requested_customer_id=tenant_id,
                    )

                if v2_res is not None:
                    is_err = v2_res.status == "failed"
                    payload = v2_res.output if not is_err else {"error": v2_res.error}
                    mcp_sp.set_output(payload)
                    if v2_res.status == "paused_hitl":
                        mcp_sp.set_status("paused_hitl")
                        mcp_sp.set_hitl(v2_res.pending_action_id)
                    elif is_err:
                        mcp_sp.set_error(v2_res.error or "MCP tool execution failed", error_type="MCPToolError")
                    result = {
                        "content": [{"type": "text", "text": json.dumps(payload, default=str)}],
                        "isError": is_err,
                    }
                    if isinstance(payload, dict) and not is_err:
                        result["structuredContent"] = payload
                else:
                    # 2. Fall back to legacy Configured Tool
                    try:
                        res = await tools_service.execute_mcp_tool_call(db, current_user, name, args)
                    except HTTPException as he:
                        mcp_sp.set_error(str(he.detail), error_type=f"HTTPException({he.status_code})")
                        if he.status_code == status.HTTP_404_NOT_FOUND:
                            return _rpc_error(req_id, -32602, f"Unknown tool: {name}")
                        raise
                    # Per MCP spec: tool execution errors are reported in result with isError=true
                    is_err = res.status != "completed"
                    payload = res.output if not is_err else {"error": res.error, "violations": res.violations}
                    mcp_sp.set_output(payload)
                    if is_err:
                        mcp_sp.set_error(res.error or "MCP legacy tool failed", error_type="MCPToolError")
                    result = {
                        "content": [{"type": "text", "text": json.dumps(payload, default=str)}],
                        "isError": is_err,
                    }
                    if isinstance(payload, dict) and not is_err:
                        result["structuredContent"] = payload
        else:
            return None if is_notification else _rpc_error(req_id, -32601, f"Method not found: {method}")
    except HTTPException as he:
        return None if is_notification else _rpc_error(req_id, -32603, str(he.detail))
    except Exception as e:  # pragma: no cover - defensive
        logger.error("mcp_request_failed", method=method, error=str(e))
        return None if is_notification else _rpc_error(req_id, -32603, "Internal error")

    return None if is_notification else _rpc_result(req_id, result)


@router.post("")
async def mcp_endpoint(
    request: Request,
    current_user: User = Depends(require_mcp_access),
    db: AsyncSession = Depends(get_db),
):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_rpc_error(None, -32700, "Parse error"), status_code=400)

    if isinstance(body, list):
        responses = [r for r in [await _handle_single(m, current_user, db) for m in body] if r is not None]
        return JSONResponse(responses) if responses else Response(status_code=202)

    resp = await _handle_single(body, current_user, db)
    if resp is None:
        return Response(status_code=202)
    return JSONResponse(resp, headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION})


@router.get("/details")
async def get_mcp_connection_details(
    request: Request,
    customer_id: Optional[str] = Query(default=None, max_length=64),
    current_user: User = Depends(require_mcp_access),
    db: AsyncSession = Depends(get_db),
):
    """
    Return tenant-scoped Gateway MCP connection details, copyable client snippets,
    and the currently shared (`is_mcp_exposed=True`, enabled) tools and resources.

    Tenant identity for `POST /api/mcp` is always derived from the Bearer token.
    Non-system-admin callers may only inspect their own tenant.
    """
    is_sysadmin = tools_service._is_sys_admin(current_user)
    caller_tenant = str(current_user.customer_id) if current_user.customer_id is not None else None

    if customer_id is not None and customer_id.strip():
        requested = customer_id.strip()
        if not is_sysadmin and requested != caller_tenant:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access Denied: cannot inspect MCP details for another tenant",
            )
        tenant_id = requested
    else:
        tenant_id = caller_tenant

    mcp_tools = await _collect_mcp_tools(db, current_user, tenant_id)
    mcp_resources = await _collect_mcp_resources(db, current_user, tenant_id)

    base_url = str(request.base_url).rstrip("/")
    endpoint_url = f"{base_url}/api/mcp"

    mcp_json_obj = {
        "mcpServers": {
            "enterprise-llm-gateway": {
                "type": "http",
                "url": endpoint_url,
                "headers": {
                    "Authorization": "Bearer gw_live_<YOUR_API_KEY>",
                },
            }
        }
    }
    curl_tools_list = (
        f'curl -X POST "{endpoint_url}" \\\n'
        f'  -H "Content-Type: application/json" \\\n'
        f'  -H "Authorization: Bearer gw_live_<YOUR_API_KEY>" \\\n'
        f'  -d \'{{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{{}}}}\''
    )

    return {
        "endpoint_url": endpoint_url,
        "endpoint_path": "/api/mcp",
        "transport": "streamable-http",
        "method": "POST",
        "protocol_version": MCP_PROTOCOL_VERSION,
        "server_info": SERVER_INFO,
        "tenant_id": tenant_id,
        "auth": {
            "type": "bearer",
            "header": "Authorization: Bearer <JWT | gw_live_ API Key>",
            "api_key_note": "Create a tenant-scoped gw_live_ key under /admin/api-keys.",
            "permission_required": "studio:hub:mcp_call",
        },
        "tools_count": len(mcp_tools),
        "tools": mcp_tools,
        "resources_count": len(mcp_resources),
        "resources": mcp_resources,
        "snippets": {
            "mcp_json": json.dumps(mcp_json_obj, indent=2),
            "curl_tools_list": curl_tools_list,
        },
    }


@router.get("")
async def mcp_sse_not_supported(_: User = Depends(require_mcp_access)):
    # Streamable HTTP: server does not offer a standalone SSE stream
    return Response(status_code=405, headers={"Allow": "POST"})
