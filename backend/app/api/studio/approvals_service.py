"""
Service layer for Unified HITL & Tool Publish Pending Actions
(EPIC-RESOURCE-001 Phase C / STORY-AGENT-011).

Engineering guarantees:
- Strict tenant isolation & IDOR prevention on all reads and decisions.
- Automatic fail-safe SLA expiry sweep: expired PENDING actions transition to EXPIRED
  (never auto-approved) and remain distinct from REJECTED for accurate MTTR/SLA analytics.
- Tenant Admin / System Admin RBAC on Approve/Reject decisions.
- Required comment on Reject (`400` if omitted).
- Approving a TOOL_PUBLISH request promotes the draft TenantToolDB to PUBLISHED.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.approvals_schemas import (
    ApprovalsDashboardResponse,
    ApprovalsKpiSummary,
    CreatePendingActionRequest,
    DecidePendingActionRequest,
    PendingActionSummary,
)
from app.api.studio.resources_service import (
    _is_sys_admin,
    _is_tenant_admin,
    _resolve_tenant_id,
)
from app.core.types.users import User
from app.models.db_models import PendingActionDB, TenantToolDB, UserDB

EXPIRING_SOON_THRESHOLD_SECONDS = 900  # 15 minutes


def _parse_iso(ts: Optional[str]) -> datetime:
    if not ts:
        return datetime.now(timezone.utc)
    cleaned = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _short_code(action_id: str) -> str:
    return f"PA-{action_id.replace('-', '')[:6].upper()}"


async def _sweep_expired_actions(db: AsyncSession, tenant_id: str, now: datetime) -> None:
    """Fail-safe SLA expiry sweep: marks overdue PENDING actions as EXPIRED (never auto-executes)."""
    rows = (
        await db.execute(
            select(
                PendingActionDB.id,
                PendingActionDB.sla_deadline_at,
                PendingActionDB.sla_seconds,
            ).where(
                PendingActionDB.customer_id == tenant_id,
                PendingActionDB.status == "PENDING",
            )
        )
    ).mappings().all()

    expired_any = False
    for r in rows:
        deadline = _parse_iso(r["sla_deadline_at"])
        if deadline <= now:
            await db.execute(
                update(PendingActionDB)
                .where(
                    PendingActionDB.id == r["id"],
                    PendingActionDB.customer_id == tenant_id,
                    PendingActionDB.status == "PENDING",
                )
                .values(
                    status="EXPIRED",
                    decided_at=r["sla_deadline_at"],
                    mttr_seconds=int(r["sla_seconds"] or 0),
                    decision_comment="SLA expired — failed safe (action not executed)",
                )
            )
            expired_any = True
    if expired_any:
        await db.commit()


def _row_to_summary(
    r: Dict[str, Any],
    now: datetime,
    requester_map: Dict[str, str],
) -> PendingActionSummary:
    deadline = _parse_iso(r["sla_deadline_at"])
    remaining = max(0, int((deadline - now).total_seconds())) if r["status"] == "PENDING" else 0
    expiring_soon = r["status"] == "PENDING" and 0 < remaining <= EXPIRING_SOON_THRESHOLD_SECONDS
    req_id = str(r["requested_by"]) if r.get("requested_by") else None

    return PendingActionSummary(
        id=r["id"],
        short_code=_short_code(r["id"]),
        customer_id=str(r["customer_id"]),
        action_type=r["action_type"],
        status=r["status"],
        workflow_id=r["workflow_id"],
        workflow_name=r["workflow_name"],
        run_id=r["run_id"],
        tool_id=r["tool_id"],
        tool_slug=r["tool_slug"],
        tool_version_number=r["tool_version_number"],
        requested_by=req_id,
        requester_name=requester_map.get(req_id) if req_id else r["workflow_name"],
        assigned_approver_role=r["assigned_approver_role"],
        summary=r["summary"],
        proposed_payload=r["proposed_payload"] or {},
        modified_payload=r["modified_payload"],
        sla_seconds=int(r["sla_seconds"] or 0),
        sla_deadline_at=r["sla_deadline_at"],
        seconds_remaining=remaining,
        is_expiring_soon=expiring_soon,
        decided_by=r["decided_by"],
        decided_at=r["decided_at"],
        decision_comment=r["decision_comment"],
        mttr_seconds=r["mttr_seconds"],
        created_at=r["created_at"],
    )


async def create_pending_action(
    db: AsyncSession,
    current_user: User,
    payload: CreatePendingActionRequest,
) -> PendingActionSummary:
    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)
    now = datetime.now(timezone.utc)
    deadline = now + timedelta(seconds=int(payload.sla_seconds))

    rec = PendingActionDB(
        customer_id=tenant_id,
        action_type=payload.action_type,
        status="PENDING",
        workflow_id=payload.workflow_id,
        workflow_name=payload.workflow_name,
        run_id=payload.run_id,
        agent_node_id=payload.agent_node_id,
        tool_id=payload.tool_id,
        tool_slug=payload.tool_slug,
        tool_version_number=payload.tool_version_number,
        requested_by=str(current_user.id),
        assigned_approver_role=payload.assigned_approver_role,
        summary=payload.summary.strip(),
        proposed_payload=dict(payload.proposed_payload or {}),
        sla_seconds=int(payload.sla_seconds),
        sla_deadline_at=deadline.isoformat(),
        created_at=now.isoformat(),
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)

    from app.core.telemetry import emit_instant_event

    emit_instant_event(
        "hitl.paused",
        span_type="hitl",
        trace_id=rec.run_id,
        customer_id=rec.customer_id,
        user_id=rec.requested_by,
        entity_type="hitl",
        entity_id=rec.tool_id or rec.workflow_id,
        entity_slug=rec.tool_slug,
        entity_name=rec.workflow_name,
        source="hitl",
        status="paused_hitl",
        input_payload=rec.proposed_payload,
        pending_action_id=rec.id,
        metadata={
            "action_type": rec.action_type,
            "sla_seconds": rec.sla_seconds,
            "assigned_approver_role": rec.assigned_approver_role,
        },
    )

    row_dict = {
        "id": rec.id,
        "customer_id": rec.customer_id,
        "action_type": rec.action_type,
        "status": rec.status,
        "workflow_id": rec.workflow_id,
        "workflow_name": rec.workflow_name,
        "run_id": rec.run_id,
        "tool_id": rec.tool_id,
        "tool_slug": rec.tool_slug,
        "tool_version_number": rec.tool_version_number,
        "requested_by": rec.requested_by,
        "assigned_approver_role": rec.assigned_approver_role,
        "summary": rec.summary,
        "proposed_payload": rec.proposed_payload,
        "modified_payload": rec.modified_payload,
        "sla_seconds": rec.sla_seconds,
        "sla_deadline_at": rec.sla_deadline_at,
        "decided_by": rec.decided_by,
        "decided_at": rec.decided_at,
        "decision_comment": rec.decision_comment,
        "mttr_seconds": rec.mttr_seconds,
        "created_at": rec.created_at,
    }
    return _row_to_summary(row_dict, now, {str(current_user.id): current_user.name or current_user.email})


async def list_approvals_dashboard(
    db: AsyncSession,
    current_user: User,
    status_filter: Optional[str] = None,
    requested_customer_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> ApprovalsDashboardResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    now = datetime.now(timezone.utc)

    # 1. Fail-safe expiry sweep before reading
    await _sweep_expired_actions(db, tenant_id, now)

    # 2. Fetch tenant actions (explicit column projection)
    base_cols = (
        PendingActionDB.id,
        PendingActionDB.customer_id,
        PendingActionDB.action_type,
        PendingActionDB.status,
        PendingActionDB.workflow_id,
        PendingActionDB.workflow_name,
        PendingActionDB.run_id,
        PendingActionDB.tool_id,
        PendingActionDB.tool_slug,
        PendingActionDB.tool_version_number,
        PendingActionDB.requested_by,
        PendingActionDB.assigned_approver_role,
        PendingActionDB.summary,
        PendingActionDB.proposed_payload,
        PendingActionDB.modified_payload,
        PendingActionDB.sla_seconds,
        PendingActionDB.sla_deadline_at,
        PendingActionDB.decided_by,
        PendingActionDB.decided_at,
        PendingActionDB.decision_comment,
        PendingActionDB.mttr_seconds,
        PendingActionDB.created_at,
    )
    all_rows = (
        await db.execute(
            select(*base_cols)
            .where(PendingActionDB.customer_id == tenant_id)
            .order_by(PendingActionDB.created_at.desc())
            .limit(200)
        )
    ).mappings().all()

    # Compute KPI metrics across recent tenant history
    pending_count = 0
    expiring_soon_count = 0
    mttr_values: List[int] = []
    decided_total = 0
    decided_within_sla = 0

    for r in all_rows:
        if r["status"] == "PENDING":
            pending_count += 1
            rem = int((_parse_iso(r["sla_deadline_at"]) - now).total_seconds())
            if 0 < rem <= EXPIRING_SOON_THRESHOLD_SECONDS:
                expiring_soon_count += 1
        elif r["status"] in ("APPROVED", "REJECTED", "EXPIRED"):
            decided_total += 1
            if r["status"] in ("APPROVED", "REJECTED"):
                decided_within_sla += 1
                if r["mttr_seconds"] is not None:
                    mttr_values.append(int(r["mttr_seconds"]))

    avg_mttr = int(round(sum(mttr_values) / len(mttr_values))) if mttr_values else None
    sla_pct = round((decided_within_sla / decided_total) * 100.0, 1) if decided_total > 0 else None

    # Hydrate requester names in one batched query
    req_ids = list({str(r["requested_by"]) for r in all_rows if r["requested_by"]})
    requester_map: Dict[str, str] = {}
    if req_ids:
        u_rows = (
            await db.execute(select(UserDB.id, UserDB.name, UserDB.email_id).where(UserDB.id.in_(req_ids)))
        ).all()
        requester_map = {str(uid): (name or email) for uid, name, email in u_rows}

    filtered = [
        r
        for r in all_rows
        if not status_filter or status_filter == "ALL" or r["status"] == status_filter
    ]

    runtime_all = [r for r in filtered if r["action_type"] == "RUNTIME_EXECUTION"]
    publish_all = [r for r in filtered if r["action_type"] == "TOOL_PUBLISH"]

    runtime_page = [_row_to_summary(dict(r), now, requester_map) for r in runtime_all[offset : offset + limit]]
    publish_page = [_row_to_summary(dict(r), now, requester_map) for r in publish_all[offset : offset + limit]]

    return ApprovalsDashboardResponse(
        kpis=ApprovalsKpiSummary(
            pending_count=pending_count,
            expiring_soon_count=expiring_soon_count,
            avg_mttr_seconds=avg_mttr,
            sla_compliance_pct=sla_pct,
        ),
        runtime_actions=runtime_page,
        publish_requests=publish_page,
        total_runtime=len(runtime_all),
        total_publish=len(publish_all),
    )


async def decide_pending_action(
    db: AsyncSession,
    current_user: User,
    action_id: str,
    payload: DecidePendingActionRequest,
    requested_customer_id: Optional[str] = None,
) -> PendingActionSummary:
    if not (_is_tenant_admin(current_user) or _is_sys_admin(current_user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins or Approvers can decide Pending Actions",
        )

    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    now = datetime.now(timezone.utc)
    await _sweep_expired_actions(db, tenant_id, now)

    rec = (
        await db.execute(
            select(PendingActionDB).where(
                PendingActionDB.id == action_id,
                PendingActionDB.customer_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="Pending Action not found")

    if rec.status != "PENDING":
        raise HTTPException(
            status_code=409,
            detail=f"Action is already finalized with status '{rec.status}'",
        )

    comment = (payload.decision_comment or "").strip()
    if payload.decision == "REJECTED" and not comment:
        raise HTTPException(
            status_code=400,
            detail="A decision comment is required when rejecting an action",
        )

    created_dt = _parse_iso(rec.created_at)
    mttr = max(0, int((now - created_dt).total_seconds()))

    rec.status = payload.decision
    rec.decided_by = str(current_user.id)
    rec.decided_at = now.isoformat()
    rec.decision_comment = comment or None
    if payload.decision == "APPROVED" and payload.modified_payload is not None:
        rec.modified_payload = dict(payload.modified_payload)
    rec.mttr_seconds = mttr

    # If approving a TOOL_PUBLISH request, publish the draft tool to the Tenant Catalog
    if rec.action_type == "TOOL_PUBLISH" and payload.decision == "APPROVED" and rec.tool_id:
        await db.execute(
            update(TenantToolDB)
            .where(
                TenantToolDB.id == rec.tool_id,
                TenantToolDB.customer_id == tenant_id,
            )
            .values(lifecycle_status="PUBLISHED", visibility="TENANT_SHARED")
        )

    await db.commit()
    await db.refresh(rec)

    from app.core.telemetry import emit_instant_event

    emit_instant_event(
        f"hitl.{payload.decision.lower()}",
        span_type="hitl",
        trace_id=rec.run_id,
        customer_id=rec.customer_id,
        user_id=rec.decided_by,
        entity_type="hitl",
        entity_id=rec.tool_id or rec.workflow_id,
        entity_slug=rec.tool_slug,
        entity_name=rec.workflow_name,
        source="hitl",
        status="completed" if payload.decision == "APPROVED" else "cancelled",
        input_payload=rec.modified_payload if rec.modified_payload is not None else rec.proposed_payload,
        pending_action_id=rec.id,
        metadata={
            "action_type": rec.action_type,
            "decision": payload.decision,
            "mttr_seconds": mttr,
            "decision_comment": comment or None,
        },
    )

    # If approving a RUNTIME_EXECUTION request for a Tier-2 tool, execute it now with approved payload
    execution_result: Optional[Dict[str, Any]] = None
    if rec.action_type == "RUNTIME_EXECUTION" and payload.decision == "APPROVED" and rec.tool_id:
        from app.api.studio.resources_service import execute_v2_tool

        approved_inputs = dict(rec.modified_payload if rec.modified_payload is not None else (rec.proposed_payload or {}))
        try:
            exec_res = await execute_v2_tool(
                db=db,
                current_user=current_user,
                tool_id=rec.tool_id,
                runtime_inputs=approved_inputs,
                version_number=rec.tool_version_number,
                requested_customer_id=tenant_id,
                source="hitl_approved",
                bypass_hitl=True,
            )
            execution_result = exec_res.model_dump()
        except HTTPException as he:
            execution_result = {"status": "skipped", "detail": str(he.detail)}
        except Exception as exc:
            execution_result = {"status": "failed", "error": str(exc)}

    row_dict = {
        "id": rec.id,
        "customer_id": rec.customer_id,
        "action_type": rec.action_type,
        "status": rec.status,
        "workflow_id": rec.workflow_id,
        "workflow_name": rec.workflow_name,
        "run_id": rec.run_id,
        "tool_id": rec.tool_id,
        "tool_slug": rec.tool_slug,
        "tool_version_number": rec.tool_version_number,
        "requested_by": rec.requested_by,
        "assigned_approver_role": rec.assigned_approver_role,
        "summary": rec.summary,
        "proposed_payload": rec.proposed_payload,
        "modified_payload": rec.modified_payload,
        "sla_seconds": rec.sla_seconds,
        "sla_deadline_at": rec.sla_deadline_at,
        "decided_by": rec.decided_by,
        "decided_at": rec.decided_at,
        "decision_comment": rec.decision_comment,
        "mttr_seconds": rec.mttr_seconds,
        "created_at": rec.created_at,
    }
    summary = _row_to_summary(row_dict, now, {})
    summary.execution_result = execution_result
    return summary
