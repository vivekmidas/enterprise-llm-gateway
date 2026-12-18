"""
Pydantic v2 DTO schemas for Unified HITL & Tool Publish Approvals
(EPIC-RESOURCE-001 Phase C / STORY-AGENT-011).
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


ApprovalActionType = Literal["RUNTIME_EXECUTION", "TOOL_PUBLISH"]
ApprovalStatus = Literal["PENDING", "APPROVED", "REJECTED", "EXPIRED"]
ApprovalDecision = Literal["APPROVED", "REJECTED"]


class CreatePendingActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: ApprovalActionType = "RUNTIME_EXECUTION"
    workflow_id: Optional[str] = Field(default=None, max_length=255)
    workflow_name: Optional[str] = Field(default=None, max_length=255)
    run_id: Optional[str] = Field(default=None, max_length=128)
    agent_node_id: Optional[str] = Field(default=None, max_length=128)
    tool_id: Optional[str] = Field(default=None, max_length=36)
    tool_slug: Optional[str] = Field(default=None, max_length=128)
    tool_version_number: Optional[int] = Field(default=None, ge=1)
    assigned_approver_role: str = Field(default="tenant_admin", max_length=64)
    summary: str = Field(..., min_length=1, max_length=2000)
    proposed_payload: Dict[str, Any] = Field(default_factory=dict)
    sla_seconds: int = Field(default=1800, ge=1, le=604800)
    customer_id: Optional[str] = Field(default=None, max_length=36)


class DecidePendingActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: ApprovalDecision
    decision_comment: Optional[str] = Field(default=None, max_length=2000)
    modified_payload: Optional[Dict[str, Any]] = Field(default=None)


class PendingActionSummary(BaseModel):
    id: str
    short_code: str
    customer_id: str
    action_type: ApprovalActionType
    status: ApprovalStatus
    workflow_id: Optional[str] = None
    workflow_name: Optional[str] = None
    run_id: Optional[str] = None
    tool_id: Optional[str] = None
    tool_slug: Optional[str] = None
    tool_version_number: Optional[int] = None
    requested_by: Optional[str] = None
    requester_name: Optional[str] = None
    assigned_approver_role: str = "tenant_admin"
    summary: str
    proposed_payload: Dict[str, Any] = Field(default_factory=dict)
    modified_payload: Optional[Dict[str, Any]] = None
    sla_seconds: int
    sla_deadline_at: str
    seconds_remaining: int = 0
    is_expiring_soon: bool = False
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None
    decision_comment: Optional[str] = None
    mttr_seconds: Optional[int] = None
    created_at: str
    execution_result: Optional[Dict[str, Any]] = None


class ApprovalsKpiSummary(BaseModel):
    pending_count: int = 0
    expiring_soon_count: int = 0
    avg_mttr_seconds: Optional[int] = None
    sla_compliance_pct: Optional[float] = None


class ApprovalsDashboardResponse(BaseModel):
    kpis: ApprovalsKpiSummary
    runtime_actions: List[PendingActionSummary] = Field(default_factory=list)
    publish_requests: List[PendingActionSummary] = Field(default_factory=list)
    total_runtime: int = 0
    total_publish: int = 0
