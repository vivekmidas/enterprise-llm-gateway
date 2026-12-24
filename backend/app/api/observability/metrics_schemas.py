"""Pydantic DTOs for the Admin Metrics / KPI API (DASH-P1-02 / #44)."""

from __future__ import annotations

from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict

TimeRangePreset = Literal["30m", "1h", "6h", "12h", "18h", "24h"]
ActivityDimension = Literal["tool", "agent"]
LatencyPercentile = Literal["p50", "p95"]


class KpiSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_executions: int
    error_rate_pct: float
    p95_latency_ms: float
    active_running: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    pending_hitl_approvals: int
    guardrail_triggers: int


class ExecutionBucket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bucket_start: str
    total: int
    completed: int
    running: int
    failed: int
    stopped: int
    error_rate_pct: float
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    estimated_cost_usd: float
    guardrail_triggers: int


class StackedActivityBucket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bucket_start: str
    counts: Dict[str, int]


class StackedActivitySeries(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension: ActivityDimension
    series_keys: List[str]
    buckets: List[StackedActivityBucket]


class ToolLatencyBucket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bucket_start: str
    values: Dict[str, Optional[float]]


class ToolLatencySeries(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension: ActivityDimension
    percentile: LatencyPercentile
    active_series: List[str]
    available_series: List[str]
    buckets: List[ToolLatencyBucket]


class ErrorBreakdownItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error_code: str
    count: int


class TenantFleetItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: str
    executions: int
    error_rate_pct: float
    estimated_cost_usd: float


class ProviderHealthItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_name: str
    executions: int
    error_rate_pct: float
    p95_latency_ms: float


class FleetPanel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    top_tenants: List[TenantFleetItem]
    provider_health: List[ProviderHealthItem]


class FilterOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflows: List[str]
    agents: List[str]
    tools: List[str]


class MetricsKpiResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    range_preset: TimeRangePreset
    bucket_minutes: int
    window_start: str
    window_end: str
    tenant_scope: str  # "all" or specific customer_id
    kpi: KpiSummary
    executions_timeseries: List[ExecutionBucket]
    tool_activity_stacked: StackedActivitySeries
    tool_latency_timeseries: ToolLatencySeries
    error_breakdown: List[ErrorBreakdownItem]
    fleet: Optional[FleetPanel] = None
    filter_options: FilterOptions
