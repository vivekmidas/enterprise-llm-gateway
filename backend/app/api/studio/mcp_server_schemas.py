"""
Pydantic v2 DTOs for External MCP Server Registry (EPIC-MCP-001 / STORY-MCP-002 / Issue #11).
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

McpServerScope = Literal["generic", "tenant"]
McpAuthType = Literal["none", "bearer", "api_key_header"]
McpAuthMode = Literal["inherit", "override"]


class CreateMcpServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    scope: McpServerScope = "tenant"
    customer_id: Optional[str] = Field(default=None, max_length=36)
    endpoint_url: str = Field(..., min_length=1, max_length=1024)
    allowed_hosts: List[str] = Field(default_factory=list)
    auth_type: McpAuthType = "none"
    auth_header_name: Optional[str] = Field(default=None, max_length=128)
    auth_secret: Optional[str] = Field(default=None, max_length=4096)
    is_enabled: bool = False


class UpdateMcpServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    endpoint_url: Optional[str] = Field(default=None, min_length=1, max_length=1024)
    allowed_hosts: Optional[List[str]] = Field(default=None)
    auth_type: Optional[McpAuthType] = Field(default=None)
    auth_header_name: Optional[str] = Field(default=None, max_length=128)
    # Replace-only: omitted/blank keeps existing secret; auth_type='none' purges secret
    auth_secret: Optional[str] = Field(default=None, max_length=4096)
    is_enabled: Optional[bool] = Field(default=None)
    reason: Optional[str] = Field(default=None, max_length=500)


class ToggleMcpServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_enabled: bool
    customer_id: Optional[str] = Field(default=None, max_length=36)
    # Required when system_admin force-enables a generic server on behalf of a tenant
    reason: Optional[str] = Field(default=None, max_length=500)


class TenantOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Optional[str] = Field(default=None, max_length=36)
    is_enabled: Optional[bool] = Field(default=None)
    auth_mode: McpAuthMode = "inherit"
    auth_type: Optional[McpAuthType] = Field(default=None)
    auth_header_name: Optional[str] = Field(default=None, max_length=128)
    auth_secret: Optional[str] = Field(default=None, max_length=4096)
    reason: Optional[str] = Field(default=None, max_length=500)


class McpServerSummary(BaseModel):
    id: str
    scope: McpServerScope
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
    opted_in_tenants_count: Optional[int] = None
    health_status: str = "untested"
    tenant_health_status: Optional[str] = None
    last_synced_at: Optional[str] = None
    tenant_last_synced_at: Optional[str] = None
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
