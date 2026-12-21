"""
Idempotent Seed Script: Node Test Playground Workflow for tenant `gateway.com`.

Creates/updates:
  1. `NodeDB` entry for `set_variable` (synced from manifest.json).
  2. `CustomerNodeDB` entitlement enabling `set_variable` for tenant `gateway.com`.
  3. Runnable sample workflow `wf-gateway-node-playground`:
       trigger_webhook (api_webhook_agent)
         -> set_order_vars (set_variable)
              |-- [state['requires_approval'] == True]  -> escalate_vars (set_variable) -> format_escalation (transformer_node)
              |-- [state['requires_approval'] == False] -> auto_approve_vars (set_variable) -> format_standard (transformer_node)

Usage:
  cd backend
  .venv/bin/python scripts/seed_gateway_node_playground.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.db_models import CustomerDB, CustomerNodeDB, NodeDB, UserDB, WorkflowDB  # noqa: E402

TARGET_DOMAIN = "gateway.com"
WORKFLOW_ID = "wf-gateway-node-playground"
WORKFLOW_NAME = "Node Test Playground (gateway.com)"
WORKFLOW_VERSION = 1

SET_VAR_MANIFEST_PATH = (
    BACKEND_ROOT / "app" / "nodes" / "built_in" / "set_variable" / "manifest.json"
)
SCHEDULER_MANIFEST_PATH = (
    BACKEND_ROOT / "app" / "nodes" / "built_in" / "webhook" / "base" / "scheduler_agent" / "manifest.json"
)
NOTIFICATION_MANIFEST_PATH = (
    BACKEND_ROOT / "app" / "nodes" / "built_in" / "notification_tool" / "manifest.json"
)
DOC_EXTRACT_MANIFEST_PATH = (
    BACKEND_ROOT / "app" / "nodes" / "built_in" / "document_extract_tool" / "manifest.json"
)
MAIL_READER_MANIFEST_PATH = (
    BACKEND_ROOT / "app" / "nodes" / "built_in" / "mails" / "mail_reader_tool" / "manifest.json"
)
MCP_CLIENT_MANIFEST_PATH = (
    BACKEND_ROOT / "app" / "nodes" / "built_in" / "mcp_client_tool" / "manifest.json"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_workflow_payload(customer_id: str, owner_user_id: str) -> Dict[str, Any]:
    """Build canvas-ready nodes_structure + edges for Node Test Playground."""
    compute_props = {
        "merge_strategy": "overwrite",
        "on_cast_error": "fail",
        "include_input_passthrough": False,
        "variables": [
            {
                "name": "sku",
                "type": "string",
                "source_mode": "expression",
                "value": "upper(default(input_data.sku, 'SKU-DEMO'))",
                "scope": "output",
            },
            {
                "name": "subtotal",
                "type": "number",
                "source_mode": "expression",
                "value": "float(default(input_data.unit_price, 50)) * int(default(input_data.qty, 25))",
                "scope": "output",
            },
            {
                "name": "requires_approval",
                "type": "boolean",
                "source_mode": "expression",
                "value": "vars.subtotal >= 1000",
                "scope": "context",
            },
            {
                "name": "priority",
                "type": "string",
                "source_mode": "expression",
                "value": "'HIGH' if vars.requires_approval else 'NORMAL'",
                "scope": "context",
            },
            {
                "name": "tags",
                "type": "list",
                "source_mode": "static",
                "value": "playground, gateway, inventory",
                "scope": "output",
            },
            {
                "name": "due_date",
                "type": "date",
                "source_mode": "expression",
                "value": "add_days(now_iso(), 3)",
                "scope": "output",
            },
        ],
    }

    escalate_props = {
        "merge_strategy": "overwrite",
        "on_cast_error": "fail",
        "include_input_passthrough": False,
        "variables": [
            {
                "name": "approval_level",
                "type": "string",
                "source_mode": "static",
                "value": "ADMIN_REQUIRED",
                "scope": "context",
            },
            {
                "name": "parent_subtotal",
                "type": "number",
                "source_mode": "node_ref",
                "value": "{{ nodes.set_order_vars.output.subtotal }}",
                "scope": "output",
            },
            {
                "name": "parent_priority",
                "type": "string",
                "source_mode": "expression",
                "value": "state.priority",
                "scope": "output",
            },
        ],
    }

    auto_props = {
        "merge_strategy": "overwrite",
        "on_cast_error": "fail",
        "include_input_passthrough": False,
        "variables": [
            {
                "name": "approval_level",
                "type": "string",
                "source_mode": "static",
                "value": "AUTO_APPROVED",
                "scope": "context",
            },
            {
                "name": "parent_subtotal",
                "type": "number",
                "source_mode": "node_ref",
                "value": "{{ nodes.set_order_vars.output.subtotal }}",
                "scope": "output",
            },
        ],
    }

    escalate_template = json.dumps(
        {
            "branch": "ESCALATION",
            "sku": "{{ context.nodes.set_order_vars.output.sku }}",
            "subtotal": "{{ input_data.parent_subtotal }}",
            "priority": "{{ input_data.parent_priority }}",
            "approval_level": "{{ input_data.approval_level }}",
            "due_date": "{{ context.nodes.set_order_vars.output.due_date }}",
        }
    )

    standard_template = json.dumps(
        {
            "branch": "AUTO_APPROVE",
            "sku": "{{ context.nodes.set_order_vars.output.sku }}",
            "subtotal": "{{ input_data.parent_subtotal }}",
            "approval_level": "{{ input_data.approval_level }}",
        }
    )

    scheduler_props = {
        "enabled": True,
        "schedule_mode": "cron",
        "cron_expression": "0 8 * * 1-5",
        "timezone": "Asia/Kolkata",
        "target_type": "workflow",
        "overlap_policy": "skip",
        "misfire_policy": "skip",
        "payload_template": {"sku": "sku-sched-1", "unit_price": 75, "qty": 20},
    }

    nodes_structure = [
        {
            "id": "trigger_webhook",
            "type": "custom",
            "position": {"x": 80, "y": 140},
            "data": {
                "name": "api_webhook_agent",
                "label": "Playground Webhook",
                "node_type": "TRIGGER",
                "category": "cloud",
                "icon": "bot",
                "color": "#5E0CEC",
                "properties": {"allowed_methods": ["POST"]},
                "user_properties": {"allowed_methods": ["POST"]},
            },
        },
        {
            "id": "trigger_scheduler",
            "type": "custom",
            "position": {"x": 80, "y": 340},
            "data": {
                "name": "scheduler_agent",
                "label": "Weekday 8am Scheduler",
                "node_type": "TRIGGER",
                "category": "trigger",
                "icon": "clock",
                "color": "#5E0CEC",
                "properties": scheduler_props,
                "user_properties": scheduler_props,
            },
        },
        {
            "id": "set_order_vars",
            "type": "custom",
            "position": {"x": 380, "y": 240},
            "data": {
                "name": "set_variable",
                "label": "Compute Order Vars",
                "node_type": "NODE",
                "category": "logic",
                "icon": "variable",
                "color": "#5E0CEC",
                "properties": compute_props,
                "user_properties": compute_props,
            },
        },
        {
            "id": "escalate_vars",
            "type": "custom",
            "position": {"x": 720, "y": 110},
            "data": {
                "name": "set_variable",
                "label": "Escalation Vars",
                "node_type": "NODE",
                "category": "logic",
                "icon": "variable",
                "color": "#5E0CEC",
                "properties": escalate_props,
                "user_properties": escalate_props,
            },
        },
        {
            "id": "auto_approve_vars",
            "type": "custom",
            "position": {"x": 720, "y": 370},
            "data": {
                "name": "set_variable",
                "label": "Auto-Approve Vars",
                "node_type": "NODE",
                "category": "logic",
                "icon": "variable",
                "color": "#5E0CEC",
                "properties": auto_props,
                "user_properties": auto_props,
            },
        },
        {
            "id": "format_escalation",
            "type": "custom",
            "position": {"x": 1060, "y": 110},
            "data": {
                "name": "transformer_node",
                "label": "Format Escalation",
                "node_type": "NODE",
                "category": "brain",
                "icon": "shuffle",
                "color": "#FFD700",
                "properties": {"mapping_template": escalate_template, "output_format": "json"},
                "user_properties": {"mapping_template": escalate_template, "output_format": "json"},
            },
        },
        {
            "id": "notify_escalation",
            "type": "custom",
            "position": {"x": 1380, "y": 110},
            "data": {
                "name": "notification_tool",
                "label": "Notify Ops (Dry Run)",
                "node_type": "TOOL",
                "category": "communication",
                "icon": "bell",
                "color": "#5E0CEC",
                "properties": {
                    "channel": "log",
                    "dry_run": False,
                    "subject": "Escalation: High-Value Reorder Approval Needed",
                    "to": "ops@gateway.com",
                },
                "user_properties": {
                    "channel": "log",
                    "dry_run": False,
                    "subject": "Escalation: High-Value Reorder Approval Needed",
                    "to": "ops@gateway.com",
                },
            },
        },
        {
            "id": "format_standard",
            "type": "custom",
            "position": {"x": 1060, "y": 370},
            "data": {
                "name": "transformer_node",
                "label": "Format Standard",
                "node_type": "NODE",
                "category": "brain",
                "icon": "shuffle",
                "color": "#FFD700",
                "properties": {"mapping_template": standard_template, "output_format": "json"},
                "user_properties": {"mapping_template": standard_template, "output_format": "json"},
            },
        },
    ]

    edges = [
        {
            "id": "e-trigger-to-vars",
            "source": "trigger_webhook",
            "target": "set_order_vars",
            "condition": "success",
        },
        {
            "id": "e-scheduler-to-vars",
            "source": "trigger_scheduler",
            "target": "set_order_vars",
            "condition": "success",
        },
        {
            "id": "e-vars-to-escalate",
            "source": "set_order_vars",
            "target": "escalate_vars",
            "condition": "requires_approval",
            "expression": "state['requires_approval'] == True",
            "label": "subtotal >= 1000",
        },
        {
            "id": "e-vars-to-auto",
            "source": "set_order_vars",
            "target": "auto_approve_vars",
            "condition": "auto_approve",
            "expression": "state['requires_approval'] == False",
            "label": "subtotal < 1000",
        },
        {
            "id": "e-escalate-to-format",
            "source": "escalate_vars",
            "target": "format_escalation",
            "condition": "success",
        },
        {
            "id": "e-format-to-notify",
            "source": "format_escalation",
            "target": "notify_escalation",
            "condition": "success",
        },
        {
            "id": "e-auto-to-format",
            "source": "auto_approve_vars",
            "target": "format_standard",
            "condition": "success",
        },
    ]

    return {
        "id": WORKFLOW_ID,
        "name": WORKFLOW_NAME,
        "description": (
            "Sandbox workflow for gateway.com to test old & new nodes "
            "(api_webhook_agent, scheduler_agent, set_variable, conditional routing, transformer_node, notification_tool). "
            "Drop in additional nodes (DB, LLM, Guard, Document Extract) to validate end-to-end."
        ),
        "version": WORKFLOW_VERSION,
        "category": "playground",
        "asset_type": "workflow",
        "tags": ["playground", "node-test", "set_variable", "gateway.com"],
        "customer_id": customer_id,
        "user_id": owner_user_id,
        "created_by": owner_user_id,
        "is_enabled": True,
        "is_runnable": True,
        "nodes_structure": json.dumps(nodes_structure),
        "edges": json.dumps(edges),
        "definition": {
            "id": WORKFLOW_ID,
            "name": WORKFLOW_NAME,
            "version": WORKFLOW_VERSION,
            "nodes_structure": nodes_structure,
            "edges": edges,
        },
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }


async def seed_playground() -> Dict[str, Any]:
    manifest = json.loads(SET_VAR_MANIFEST_PATH.read_text(encoding="utf-8"))

    async with AsyncSessionLocal() as db:
        tenant = (
            await db.execute(select(CustomerDB).where(CustomerDB.domain == TARGET_DOMAIN))
        ).scalar_one_or_none()
        if not tenant:
            raise RuntimeError(f"Tenant with domain '{TARGET_DOMAIN}' not found.")

        owner = (
            await db.execute(
                select(UserDB).where(
                    UserDB.customer_id == tenant.id,
                    UserDB.role.in_(["workflow_designer", "tenant_admin", "system_admin"]),
                )
            )
        ).scalars().first()
        if not owner:
            raise RuntimeError(f"No designer/admin user found for tenant '{TARGET_DOMAIN}'.")

        # 1. Upsert NodeDB entry for `set_variable`
        db_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == "set_variable"))
        ).scalar_one_or_none()
        if not db_node:
            db_node = NodeDB(
                id="node-set-variable",
                name=manifest["name"],
                label=manifest["label"],
                node_type=manifest["node_type"],
                description=manifest["description"],
                version=manifest["version"],
                category=manifest["category"],
                group=manifest["group"],
                icon=manifest["icon"],
                color=manifest["color"],
                badge=manifest["badge"],
                sub_label=manifest["sub_label"],
                user_properties=manifest["user_properties"],
                system_properties=manifest["system_properties"],
                input_contract=manifest["input_contract"],
                output_contract=manifest["output_contract"],
                available_for_end_user=True,
                is_configured_tool=False,
                created_by=owner.id,
                created_at=_now_iso(),
                updated_at=_now_iso(),
            )
            db.add(db_node)
        else:
            db_node.label = manifest["label"]
            db_node.description = manifest["description"]
            db_node.version = manifest["version"]
            db_node.user_properties = manifest["user_properties"]
            db_node.system_properties = manifest["system_properties"]
            db_node.input_contract = manifest["input_contract"]
            db_node.output_contract = manifest["output_contract"]
            db_node.updated_at = _now_iso()

        # 2. Upsert CustomerNodeDB entitlement for gateway.com
        cn = (
            await db.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == tenant.id,
                    CustomerNodeDB.node_name == "set_variable",
                )
            )
        ).scalar_one_or_none()
        if not cn:
            cn = CustomerNodeDB(
                id=f"cn-{tenant.id[:8]}-set-variable",
                customer_id=tenant.id,
                node_name="set_variable",
                label="Set Variables",
                properties={},
                is_enabled=True,
                input_contract=manifest["input_contract"],
                output_contract=manifest["output_contract"],
                updated_at=_now_iso(),
            )
            db.add(cn)
        else:
            cn.is_enabled = True
            cn.updated_at = _now_iso()

        # 2b. Sync `scheduler_agent` manifest into NodeDB
        sched_manifest = json.loads(SCHEDULER_MANIFEST_PATH.read_text(encoding="utf-8"))
        sched_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == "scheduler_agent"))
        ).scalar_one_or_none()
        if sched_node:
            sched_node.label = sched_manifest["label"]
            sched_node.description = sched_manifest["description"]
            sched_node.version = sched_manifest["version"]
            sched_node.category = sched_manifest["category"]
            sched_node.group = sched_manifest["group"]
            sched_node.icon = sched_manifest["icon"]
            sched_node.badge = sched_manifest["badge"]
            sched_node.user_properties = sched_manifest["user_properties"]
            sched_node.system_properties = sched_manifest["system_properties"]
            sched_node.input_contract = sched_manifest["input_contract"]
            sched_node.output_contract = sched_manifest["output_contract"]
            sched_node.updated_at = _now_iso()

        # 2c. Upsert NodeDB + CustomerNodeDB for `notification_tool`
        notif_manifest = json.loads(NOTIFICATION_MANIFEST_PATH.read_text(encoding="utf-8"))
        notif_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == "notification_tool"))
        ).scalar_one_or_none()
        if not notif_node:
            notif_node = NodeDB(
                id="node-notification-tool",
                name=notif_manifest["name"],
                label=notif_manifest["label"],
                node_type=notif_manifest["node_type"],
                description=notif_manifest["description"],
                version=notif_manifest["version"],
                category=notif_manifest["category"],
                group=notif_manifest["group"],
                icon=notif_manifest["icon"],
                color=notif_manifest["color"],
                badge=notif_manifest["badge"],
                sub_label=notif_manifest["sub_label"],
                user_properties=notif_manifest["user_properties"],
                system_properties=notif_manifest["system_properties"],
                input_contract=notif_manifest["input_contract"],
                output_contract=notif_manifest["output_contract"],
                available_for_end_user=True,
                is_configured_tool=False,
                created_by=owner.id,
                created_at=_now_iso(),
                updated_at=_now_iso(),
            )
            db.add(notif_node)
        else:
            notif_node.label = notif_manifest["label"]
            notif_node.description = notif_manifest["description"]
            notif_node.version = notif_manifest["version"]
            notif_node.user_properties = notif_manifest["user_properties"]
            notif_node.system_properties = notif_manifest["system_properties"]
            notif_node.input_contract = notif_manifest["input_contract"]
            notif_node.output_contract = notif_manifest["output_contract"]
            notif_node.updated_at = _now_iso()

        notif_cn = (
            await db.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == tenant.id,
                    CustomerNodeDB.node_name == "notification_tool",
                )
            )
        ).scalar_one_or_none()
        if not notif_cn:
            db.add(
                CustomerNodeDB(
                    id=f"cn-{tenant.id[:8]}-notification-tool",
                    customer_id=tenant.id,
                    node_name="notification_tool",
                    label="Notification Tool",
                    properties={},
                    is_enabled=True,
                    input_contract=notif_manifest["input_contract"],
                    output_contract=notif_manifest["output_contract"],
                    updated_at=_now_iso(),
                )
            )
        else:
            notif_cn.is_enabled = True
            notif_cn.updated_at = _now_iso()

        # 2d. Upsert NodeDB + CustomerNodeDB for `document_extract_tool`
        doc_manifest = json.loads(DOC_EXTRACT_MANIFEST_PATH.read_text(encoding="utf-8"))
        doc_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == "document_extract_tool"))
        ).scalar_one_or_none()
        if not doc_node:
            db.add(
                NodeDB(
                    id="node-document-extract-tool",
                    name=doc_manifest["name"],
                    label=doc_manifest["label"],
                    node_type=doc_manifest["node_type"],
                    description=doc_manifest["description"],
                    version=doc_manifest["version"],
                    category=doc_manifest["category"],
                    group=doc_manifest["group"],
                    icon=doc_manifest["icon"],
                    color=doc_manifest["color"],
                    badge=doc_manifest["badge"],
                    sub_label=doc_manifest["sub_label"],
                    user_properties=doc_manifest["user_properties"],
                    system_properties=doc_manifest["system_properties"],
                    input_contract=doc_manifest["input_contract"],
                    output_contract=doc_manifest["output_contract"],
                    available_for_end_user=True,
                    is_configured_tool=False,
                    created_by=owner.id,
                    created_at=_now_iso(),
                    updated_at=_now_iso(),
                )
            )
        else:
            doc_node.label = doc_manifest["label"]
            doc_node.description = doc_manifest["description"]
            doc_node.version = doc_manifest["version"]
            doc_node.user_properties = doc_manifest["user_properties"]
            doc_node.system_properties = doc_manifest["system_properties"]
            doc_node.input_contract = doc_manifest["input_contract"]
            doc_node.output_contract = doc_manifest["output_contract"]
            doc_node.updated_at = _now_iso()

        doc_cn = (
            await db.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == tenant.id,
                    CustomerNodeDB.node_name == "document_extract_tool",
                )
            )
        ).scalar_one_or_none()
        if not doc_cn:
            db.add(
                CustomerNodeDB(
                    id=f"cn-{tenant.id[:8]}-document-extract-tool",
                    customer_id=tenant.id,
                    node_name="document_extract_tool",
                    label="Document Extract Tool",
                    properties={},
                    is_enabled=True,
                    input_contract=doc_manifest["input_contract"],
                    output_contract=doc_manifest["output_contract"],
                    updated_at=_now_iso(),
                )
            )
        else:
            doc_cn.is_enabled = True
            doc_cn.updated_at = _now_iso()

        # 2e. Upsert NodeDB + CustomerNodeDB for `mail_reader_tool`
        mail_manifest = json.loads(MAIL_READER_MANIFEST_PATH.read_text(encoding="utf-8"))
        mail_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == "mail_reader_tool"))
        ).scalar_one_or_none()
        if not mail_node:
            db.add(
                NodeDB(
                    id="node-mail-reader-tool",
                    name=mail_manifest["name"],
                    label=mail_manifest["label"],
                    node_type=mail_manifest["node_type"],
                    description=mail_manifest["description"],
                    version=mail_manifest["version"],
                    category=mail_manifest["category"],
                    group=mail_manifest["group"],
                    icon=mail_manifest["icon"],
                    color=mail_manifest["color"],
                    badge=mail_manifest["badge"],
                    sub_label=mail_manifest["sub_label"],
                    user_properties=mail_manifest["user_properties"],
                    system_properties=mail_manifest["system_properties"],
                    input_contract=mail_manifest["input_contract"],
                    output_contract=mail_manifest["output_contract"],
                    available_for_end_user=True,
                    is_configured_tool=False,
                    created_by=owner.id,
                    created_at=_now_iso(),
                    updated_at=_now_iso(),
                )
            )
        else:
            mail_node.label = mail_manifest["label"]
            mail_node.description = mail_manifest["description"]
            mail_node.version = mail_manifest["version"]
            mail_node.user_properties = mail_manifest["user_properties"]
            mail_node.system_properties = mail_manifest["system_properties"]
            mail_node.input_contract = mail_manifest["input_contract"]
            mail_node.output_contract = mail_manifest["output_contract"]
            mail_node.updated_at = _now_iso()

        mail_cn = (
            await db.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == tenant.id,
                    CustomerNodeDB.node_name == "mail_reader_tool",
                )
            )
        ).scalar_one_or_none()
        if not mail_cn:
            db.add(
                CustomerNodeDB(
                    id=f"cn-{tenant.id[:8]}-mail-reader-tool",
                    customer_id=tenant.id,
                    node_name="mail_reader_tool",
                    label="Mail Reader Tool",
                    properties={},
                    is_enabled=True,
                    input_contract=mail_manifest["input_contract"],
                    output_contract=mail_manifest["output_contract"],
                    updated_at=_now_iso(),
                )
            )
        else:
            mail_cn.is_enabled = True
            mail_cn.updated_at = _now_iso()

        # 2f. Upsert NodeDB + CustomerNodeDB for `mcp_client_tool`
        mcp_manifest = json.loads(MCP_CLIENT_MANIFEST_PATH.read_text(encoding="utf-8"))
        mcp_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == "mcp_client_tool"))
        ).scalar_one_or_none()
        if not mcp_node:
            db.add(
                NodeDB(
                    id="node-mcp-client-tool",
                    name=mcp_manifest["name"],
                    label=mcp_manifest["label"],
                    node_type=mcp_manifest["node_type"],
                    description=mcp_manifest["description"],
                    version=mcp_manifest["version"],
                    category=mcp_manifest["category"],
                    group=mcp_manifest["group"],
                    icon=mcp_manifest["icon"],
                    color=mcp_manifest["color"],
                    badge=mcp_manifest["badge"],
                    sub_label=mcp_manifest["sub_label"],
                    user_properties=mcp_manifest["user_properties"],
                    system_properties=mcp_manifest["system_properties"],
                    input_contract=mcp_manifest["input_contract"],
                    output_contract=mcp_manifest["output_contract"],
                    available_for_end_user=True,
                    is_configured_tool=False,
                    created_by=owner.id,
                    created_at=_now_iso(),
                    updated_at=_now_iso(),
                )
            )
        else:
            mcp_node.label = mcp_manifest["label"]
            mcp_node.description = mcp_manifest["description"]
            mcp_node.version = mcp_manifest["version"]
            mcp_node.user_properties = mcp_manifest["user_properties"]
            mcp_node.system_properties = mcp_manifest["system_properties"]
            mcp_node.input_contract = mcp_manifest["input_contract"]
            mcp_node.output_contract = mcp_manifest["output_contract"]
            mcp_node.updated_at = _now_iso()

        mcp_cn = (
            await db.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == tenant.id,
                    CustomerNodeDB.node_name == "mcp_client_tool",
                )
            )
        ).scalar_one_or_none()
        if not mcp_cn:
            db.add(
                CustomerNodeDB(
                    id=f"cn-{tenant.id[:8]}-mcp-client-tool",
                    customer_id=tenant.id,
                    node_name="mcp_client_tool",
                    label="External MCP Client",
                    properties={},
                    is_enabled=True,
                    input_contract=mcp_manifest["input_contract"],
                    output_contract=mcp_manifest["output_contract"],
                    updated_at=_now_iso(),
                )
            )
        else:
            mcp_cn.is_enabled = True
            mcp_cn.updated_at = _now_iso()

        # 3. Upsert WorkflowDB playground workflow
        wf_data = _build_workflow_payload(tenant.id, owner.id)
        existing_wf = (
            await db.execute(
                select(WorkflowDB).where(
                    WorkflowDB.id == WORKFLOW_ID,
                    WorkflowDB.customer_id == tenant.id,
                )
            )
        ).scalar_one_or_none()
        if not existing_wf:
            existing_wf = WorkflowDB(**wf_data)
            db.add(existing_wf)
        else:
            for key, value in wf_data.items():
                if key not in {"id", "created_by", "created_at"}:
                    setattr(existing_wf, key, value)
            existing_wf.updated_at = _now_iso()

        await db.commit()

        return {
            "tenant_id": tenant.id,
            "domain": tenant.domain,
            "owner_username": owner.username,
            "workflow_id": WORKFLOW_ID,
            "workflow_name": WORKFLOW_NAME,
            "nodes_enabled": [
                "set_variable",
                "notification_tool",
                "document_extract_tool",
                "mail_reader_tool",
                "mcp_client_tool",
            ],
        }


if __name__ == "__main__":
    summary = asyncio.run(seed_playground())
    print(json.dumps(summary, indent=2))
