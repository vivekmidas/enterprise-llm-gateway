"""
Unified Studio Control Panel API Router (STORY-AGENT-001).
Protected by default-deny `dynamic_api_guard` + `get_current_user`.
"""

from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth.dependencies import dynamic_api_guard, get_current_user
from app.api.studio import agents_service, approvals_service, context_resources_service, hosted_mcp_service, mcp_discovery_service, mcp_oauth_service, mcp_servers_service, resources_service, service, tools_service, user_workspace_service
from app.api.studio.mcp_server_schemas import (
    AvailableMcpToolsResponse,
    BulkAssignMcpTenantsRequest,
    BulkAssignMcpTenantsResponse,
    BulkToggleMcpToolsRequest,
    BulkToggleMcpToolsResponse,
    CreateMcpServerRequest,
    DeleteMcpServerResponse,
    DeleteMcpToolResponse,
    McpAuditLogListResponse,
    McpServerListResponse,
    McpServerResourceListResponse,
    McpServerSummary,
    McpServerTenantAssignmentsResponse,
    McpServerToolBindingCreateRequest,
    McpServerToolBindingListResponse,
    McpServerToolBindingSummary,
    McpServerToolBindingUpdateRequest,
    McpServerToolListResponse,
    McpServerToolSummary,
    SyncMcpServerRequest,
    SyncMcpServerResponse,
    TenantOverrideRequest,
    TestMcpConnectionRequest,
    TestMcpConnectionResponse,
    TestMcpToolRequest,
    TestMcpToolResponse,
    ToggleMcpServerRequest,
    ToggleMcpToolRequest,
    UpdateMcpScheduleRequest,
    UpdateMcpServerRequest,
)
from app.api.studio.context_resource_schemas import (
    ContextResourceDetailResponse,
    ContextResourceListResponse,
    CreateContextResourceRequest,
    DeleteContextResourceResponse,
    KnowledgeBaseOptionListResponse,
    UpdateContextResourceRequest,
)
from app.api.studio.approvals_schemas import (
    ApprovalsDashboardResponse,
    CreatePendingActionRequest,
    DecidePendingActionRequest,
    PendingActionSummary,
)
from app.api.studio.agent_schemas import (
    AgentConfigResponse,
    AgentTestRequest,
    AgentTestResponse,
    CreateAgentRequest,
    DraftAgentInstructionsRequest,
    DraftAgentInstructionsResponse,
    UpdateAgentRequest,
)
from app.api.studio.resource_schemas import (
    CreateTenantResourceRequest,
    CreateV2ToolRequest,
    DeleteTenantResourceResponse,
    DeleteV2ToolResponse,
    DraftToolDescriptionRequest,
    DraftToolDescriptionResponse,
    ExecuteV2ToolResponse,
    ResolveToolRuntimeRequest,
    ResolveToolRuntimeResponse,
    TenantResourceDetailResponse,
    TenantResourceListResponse,
    TenantToolDetailResponse,
    TenantToolListResponse,
    UpdateTenantResourceRequest,
    UpdateV2ToolRequest,
)
from app.api.studio.schemas import (
    BaseToolBlueprintResponse,
    CloneConfiguredToolRequest,
    ConfiguredToolDetailResponse,
    CreateConfiguredToolRequest,
    DeleteConfiguredToolResponse,
    PinAssetRequest,
    PinAssetResponse,
    StudioAssetListResponse,
    StudioAssetProfileResponse,
    StudioOverviewResponse,
    StudioRunsListResponse,
    StudioSearchResponse,
    StudioToolsCatalogResponse,
    TestConfiguredToolRequest,
    TestConfiguredToolResponse,
    ToggleConfiguredToolMcpRequest,
    UpdateConfiguredToolRequest,
)
from app.core.database import get_db
from app.core.types.users import User


async def require_studio_access(
    request: Request,
    current_user: User = Depends(dynamic_api_guard),
) -> User:
    """
    Fail-closed authorization guard for Studio Control Panel endpoints.
    Ensures non-authorized roles (e.g. `tenant_user`) receive 403 even if dynamic
    RoutePermissionDB rules have not been seeded yet.
    """
    if service.is_system_admin(current_user):
        return current_user

    method = (request.method or "GET").upper()
    # STORY-HITL-WF-001: Allow any authenticated tenant user to hit /api/studio/approvals;
    # the service layer strictly enforces least-privilege visibility & decision authority
    # (assigned user / assigned role / tenant_admin / system_admin within customer_id).
    if request.url.path.startswith("/api/studio/approvals"):
        return current_user

    # End-user workspace (`/home`) uses dedicated `user_workspace_router` with get_current_user.

    # STORY-AGENT-002 & EPIC-RESOURCE-001: Tools, Resources & Agents mutations accept `studio:hub:tools`
    is_tools_path = (
        request.url.path.startswith("/api/studio/tools/configured")
        or request.url.path.startswith("/api/studio/node-configs")
        or request.url.path.startswith("/api/studio/resources")
        or request.url.path.startswith("/api/studio/v2/tools")
        or request.url.path.startswith("/api/studio/agents")
        or request.url.path.startswith("/api/studio/mcp-servers")
        or request.url.path.startswith("/api/studio/mcp-oauth-apps")
    )
    is_invoke_path = request.url.path.endswith("/invoke") or request.url.path.endswith("/execute")
    required_any = (
        ("studio:hub:view", "workflows:builder:view", "admin:workflows:view")
        if method == "GET"
        else (
            ("studio:hub:execute", "studio:hub:tools", "studio:hub:manage")
            if is_invoke_path
            else (
                ("studio:hub:tools", "studio:hub:manage")
                if is_tools_path
                else ("studio:hub:execute", "studio:hub:manage", "workflows:builder:edit", "admin:workflows:edit")
            )
        )
    )
    if any(current_user.has_permission(p, method) for p in required_any):
        return current_user

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Access Denied: Studio Control Panel permission required",
    )


router = APIRouter(
    prefix="/api/studio",
    tags=["Studio Control Panel"],
    dependencies=[Depends(require_studio_access)],
)

# Public callback router for external OAuth provider redirects (authenticated via one-time CSRF state nonce).
public_mcp_oauth_router = APIRouter(prefix="/api/studio", tags=["Studio MCP OAuth"])


@public_mcp_oauth_router.get("/mcp-servers/oauth/callback", response_class=HTMLResponse)
async def studio_mcp_oauth_callback(
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
    error_description: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    html_body = await mcp_oauth_service.handle_oauth_callback(
        db,
        code=code,
        state=state,
        error=error,
        error_description=error_description,
    )
    return HTMLResponse(content=html_body)


@router.get("/overview", response_model=StudioOverviewResponse)
async def studio_overview(
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.get_studio_overview(
        db=db,
        current_user=current_user,
        requested_customer_id=customer_id,
    )


@router.get("/assets", response_model=StudioAssetListResponse)
async def studio_assets(
    asset_type: Literal["all", "agent", "workflow"] = Query(default="all"),
    scope: Literal["all", "mine"] = Query(default="all"),
    status: Literal["all", "enabled", "disabled"] = Query(default="all"),
    model_profile_id: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None, max_length=100),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.list_studio_assets(
        db=db,
        current_user=current_user,
        asset_type=asset_type,
        scope=scope,
        status_filter=status,
        model_profile_id=model_profile_id,
        q=q,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.get("/assets/{workflow_id}/profile", response_model=StudioAssetProfileResponse)
async def studio_asset_profile(
    workflow_id: str = Path(..., min_length=1, max_length=255),
    minutes: int = Query(default=1440, ge=5, le=1440),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.get_studio_asset_profile(
        db=db,
        current_user=current_user,
        workflow_id=workflow_id,
        minutes=minutes,
        limit=limit,
        offset=offset,
    )


@router.get("/tools", response_model=StudioToolsCatalogResponse)
async def studio_tools(
    tab: Literal["all", "base", "configured", "mcp"] = Query(default="all"),
    taxonomy: Literal["all", "triggers", "models", "tools", "agents"] = Query(default="all"),
    q: Optional[str] = Query(default=None, max_length=100),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.list_studio_tools(
        db=db,
        current_user=current_user,
        tab=tab,
        taxonomy=taxonomy,
        q=q,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.get("/runs", response_model=StudioRunsListResponse)
async def studio_runs(
    minutes: int = Query(default=1440, ge=5, le=1440),
    workflow_id: Optional[str] = Query(default=None),
    asset_type: Literal["all", "agent", "workflow"] = Query(default="all"),
    status: Literal["all", "completed", "failed", "running"] = Query(default="all"),
    scope: Literal["all", "mine"] = Query(default="all"),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.list_studio_runs(
        db=db,
        current_user=current_user,
        minutes=minutes,
        workflow_id=workflow_id,
        asset_type=asset_type,
        status_filter=status,
        scope=scope,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.get("/search", response_model=StudioSearchResponse)
async def studio_search(
    q: str = Query(..., min_length=1, max_length=100),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.search_studio(
        db=db,
        current_user=current_user,
        q=q,
        requested_customer_id=customer_id,
    )


@router.post("/pins", response_model=PinAssetResponse)
async def pin_asset(
    body: PinAssetRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.pin_studio_asset(
        db=db,
        current_user=current_user,
        workflow_id=body.workflow_id,
    )


@router.delete("/pins/{workflow_id}", response_model=PinAssetResponse)
async def unpin_asset(
    workflow_id: str = Path(..., min_length=1, max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.unpin_studio_asset(
        db=db,
        current_user=current_user,
        workflow_id=workflow_id,
    )


# ==============================================================================
# BLOCK COMMENT: SINGLE-PURPOSE CONFIGURED TOOLS ENDPOINTS (STORY-AGENT-002)
# ==============================================================================
@router.get("/tools/base/{base_node_name}/blueprint", response_model=BaseToolBlueprintResponse)
async def base_tool_blueprint(
    base_node_name: str = Path(..., min_length=1, max_length=255),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.get_base_tool_blueprint(db, current_user, base_node_name, customer_id)


@router.post("/tools/configured", response_model=ConfiguredToolDetailResponse, status_code=status.HTTP_201_CREATED)
async def create_configured_tool(
    body: CreateConfiguredToolRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.create_configured_tool(db, current_user, body)


# NOTE: `/test` is declared before `/{tool_id}` routes so it is never shadowed.
@router.post("/tools/configured/test", response_model=TestConfiguredToolResponse)
async def test_configured_tool(
    body: TestConfiguredToolRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.test_configured_tool(db, current_user, body)


@router.get("/tools/configured/{tool_id}", response_model=ConfiguredToolDetailResponse)
async def get_configured_tool(
    tool_id: str = Path(..., min_length=1, max_length=255),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.get_configured_tool_detail(db, current_user, tool_id, customer_id)


@router.put("/tools/configured/{tool_id}", response_model=ConfiguredToolDetailResponse)
async def update_configured_tool(
    body: UpdateConfiguredToolRequest,
    tool_id: str = Path(..., min_length=1, max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.update_configured_tool(db, current_user, tool_id, body)


@router.patch("/tools/configured/{tool_id}/mcp", response_model=ConfiguredToolDetailResponse)
async def toggle_configured_tool_mcp(
    body: ToggleConfiguredToolMcpRequest,
    tool_id: str = Path(..., min_length=1, max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.toggle_configured_tool_mcp(db, current_user, tool_id, body)


@router.post("/tools/configured/{tool_id}/clone", response_model=ConfiguredToolDetailResponse, status_code=status.HTTP_201_CREATED)
async def clone_configured_tool(
    body: CloneConfiguredToolRequest,
    tool_id: str = Path(..., min_length=1, max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.clone_configured_tool(db, current_user, tool_id, body)


@router.delete("/tools/configured/{tool_id}", response_model=DeleteConfiguredToolResponse)
async def delete_configured_tool(
    tool_id: str = Path(..., min_length=1, max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await tools_service.delete_configured_tool(db, current_user, tool_id)


# ==============================================================================
# EPIC-RESOURCE-001 (v1.1.0): Tier-1 Node Configs (/node-configs) &
# Tier-2 Versioned Tools (/v2/tools)
# ==============================================================================

@router.get("/node-configs", response_model=TenantResourceListResponse)
async def list_studio_node_configs(
    customer_id: Optional[str] = Query(default=None),
    resource_mode: Optional[Literal["BASE_ONLY", "RUNNABLE"]] = Query(default=None),
    category_id: Optional[str] = Query(default=None),
    base_node_name: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.list_tenant_resources(
        db=db,
        current_user=current_user,
        requested_customer_id=customer_id,
        resource_mode=resource_mode,
        category_id=category_id,
        base_node_name=base_node_name,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/node-configs", response_model=TenantResourceDetailResponse, status_code=status.HTTP_201_CREATED)
async def create_studio_node_config(
    body: CreateTenantResourceRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.create_tenant_resource(db, current_user, body)


@router.get("/node-configs/{config_id}", response_model=TenantResourceDetailResponse)
async def get_studio_node_config(
    config_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.get_tenant_resource(db, current_user, config_id, customer_id)


@router.put("/node-configs/{config_id}", response_model=TenantResourceDetailResponse)
async def update_studio_node_config(
    body: UpdateTenantResourceRequest,
    config_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.update_tenant_resource(db, current_user, config_id, body, customer_id)


@router.delete("/node-configs/{config_id}", response_model=DeleteTenantResourceResponse)
async def delete_studio_node_config(
    config_id: str = Path(..., min_length=1, max_length=36),
    force: bool = Query(default=False),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.delete_tenant_resource(db, current_user, config_id, force, customer_id)


# ==============================================================================
# EPIC-RESOURCE-001 (v1.1.0): Anthropic/MCP Read-Only Context Resources (/resources)
# Phase 1: STATIC_DOC & KNOWLEDGE_BASE
# ==============================================================================

@router.get("/resources/knowledge-bases", response_model=KnowledgeBaseOptionListResponse)
async def list_resource_knowledge_bases(
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await context_resources_service.list_available_knowledge_bases(
        db=db,
        current_user=current_user,
        requested_customer_id=customer_id,
    )


@router.get("/resources", response_model=ContextResourceListResponse)
async def list_studio_context_resources(
    customer_id: Optional[str] = Query(default=None),
    source_type: Optional[Literal["STATIC_DOC", "KNOWLEDGE_BASE"]] = Query(default=None),
    category_id: Optional[str] = Query(default=None),
    mcp_only: bool = Query(default=False),
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await context_resources_service.list_context_resources(
        db=db,
        current_user=current_user,
        requested_customer_id=customer_id,
        source_type=source_type,
        category_id=category_id,
        mcp_only=mcp_only,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/resources", response_model=ContextResourceDetailResponse, status_code=status.HTTP_201_CREATED)
async def create_studio_context_resource(
    body: CreateContextResourceRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await context_resources_service.create_context_resource(db, current_user, body)


@router.get("/resources/{resource_id}", response_model=ContextResourceDetailResponse)
async def get_studio_context_resource(
    resource_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await context_resources_service.get_context_resource(
        db, current_user, resource_id, requested_customer_id=customer_id
    )


@router.put("/resources/{resource_id}", response_model=ContextResourceDetailResponse)
async def update_studio_context_resource(
    body: UpdateContextResourceRequest,
    resource_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await context_resources_service.update_context_resource(
        db, current_user, resource_id, body, requested_customer_id=customer_id
    )


@router.delete("/resources/{resource_id}", response_model=DeleteContextResourceResponse)
async def delete_studio_context_resource(
    resource_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await context_resources_service.delete_context_resource(
        db, current_user, resource_id, requested_customer_id=customer_id
    )


# ==============================================================================
# EXTERNAL MCP OAUTH 2.0 APPS & CONNECTIONS (EPIC-MCP-001 / STORY-MCP-007 / #16)
# ==============================================================================
@router.get("/mcp-oauth-apps/presets", response_model=list[mcp_oauth_service.McpOAuthPresetSummary])
async def list_studio_mcp_oauth_presets(
    include_disabled: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.list_oauth_presets(
        db,
        current_user,
        include_disabled=include_disabled,
    )


@router.post(
    "/mcp-oauth-apps/presets",
    response_model=mcp_oauth_service.McpOAuthPresetSummary,
    status_code=status.HTTP_201_CREATED,
)
async def create_studio_mcp_oauth_preset(
    body: mcp_oauth_service.McpOAuthPresetCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.create_oauth_preset(db, current_user, body)


@router.post(
    "/mcp-oauth-apps/presets/seed",
    response_model=mcp_oauth_service.McpOAuthPresetSeedResponse,
)
async def seed_studio_mcp_oauth_presets(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.seed_oauth_presets_action(db, current_user)


@router.put(
    "/mcp-oauth-apps/presets/{preset_key}",
    response_model=mcp_oauth_service.McpOAuthPresetSummary,
)
async def update_studio_mcp_oauth_preset(
    body: mcp_oauth_service.McpOAuthPresetUpdateRequest,
    preset_key: str = Path(..., min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.update_oauth_preset(db, current_user, preset_key, body)


@router.delete("/mcp-oauth-apps/presets/{preset_key}")
async def delete_studio_mcp_oauth_preset(
    preset_key: str = Path(..., min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.delete_oauth_preset(db, current_user, preset_key)


@router.post("/mcp-oauth-apps/test", response_model=mcp_oauth_service.McpOAuthTestResponse)
async def test_studio_mcp_oauth_app(
    body: mcp_oauth_service.McpOAuthTestRequest,
    current_user: User = Depends(get_current_user),
):
    return await mcp_oauth_service.test_oauth_app_config(current_user, body)


@router.get("/mcp-oauth-apps", response_model=mcp_oauth_service.McpOAuthAppListResponse)
async def list_studio_mcp_oauth_apps(
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.list_oauth_apps(db, current_user, requested_customer_id=customer_id)


@router.post("/mcp-oauth-apps", response_model=mcp_oauth_service.McpOAuthAppSummary, status_code=status.HTTP_201_CREATED)
async def create_studio_mcp_oauth_app(
    body: mcp_oauth_service.McpOAuthAppCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.create_oauth_app(db, current_user, body)


@router.put("/mcp-oauth-apps/{app_id}", response_model=mcp_oauth_service.McpOAuthAppSummary)
async def update_studio_mcp_oauth_app(
    body: mcp_oauth_service.McpOAuthAppUpdateRequest,
    app_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.update_oauth_app(db, current_user, app_id, body)


@router.delete("/mcp-oauth-apps/{app_id}")
async def delete_studio_mcp_oauth_app(
    app_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.delete_oauth_app(db, current_user, app_id)


@router.post("/mcp-servers/{server_id}/oauth/authorize", response_model=mcp_oauth_service.McpOAuthAuthorizeResponse)
async def authorize_studio_mcp_server_oauth(
    request: Request,
    body: mcp_oauth_service.McpOAuthAuthorizeRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    base_url = str(request.base_url).rstrip("/")
    return await mcp_oauth_service.start_oauth_authorize(db, current_user, server_id, body, request_base_url=base_url)


@router.post("/mcp-servers/{server_id}/oauth/disconnect", response_model=mcp_oauth_service.McpOAuthConnectionStatusResponse)
async def disconnect_studio_mcp_server_oauth(
    body: mcp_oauth_service.McpOAuthDisconnectRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.disconnect_mcp_server_oauth(db, current_user, server_id, body)


# ==============================================================================
# EXTERNAL MCP SERVER REGISTRY (EPIC-MCP-001 / STORY-MCP-002 / Issue #11)
# ==============================================================================
@router.get("/mcp-servers", response_model=McpServerListResponse)
async def list_studio_mcp_servers(
    scope: Literal["all", "generic", "tenant"] = Query(default="all"),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.list_mcp_servers(
        db, current_user, scope=scope, requested_customer_id=customer_id
    )


@router.get("/mcp-servers/audit-logs", response_model=McpAuditLogListResponse)
async def list_studio_mcp_audit_logs(
    server_id: Optional[str] = Query(default=None),
    customer_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.list_mcp_audit_logs(
        db, current_user, server_id=server_id, requested_customer_id=customer_id, limit=limit
    )


@router.get("/mcp-servers/runtime-limits")
async def get_mcp_runtime_limits(
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return resolved Platform + optional Tenant MCP runtime limits."""
    from app.core.platform_settings import (
        DEFAULT_MCP_DESCRIPTION_MAX_CHARS,
        DEFAULT_MCP_OBSERVATION_CEILING_CHARS,
        DEFAULT_MCP_OBSERVATION_MAX_CHARS,
        MAX_MCP_DESCRIPTION_MAX_CHARS,
        MAX_MCP_OBSERVATION_MAX_CHARS,
        MIN_MCP_DESCRIPTION_MAX_CHARS,
        MIN_MCP_OBSERVATION_MAX_CHARS,
        resolve_mcp_description_limits,
        resolve_mcp_observation_limits,
    )

    is_sys = service.is_system_admin(current_user)
    if is_sys:
        eff_tenant = (
            str(customer_id).strip()
            if customer_id and str(customer_id).strip() and str(customer_id).strip() != "all"
            else None
        )
    else:
        user_tenant = str(current_user.customer_id or "").strip()
        if customer_id and str(customer_id).strip() not in ("", "all", user_tenant):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-tenant access denied",
            )
        eff_tenant = user_tenant or None

    obs = await resolve_mcp_observation_limits(db, tenant_id=eff_tenant)
    desc = await resolve_mcp_description_limits(db, tenant_id=eff_tenant)
    return {
        "customer_id": eff_tenant,
        "can_edit_platform": is_sys,
        "can_edit_tenant": bool(eff_tenant),
        "observation": obs,
        "description": desc,
        "defaults": {
            "observation_max_chars": DEFAULT_MCP_OBSERVATION_MAX_CHARS,
            "observation_ceiling_chars": DEFAULT_MCP_OBSERVATION_CEILING_CHARS,
            "description_max_chars": DEFAULT_MCP_DESCRIPTION_MAX_CHARS,
        },
        "bounds": {
            "observation_max_chars": {
                "min": MIN_MCP_OBSERVATION_MAX_CHARS,
                "max": MAX_MCP_OBSERVATION_MAX_CHARS,
            },
            "description_max_chars": {
                "min": MIN_MCP_DESCRIPTION_MAX_CHARS,
                "max": MAX_MCP_DESCRIPTION_MAX_CHARS,
            },
        },
    }


@router.put("/mcp-servers/runtime-limits")
async def update_mcp_runtime_limits(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update Platform defaults/ceiling (System Admin) or Tenant overrides (Tenant/System Admin)."""
    from app.core.platform_settings import (
        KEY_MCP_DESCRIPTION_MAX_CHARS,
        KEY_MCP_OBSERVATION_CEILING_CHARS,
        KEY_MCP_OBSERVATION_MAX_CHARS,
        MAX_MCP_DESCRIPTION_MAX_CHARS,
        MAX_MCP_OBSERVATION_MAX_CHARS,
        MIN_MCP_DESCRIPTION_MAX_CHARS,
        MIN_MCP_OBSERVATION_MAX_CHARS,
        delete_platform_setting,
        resolve_mcp_description_limits,
        resolve_mcp_observation_limits,
        set_platform_setting,
        tenant_mcp_description_key,
        tenant_mcp_observation_key,
    )

    scope = str(body.get("scope") or "tenant").strip().lower()
    if scope not in ("platform", "tenant"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="scope must be 'platform' or 'tenant'",
        )

    is_sys = service.is_system_admin(current_user)
    actor_id = str(current_user.id) if getattr(current_user, "id", None) is not None else None

    def _validate_int(val, name: str, lo: int, hi: int, *, allow_none: bool = False) -> Optional[int]:
        if val is None or val == "":
            if allow_none:
                return None
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{name} is required",
            )
        try:
            n = int(val)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{name} must be an integer",
            )
        if n < lo or n > hi:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{name} must be between {lo} and {hi}",
            )
        return n

    if scope == "platform":
        if not is_sys:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only System Admins can update platform-wide MCP runtime limits",
            )
        if "observation_max_chars" in body:
            val = _validate_int(
                body.get("observation_max_chars"),
                "observation_max_chars",
                MIN_MCP_OBSERVATION_MAX_CHARS,
                MAX_MCP_OBSERVATION_MAX_CHARS,
            )
            await set_platform_setting(
                db,
                KEY_MCP_OBSERVATION_MAX_CHARS,
                val,
                description="Platform default max characters kept from an external MCP tool response.",
                updated_by=actor_id,
            )
        if "observation_ceiling_chars" in body:
            val = _validate_int(
                body.get("observation_ceiling_chars"),
                "observation_ceiling_chars",
                MIN_MCP_OBSERVATION_MAX_CHARS,
                MAX_MCP_OBSERVATION_MAX_CHARS,
            )
            await set_platform_setting(
                db,
                KEY_MCP_OBSERVATION_CEILING_CHARS,
                val,
                description="Hard upper ceiling for tenant and agent MCP observation char overrides.",
                updated_by=actor_id,
            )
        if "description_max_chars" in body:
            val = _validate_int(
                body.get("description_max_chars"),
                "description_max_chars",
                MIN_MCP_DESCRIPTION_MAX_CHARS,
                MAX_MCP_DESCRIPTION_MAX_CHARS,
            )
            await set_platform_setting(
                db,
                KEY_MCP_DESCRIPTION_MAX_CHARS,
                val,
                description="Platform default max characters kept from an external MCP tool description.",
                updated_by=actor_id,
            )
        eff_tenant = body.get("customer_id")
        eff_tenant = str(eff_tenant).strip() if eff_tenant and str(eff_tenant).strip() != "all" else None
    else:
        raw_cid = body.get("customer_id")
        if is_sys:
            eff_tenant = str(raw_cid).strip() if raw_cid and str(raw_cid).strip() != "all" else None
            if not eff_tenant:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="customer_id is required for tenant scope",
                )
        else:
            user_tenant = str(current_user.customer_id or "").strip()
            if raw_cid and str(raw_cid).strip() not in ("", "all", user_tenant):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cross-tenant access denied",
                )
            eff_tenant = user_tenant
            if not eff_tenant:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="No tenant associated with user",
                )

        if "observation_max_chars" in body:
            val = _validate_int(
                body.get("observation_max_chars"),
                "observation_max_chars",
                MIN_MCP_OBSERVATION_MAX_CHARS,
                MAX_MCP_OBSERVATION_MAX_CHARS,
                allow_none=True,
            )
            key = tenant_mcp_observation_key(eff_tenant)
            if val is None:
                await delete_platform_setting(db, key)
            else:
                await set_platform_setting(
                    db,
                    key,
                    val,
                    description=f"Tenant {eff_tenant} MCP observation max chars override.",
                    updated_by=actor_id,
                )

        if "description_max_chars" in body:
            val = _validate_int(
                body.get("description_max_chars"),
                "description_max_chars",
                MIN_MCP_DESCRIPTION_MAX_CHARS,
                MAX_MCP_DESCRIPTION_MAX_CHARS,
                allow_none=True,
            )
            key = tenant_mcp_description_key(eff_tenant)
            if val is None:
                await delete_platform_setting(db, key)
            else:
                await set_platform_setting(
                    db,
                    key,
                    val,
                    description=f"Tenant {eff_tenant} MCP description max chars override.",
                    updated_by=actor_id,
                )

    return {
        "status": "updated",
        "customer_id": eff_tenant,
        "observation": await resolve_mcp_observation_limits(db, tenant_id=eff_tenant),
        "description": await resolve_mcp_description_limits(db, tenant_id=eff_tenant),
    }


@router.post("/mcp-servers", response_model=McpServerSummary, status_code=status.HTTP_201_CREATED)
async def create_studio_mcp_server(
    body: CreateMcpServerRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.create_mcp_server(db, current_user, body)


@router.put("/mcp-servers/{server_id}", response_model=McpServerSummary)
async def update_studio_mcp_server(
    body: UpdateMcpServerRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.update_mcp_server(db, current_user, server_id, body)


@router.post("/mcp-servers/{server_id}/toggle", response_model=McpServerSummary)
async def toggle_studio_mcp_server(
    body: ToggleMcpServerRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.toggle_mcp_server(db, current_user, server_id, body)


@router.put("/mcp-servers/{server_id}/override", response_model=McpServerSummary)
async def upsert_studio_mcp_server_override(
    body: TenantOverrideRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.upsert_tenant_override(db, current_user, server_id, body)


@router.get("/mcp-servers/{server_id}/tenants", response_model=McpServerTenantAssignmentsResponse)
async def list_studio_mcp_server_tenants(
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.list_mcp_server_tenants(db, current_user, server_id)


@router.put("/mcp-servers/{server_id}/tenants", response_model=BulkAssignMcpTenantsResponse)
async def bulk_assign_studio_mcp_server_tenants(
    body: BulkAssignMcpTenantsRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.bulk_assign_mcp_server_tenants(db, current_user, server_id, body)


@router.delete("/mcp-servers/{server_id}", response_model=DeleteMcpServerResponse)
async def delete_studio_mcp_server(
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_servers_service.delete_mcp_server(db, current_user, server_id)


# ==============================================================================
# EPIC-MCP-HOSTED-001: Hosted MCP Server Tool Bindings (Many-to-Many + Scopes)
# ==============================================================================

@router.get("/mcp-servers/{server_id}/bindings", response_model=McpServerToolBindingListResponse)
async def list_studio_hosted_mcp_bindings(
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await hosted_mcp_service.list_server_tool_bindings(db, current_user, server_id)


@router.post(
    "/mcp-servers/{server_id}/bindings",
    response_model=McpServerToolBindingSummary,
    status_code=status.HTTP_201_CREATED,
)
async def create_studio_hosted_mcp_binding(
    body: McpServerToolBindingCreateRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await hosted_mcp_service.create_server_tool_binding(db, current_user, server_id, body)


@router.patch(
    "/mcp-servers/{server_id}/bindings/{binding_id}",
    response_model=McpServerToolBindingSummary,
)
async def update_studio_hosted_mcp_binding(
    body: McpServerToolBindingUpdateRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    binding_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await hosted_mcp_service.update_server_tool_binding(db, current_user, server_id, binding_id, body)


@router.delete("/mcp-servers/{server_id}/bindings/{binding_id}")
async def delete_studio_hosted_mcp_binding(
    server_id: str = Path(..., min_length=1, max_length=36),
    binding_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await hosted_mcp_service.delete_server_tool_binding(db, current_user, server_id, binding_id)


# ==============================================================================
# STORY-MCP-003 (Issue #12): Discovery, Sync, Optional Auto-Sync & Tool Testing
# ==============================================================================

@router.post("/mcp-servers/{server_id}/test", response_model=TestMcpConnectionResponse)
async def test_studio_mcp_server(
    body: TestMcpConnectionRequest = TestMcpConnectionRequest(),
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.test_mcp_server_connection(
        db, current_user, server_id, body.customer_id
    )


@router.post("/mcp-servers/{server_id}/sync", response_model=SyncMcpServerResponse)
async def sync_studio_mcp_server(
    body: SyncMcpServerRequest = SyncMcpServerRequest(),
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.sync_mcp_server(
        db, current_user, server_id, body.customer_id
    )


@router.patch("/mcp-servers/{server_id}/schedule")
async def update_studio_mcp_server_schedule(
    body: UpdateMcpScheduleRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.update_mcp_schedule(db, current_user, server_id, body)


@router.get("/mcp-servers/{server_id}/tools", response_model=McpServerToolListResponse)
async def list_studio_mcp_server_tools(
    server_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.list_mcp_server_tools(db, current_user, server_id, customer_id)


@router.post("/mcp-servers/{server_id}/tools/bulk-toggle", response_model=BulkToggleMcpToolsResponse)
async def bulk_toggle_studio_mcp_server_tools(
    body: BulkToggleMcpToolsRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.bulk_toggle_mcp_server_tools(db, current_user, server_id, body)


@router.patch("/mcp-servers/{server_id}/tools/{tool_id}", response_model=McpServerToolSummary)
async def toggle_studio_mcp_server_tool(
    body: ToggleMcpToolRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    tool_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.toggle_mcp_server_tool(db, current_user, server_id, tool_id, body)


@router.delete("/mcp-servers/{server_id}/tools/{tool_id}", response_model=DeleteMcpToolResponse)
async def delete_studio_stale_mcp_tool(
    server_id: str = Path(..., min_length=1, max_length=36),
    tool_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.delete_stale_mcp_tool(db, current_user, server_id, tool_id)


@router.post("/mcp-servers/{server_id}/tools/{tool_id}/test", response_model=TestMcpToolResponse)
async def test_studio_mcp_server_tool(
    body: TestMcpToolRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    tool_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.test_mcp_server_tool(
        db=db,
        current_user=current_user,
        server_id=server_id,
        tool_id=tool_id,
        arguments=body.arguments,
        requested_customer_id=body.customer_id,
        reason=body.reason,
    )


@router.get("/mcp-servers/{server_id}/resources", response_model=McpServerResourceListResponse)
async def list_studio_mcp_server_resources(
    server_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.list_mcp_server_resources(db, current_user, server_id, customer_id)


@router.get("/mcp-tools/available", response_model=AvailableMcpToolsResponse)
async def list_studio_available_mcp_tools(
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_discovery_service.list_available_mcp_tools(db, current_user, customer_id)


@router.get("/v2/tools", response_model=TenantToolListResponse)
async def list_studio_v2_tools(
    customer_id: Optional[str] = Query(default=None),
    parent_resource_id: Optional[str] = Query(default=None),
    category_id: Optional[str] = Query(default=None),
    base_node_name: Optional[str] = Query(default=None),
    lifecycle_status: Optional[Literal["DRAFT", "PENDING_APPROVAL", "PUBLISHED", "DEPRECATED"]] = Query(default=None),
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.list_v2_tools(
        db=db,
        current_user=current_user,
        requested_customer_id=customer_id,
        parent_resource_id=parent_resource_id,
        category_id=category_id,
        base_node_name=base_node_name,
        lifecycle_status=lifecycle_status,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/v2/tools", response_model=TenantToolDetailResponse, status_code=status.HTTP_201_CREATED)
async def create_studio_v2_tool(
    body: CreateV2ToolRequest,
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.create_v2_tool(db, current_user, body, customer_id)


@router.post("/v2/tools/draft-description", response_model=DraftToolDescriptionResponse)
async def draft_studio_v2_tool_description(
    body: DraftToolDescriptionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await agents_service.draft_tool_description(db, current_user, body)


@router.get("/v2/tools/{tool_id}", response_model=TenantToolDetailResponse)
async def get_studio_v2_tool(
    tool_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.get_v2_tool(db, current_user, tool_id, customer_id)


@router.put("/v2/tools/{tool_id}", response_model=TenantToolDetailResponse)
async def update_studio_v2_tool(
    body: UpdateV2ToolRequest,
    tool_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.update_v2_tool(db, current_user, tool_id, body, customer_id)


@router.delete("/v2/tools/{tool_id}", response_model=DeleteV2ToolResponse)
async def delete_studio_v2_tool(
    tool_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.delete_v2_tool(db, current_user, tool_id, customer_id)


@router.post("/v2/tools/{tool_id}/resolve", response_model=ResolveToolRuntimeResponse)
async def resolve_studio_v2_tool_runtime(
    body: ResolveToolRuntimeRequest,
    tool_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await resources_service.resolve_tool_runtime_payload(
        db=db,
        current_user=current_user,
        tool_id=tool_id,
        runtime_inputs=body.runtime_inputs,
        version_number=body.version_number,
        requested_customer_id=customer_id,
    )


@router.post("/v2/tools/{tool_id}/execute", response_model=ExecuteV2ToolResponse)
async def execute_studio_v2_tool(
    body: ResolveToolRuntimeRequest,
    tool_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Resolve locked_functional_config + exposed runtime_inputs so /studio/tools Test matches Agent/MCP execution.
    return await resources_service.execute_v2_tool(
        db=db,
        current_user=current_user,
        tool_id=tool_id,
        runtime_inputs=body.runtime_inputs,
        version_number=body.version_number,
        requested_customer_id=customer_id,
        source="studio_api",
        bypass_hitl=False,
    )


# ==============================================================================
# EPIC-RESOURCE-001 (Phase B): Dedicated No-Graph Agent Builder & Tool Bindings
# ==============================================================================

@router.get("/agents", response_model=StudioAssetListResponse)
async def list_studio_agents(
    scope: Literal["all", "mine"] = Query(default="all"),
    status: Literal["all", "enabled", "disabled"] = Query(default="all"),
    model_profile_id: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None, max_length=100),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.list_studio_assets(
        db=db,
        current_user=current_user,
        asset_type="agent",
        scope=scope,
        status_filter=status,
        model_profile_id=model_profile_id,
        q=q,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.post("/agents", response_model=AgentConfigResponse, status_code=status.HTTP_201_CREATED)
async def create_studio_agent(
    body: CreateAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await agents_service.create_agent(db, current_user, body)


@router.post("/agents/draft-instructions", response_model=DraftAgentInstructionsResponse)
async def draft_studio_agent_instructions(
    body: DraftAgentInstructionsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await agents_service.draft_agent_instructions(db, current_user, body)


@router.get("/agents/export-bundle", response_model=dict)
async def export_studio_agents_bundle(
    customer_id: Optional[str] = Query(default=None),
    include_workflows: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.api.studio import bundle_export_service

    return await bundle_export_service.export_tenant_bundle(
        db=db,
        current_user=current_user,
        requested_customer_id=customer_id,
        include_workflows=include_workflows,
    )


@router.post("/agents/import-bundle", response_model=dict)
async def import_studio_agents_bundle(
    payload: Dict[str, Any] = Body(...),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.api.studio import bundle_export_service

    return await bundle_export_service.import_tenant_bundle(
        db=db,
        current_user=current_user,
        payload=payload,
        requested_customer_id=customer_id,
    )


@router.get("/agents/{agent_id}", response_model=AgentConfigResponse)
async def get_studio_agent(
    agent_id: str = Path(..., min_length=1, max_length=255),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await agents_service.get_agent_config(db, current_user, agent_id, customer_id)


@router.put("/agents/{agent_id}", response_model=AgentConfigResponse)
async def update_studio_agent(
    body: UpdateAgentRequest,
    agent_id: str = Path(..., min_length=1, max_length=255),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await agents_service.update_agent(db, current_user, agent_id, body, customer_id)


@router.post("/agents/{agent_id}/test", response_model=AgentTestResponse)
async def test_studio_agent(
    body: AgentTestRequest,
    agent_id: str = Path(..., min_length=1, max_length=255),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await agents_service.run_agent_test(db, current_user, agent_id, body, customer_id)


@router.post("/agents/{agent_id}/invoke", response_model=AgentTestResponse)
async def invoke_studio_agent(
    body: AgentTestRequest,
    agent_id: str = Path(..., min_length=1, max_length=255),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await agents_service.invoke_agent(db, current_user, agent_id, body, customer_id)


# ==============================================================================
# END-USER WORKSPACE (`/home`): Least-Privilege Agent List, Runs & Per-User OAuth
# Uses `get_current_user` (AuthN) directly rather than Studio `dynamic_api_guard`;
# service layer strictly enforces `customer_id` and `user_id` isolation.
# ==============================================================================

user_workspace_router = APIRouter(prefix="/api/studio/me", tags=["User Workspace"])


@user_workspace_router.get("/agents", response_model=user_workspace_service.UserAgentListResponse)
async def list_my_studio_agents(
    hours: int = Query(default=24, ge=1, le=720),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await user_workspace_service.list_my_agents(db, current_user, hours=hours)


@user_workspace_router.post("/agents/{agent_id}/invoke", response_model=AgentTestResponse)
async def invoke_my_studio_agent(
    body: AgentTestRequest,
    agent_id: str = Path(..., min_length=1, max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Strictly derive tenant_id from current_user (never client-supplied customer_id).
    return await agents_service.invoke_agent(db, current_user, agent_id, body, requested_customer_id=None, source="user_home")


@user_workspace_router.post("/mcp-servers/{server_id}/oauth/authorize", response_model=mcp_oauth_service.McpOAuthAuthorizeResponse)
async def authorize_my_mcp_server_oauth(
    request: Request,
    body: mcp_oauth_service.McpOAuthAuthorizeRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    base_url = str(request.base_url).rstrip("/")
    return await mcp_oauth_service.start_oauth_authorize(
        db,
        current_user,
        server_id,
        body,
        request_base_url=base_url,
        allow_end_user=True,
    )


@user_workspace_router.post("/mcp-servers/{server_id}/oauth/disconnect", response_model=mcp_oauth_service.McpOAuthConnectionStatusResponse)
async def disconnect_my_mcp_server_oauth(
    body: mcp_oauth_service.McpOAuthDisconnectRequest,
    server_id: str = Path(..., min_length=1, max_length=36),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await mcp_oauth_service.disconnect_mcp_server_oauth(
        db,
        current_user,
        server_id,
        body,
        allow_end_user=True,
    )


# ==============================================================================
# EPIC-RESOURCE-001 (Phase C): Unified HITL & Tool Publish Pending Actions
# ==============================================================================

@router.get("/approvals", response_model=ApprovalsDashboardResponse)
async def list_studio_approvals(
    status: Optional[Literal["ALL", "PENDING", "APPROVED", "REJECTED", "EXPIRED"]] = Query(default="ALL"),
    customer_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await approvals_service.list_approvals_dashboard(
        db=db,
        current_user=current_user,
        status_filter=status,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.post("/approvals", response_model=PendingActionSummary, status_code=status.HTTP_201_CREATED)
async def create_studio_approval(
    body: CreatePendingActionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await approvals_service.create_pending_action(db, current_user, body)


@router.post("/approvals/{action_id}/decide", response_model=PendingActionSummary)
async def decide_studio_approval(
    body: DecidePendingActionRequest,
    action_id: str = Path(..., min_length=1, max_length=36),
    customer_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await approvals_service.decide_pending_action(
        db=db,
        current_user=current_user,
        action_id=action_id,
        payload=body,
        requested_customer_id=customer_id,
    )
