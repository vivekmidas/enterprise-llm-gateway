"""
Pydantic v2 DTOs for External MCP Server Registry (EPIC-MCP-001 / STORY-MCP-002 / Issue #11).
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

McpServerScope = Literal["generic", "tenant"]
McpServerKind = Literal["external", "hosted"]
McpBindingTargetType = Literal["TIER2_TOOL", "WORKFLOW", "RESOURCE"]
McpAuthType = Literal["none", "bearer", "api_key_header", "oauth2"]
McpAuthMode = Literal["inherit", "override"]
# Free-form validated preset slug (DB-backed via oauth_provider_presets)
McpOAuthPreset = str
McpOAuthConnectionStatus = Literal["connected", "needs_reauth", "disconnected", "unconfigured"]


class CreateMcpServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    scope: McpServerScope = "tenant"
    server_kind: McpServerKind = "external"
    require_auth_for_list: bool = False
    customer_id: Optional[str] = Field(default=None, max_length=36)
    endpoint_url: Optional[str] = Field(default=None, max_length=1024)
    allowed_hosts: List[str] = Field(default_factory=list)
    auth_type: McpAuthType = "none"
    auth_header_name: Optional[str] = Field(default=None, max_length=128)
    auth_secret: Optional[str] = Field(default=None, max_length=4096)
    oauth_app_id: Optional[str] = Field(default=None, max_length=36)
    is_enabled: bool = False


class UpdateMcpServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    endpoint_url: Optional[str] = Field(default=None, min_length=1, max_length=1024)
    require_auth_for_list: Optional[bool] = None
    allowed_hosts: Optional[List[str]] = Field(default=None)
    auth_type: Optional[McpAuthType] = Field(default=None)
    auth_header_name: Optional[str] = Field(default=None, max_length=128)
    # Replace-only: omitted/blank keeps existing secret; auth_type='none' purges secret
    auth_secret: Optional[str] = Field(default=None, max_length=4096)
    oauth_app_id: Optional[str] = Field(default=None, max_length=36)
    is_enabled: Optional[bool] = Field(default=None)
    reason: Optional[str] = Field(default=None, max_length=500)
    # P1-6: Optional optimistic concurrency (CAS) guard
    expected_updated_at: Optional[str] = Field(default=None, max_length=64)


class ToggleMcpServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_enabled: bool
    customer_id: Optional[str] = Field(default=None, max_length=36)
    # Required when system_admin force-enables a generic server on behalf of a tenant
    reason: Optional[str] = Field(default=None, max_length=500)
    # P1-6: Optional optimistic concurrency (CAS) guard
    expected_updated_at: Optional[str] = Field(default=None, max_length=64)


class TenantOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)
    is_enabled: Optional[bool] = Field(default=None)
    auth_mode: McpAuthMode = "inherit"
    auth_type: Optional[McpAuthType] = Field(default=None)
    auth_header_name: Optional[str] = Field(default=None, max_length=128)
    auth_secret: Optional[str] = Field(default=None, max_length=4096)
    oauth_app_id: Optional[str] = Field(default=None, max_length=36)
    reason: Optional[str] = Field(default=None, max_length=500)


class McpServerSummary(BaseModel):
    id: str
    scope: McpServerScope
    server_kind: McpServerKind = "external"
    require_auth_for_list: bool = False
    customer_id: Optional[str] = None
    customer_name: Optional[str] = None
    slug: str
    name: str
    description: Optional[str] = None
    endpoint_url: str
    # Redacted (None) for workflow_designer
    allowed_hosts: Optional[List[str]] = None
    auth_type: Optional[McpAuthType] = None
    auth_header_name: Optional[str] = None
    has_secret: Optional[bool] = None
    oauth_app_id: Optional[str] = None
    oauth_app_name: Optional[str] = None
    oauth_connection_status: Optional[McpOAuthConnectionStatus] = None
    oauth_expires_at: Optional[str] = None
    oauth_has_refresh_token: Optional[bool] = None
    # Global toggle (for generic) or local toggle (for tenant)
    is_enabled: bool
    # Per-tenant opt-in toggle (for generic servers in a tenant context)
    tenant_enabled: Optional[bool] = None
    effective_enabled: bool
    disabled_globally: bool = False
    # Tenant override details (redacted for workflow_designer)
    auth_mode: Optional[McpAuthMode] = None
    override_auth_type: Optional[McpAuthType] = None
    override_auth_header_name: Optional[str] = None
    override_has_secret: Optional[bool] = None
    override_oauth_app_id: Optional[str] = None
    opted_in_tenants_count: Optional[int] = None
    health_status: str = "untested"
    tenant_health_status: Optional[str] = None
    last_error: Optional[str] = None
    tenant_last_error: Optional[str] = None
    last_tested_at: Optional[str] = None
    tenant_last_tested_at: Optional[str] = None
    last_synced_at: Optional[str] = None
    tenant_last_synced_at: Optional[str] = None
    # STORY-MCP-003: Optional per-server auto-sync schedule (OFF by default, 24h default)
    auto_sync_enabled: bool = False
    auto_sync_interval_hours: int = 24
    next_sync_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class McpServerListResponse(BaseModel):
    items: List[McpServerSummary] = Field(default_factory=list)
    total: int = 0


class DeleteMcpServerResponse(BaseModel):
    id: str
    deleted: bool = True


class McpAuditLogSummary(BaseModel):
    id: str
    server_id: Optional[str] = None
    server_slug: str
    server_scope: str
    customer_id: Optional[str] = None
    actor_user_id: Optional[str] = None
    actor_role: str
    action: str
    reason: Optional[str] = None
    diff_json: Dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[str] = None


class McpAuditLogListResponse(BaseModel):
    items: List[McpAuditLogSummary] = Field(default_factory=list)
    total: int = 0


# ==============================================================================
# STORY-MCP-003 (Issue #12): Discovery, Sync, Schedule & In-UI Tool Testing DTOs
# ==============================================================================

class TestMcpConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)


class McpStageResult(BaseModel):
    stage: str
    label: str
    status: Literal["passed", "failed", "skipped", "warning"]
    latency_ms: int = 0
    detail: Optional[str] = None


class TestMcpConnectionResponse(BaseModel):
    server_id: str
    health_status: str
    latency_ms: int
    protocol_version: Optional[str] = None
    capabilities: Dict[str, Any] = Field(default_factory=dict)
    last_tested_at: str
    error: Optional[str] = None
    error_code: Optional[str] = None
    stages: List[McpStageResult] = Field(default_factory=list)


class SyncMcpServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)


class SyncMcpServerResponse(BaseModel):
    server_id: str
    scope_mode: Literal["global", "tenant", "tenant_connectivity_only"]
    health_status: str
    added: int = 0
    updated: int = 0
    schema_changed: int = 0
    marked_stale: int = 0
    resources_count: int = 0
    last_synced_at: Optional[str] = None
    last_tested_at: str
    warnings: List[str] = Field(default_factory=list)
    sync_truncated: bool = False
    error: Optional[str] = None
    error_code: Optional[str] = None
    stages: List[McpStageResult] = Field(default_factory=list)


class UpdateMcpScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_sync_enabled: bool
    auto_sync_interval_hours: int = Field(default=24, ge=1, le=168)


class McpServerToolSummary(BaseModel):
    id: str
    server_id: str
    name: str
    category: Optional[str] = None
    description: Optional[str] = None
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    schema_hash: str
    # Global layer toggle (for generic) or direct toggle (for tenant)
    global_enabled_for_agent: bool = False
    global_exposed_via_gateway: bool = False
    # Tenant override layer (for generic in tenant context)
    tenant_enabled_for_agent: Optional[bool] = None
    tenant_exposed_via_gateway: Optional[bool] = None
    # Effective toggle state after dual-gate enforcement
    enabled_for_agent: bool = False
    exposed_via_gateway: bool = False
    is_stale: bool = False
    schema_changed_at: Optional[str] = None
    removed_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class McpServerToolListResponse(BaseModel):
    items: List[McpServerToolSummary] = Field(default_factory=list)
    total: int = 0
    context_mode: Literal["global", "tenant"] = "tenant"
    customer_id: Optional[str] = None
    customer_name: Optional[str] = None


class ToggleMcpToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)
    enabled_for_agent: Optional[bool] = None
    exposed_via_gateway: Optional[bool] = None


class BulkToggleMcpToolsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_ids: List[str] = Field(..., min_length=1, max_length=500)
    customer_id: Optional[str] = Field(default=None, max_length=36)
    enabled_for_agent: Optional[bool] = None
    exposed_via_gateway: Optional[bool] = None


class BulkToggleMcpToolsResponse(BaseModel):
    server_id: str
    updated: int = 0
    skipped: int = 0


class DeleteMcpToolResponse(BaseModel):
    id: str
    deleted: bool = True


class McpServerResourceSummary(BaseModel):
    id: str
    server_id: str
    uri: str
    name: str
    mime_type: Optional[str] = None
    description: Optional[str] = None
    is_stale: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class McpServerResourceListResponse(BaseModel):
    items: List[McpServerResourceSummary] = Field(default_factory=list)
    total: int = 0


class TestMcpToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)
    arguments: Dict[str, Any] = Field(default_factory=dict)
    # Required when system_admin tests a tool on a disabled server
    reason: Optional[str] = Field(default=None, max_length=500)


class TestMcpToolResponse(BaseModel):
    tool_id: str
    tool_name: str
    content: List[Dict[str, Any]] = Field(default_factory=list)
    is_error: bool = False
    protocol_error: Optional[str] = None
    error_code: Optional[str] = None
    latency_ms: int
    trace_id: str
    truncated: bool = False


# ==============================================================================
# STORY-MCP-004 (Issue #13): Agent-Available External MCP Tools Picker DTOs
# ==============================================================================

class AvailableMcpToolSummary(BaseModel):
    id: str
    server_id: str
    server_name: str
    server_slug: str
    server_scope: McpServerScope
    server_health_status: str
    name: str
    llm_tool_name: str
    category: Optional[str] = None
    description: Optional[str] = None
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    exposed_param_names: List[str] = Field(default_factory=list)
    schema_hash: str
    updated_at: Optional[str] = None


class AvailableMcpToolsResponse(BaseModel):
    items: List[AvailableMcpToolSummary] = Field(default_factory=list)
    total: int = 0


# ==============================================================================
# Generic MCP Server Tenant Assignment DTOs (Bulk Opt-In / Revoke)
# ==============================================================================

class McpServerTenantAssignmentSummary(BaseModel):
    customer_id: str
    customer_name: str
    customer_domain: Optional[str] = None
    is_enabled: bool = False
    auth_mode: McpAuthMode = "inherit"
    has_override_secret: bool = False
    health_status: str = "untested"
    last_error: Optional[str] = None
    enabled_tools_count: int = 0
    total_tools_count: int = 0


class McpServerTenantAssignmentsResponse(BaseModel):
    server_id: str
    server_name: str
    global_enabled: bool
    items: List[McpServerTenantAssignmentSummary] = Field(default_factory=list)
    total: int = 0


class McpTenantAssignmentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(..., min_length=1, max_length=36)
    is_enabled: bool


class BulkAssignMcpTenantsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignments: List[McpTenantAssignmentItem] = Field(..., min_length=1, max_length=200)
    reason: Optional[str] = Field(default=None, max_length=500)


class BulkAssignMcpTenantsResponse(BaseModel):
    server_id: str
    updated: int = 0
    skipped: List[Dict[str, str]] = Field(default_factory=list)


# ==============================================================================
# EPIC-MCP-HOSTED-001: Hosted MCP Server Tool Binding DTOs
# ==============================================================================

class McpServerToolBindingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_type: McpBindingTargetType = "TIER2_TOOL"
    target_id: str = Field(..., min_length=1, max_length=36)
    tool_name_override: Optional[str] = Field(default=None, max_length=128)
    required_scopes: List[str] = Field(default_factory=list)
    is_enabled: bool = True


class McpServerToolBindingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_name_override: Optional[str] = Field(default=None, max_length=128)
    required_scopes: Optional[List[str]] = None
    is_enabled: Optional[bool] = None


class McpServerToolBindingSummary(BaseModel):
    id: str
    server_id: str
    target_type: McpBindingTargetType
    target_id: str
    tool_name: Optional[str] = None
    tool_name_override: Optional[str] = None
    description: Optional[str] = None
    required_scopes: List[str] = Field(default_factory=list)
    is_enabled: bool = True
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class McpServerToolBindingListResponse(BaseModel):
    items: List[McpServerToolBindingSummary] = Field(default_factory=list)
    total: int = 0
