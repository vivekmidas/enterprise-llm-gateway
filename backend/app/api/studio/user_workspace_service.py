"""
Least-privilege end-user workspace service (`/home`).

Provides:
- `list_my_agents`: Lists enabled standalone agents in the caller's tenant along
  with any bound OAuth2 MCP servers and the CALLER's own OAuth connection status.
- Never leaks tokens, secrets, or another user's connection details.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, List, Literal, Optional, Set

from fastapi import HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db_models import (
    AgentToolBindingDB,
    ExecutionTelemetryDB,
    McpOAuthConnectionDB,
    McpServerDB,
    McpServerTenantOverrideDB,
    McpServerToolDB,
    WorkflowDB,
)
from app.core.types.users import User


class UserAgentOAuthRequirement(BaseModel):
    server_id: str
    server_name: str
    server_slug: str
    status: Literal["connected", "needs_reauth", "disconnected"]
    connected_email: Optional[str] = None
    last_error: Optional[str] = None


class UserAgentRunSummary(BaseModel):
    id: str
    status: str
    latency_ms: float = 0.0
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    started_at: str


class UserAgentSummary(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    oauth_requirements: List[UserAgentOAuthRequirement] = Field(default_factory=list)
    ready: bool = True
    run_count: int = 0
    last_run_status: Optional[str] = None
    last_run_at: Optional[str] = None
    recent_runs: List[UserAgentRunSummary] = Field(default_factory=list)


class UserAgentListResponse(BaseModel):
    items: List[UserAgentSummary] = Field(default_factory=list)
    total: int = 0
    hours: int = 24


async def list_my_agents(
    db: AsyncSession,
    current_user: User,
    *,
    hours: int = 24,
) -> UserAgentListResponse:
    """Return enabled standalone agents in `current_user.customer_id` with caller's OAuth status and recent runs."""
    tenant_id = str(current_user.customer_id or "").strip()
    user_id = str(current_user.id or "").strip()
    if not tenant_id or not user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant association and user identity are required.",
        )

    clamped_hours = max(1, min(int(hours or 24), 720))

    wf_rows = (
        await db.execute(
            select(
                WorkflowDB.id,
                WorkflowDB.name,
                WorkflowDB.description,
                WorkflowDB.tags,
            )
            .where(
                WorkflowDB.customer_id == tenant_id,
                WorkflowDB.asset_type == "agent",
                WorkflowDB.is_enabled == True,  # noqa: E712
                WorkflowDB.is_runnable == True,  # noqa: E712
            )
            .order_by(WorkflowDB.name.asc())
        )
    ).all()

    if not wf_rows:
        return UserAgentListResponse(items=[], total=0, hours=clamped_hours)

    wf_ids = [r.id for r in wf_rows]

    # Resolve bound MCP tools -> servers for these agents in batched queries
    binding_rows = (
        await db.execute(
            select(
                AgentToolBindingDB.workflow_id,
                AgentToolBindingDB.target_id,
            ).where(
                AgentToolBindingDB.customer_id == tenant_id,
                AgentToolBindingDB.workflow_id.in_(wf_ids),
                AgentToolBindingDB.target_type == "MCP_TOOL",
                AgentToolBindingDB.is_enabled == True,  # noqa: E712
            )
        )
    ).all()

    tool_ids: Set[str] = {b.target_id for b in binding_rows if b.target_id}
    tool_to_server: Dict[str, str] = {}
    server_map: Dict[str, McpServerDB] = {}
    override_map: Dict[str, McpServerTenantOverrideDB] = {}
    conn_map: Dict[str, McpOAuthConnectionDB] = {}

    if tool_ids:
        t_rows = (
            await db.execute(
                select(McpServerToolDB.id, McpServerToolDB.server_id).where(
                    McpServerToolDB.id.in_(tool_ids)
                )
            )
        ).all()
        tool_to_server = {t.id: t.server_id for t in t_rows}

    server_ids: Set[str] = set(tool_to_server.values())
    if server_ids:
        s_rows = (
            await db.execute(
                select(
                    McpServerDB.id,
                    McpServerDB.name,
                    McpServerDB.slug,
                    McpServerDB.scope,
                    McpServerDB.auth_type,
                ).where(McpServerDB.id.in_(server_ids))
            )
        ).all()
        server_map = {s.id: s for s in s_rows}

        ov_rows = (
            await db.execute(
                select(
                    McpServerTenantOverrideDB.server_id,
                    McpServerTenantOverrideDB.auth_mode,
                    McpServerTenantOverrideDB.auth_type,
                ).where(
                    McpServerTenantOverrideDB.server_id.in_(server_ids),
                    McpServerTenantOverrideDB.customer_id == tenant_id,
                )
            )
        ).all()
        override_map = {o.server_id: o for o in ov_rows}

        # Strictly fetch ONLY this user's OAuth connections (never another user's).
        c_rows = (
            await db.execute(
                select(
                    McpOAuthConnectionDB.server_id,
                    McpOAuthConnectionDB.status,
                    McpOAuthConnectionDB.connected_email,
                    McpOAuthConnectionDB.last_error,
                ).where(
                    McpOAuthConnectionDB.server_id.in_(server_ids),
                    McpOAuthConnectionDB.customer_id == tenant_id,
                    McpOAuthConnectionDB.user_id == user_id,
                )
            )
        ).all()
        conn_map = {c.server_id: c for c in c_rows}

    # Map workflow_id -> ordered unique oauth2 server_ids
    wf_oauth_servers: Dict[str, List[str]] = {wid: [] for wid in wf_ids}
    seen_per_wf: Dict[str, Set[str]] = {wid: set() for wid in wf_ids}
    for b in binding_rows:
        sid = tool_to_server.get(b.target_id)
        if not sid or sid in seen_per_wf[b.workflow_id]:
            continue
        srv = server_map.get(sid)
        if srv is None:
            continue
        ov = override_map.get(sid)
        is_override = srv.scope == "generic" and ov is not None and ov.auth_mode == "override"
        eff_auth_type = (ov.auth_type if is_override else srv.auth_type) or "none"
        if eff_auth_type == "oauth2":
            seen_per_wf[b.workflow_id].add(sid)
            wf_oauth_servers[b.workflow_id].append(sid)

    # Fetch this user's recent agent runs within the requested hour window.
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=clamped_hours)
    tel_rows = (
        await db.execute(
            select(
                ExecutionTelemetryDB.id,
                ExecutionTelemetryDB.agent_id,
                ExecutionTelemetryDB.status,
                ExecutionTelemetryDB.latency_ms,
                ExecutionTelemetryDB.error_code,
                ExecutionTelemetryDB.error_message,
                ExecutionTelemetryDB.started_at,
            )
            .where(
                ExecutionTelemetryDB.customer_id == tenant_id,
                ExecutionTelemetryDB.user_id == user_id,
                ExecutionTelemetryDB.span_type == "agent",
                ExecutionTelemetryDB.agent_id.in_(wf_ids),
                ExecutionTelemetryDB.started_at >= cutoff,
            )
            .order_by(ExecutionTelemetryDB.started_at.desc())
            .limit(200)
        )
    ).all()

    runs_by_agent: Dict[str, List[UserAgentRunSummary]] = {wid: [] for wid in wf_ids}
    run_counts: Dict[str, int] = {wid: 0 for wid in wf_ids}
    for tr in tel_rows:
        aid = str(tr.agent_id or "")
        if aid not in runs_by_agent:
            continue
        run_counts[aid] += 1
        if len(runs_by_agent[aid]) < 5:
            runs_by_agent[aid].append(
                UserAgentRunSummary(
                    id=tr.id,
                    status=str(tr.status or "unknown"),
                    latency_ms=float(tr.latency_ms or 0.0),
                    error_code=tr.error_code,
                    error_message=tr.error_message,
                    started_at=tr.started_at.isoformat() + "Z" if tr.started_at else "",
                )
            )

    items: List[UserAgentSummary] = []
    for wf in wf_rows:
        reqs: List[UserAgentOAuthRequirement] = []
        for sid in wf_oauth_servers.get(wf.id, []):
            srv = server_map[sid]
            conn = conn_map.get(sid)
            c_status = conn.status if conn is not None and conn.status in {"connected", "needs_reauth", "disconnected"} else "disconnected"
            reqs.append(
                UserAgentOAuthRequirement(
                    server_id=srv.id,
                    server_name=srv.name,
                    server_slug=srv.slug,
                    status=c_status,  # type: ignore[arg-type]
                    connected_email=conn.connected_email if conn is not None and c_status == "connected" else None,
                    last_error=conn.last_error if conn is not None and c_status == "needs_reauth" else None,
                )
            )
        tags = wf.tags if isinstance(wf.tags, list) else []
        recent = runs_by_agent.get(wf.id, [])
        items.append(
            UserAgentSummary(
                id=wf.id,
                name=wf.name,
                description=wf.description,
                tags=[str(t) for t in tags],
                oauth_requirements=reqs,
                ready=all(r.status == "connected" for r in reqs),
                run_count=run_counts.get(wf.id, 0),
                last_run_status=recent[0].status if recent else None,
                last_run_at=recent[0].started_at if recent else None,
                recent_runs=recent,
            )
        )

    return UserAgentListResponse(items=items, total=len(items), hours=clamped_hours)
