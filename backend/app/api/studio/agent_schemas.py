"""
Pydantic v2 DTO schemas for Dedicated No-Graph Agent Builder & Tool Bindings
(EPIC-RESOURCE-001 Phase B / STORY-AGENT-003).
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


BindingTargetType = Literal["TENANT_TOOL", "WORKFLOW_AS_TOOL", "MCP_TOOL"]
ResourceAttachMode = Literal["ALWAYS_ATTACH", "ON_DEMAND"]
PinStrategy = Literal["EXACT_VERSION", "LATEST_COMPATIBLE"]
ReasoningStrategy = Literal["function_calling", "react"]


class AgentResourceBindingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_id: str = Field(..., min_length=1, max_length=36)
    attach_mode: ResourceAttachMode = "ALWAYS_ATTACH"
    is_enabled: bool = True


class AgentToolBindingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_type: BindingTargetType = "TENANT_TOOL"
    target_id: str = Field(..., min_length=1, max_length=255)
    pinned_version_number: Optional[int] = Field(default=None, ge=1)
    pin_strategy: PinStrategy = "EXACT_VERSION"
    agent_locked_inputs: Dict[str, Any] = Field(default_factory=dict)
    require_hitl: bool = False
    sla_seconds_override: Optional[int] = Field(default=None, ge=1, le=604800)
    usage_instructions_override: Optional[str] = Field(default=None, max_length=1000)
    observation_max_chars: Optional[int] = Field(default=None, ge=500, le=100_000)
    is_enabled: bool = True


class CreateAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    category: Optional[str] = Field(default=None, max_length=255)
    tags: List[str] = Field(default_factory=list)
    model_profile_id: Optional[str] = Field(default=None, max_length=100)
    instructions: str = Field(default="", max_length=16000)
    reasoning_strategy: ReasoningStrategy = "function_calling"
    max_iterations: int = Field(default=5, ge=1, le=20)
    memory_enabled: bool = False
    memory_window_turns: int = Field(default=10, ge=1, le=50)
    tool_bindings: List[AgentToolBindingInput] = Field(default_factory=list)
    resource_bindings: List[AgentResourceBindingInput] = Field(default_factory=list)
    customer_id: Optional[str] = Field(default=None, max_length=36)


class UpdateAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    category: Optional[str] = Field(default=None, max_length=255)
    tags: Optional[List[str]] = Field(default=None)
    is_enabled: Optional[bool] = Field(default=None)
    model_profile_id: Optional[str] = Field(default=None, max_length=100)
    instructions: Optional[str] = Field(default=None, max_length=16000)
    reasoning_strategy: Optional[ReasoningStrategy] = Field(default=None)
    max_iterations: Optional[int] = Field(default=None, ge=1, le=20)
    memory_enabled: Optional[bool] = Field(default=None)
    memory_window_turns: Optional[int] = Field(default=None, ge=1, le=50)
    tool_bindings: Optional[List[AgentToolBindingInput]] = Field(default=None)
    resource_bindings: Optional[List[AgentResourceBindingInput]] = Field(default=None)


class AgentToolBindingDetail(BaseModel):
    id: str
    target_type: BindingTargetType
    target_id: str
    target_name: str
    target_slug: str
    target_description: Optional[str] = None
    category_label: Optional[str] = None
    author_name: Optional[str] = None
    pinned_version_number: Optional[int] = None
    latest_version_number: Optional[int] = None
    has_newer_version: bool = False
    pin_strategy: PinStrategy = "EXACT_VERSION"
    risk_level: str = "READ_ONLY"
    tool_hitl_policy: str = "OPTIONAL"
    require_hitl: bool = False
    effective_hitl_required: bool = False
    sla_seconds_override: Optional[int] = None
    effective_sla_seconds: Optional[int] = None
    agent_locked_inputs: Dict[str, Any] = Field(default_factory=dict)
    exposed_param_names: List[str] = Field(default_factory=list)
    llm_visible_param_names: List[str] = Field(default_factory=list)
    usage_instructions_override: Optional[str] = None
    observation_max_chars: Optional[int] = None
    effective_observation_max_chars: Optional[int] = None
    observation_limit_source: Optional[Literal["agent", "tenant", "platform"]] = None
    platform_observation_default: Optional[int] = None
    platform_observation_ceiling: Optional[int] = None
    tenant_observation_override: Optional[int] = None
    observation_capped_by_ceiling: bool = False
    is_enabled: bool = True
    is_available: bool = True
    # P1-14: Non-sensitive reason why a bound MCP tool is unavailable (no URLs/secrets)
    unavailable_reason: Optional[str] = None


class AgentResourceBindingDetail(BaseModel):
    id: str
    resource_id: str
    uri: str
    name: str
    slug: str
    description: Optional[str] = None
    source_type: Literal["STATIC_DOC", "KNOWLEDGE_BASE"] = "STATIC_DOC"
    mime_type: str = "text/markdown"
    attach_mode: ResourceAttachMode = "ALWAYS_ATTACH"
    is_mcp_exposed: bool = False
    is_enabled: bool = True
    is_available: bool = True


class AgentConfigResponse(BaseModel):
    id: str
    customer_id: str
    name: str
    description: Optional[str] = None
    category: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    version: int = 1
    is_enabled: bool = True
    model_profile_id: Optional[str] = None
    instructions: str = ""
    reasoning_strategy: ReasoningStrategy = "function_calling"
    max_iterations: int = 5
    memory_enabled: bool = False
    memory_window_turns: int = 10
    tool_bindings: List[AgentToolBindingDetail] = Field(default_factory=list)
    resource_bindings: List[AgentResourceBindingDetail] = Field(default_factory=list)
    llm_tool_specs: List[Dict[str, Any]] = Field(default_factory=list)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class AgentTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=8000)
    session_id: Optional[str] = Field(default=None, max_length=128)
    session_context: Dict[str, Any] = Field(default_factory=dict)
    context: Dict[str, Any] = Field(default_factory=dict)
    include_debug_trace: Optional[bool] = Field(default=None)
    include_reasoning: Optional[bool] = Field(default=None)


class AgentTraceEvent(BaseModel):
    seq: int
    iteration: int = 0
    kind: Literal["llm_call", "tool_call", "hitl_pause", "tool_skipped", "fallback"]
    name: str
    status: Literal["COMPLETED", "PAUSED_HITL", "SKIPPED", "ERROR"] = "COMPLETED"
    latency_ms: float = 0.0
    input: Any = None
    output: Any = None
    error: Optional[str] = None
    reasoning: Optional[str] = None
    reasoning_source: Optional[Literal["native_thinking", "prompted_rationale", "runtime_note"]] = None
    tokens: Optional[Dict[str, Optional[int]]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AgentReasoningStep(BaseModel):
    iteration: int
    thought: str
    tool_slug: Optional[str] = None
    tool_name: Optional[str] = None
    proposed_inputs: Dict[str, Any] = Field(default_factory=dict)
    status: Literal["COMPLETED", "PAUSED_HITL", "SKIPPED", "ERROR"] = "COMPLETED"
    sla_seconds: Optional[int] = None
    observation: str = ""
    output: Any = None
    pending_action_id: Optional[str] = None
    latency_ms: Optional[float] = None
    error: Optional[str] = None


class AgentTestResponse(BaseModel):
    agent_id: str
    session_id: str
    trace_id: Optional[str] = None
    status: Literal["COMPLETED", "PAUSED_HITL", "ERROR"] = "COMPLETED"
    steps: List[AgentReasoningStep] = Field(default_factory=list)
    final_answer: str
    active_tool_count: int = 0
    available_tools: List[str] = Field(default_factory=list)
    tools_used: List[str] = Field(default_factory=list)
    pending_action_id: Optional[str] = None
    pending_action_short_code: Optional[str] = None
    llm_mode: Literal["llm", "deterministic_fallback", "error"] = "error"
    llm_model: Optional[str] = None
    llm_provider: Optional[str] = None
    llm_fallback_reason: Optional[str] = None
    total_latency_ms: float = 0.0
    llm_latency_ms: float = 0.0
    tool_latency_ms: float = 0.0
    token_usage: Optional[Dict[str, int]] = None
    trace: List[AgentTraceEvent] = Field(default_factory=list)
    debug_trace_enabled: bool = False
    reasoning_enabled: bool = False
    trace_mode: Literal["test", "prod_off", "prod_on"] = "prod_off"


class DraftToolSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=1000)
    exposed_params: List[str] = Field(default_factory=list, max_length=50)
    require_hitl: bool = False


class DraftAgentInstructionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    goal: Optional[str] = Field(default=None, max_length=4000)
    current_instructions: Optional[str] = Field(default=None, max_length=16000)
    model_profile_id: Optional[str] = Field(default=None, max_length=100)
    reasoning_strategy: ReasoningStrategy = "function_calling"
    tools: List[DraftToolSummary] = Field(default_factory=list, max_length=50)
    customer_id: Optional[str] = Field(default=None, max_length=36)


class DraftAgentInstructionsResponse(BaseModel):
    instructions: str
    llm_mode: Literal["llm", "deterministic_fallback", "error"] = "error"
