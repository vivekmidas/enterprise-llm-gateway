"""
Unit & RBAC tests for first-order Workflow Approval Gate Node (STORY-HITL-WF-001).
"""

from __future__ import annotations

import json
import pytest

from app.api.studio.approvals_service import _can_view_or_decide_row
from app.core.types.common import NodeInput
from app.core.types.users import User
from app.nodes.built_in.approval_gate import ApprovalGateNode
from app.workflows.executor import WorkflowExecutor


def _make_user(user_id: str, role: str, customer_id: str = "cust-1") -> User:
    return User(
        id=user_id,
        email=f"{user_id}@test.com",
        name=user_id,
        role=role,
        customer_id=customer_id,
        permissions=[],
    )


@pytest.mark.asyncio
async def test_first_match_wins_routes_to_manager_above_20000():
    node = ApprovalGateNode()
    rules = [
        {
            "priority": 1,
            "label": "Director",
            "condition": "amount > 50000",
            "action": "require_approval",
            "approver_type": "role",
            "approver_role": "director",
            "sla_seconds": 3600,
        },
        {
            "priority": 2,
            "label": "Manager",
            "condition": "amount > 20000",
            "action": "require_approval",
            "approver_type": "role",
            "approver_role": "manager",
            "sla_seconds": 7200,
        },
        {
            "priority": 3,
            "label": "Supervisor",
            "condition": "amount > 1000",
            "action": "require_approval",
            "approver_type": "role",
            "approver_role": "supervisor",
            "sla_seconds": 1800,
        },
    ]
    out = await node.execute(
        NodeInput(
            trace_id="t-1",
            data=json.dumps({"amount": 25000, "vendor": "Acme"}),
            config={
                "title": "PO Approval",
                "summary_template": "Approve {{amount}} for {{vendor}}",
                "approval_rules": rules,
                "context_fields": ["amount", "vendor"],
            },
            context={"state": {}},
        )
    )
    assert out.metadata["paused_hitl"] is True
    assert out.metadata["assigned_approver_role"] == "manager"
    assert out.metadata["sla_seconds"] == 7200
    assert out.metadata["summary"] == "Approve 25000 for Acme"
    assert out.metadata["context_snapshot"] == {"amount": 25000, "vendor": "Acme"}
    assert "Manager" in out.metadata["matched_rule_summary"]


@pytest.mark.asyncio
async def test_no_matching_rule_never_auto_approves():
    node = ApprovalGateNode()
    out = await node.execute(
        NodeInput(
            trace_id="t-2",
            data=json.dumps({"amount": 500}),
            config={
                "title": "PO Approval",
                "approval_rules": [
                    {
                        "priority": 1,
                        "label": "Supervisor",
                        "condition": "amount > 1000",
                        "action": "require_approval",
                        "approver_role": "supervisor",
                    }
                ],
                "default_approver_role": "tenant_admin",
            },
            context={},
        )
    )
    assert out.metadata["paused_hitl"] is True
    assert out.metadata["assigned_approver_role"] == "tenant_admin"


@pytest.mark.asyncio
async def test_explicit_auto_approve_rule_completes_without_pause():
    node = ApprovalGateNode()
    out = await node.execute(
        NodeInput(
            trace_id="t-3",
            data=json.dumps({"amount": 200}),
            config={
                "title": "PO Approval",
                "approval_rules": [
                    {
                        "priority": 1,
                        "label": "Small Amount Auto",
                        "condition": "amount <= 500",
                        "action": "auto_approve",
                    },
                    {
                        "priority": 2,
                        "label": "Supervisor",
                        "condition": "amount > 500",
                        "action": "require_approval",
                        "approver_role": "supervisor",
                    },
                ],
            },
            context={},
        )
    )
    assert out.metadata["paused_hitl"] is False
    assert out.metadata["condition_result"] == "auto_approved"
    parsed = json.loads(out.data)
    assert parsed["decision"] == "AUTO_APPROVED"


def test_resolve_approval_resume_targets_never_falls_back_to_approved():
    cfg = {
        "edges_structure": [
            {"source": "gate-1", "target": "node-pay", "sourceHandle": "approved"},
            {"source": "gate-1", "target": "node-reject", "sourceHandle": "rejected"},
            {"source": "gate-1", "target": "node-expire", "sourceHandle": "expired"},
            {"source": "gate-1", "target": "node-default", "condition": "default"},
        ]
    }
    assert WorkflowExecutor.resolve_approval_resume_targets(cfg, "gate-1", "approved") == ["node-pay"]
    assert WorkflowExecutor.resolve_approval_resume_targets(cfg, "gate-1", "rejected") == ["node-reject"]
    assert WorkflowExecutor.resolve_approval_resume_targets(cfg, "gate-1", "expired") == ["node-expire"]
    assert WorkflowExecutor.resolve_approval_resume_targets(cfg, "gate-1", "hold") == []


def test_rbac_least_privilege_for_assigned_user_and_role():
    admin = _make_user("u-admin", "tenant_admin")
    sup = _make_user("u-sup", "supervisor")
    other = _make_user("u-other", "tenant_user")
    target = _make_user("u-alice", "tenant_user")

    role_row = {"assigned_approver_role": "supervisor", "assigned_approver_user_id": None}
    assert _can_view_or_decide_row(admin, role_row) is True
    assert _can_view_or_decide_row(sup, role_row) is True
    assert _can_view_or_decide_row(other, role_row) is False

    user_row = {"assigned_approver_role": "tenant_admin", "assigned_approver_user_id": "u-alice"}
    assert _can_view_or_decide_row(admin, user_row) is True
    assert _can_view_or_decide_row(target, user_row) is True
    assert _can_view_or_decide_row(other, user_row) is False
