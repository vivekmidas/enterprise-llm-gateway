"""
Strict Pydantic v2 DTOs for the Unified Studio Control Panel (STORY-AGENT-001).
All write models enforce `extra="forbid"` to prevent mass assignment.
"""

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class StudioKpiSummary(BaseModel):
    active_agents: int = 0
    total_agents: int = 0
    active_workflows: int = 0
    total_workflows: int = 0
    base_tools_count: int = 0
    configured_tools_count: int = 0
    mcp_servers_count: int = 0
    runs_24h: int = 0
    success_rate_24h: Optional[float] = None
    avg_latency_ms_24h: float = 0.0


class StudioAssetSummary(BaseModel):
    id: str
    name: str
    description: str = ""
    asset_type: Literal["workflow", "agent"] = "workflow"
    version: int = 1
    is_enabled: bool = True
    is_runnable: bool = True
    category: Optional[str] = "default"
    tags: List[str] = Field(default_factory=list)
    customer_id: Optional[str] = None
    user_id: Optional[str] = None
    updated_at: Optional[str] = None
    created_at: Optional[str] = None
    bound_model: Optional[str] = None
    bound_profile_id: Optional[str] = None
    attached_tools: List[str] = Field(default_factory=list)
    attached_tools_count: int = 0
    is_pinned: bool = False
    last_run_status: Optional[str] = None
    last_run_at: Optional[str] = None
    avg_latency_ms_24h: Optional[float] = None
    runs_24h: int = 0


class StudioRunSummary(BaseModel):
    trace_id: str
    workflow_id: Optional[str] = None
    workflow_name: str = "Unknown"
    asset_type: Literal["workflow", "agent"] = "workflow"
    status: str = "unknown"
    source: str = "api"
    latency_ms: float = 0.0
    nodes_executed: int = 0
    total_tokens: Optional[int] = None
    user_id: Optional[str] = None
    customer_id: Optional[str] = None
    timestamp: Optional[float] = None
    timestamp_iso: Optional[str] = None
    error: Optional[str] = None


class StudioOverviewResponse(BaseModel):
    tenant_id: Optional[str] = None
    tenant_name: Optional[str] = None
    tenant_domain: Optional[str] = None
    kpis: StudioKpiSummary
    quick_launch: List[StudioAssetSummary] = Field(default_factory=list)
    recent_runs: List[StudioRunSummary] = Field(default_factory=list)
    traces_degraded: bool = False


class StudioAssetListResponse(BaseModel):
    items: List[StudioAssetSummary] = Field(default_factory=list)
    total: int = 0
    limit: int = 24
    offset: int = 0
    available_models: List[Dict[str, str]] = Field(default_factory=list)


class StudioToolUtilization(BaseModel):
    node_name: str
    label: str
    calls: int = 0
    avg_latency_ms: float = 0.0
    failure_count: int = 0
    failure_rate_pct: float = 0.0


class StudioAssetProfileMetrics(BaseModel):
    total_runs: int = 0
    success_count: int = 0
    failure_count: int = 0
    running_count: int = 0
    success_rate_pct: Optional[float] = None
    avg_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    total_tokens: int = 0
    avg_tokens_per_run: float = 0.0
    avg_iterations: float = 1.0
    window_minutes: int = 1440


class StudioAssetProfileResponse(BaseModel):
    asset: StudioAssetSummary
    metrics: StudioAssetProfileMetrics
    tool_utilization: List[StudioToolUtilization] = Field(default_factory=list)
    runs: List[StudioRunSummary] = Field(default_factory=list)
    total_runs_count: int = 0
    limit: int = 25
    offset: int = 0
    traces_degraded: bool = False


class StudioBaseToolSummary(BaseModel):
    name: str
    label: str
    description: str = ""
    node_type: str = "NODE"
    taxonomy: Literal["triggers", "models", "tools", "agents"] = "tools"
    category: Optional[str] = None
    group: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    version: Optional[str] = None
    is_enabled: bool = True
    usage_count: int = 0
    input_contract: Dict[str, Any] = Field(default_factory=dict)
    output_contract: Dict[str, Any] = Field(default_factory=dict)
    parameter_names: List[str] = Field(default_factory=list)


class StudioConfiguredToolSummary(BaseModel):
    id: str
    name: str
    slug: str
    parent_base_tool: str
    description: str = ""
    dynamic_inputs_count: int = 0
    usage_count: int = 0
    is_enabled: bool = True


class StudioMcpServerSummary(BaseModel):
    id: str
    name: str
    endpoint_url: str
    health_status: str = "unknown"
    discovered_tools_count: int = 0
    is_enabled: bool = True


class StudioToolsCatalogResponse(BaseModel):
    base_tools: List[StudioBaseToolSummary] = Field(default_factory=list)
    base_tools_total: int = 0
    configured_tools: List[StudioConfiguredToolSummary] = Field(default_factory=list)
    configured_tools_feature_ready: bool = False
    mcp_servers: List[StudioMcpServerSummary] = Field(default_factory=list)
    mcp_servers_feature_ready: bool = False
    limit: int = 50
    offset: int = 0


class StudioRunsListResponse(BaseModel):
    items: List[StudioRunSummary] = Field(default_factory=list)
    total: int = 0
    limit: int = 25
    offset: int = 0
    summary: StudioAssetProfileMetrics
    assets_filter_options: List[Dict[str, str]] = Field(default_factory=list)
    traces_degraded: bool = False


class StudioSearchItem(BaseModel):
    id: str
    name: str
    description: str = ""
    kind: Literal["agent", "workflow", "tool"]
    is_enabled: bool = True
    subtitle: Optional[str] = None


class StudioSearchResponse(BaseModel):
    query: str
    agents: List[StudioSearchItem] = Field(default_factory=list)
    workflows: List[StudioSearchItem] = Field(default_factory=list)
    tools: List[StudioSearchItem] = Field(default_factory=list)


class PinAssetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: str = Field(..., min_length=1, max_length=255)


class PinAssetResponse(BaseModel):
    workflow_id: str
    is_pinned: bool
    pinned_at: Optional[str] = None
