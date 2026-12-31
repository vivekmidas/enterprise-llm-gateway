"""
Pydantic v2 DTO schemas for Unified Tier-1 Tenant Resources & Tier-2 Versioned Tools
(EPIC-RESOURCE-001 Phase A).

All write DTOs enforce `ConfigDict(extra="forbid")` to prevent mass assignment.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


# ==============================================================================
# Tier-1 Tenant Resources
# ==============================================================================

ResourceMode = Literal["BASE_ONLY", "RUNNABLE"]


class CreateTenantResourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_node_name: str = Field(..., min_length=1, max_length=255)
    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    category_id: Optional[str] = Field(default=None, max_length=36)
    resource_mode: ResourceMode = Field(default="BASE_ONLY")
    system_properties: Dict[str, Any] = Field(default_factory=dict)
    default_properties: Dict[str, Any] = Field(default_factory=dict)
    customer_id: Optional[str] = Field(default=None, max_length=36)


class UpdateTenantResourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    category_id: Optional[str] = Field(default=None, max_length=36)
    resource_mode: Optional[ResourceMode] = Field(default=None)
    system_properties: Optional[Dict[str, Any]] = Field(default=None)
    default_properties: Optional[Dict[str, Any]] = Field(default=None)
    is_enabled: Optional[bool] = Field(default=None)


class TenantResourceSummary(BaseModel):
    id: str
    customer_id: str
    base_node_name: str
    base_node_label: Optional[str] = None
    category_id: Optional[str] = None
    category_label: Optional[str] = None
    slug: str
    name: str
    description: Optional[str] = None
    resource_mode: ResourceMode
    is_enabled: bool
    child_tool_count: int = 0
    created_by: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class TenantResourceDetailResponse(TenantResourceSummary):
    system_properties: Dict[str, Any] = Field(default_factory=dict)
    default_properties: Dict[str, Any] = Field(default_factory=dict)
    secrets_masked: bool = False
    manifest_input_contract: Optional[Dict[str, Any]] = None
    manifest_output_contract: Optional[Dict[str, Any]] = None


class TenantResourceListResponse(BaseModel):
    items: List[TenantResourceSummary]
    total: int


class DeleteTenantResourceResponse(BaseModel):
    id: str
    deleted: bool = True


# ==============================================================================
# Tier-2 Versioned Functional Tools
# ==============================================================================

ToolVisibility = Literal["PRIVATE", "TENANT_SHARED"]
ToolLifecycleStatus = Literal["DRAFT", "PENDING_APPROVAL", "PUBLISHED", "DEPRECATED"]
ToolRiskLevel = Literal["READ_ONLY", "MUTATING"]
ToolHitlPolicy = Literal["OPTIONAL", "ADMIN_REQUIRED"]


class ExposedParamSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=128)
    type: Literal["string", "integer", "number", "boolean", "object", "array", "json"] = "string"
    required: bool = True
    description: Optional[str] = Field(default=None, max_length=500)
    default: Optional[Any] = None


class CreateV2ToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_resource_id: str = Field(..., min_length=1, max_length=36)
    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    category_id: Optional[str] = Field(default=None, max_length=36)
    visibility: ToolVisibility = Field(default="TENANT_SHARED")
    lifecycle_status: ToolLifecycleStatus = Field(default="PUBLISHED")
    risk_level: ToolRiskLevel = Field(default="READ_ONLY")
    hitl_policy: ToolHitlPolicy = Field(default="OPTIONAL")
    default_sla_seconds: Optional[int] = Field(default=None, ge=1, le=604800)
    is_mcp_exposed: bool = Field(default=False)
    locked_functional_config: Dict[str, Any] = Field(default_factory=dict)
    exposed_params: List[ExposedParamSpec] = Field(default_factory=list)
    changelog: Optional[str] = Field(default=None, max_length=1000)


class UpdateV2ToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    category_id: Optional[str] = Field(default=None, max_length=36)
    visibility: Optional[ToolVisibility] = Field(default=None)
    lifecycle_status: Optional[ToolLifecycleStatus] = Field(default=None)
    risk_level: Optional[ToolRiskLevel] = Field(default=None)
    hitl_policy: Optional[ToolHitlPolicy] = Field(default=None)
    default_sla_seconds: Optional[int] = Field(default=None, ge=1, le=604800)
    is_mcp_exposed: Optional[bool] = Field(default=None)
    is_enabled: Optional[bool] = Field(default=None)
    locked_functional_config: Optional[Dict[str, Any]] = Field(default=None)
    exposed_params: Optional[List[ExposedParamSpec]] = Field(default=None)
    changelog: Optional[str] = Field(default=None, max_length=1000)


class ToolVersionSummary(BaseModel):
    id: str
    version_number: int
    locked_functional_config: Dict[str, Any] = Field(default_factory=dict)
    exposed_input_schema: Dict[str, Any] = Field(default_factory=dict)
    output_schema: Optional[Dict[str, Any]] = None
    is_breaking_change: bool = False
    changelog: Optional[str] = None
    published_by: Optional[str] = None
    published_at: Optional[str] = None


class ToolHostedMcpBindingInfo(BaseModel):
    server_id: str
    server_name: str
    server_slug: str
    endpoint_url: str
    auth_type: str = "bearer"
    auth_required: bool = True
    required_scopes: List[str] = Field(default_factory=list)
    is_enabled: bool = True


class TenantToolSummary(BaseModel):
    id: str
    customer_id: str
    parent_resource_id: str
    parent_resource_slug: Optional[str] = None
    parent_resource_name: Optional[str] = None
    base_node_name: Optional[str] = None
    category_id: Optional[str] = None
    category_label: Optional[str] = None
    category_inherited: bool = False
    slug: str
    name: str
    description: Optional[str] = None
    author_id: Optional[str] = None
    author_name: Optional[str] = None
    visibility: ToolVisibility
    lifecycle_status: ToolLifecycleStatus
    active_version_number: int
    risk_level: ToolRiskLevel
    hitl_policy: ToolHitlPolicy
    default_sla_seconds: Optional[int] = None
    is_mcp_exposed: bool = False
    is_enabled: bool = True
    exposed_param_names: List[str] = Field(default_factory=list)
    hosted_mcp_bindings: List[ToolHostedMcpBindingInfo] = Field(default_factory=list)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class TenantToolDetailResponse(TenantToolSummary):
    active_version: Optional[ToolVersionSummary] = None
    versions: List[ToolVersionSummary] = Field(default_factory=list)
    mcp_tool_spec: Dict[str, Any] = Field(default_factory=dict)


class TenantToolListResponse(BaseModel):
    items: List[TenantToolSummary]
    total: int


class DeleteV2ToolResponse(BaseModel):
    id: str
    deleted: bool = True


class ResolveToolRuntimeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_inputs: Dict[str, Any] = Field(default_factory=dict)
    version_number: Optional[int] = Field(default=None, ge=1)


class ResolveToolRuntimeResponse(BaseModel):
    tool_id: str
    version_number: int
    base_node_name: str
    resolved_manifest_inputs: Dict[str, Any] = Field(default_factory=dict)
    effective_hitl_required: bool = False
    effective_sla_seconds: Optional[int] = None


class ExecuteV2ToolResponse(BaseModel):
    tool_id: str
    tool_slug: str
    version_number: int
    base_node_name: str
    status: Literal["completed", "failed", "paused_hitl"]
    output: Any = None
    error: Optional[str] = None
    latency_ms: float = 0.0
    pending_action_id: Optional[str] = None
    pending_action_short_code: Optional[str] = None
    sla_seconds: Optional[int] = None


class DraftToolDescriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, max_length=255)
    slug: Optional[str] = Field(default=None, max_length=128)
    description: Optional[str] = Field(default=None, max_length=4000)
    risk_level: Optional[str] = Field(default=None, max_length=64)
    locked_config: Dict[str, Any] = Field(default_factory=dict)
    exposed_params: List[Dict[str, Any]] = Field(default_factory=list, max_length=50)
    model_profile_id: Optional[str] = Field(default=None, max_length=100)
    customer_id: Optional[str] = Field(default=None, max_length=36)


class DraftToolDescriptionResponse(BaseModel):
    description: str
    llm_mode: Literal["llm", "deterministic_fallback"] = "deterministic_fallback"
