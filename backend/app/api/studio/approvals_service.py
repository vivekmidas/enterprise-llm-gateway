"""
Service layer for Unified HITL & Tool Publish Pending Actions
(EPIC-RESOURCE-001 Phase C / STORY-AGENT-011 / STORY-HITL-WF-001).

Engineering guarantees:
- Strict tenant isolation & IDOR prevention on all reads and decisions.
- Least-privilege routing: non-admin users only see and decide items assigned
  to their user ID or role within their tenant; Tenant/System Admins keep override.
- Automatic fail-safe SLA & Hold expiry sweep: overdue items transition to
  ESCALATED (if configured) or EXPIRED — NEVER auto-approved.
- Required comment on REJECTED, HOLD, and ESCALATED (`400` if omitted).
- Approving a TOOL_PUBLISH request promotes the draft TenantToolDB to PUBLISHED.
- Deciding or expiring a WORKFLOW_APPROVAL resumes the paused workflow strictly
  along the matching outcome edge (`approved`, `rejected`, `expired`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import structlog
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

logger = structlog.get_logger(__name__)

EXPIRING_SOON_THRESHOLD_SECONDS = 900  # 15 minutes
ACTIVE_WAITING_STATUSES = ("PENDING", "HOLD", "ESCALATED")
TERMINAL_STATUSES = ("APPROVED", "REJECTED", "EXPIRED", "AUTO_APPROVED")


def _parse_iso(ts: Optional[str]) -> datetime:
    if not ts:
        return datetime.now(timezone.utc)
    cleaned = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _short_code(action_id: str) -> str:
    return f"PA-{action_id.replace('-', '')[:6].upper()}"


def _user_role_names(user: User) -> set[str]:
    names: set[str] = set()
    for attr in ("role", "role_type", "role_name"):
        val = getattr(user, attr, None)
        if val:
            names.add(str(val).strip().lower())
    return names


def _can_view_or_decide_row(current_user: User, row: Dict[str, Any]) -> bool:
    """Tenant-scoped authorization for PendingActionDB viewing/deciding."""
    if _is_sys_admin(current_user) or _is_tenant_admin(current_user):
        return True
    uid = str(getattr(current_user, "id", "") or "")
    assigned_uid = str(row.get("assigned_approver_user_id") or "")
    if assigned_uid and uid and assigned_uid == uid:
        return True
    assigned_role = str(row.get("assigned_approver_role") or "").strip().lower()
    if not assigned_uid and assigned_role and assigned_role in _user_role_names(current_user):
        return True
    return False


async def _resume_workflow_after_action(
    rec: PendingActionDB,
    outcome: str,
    decision_output: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Best-effort resume for WORKFLOW_APPROVAL records with a saved resume_snapshot."""
    if rec.action_type != "WORKFLOW_APPROVAL" or not rec.resume_snapshot or not rec.workflow_id:
        return None
    try:
        from app.workflows.executor import WorkflowExecutor
        from app.workflows.service import get_compiled_workflow_data

        snapshot = dict(rec.resume_snapshot or {})
        version = str(snapshot.get("workflow_version") or "1")
        wf_data = await get_compiled_workflow_data(
            rec.workflow_id,
            version,
            customer_id=rec.customer_id,
        )
        agent_config = wf_data.get("agent_config") or {"id": rec.workflow_id, "customer_id": rec.customer_id}
        return await WorkflowExecutor.resume_from_approval(
            agent_config=agent_config,
            resume_snapshot=snapshot,
            decision_output=decision_output,
            outcome=outcome,
        )
    except Exception as exc:
        logger.error(
            "workflow_resume_failed",
            action_id=rec.id,
            customer_id=rec.customer_id,
            run_id=rec.run_id,
            workflow_id=rec.workflow_id,
            outcome=outcome,
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return {"status": "resume_error", "error": str(exc)}


async def _sweep_expired_actions(db: AsyncSession, tenant_id: str, now: datetime) -> None:
    """
    Fail-safe SLA & Hold expiry sweep.
    NEVER auto-approves: transitions overdue items strictly to ESCALATED (once)
    or EXPIRED (and resumes the workflow's `expired` branch if wired).
    """
    rows = (
        await db.execute(
            select(PendingActionDB).where(
                PendingActionDB.customer_id == tenant_id,
                PendingActionDB.status.in_(ACTIVE_WAITING_STATUSES),
            )
        )
    ).scalars().all()

    to_resume: List[PendingActionDB] = []
    changed = False

    for rec in rows:
        is_hold_expired = (
            rec.status == "HOLD"
            and rec.hold_expires_at is not None
            and _parse_iso(rec.hold_expires_at) <= now
        )
        is_sla_expired = (
            rec.status in ("PENDING", "ESCALATED")
            and _parse_iso(rec.sla_deadline_at) <= now
        )
        if not (is_hold_expired or is_sla_expired):
            continue

        trail = list(rec.audit_trail or [])
        reason = "Hold timeout expired" if is_hold_expired else "SLA expired"

        # Escalate only once if explicitly configured and not already escalated
        if (
            str(rec.on_expire_action or "EXPIRED").upper() == "ESCALATED"
            and rec.escalation_role
            and rec.status != "ESCALATED"
        ):
            rec.status = "ESCALATED"
            rec.assigned_approver_role = rec.escalation_role
            rec.assigned_approver_user_id = None
            rec.pause_reason = f"Escalated to {rec.escalation_role} ({reason})"
            rec.hold_expires_at = None
            rec.sla_deadline_at = (now + timedelta(seconds=int(rec.sla_seconds or 1800))).isoformat()
            trail.append({
                "event": "ESCALATED",
                "status": "ESCALATED",
                "actor": "sla_sweep",
                "at": now.isoformat(),
                "detail": f"{reason} — escalated to {rec.escalation_role} (never auto-approved)",
            })
            rec.audit_trail = trail
            changed = True
            continue

        # Fail-safe expire (never auto-approve)
        rec.status = "EXPIRED"
        rec.decided_at = now.isoformat()
        rec.mttr_seconds = int(rec.sla_seconds or 0)
        rec.decision_comment = f"{reason} — failed safe (action not executed)"
        trail.append({
            "event": "EXPIRED",
            "status": "EXPIRED",
            "actor": "sla_sweep",
            "at": now.isoformat(),
            "detail": rec.decision_comment,
        })
        rec.audit_trail = trail
        changed = True
        if rec.action_type == "WORKFLOW_APPROVAL" and rec.resume_snapshot:
            to_resume.append(rec)

    if changed:
        await db.commit()

    for rec in to_resume:
        await _resume_workflow_after_action(
            rec,
            outcome="expired",
            decision_output={
                "decision": "EXPIRED",
                "approved_by": None,
                "approved_by_name": None,
                "comment": rec.decision_comment,
                "matched_rule": rec.matched_rule_summary,
                "pending_action_id": rec.id,
                "decided_at": rec.decided_at,
                "modified_payload": rec.proposed_payload or {},
            },
        )


def _row_to_summary(
    r: Dict[str, Any],
    now: datetime,
    user_map: Dict[str, str],
    current_user: Optional[User] = None,
) -> PendingActionSummary:
    status_val = r["status"]
    deadline_src = r.get("hold_expires_at") if status_val == "HOLD" and r.get("hold_expires_at") else r["sla_deadline_at"]
    deadline = _parse_iso(deadline_src)
    remaining = max(0, int((deadline - now).total_seconds())) if status_val in ACTIVE_WAITING_STATUSES else 0
    expiring_soon = status_val in ACTIVE_WAITING_STATUSES and 0 < remaining <= EXPIRING_SOON_THRESHOLD_SECONDS
    req_id = str(r["requested_by"]) if r.get("requested_by") else None
    assignee_uid = str(r["assigned_approver_user_id"]) if r.get("assigned_approver_user_id") else None
    can_decide = (
        status_val in ACTIVE_WAITING_STATUSES
        and current_user is not None
        and _can_view_or_decide_row(current_user, r)
    )

    return PendingActionSummary(
        id=r["id"],
        short_code=_short_code(r["id"]),
        customer_id=str(r["customer_id"]),
        action_type=r["action_type"],
        status=status_val,
        workflow_id=r.get("workflow_id"),
        workflow_name=r.get("workflow_name"),
        run_id=r.get("run_id"),
        agent_node_id=r.get("agent_node_id"),
        node_label=r.get("node_label"),
        tool_id=r.get("tool_id"),
        tool_slug=r.get("tool_slug"),
        tool_version_number=r.get("tool_version_number"),
        requested_by=req_id,
        requester_name=user_map.get(req_id) if req_id else r.get("workflow_name"),
        assigned_approver_role=r.get("assigned_approver_role") or "tenant_admin",
        assigned_approver_user_id=assignee_uid,
        assigned_approver_name=user_map.get(assignee_uid) if assignee_uid else None,
        escalation_role=r.get("escalation_role"),
        pause_reason=r.get("pause_reason"),
        matched_rule_summary=r.get("matched_rule_summary"),
        on_expire_action=r.get("on_expire_action") or "EXPIRED",
        hold_timeout_seconds=r.get("hold_timeout_seconds"),
        hold_expires_at=r.get("hold_expires_at"),
        context_snapshot=r.get("context_snapshot") or {},
        workflow_history=r.get("workflow_history") or [],
        audit_trail=r.get("audit_trail") or [],
        summary=r["summary"],
        proposed_payload=r.get("proposed_payload") or {},
        modified_payload=r.get("modified_payload"),
        sla_seconds=int(r.get("sla_seconds") or 0),
        sla_deadline_at=r["sla_deadline_at"],
        seconds_remaining=remaining,
        is_expiring_soon=expiring_soon,
        can_decide=can_decide,
        decided_by=r.get("decided_by"),
        decided_at=r.get("decided_at"),
        decision_comment=r.get("decision_comment"),
        mttr_seconds=r.get("mttr_seconds"),
        created_at=r["created_at"],
    )


def _rec_to_dict(rec: PendingActionDB) -> Dict[str, Any]:
    return {
        "id": rec.id,
        "customer_id": rec.customer_id,
        "action_type": rec.action_type,
        "status": rec.status,
        "workflow_id": rec.workflow_id,
        "workflow_name": rec.workflow_name,
        "run_id": rec.run_id,
        "agent_node_id": rec.agent_node_id,
        "node_label": rec.node_label,
        "tool_id": rec.tool_id,
        "tool_slug": rec.tool_slug,
        "tool_version_number": rec.tool_version_number,
        "requested_by": rec.requested_by,
        "assigned_approver_role": rec.assigned_approver_role,
        "assigned_approver_user_id": rec.assigned_approver_user_id,
        "escalation_role": rec.escalation_role,
        "pause_reason": rec.pause_reason,
        "matched_rule_summary": rec.matched_rule_summary,
        "on_expire_action": rec.on_expire_action,
        "hold_timeout_seconds": rec.hold_timeout_seconds,
        "hold_expires_at": rec.hold_expires_at,
        "context_snapshot": rec.context_snapshot,
        "workflow_history": rec.workflow_history,
        "audit_trail": rec.audit_trail,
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
        node_label=payload.node_label,
        tool_id=payload.tool_id,
        tool_slug=payload.tool_slug,
        tool_version_number=payload.tool_version_number,
        requested_by=str(current_user.id),
        assigned_approver_role=payload.assigned_approver_role,
        assigned_approver_user_id=payload.assigned_approver_user_id,
        escalation_role=payload.escalation_role,
        pause_reason=payload.pause_reason,
        matched_rule_summary=payload.matched_rule_summary,
        on_expire_action=payload.on_expire_action,
        hold_timeout_seconds=payload.hold_timeout_seconds,
        context_snapshot=dict(payload.context_snapshot or {}),
        workflow_history=list(payload.workflow_history or []),
        audit_trail=[
            {
                "event": "CREATED",
                "status": "PENDING",
                "actor": str(current_user.id),
                "at": now.isoformat(),
                "detail": payload.pause_reason or payload.summary.strip(),
            }
        ],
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
            "assigned_approver_user_id": rec.assigned_approver_user_id,
        },
    )

    user_map = {str(current_user.id): current_user.name or current_user.email}
    return _row_to_summary(_rec_to_dict(rec), now, user_map, current_user)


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

    # 1. Fail-safe SLA / Hold expiry sweep before reading
    await _sweep_expired_actions(db, tenant_id, now)

    # 2. Fetch tenant actions (explicit column projection; excludes heavy resume_snapshot)
    base_cols = (
        PendingActionDB.id,
        PendingActionDB.customer_id,
        PendingActionDB.action_type,
        PendingActionDB.status,
        PendingActionDB.workflow_id,
        PendingActionDB.workflow_name,
        PendingActionDB.run_id,
        PendingActionDB.agent_node_id,
        PendingActionDB.node_label,
        PendingActionDB.tool_id,
        PendingActionDB.tool_slug,
        PendingActionDB.tool_version_number,
        PendingActionDB.requested_by,
        PendingActionDB.assigned_approver_role,
        PendingActionDB.assigned_approver_user_id,
        PendingActionDB.escalation_role,
        PendingActionDB.pause_reason,
        PendingActionDB.matched_rule_summary,
        PendingActionDB.on_expire_action,
        PendingActionDB.hold_timeout_seconds,
        PendingActionDB.hold_expires_at,
        PendingActionDB.context_snapshot,
        PendingActionDB.workflow_history,
        PendingActionDB.audit_trail,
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
    all_rows_raw = (
        await db.execute(
            select(*base_cols)
            .where(PendingActionDB.customer_id == tenant_id)
            .order_by(PendingActionDB.created_at.desc())
            .limit(200)
        )
    ).mappings().all()

    # Least-privilege filter for non-admin approvers
    is_admin = _is_sys_admin(current_user) or _is_tenant_admin(current_user)
    all_rows = [
        dict(r)
        for r in all_rows_raw
        if is_admin or _can_view_or_decide_row(current_user, dict(r))
    ]

    pending_count = 0
    hold_count = 0
    escalated_count = 0
    expiring_soon_count = 0
    mttr_values: List[int] = []
    decided_total = 0
    decided_within_sla = 0

    for r in all_rows:
        st = r["status"]
        if st in ACTIVE_WAITING_STATUSES:
            if st == "PENDING":
                pending_count += 1
            elif st == "HOLD":
                hold_count += 1
            elif st == "ESCALATED":
                escalated_count += 1
            deadline_src = r.get("hold_expires_at") if st == "HOLD" and r.get("hold_expires_at") else r["sla_deadline_at"]
            rem = int((_parse_iso(deadline_src) - now).total_seconds())
            if 0 < rem <= EXPIRING_SOON_THRESHOLD_SECONDS:
                expiring_soon_count += 1
        elif st in ("APPROVED", "REJECTED", "EXPIRED"):
            decided_total += 1
            if st in ("APPROVED", "REJECTED"):
                decided_within_sla += 1
                if r.get("mttr_seconds") is not None:
                    mttr_values.append(int(r["mttr_seconds"]))

    avg_mttr = int(round(sum(mttr_values) / len(mttr_values))) if mttr_values else None
    sla_pct = round((decided_within_sla / decided_total) * 100.0, 1) if decided_total > 0 else None

    # Hydrate requester & assignee names in one batched query
    user_ids = list(
        {
            str(uid)
            for r in all_rows
            for uid in (r.get("requested_by"), r.get("assigned_approver_user_id"))
            if uid
        }
    )
    user_map: Dict[str, str] = {}
    if user_ids:
        u_rows = (
            await db.execute(select(UserDB.id, UserDB.name, UserDB.email_id).where(UserDB.id.in_(user_ids)))
        ).all()
        user_map = {str(uid): (name or email) for uid, name, email in u_rows}

    if status_filter == "WAITING":
        filtered = [r for r in all_rows if r["status"] in ACTIVE_WAITING_STATUSES]
    elif status_filter == "HISTORY":
        filtered = [r for r in all_rows if r["status"] in TERMINAL_STATUSES]
    elif not status_filter or status_filter == "ALL":
        filtered = all_rows
    else:
        filtered = [r for r in all_rows if r["status"] == status_filter]

    wf_all = [r for r in filtered if r["action_type"] == "WORKFLOW_APPROVAL"]
    runtime_all = [r for r in filtered if r["action_type"] == "RUNTIME_EXECUTION"]
    publish_all = [r for r in filtered if r["action_type"] == "TOOL_PUBLISH"]

    wf_page = [_row_to_summary(r, now, user_map, current_user) for r in wf_all[offset : offset + limit]]
    runtime_page = [_row_to_summary(r, now, user_map, current_user) for r in runtime_all[offset : offset + limit]]
    publish_page = [_row_to_summary(r, now, user_map, current_user) for r in publish_all[offset : offset + limit]]

    return ApprovalsDashboardResponse(
        kpis=ApprovalsKpiSummary(
            pending_count=pending_count,
            hold_count=hold_count,
            escalated_count=escalated_count,
            expiring_soon_count=expiring_soon_count,
            avg_mttr_seconds=avg_mttr,
            sla_compliance_pct=sla_pct,
        ),
        workflow_approvals=wf_page,
        runtime_actions=runtime_page,
        publish_requests=publish_page,
        total_workflow=len(wf_all),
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

    if not _can_view_or_decide_row(current_user, _rec_to_dict(rec)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to decide this approval request",
        )

    if rec.status not in ACTIVE_WAITING_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Action is already finalized with status '{rec.status}'",
        )

    comment = (payload.decision_comment or "").strip()
    if payload.decision in ("REJECTED", "HOLD", "ESCALATED") and not comment:
        raise HTTPException(
            status_code=400,
            detail=f"A decision comment is required when setting status to '{payload.decision}'",
        )

    actor_name = current_user.name or current_user.email or str(current_user.id)
    trail = list(rec.audit_trail or [])

    if payload.decision == "HOLD":
        rec.status = "HOLD"
        rec.pause_reason = f"On Hold — {comment[:120]}"
        rec.decision_comment = comment
        if rec.hold_timeout_seconds:
            rec.hold_expires_at = (now + timedelta(seconds=int(rec.hold_timeout_seconds))).isoformat()
        trail.append({
            "event": "HOLD",
            "status": "HOLD",
            "actor": actor_name,
            "at": now.isoformat(),
            "detail": comment,
        })
        rec.audit_trail = trail
        await db.commit()
        await db.refresh(rec)
        return _row_to_summary(_rec_to_dict(rec), now, {}, current_user)

    if payload.decision == "ESCALATED":
        next_role = rec.escalation_role or "tenant_admin"
        rec.status = "ESCALATED"
        rec.assigned_approver_role = next_role
        rec.assigned_approver_user_id = None
        rec.pause_reason = f"Escalated to {next_role} — {comment[:120]}"
        rec.decision_comment = comment
        rec.hold_expires_at = None
        rec.sla_deadline_at = (now + timedelta(seconds=int(rec.sla_seconds or 1800))).isoformat()
        trail.append({
            "event": "ESCALATED",
            "status": "ESCALATED",
            "actor": actor_name,
            "at": now.isoformat(),
            "detail": f"Escalated to {next_role}: {comment}",
        })
        rec.audit_trail = trail
        await db.commit()
        await db.refresh(rec)
        return _row_to_summary(_rec_to_dict(rec), now, {}, current_user)

    # Terminal decision: APPROVED or REJECTED
    created_dt = _parse_iso(rec.created_at)
    mttr = max(0, int((now - created_dt).total_seconds()))

    rec.status = payload.decision
    rec.decided_by = str(current_user.id)
    rec.decided_at = now.isoformat()
    rec.decision_comment = comment or None
    rec.hold_expires_at = None
    if payload.decision == "APPROVED" and payload.modified_payload is not None:
        rec.modified_payload = dict(payload.modified_payload)
    rec.mttr_seconds = mttr
    trail.append({
        "event": payload.decision,
        "status": payload.decision,
        "actor": actor_name,
        "at": now.isoformat(),
        "detail": comment or ("Approved" if payload.decision == "APPROVED" else "Rejected"),
    })
    rec.audit_trail = trail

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

    execution_result: Optional[Dict[str, Any]] = None

    # Resume paused workflow for WORKFLOW_APPROVAL decisions (both APPROVED and REJECTED branches)
    if rec.action_type == "WORKFLOW_APPROVAL":
        decision_output = {
            "decision": payload.decision,
            "approved_by": str(current_user.id),
            "approved_by_name": actor_name,
            "comment": comment or None,
            "matched_rule": rec.matched_rule_summary,
            "pending_action_id": rec.id,
            "decided_at": rec.decided_at,
            "modified_payload": dict(rec.modified_payload if rec.modified_payload is not None else (rec.proposed_payload or {})),
        }
        execution_result = await _resume_workflow_after_action(
            rec,
            outcome=payload.decision.lower(),
            decision_output=decision_output,
        )
    elif rec.action_type == "RUNTIME_EXECUTION" and payload.decision == "APPROVED":
        snap = dict(rec.context_snapshot or {})
        locked_inputs = (
            dict(snap.get("agent_locked_inputs") or {})
            if isinstance(snap.get("agent_locked_inputs"), dict)
            else {}
        )
        approved_inputs = dict(
            rec.modified_payload if rec.modified_payload is not None else (rec.proposed_payload or {})
        )
        # Security invariant: Designer-pinned agent_locked_inputs unconditionally override
        # even approver-modified payloads on HITL resume.
        if locked_inputs:
            approved_inputs = {**approved_inputs, **locked_inputs}

        if snap.get("target_type") == "MCP_TOOL" and snap.get("mcp_tool_id"):
            from app.api.studio.mcp_discovery_service import execute_bound_mcp_tool

            try:
                exec_status, exec_output, exec_obs = await execute_bound_mcp_tool(
                    db=db,
                    current_user=current_user,
                    tenant_id=tenant_id,
                    mcp_tool_id=str(snap["mcp_tool_id"]),
                    runtime_inputs=approved_inputs,
                    locked_inputs=locked_inputs,
                    origin="hitl_approved",
                    observation_max_chars_override=snap.get("observation_max_chars"),
                )
                execution_result = {
                    "status": "completed" if exec_status == "COMPLETED" else "failed",
                    "tool_id": str(snap["mcp_tool_id"]),
                    "tool_slug": rec.tool_slug,
                    "output": exec_output,
                    "observation": exec_obs,
                }
                if exec_status != "COMPLETED" and isinstance(exec_output, dict):
                    execution_result["error"] = exec_output.get("error")
            except HTTPException as he:
                execution_result = {"status": "skipped", "detail": str(he.detail)}
            except Exception as exc:
                execution_result = {"status": "failed", "error": str(exc)}
        elif rec.tool_id:
            from app.api.studio.resources_service import execute_v2_tool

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

    summary = _row_to_summary(_rec_to_dict(rec), now, {}, current_user)
    summary.execution_result = execution_result
    return summary
