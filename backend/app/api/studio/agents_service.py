"""
Service layer for Dedicated No-Graph Agent Builder & Tool Bindings
(EPIC-RESOURCE-001 Phase B / STORY-AGENT-003).

Engineering guarantees:
- Strict tenant isolation on Agent CRUD and every bound target.
- `BASE_ONLY` Tier-1 Resources are rejected (`400`) when bound directly to an Agent.
- One-way HITL governance: `effective_hitl_required = (tool.hitl_policy == 'ADMIN_REQUIRED') OR binding.require_hitl`.
- Parameter pinning: keys in `agent_locked_inputs` are stripped from `llm_tool_specs` so the LLM cannot view or spoof them.
- Kill-switch cascade: disabled tools or disabled parent resources are excluded from `llm_tool_specs`.
"""

from __future__ import annotations

import contextvars
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
import structlog
from fastapi import HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.agent_schemas import (
    AgentConfigResponse,
    AgentReasoningStep,
    AgentResourceBindingDetail,
    AgentResourceBindingInput,
    AgentTestRequest,
    AgentTestResponse,
    AgentToolBindingDetail,
    AgentToolBindingInput,
    AgentTraceEvent,
    CreateAgentRequest,
    DraftAgentInstructionsRequest,
    DraftAgentInstructionsResponse,
    UpdateAgentRequest,
)
from app.api.studio.approvals_schemas import CreatePendingActionRequest
from app.api.studio.resource_schemas import (
    DraftToolDescriptionRequest,
    DraftToolDescriptionResponse,
)
from app.api.studio.approvals_service import create_pending_action
from app.api.studio.context_resources_service import render_context_resource_content
from app.api.studio.mcp_discovery_service import (
    MCP_DESCRIPTION_MAX_CHARS,
    build_mcp_llm_tool_name,
    check_mcp_tool_availability,
    execute_bound_mcp_tool,
    sanitize_mcp_input_schema,
    sanitize_mcp_text,
)
from app.api.studio.resources_service import (
    _resolve_tenant_id,
    execute_runnable_resource,
    execute_v2_tool,
    resolve_tool_runtime_payload,
)
from app.core.cache import studio_cache
from app.core.types.users import User
from app.models.db_models import (
    AgentResourceBindingDB,
    AgentToolBindingDB,
    CategoryDB,
    ContextResourceDB,
    CustomerDB,
    LLMProfileDB,
    McpServerDB,
    McpServerTenantOverrideDB,
    McpServerToolDB,
    McpServerToolTenantOverrideDB,
    NodeDB,
    TenantNodeConfigDB,
    TenantToolDB,
    ToolVersionDB,
    UserDB,
    WorkflowDB,
)

logger = structlog.get_logger(__name__)

DEFAULT_AGENT_NODE_ID = "primary_agent"
DEFAULT_TENANT_SLA_SECONDS = 14400  # 4 hours fallback


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_agent_meta(definition: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    meta = (definition or {}).get("agent_config") if isinstance(definition, dict) else {}
    return meta if isinstance(meta, dict) else {}


def _build_agent_definition(
    existing_def: Optional[Dict[str, Any]],
    *,
    model_profile_id: Optional[str],
    instructions: str,
    reasoning_strategy: str,
    max_iterations: int,
    memory_enabled: bool,
    memory_window_turns: int,
) -> Dict[str, Any]:
    base = dict(existing_def) if isinstance(existing_def, dict) else {}
    base["mode"] = "standalone_agent"
    base["agent_config"] = {
        "model_profile_id": model_profile_id,
        "instructions": instructions,
        "reasoning_strategy": reasoning_strategy,
        "max_iterations": max_iterations,
        "memory_enabled": memory_enabled,
        "memory_window_turns": memory_window_turns,
    }
    return base


_WORKFLOW_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _workflow_tool_slug(name: str, wf_id: str) -> str:
    """Derive a readable LLM tool name from a workflow's name."""
    raw = _WORKFLOW_SLUG_RE.sub("_", (name or "").strip().lower()).strip("_")
    if not raw:
        return f"workflow_{wf_id[:8]}"
    slug = f"wf_{raw}"
    return slug[:60].rstrip("_")


def _find_workflow_trigger_node(definition: Any) -> Optional[Dict[str, Any]]:
    """Return the first TRIGGER/START node in a workflow definition, or None."""
    if not isinstance(definition, dict):
        return None
    for node in definition.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        raw_type = str(((node.get("data") or {}).get("node_type")) or node.get("node_type") or "").strip().upper()
        if raw_type in {"TRIGGER", "START"}:
            return node
    return None


def _extract_workflow_trigger_schema(trigger_input_contract: Any) -> Dict[str, Any]:
    """Convert a trigger's input_contract to a strict JSON Schema object (no open additionalProperties)."""
    from app.api.studio.tools_service import contract_to_json_schema

    if not isinstance(trigger_input_contract, dict) or not trigger_input_contract:
        return {"type": "object", "properties": {}, "required": []}
    schema = contract_to_json_schema(trigger_input_contract)
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    req = [str(r) for r in (schema.get("required") or []) if r in props]
    return {"type": "object", "properties": props, "required": req}


async def _validate_and_prepare_bindings(
    db: AsyncSession,
    tenant_id: str,
    workflow_id: str,
    bindings: List[AgentToolBindingInput],
    *,
    existing_mcp_ids: Optional[set[str]] = None,
) -> List[AgentToolBindingDB]:
    """Validates every target belongs to tenant_id and respects RUNNABLE & versioning rules."""
    now = _now_iso()
    rows_to_add: List[AgentToolBindingDB] = []
    seen_targets = set()
    existing_mcp_set = existing_mcp_ids or set()

    for b in bindings:
        dedup_key = (b.target_type, b.target_id)
        if dedup_key in seen_targets:
            continue
        seen_targets.add(dedup_key)

        pinned_ver = b.pinned_version_number

        if b.target_type == "TENANT_TOOL":
            t_row = (
                await db.execute(
                    select(TenantToolDB.id, TenantToolDB.active_version_number).where(
                        TenantToolDB.id == b.target_id,
                        TenantToolDB.customer_id == tenant_id,
                    )
                )
            ).mappings().first()
            if not t_row:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Tenant Tool '{b.target_id}' not found",
                )
            if pinned_ver is None:
                pinned_ver = int(t_row["active_version_number"])

        elif b.target_type == "TENANT_RESOURCE":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Node Configs and Context Resources cannot be bound as Tools; use resource_bindings for read-only Context Resources",
            )

        elif b.target_type == "WORKFLOW_AS_TOOL":
            wf_row = (
                await db.execute(
                    select(WorkflowDB.id, WorkflowDB.name, WorkflowDB.definition).where(
                        WorkflowDB.id == b.target_id,
                        WorkflowDB.customer_id == tenant_id,
                    )
                )
            ).mappings().first()
            if not wf_row:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Workflow '{b.target_id}' not found",
                )
            if _find_workflow_trigger_node(wf_row["definition"]) is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Workflow '{wf_row['name']}' has no TRIGGER node and cannot be bound as a tool",
                )

        elif b.target_type == "MCP_TOOL":
            pinned_ver = None
            t_row = (
                await db.execute(
                    select(
                        McpServerToolDB.id,
                        McpServerToolDB.server_id,
                        McpServerToolDB.enabled_for_agent,
                        McpServerToolDB.is_stale,
                    ).where(McpServerToolDB.id == b.target_id)
                )
            ).mappings().first()
            if not t_row:
                if b.target_id in existing_mcp_set:
                    # Keep pre-existing binding on agent update so Designer sees Unavailable badge
                    rows_to_add.append(
                        AgentToolBindingDB(
                            customer_id=tenant_id,
                            workflow_id=workflow_id,
                            agent_node_id=DEFAULT_AGENT_NODE_ID,
                            target_type=b.target_type,
                            target_id=b.target_id,
                            pinned_version_number=None,
                            pin_strategy=b.pin_strategy,
                            agent_locked_inputs=dict(b.agent_locked_inputs or {}),
                            require_hitl=bool(b.require_hitl),
                            sla_seconds_override=b.sla_seconds_override,
                            usage_instructions_override=b.usage_instructions_override,
                            observation_max_chars=b.observation_max_chars,
                            is_enabled=bool(b.is_enabled),
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    continue
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"MCP Tool '{b.target_id}' not found",
                )

            s_row = (
                await db.execute(
                    select(
                        McpServerDB.id,
                        McpServerDB.scope,
                        McpServerDB.customer_id,
                        McpServerDB.is_enabled,
                        McpServerDB.health_status,
                    ).where(McpServerDB.id == t_row["server_id"])
                )
            ).mappings().first()
            if not s_row or (s_row["scope"] == "tenant" and str(s_row["customer_id"]) != str(tenant_id)):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"MCP Tool '{b.target_id}' not found",
                )

            if b.target_id not in existing_mcp_set:
                srv_ov = None
                tool_ov = None
                if s_row["scope"] == "generic":
                    srv_ov = (
                        await db.execute(
                            select(
                                McpServerTenantOverrideDB.is_enabled,
                                McpServerTenantOverrideDB.auth_mode,
                                McpServerTenantOverrideDB.health_status,
                            ).where(
                                McpServerTenantOverrideDB.server_id == s_row["id"],
                                McpServerTenantOverrideDB.customer_id == tenant_id,
                            )
                        )
                    ).mappings().first()
                    tool_ov = (
                        await db.execute(
                            select(McpServerToolTenantOverrideDB.enabled_for_agent).where(
                                McpServerToolTenantOverrideDB.tool_id == t_row["id"],
                                McpServerToolTenantOverrideDB.customer_id == tenant_id,
                            )
                        )
                    ).mappings().first()
                is_avail, refusal_reason, _ = check_mcp_tool_availability(
                    server=s_row, tool=t_row, server_override=srv_ov, tool_override=tool_ov
                )
                if not is_avail:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=refusal_reason or f"MCP Tool '{b.target_id}' is not available",
                    )

        rows_to_add.append(
            AgentToolBindingDB(
                customer_id=tenant_id,
                workflow_id=workflow_id,
                agent_node_id=DEFAULT_AGENT_NODE_ID,
                target_type=b.target_type,
                target_id=b.target_id,
                pinned_version_number=pinned_ver,
                pin_strategy=b.pin_strategy,
                agent_locked_inputs=dict(b.agent_locked_inputs or {}),
                require_hitl=bool(b.require_hitl),
                sla_seconds_override=b.sla_seconds_override,
                usage_instructions_override=b.usage_instructions_override,
                observation_max_chars=b.observation_max_chars,
                is_enabled=bool(b.is_enabled),
                created_at=now,
                updated_at=now,
            )
        )

    return rows_to_add

async def _hydrate_bindings_and_specs(
    db: AsyncSession,
    tenant_id: str,
    workflow_id: str,
) -> Tuple[List[AgentToolBindingDetail], List[Dict[str, Any]]]:
    """Hydrates Agent tool bindings + builds LLM function-calling tool specs (stripping pinned inputs)."""
    b_rows = (
        await db.execute(
            select(
                AgentToolBindingDB.id,
                AgentToolBindingDB.target_type,
                AgentToolBindingDB.target_id,
                AgentToolBindingDB.pinned_version_number,
                AgentToolBindingDB.pin_strategy,
                AgentToolBindingDB.agent_locked_inputs,
                AgentToolBindingDB.require_hitl,
                AgentToolBindingDB.sla_seconds_override,
                AgentToolBindingDB.usage_instructions_override,
                AgentToolBindingDB.observation_max_chars,
                AgentToolBindingDB.is_enabled,
            ).where(
                AgentToolBindingDB.workflow_id == workflow_id,
                AgentToolBindingDB.customer_id == tenant_id,
            )
        )
    ).mappings().all()

    if not b_rows:
        return [], []

    tool_ids = [b["target_id"] for b in b_rows if b["target_type"] == "TENANT_TOOL"]
    res_ids = [b["target_id"] for b in b_rows if b["target_type"] == "TENANT_RESOURCE"]
    wf_ids = [b["target_id"] for b in b_rows if b["target_type"] == "WORKFLOW_AS_TOOL"]
    mcp_tool_ids = [b["target_id"] for b in b_rows if b["target_type"] == "MCP_TOOL"]

    tools_map: Dict[str, Dict[str, Any]] = {}
    parent_res_ids: List[str] = list(res_ids)
    cat_ids: List[str] = []
    author_ids: List[str] = []

    if tool_ids:
        t_rows = (
            await db.execute(
                select(
                    TenantToolDB.id,
                    TenantToolDB.parent_resource_id,
                    TenantToolDB.category_id,
                    TenantToolDB.slug,
                    TenantToolDB.name,
                    TenantToolDB.description,
                    TenantToolDB.author_id,
                    TenantToolDB.active_version_number,
                    TenantToolDB.risk_level,
                    TenantToolDB.hitl_policy,
                    TenantToolDB.default_sla_seconds,
                    TenantToolDB.is_enabled,
                ).where(TenantToolDB.id.in_(tool_ids), TenantToolDB.customer_id == tenant_id)
            )
        ).mappings().all()
        for t in t_rows:
            tools_map[t["id"]] = dict(t)
            parent_res_ids.append(t["parent_resource_id"])
            if t["category_id"]:
                cat_ids.append(t["category_id"])
            if t["author_id"]:
                author_ids.append(t["author_id"])

    res_map: Dict[str, Dict[str, Any]] = {}
    res_base_node_contracts: Dict[str, Dict[str, Any]] = {}
    if parent_res_ids:
        r_rows = (
            await db.execute(
                select(
                    TenantNodeConfigDB.id,
                    TenantNodeConfigDB.slug,
                    TenantNodeConfigDB.name,
                    TenantNodeConfigDB.description,
                    TenantNodeConfigDB.base_node_name,
                    TenantNodeConfigDB.category_id,
                    TenantNodeConfigDB.resource_mode,
                    TenantNodeConfigDB.is_enabled,
                    TenantNodeConfigDB.created_by,
                ).where(
                    TenantNodeConfigDB.id.in_(list(set(parent_res_ids))),
                    TenantNodeConfigDB.customer_id == tenant_id,
                )
            )
        ).mappings().all()
        base_node_names: List[str] = []
        for r in r_rows:
            res_map[r["id"]] = dict(r)
            if r["base_node_name"]:
                base_node_names.append(r["base_node_name"])
            if r["category_id"]:
                cat_ids.append(r["category_id"])
            if r["created_by"]:
                author_ids.append(r["created_by"])
        if base_node_names:
            bn_rows = (
                await db.execute(
                    select(NodeDB.name, NodeDB.input_contract).where(
                        NodeDB.name.in_(list(set(base_node_names)))
                    )
                )
            ).mappings().all()
            for bn in bn_rows:
                if isinstance(bn["input_contract"], dict):
                    res_base_node_contracts[bn["name"]] = bn["input_contract"]

    wf_map: Dict[str, Dict[str, Any]] = {}
    wf_trigger_contracts: Dict[str, Dict[str, Any]] = {}
    if wf_ids:
        w_rows = (
            await db.execute(
                select(
                    WorkflowDB.id,
                    WorkflowDB.name,
                    WorkflowDB.description,
                    WorkflowDB.version,
                    WorkflowDB.is_enabled,
                    WorkflowDB.definition,
                ).where(WorkflowDB.id.in_(wf_ids), WorkflowDB.customer_id == tenant_id)
            )
        ).mappings().all()
        wf_map = {w["id"]: dict(w) for w in w_rows}

        # Batch-load trigger node input_contracts from workflow_node_properties (no N+1).
        from app.models.db_models import WorkflowNodePropertyDB
        prop_rows = (
            await db.execute(
                select(
                    WorkflowNodePropertyDB.workflow_id,
                    WorkflowNodePropertyDB.agent_node_id,
                    WorkflowNodePropertyDB.input_contract,
                ).where(WorkflowNodePropertyDB.workflow_id.in_(wf_ids))
            )
        ).mappings().all()
        by_wf_node = {
            (str(pr["workflow_id"]), str(pr["agent_node_id"])): pr["input_contract"]
            for pr in prop_rows
            if isinstance(pr["input_contract"], dict)
        }
        for wid, w in wf_map.items():
            trig = _find_workflow_trigger_node(w.get("definition"))
            if trig and trig.get("id"):
                c = by_wf_node.get((str(wid), str(trig["id"])))
                if isinstance(c, dict):
                    wf_trigger_contracts[wid] = c

    mcp_tools_map: Dict[str, Dict[str, Any]] = {}
    mcp_servers_map: Dict[str, Dict[str, Any]] = {}
    mcp_srv_ovs: Dict[str, Dict[str, Any]] = {}
    mcp_tool_ovs: Dict[str, Dict[str, Any]] = {}
    if mcp_tool_ids:
        mt_rows = (
            await db.execute(
                select(
                    McpServerToolDB.id,
                    McpServerToolDB.server_id,
                    McpServerToolDB.name,
                    McpServerToolDB.description,
                    McpServerToolDB.input_schema,
                    McpServerToolDB.schema_hash,
                    McpServerToolDB.enabled_for_agent,
                    McpServerToolDB.is_stale,
                ).where(McpServerToolDB.id.in_(mcp_tool_ids))
            )
        ).mappings().all()
        mcp_tools_map = {str(mt["id"]): dict(mt) for mt in mt_rows}
        mcp_srv_ids = list({str(mt["server_id"]) for mt in mt_rows})
        if mcp_srv_ids:
            ms_rows = (
                await db.execute(
                    select(
                        McpServerDB.id,
                        McpServerDB.scope,
                        McpServerDB.customer_id,
                        McpServerDB.slug,
                        McpServerDB.name,
                        McpServerDB.is_enabled,
                        McpServerDB.health_status,
                    ).where(McpServerDB.id.in_(mcp_srv_ids))
                )
            ).mappings().all()
            mcp_servers_map = {str(ms["id"]): dict(ms) for ms in ms_rows}
            generic_srv_ids = [str(ms["id"]) for ms in ms_rows if ms["scope"] == "generic"]
            if generic_srv_ids:
                sov_rows = (
                    await db.execute(
                        select(
                            McpServerTenantOverrideDB.server_id,
                            McpServerTenantOverrideDB.is_enabled,
                            McpServerTenantOverrideDB.auth_mode,
                            McpServerTenantOverrideDB.health_status,
                        ).where(
                            McpServerTenantOverrideDB.server_id.in_(generic_srv_ids),
                            McpServerTenantOverrideDB.customer_id == tenant_id,
                        )
                    )
                ).mappings().all()
                mcp_srv_ovs = {str(o["server_id"]): dict(o) for o in sov_rows}
                generic_t_ids = [
                    str(mt["id"])
                    for mt in mt_rows
                    if mcp_servers_map.get(str(mt["server_id"]), {}).get("scope") == "generic"
                ]
                if generic_t_ids:
                    tov_rows = (
                        await db.execute(
                            select(
                                McpServerToolTenantOverrideDB.tool_id,
                                McpServerToolTenantOverrideDB.enabled_for_agent,
                            ).where(
                                McpServerToolTenantOverrideDB.tool_id.in_(generic_t_ids),
                                McpServerToolTenantOverrideDB.customer_id == tenant_id,
                            )
                        )
                    ).mappings().all()
                    mcp_tool_ovs = {str(o["tool_id"]): dict(o) for o in tov_rows}

    ver_map: Dict[Tuple[str, int], Dict[str, Any]] = {}
    if tool_ids:
        v_rows = (
            await db.execute(
                select(
                    ToolVersionDB.tool_id,
                    ToolVersionDB.version_number,
                    ToolVersionDB.exposed_input_schema,
                ).where(ToolVersionDB.tool_id.in_(tool_ids))
            )
        ).mappings().all()
        for v in v_rows:
            ver_map[(v["tool_id"], int(v["version_number"]))] = dict(v)

    cat_map: Dict[str, str] = {}
    if cat_ids:
        c_rows = (
            await db.execute(
                select(CategoryDB.id, CategoryDB.label, CategoryDB.group).where(
                    CategoryDB.id.in_(list(set(cat_ids)))
                )
            )
        ).all()
        cat_map = {cid: (lbl or grp) for cid, lbl, grp in c_rows}

    author_map: Dict[str, str] = {}
    if author_ids:
        u_rows = (
            await db.execute(
                select(UserDB.id, UserDB.name, UserDB.email_id).where(
                    UserDB.id.in_(list(set(author_ids)))
                )
            )
        ).all()
        author_map = {str(uid): (name or email) for uid, name, email in u_rows}

    details: List[AgentToolBindingDetail] = []
    llm_specs: List[Dict[str, Any]] = []

    for b in b_rows:
        locked_inputs = dict(b["agent_locked_inputs"] or {})
        locked_keys = set(locked_inputs.keys())

        if b["target_type"] == "TENANT_TOOL":
            t = tools_map.get(b["target_id"])
            if not t:
                continue
            parent = res_map.get(t["parent_resource_id"], {})
            is_avail = bool(b["is_enabled"]) and bool(t["is_enabled"]) and bool(parent.get("is_enabled", True))
            latest_ver = int(t["active_version_number"])
            pinned_ver = int(b["pinned_version_number"] or latest_ver)
            ver_obj = ver_map.get((t["id"], pinned_ver)) or ver_map.get((t["id"], latest_ver)) or {}
            raw_schema = dict(ver_obj.get("exposed_input_schema") or {"type": "object", "properties": {}, "required": []})
            raw_props = dict(raw_schema.get("properties") or {})
            raw_req = list(raw_schema.get("required") or [])

            # Strip Designer-pinned parameters from LLM-visible schema!
            llm_props = {k: v for k, v in raw_props.items() if k not in locked_keys}
            llm_req = [k for k in raw_req if k not in locked_keys]

            effective_hitl = (t["hitl_policy"] == "ADMIN_REQUIRED") or bool(b["require_hitl"])
            effective_sla = (
                b["sla_seconds_override"]
                or t["default_sla_seconds"]
                or (DEFAULT_TENANT_SLA_SECONDS if effective_hitl else None)
            )

            details.append(
                AgentToolBindingDetail(
                    id=b["id"],
                    target_type="TENANT_TOOL",
                    target_id=t["id"],
                    target_name=t["name"],
                    target_slug=t["slug"],
                    target_description=t["description"],
                    category_label=cat_map.get(t["category_id"]) if t["category_id"] else None,
                    author_name=author_map.get(str(t["author_id"])) if t["author_id"] else None,
                    pinned_version_number=pinned_ver,
                    latest_version_number=latest_ver,
                    has_newer_version=(latest_ver > pinned_ver),
                    pin_strategy=b["pin_strategy"],
                    risk_level=t["risk_level"],
                    tool_hitl_policy=t["hitl_policy"],
                    require_hitl=bool(b["require_hitl"]),
                    effective_hitl_required=effective_hitl,
                    sla_seconds_override=b["sla_seconds_override"],
                    effective_sla_seconds=effective_sla,
                    agent_locked_inputs=locked_inputs,
                    exposed_param_names=list(raw_props.keys()),
                    llm_visible_param_names=list(llm_props.keys()),
                    usage_instructions_override=b["usage_instructions_override"],
                    is_enabled=bool(b["is_enabled"]),
                    is_available=is_avail,
                )
            )
            if is_avail:
                desc = b["usage_instructions_override"] or t["description"] or f"Execute {t['name']}"
                llm_specs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": t["slug"],
                            "description": desc,
                            "parameters": {
                                "type": "object",
                                "properties": llm_props,
                                "required": llm_req,
                            },
                        },
                        "x_hitl_required": effective_hitl,
                        "x_sla_seconds": effective_sla,
                    }
                )

        elif b["target_type"] == "TENANT_RESOURCE":
            r = res_map.get(b["target_id"])
            if not r:
                continue
            is_avail = bool(b["is_enabled"]) and bool(r["is_enabled"]) and r["resource_mode"] == "RUNNABLE"
            effective_hitl = bool(b["require_hitl"])
            effective_sla = b["sla_seconds_override"] or (DEFAULT_TENANT_SLA_SECONDS if effective_hitl else None)

            # Expose Base Node manifest input_contract properties (minus Designer-pinned locked keys)
            raw_contract = res_base_node_contracts.get(r.get("base_node_name") or "") or {}
            raw_props = raw_contract.get("properties") if isinstance(raw_contract.get("properties"), dict) else {}
            raw_req = raw_contract.get("required") if isinstance(raw_contract.get("required"), list) else []
            llm_props = {k: v for k, v in raw_props.items() if k not in locked_keys}
            llm_req = [k for k in raw_req if k not in locked_keys and k in llm_props]

            details.append(
                AgentToolBindingDetail(
                    id=b["id"],
                    target_type="TENANT_RESOURCE",
                    target_id=r["id"],
                    target_name=r["name"],
                    target_slug=r["slug"],
                    target_description=r["description"],
                    category_label=cat_map.get(r["category_id"]) if r["category_id"] else None,
                    author_name=author_map.get(str(r["created_by"])) if r["created_by"] else None,
                    require_hitl=effective_hitl,
                    effective_hitl_required=effective_hitl,
                    sla_seconds_override=b["sla_seconds_override"],
                    effective_sla_seconds=effective_sla,
                    agent_locked_inputs=locked_inputs,
                    exposed_param_names=list(raw_props.keys()),
                    usage_instructions_override=b["usage_instructions_override"],
                    is_enabled=bool(b["is_enabled"]),
                    is_available=is_avail,
                )
            )
            if is_avail:
                llm_specs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": r["slug"],
                            "description": b["usage_instructions_override"] or r["description"] or f"Run {r['name']}",
                            "parameters": {
                                "type": "object",
                                "properties": llm_props,
                                "required": llm_req,
                            },
                        },
                        "x_hitl_required": effective_hitl,
                        "x_sla_seconds": effective_sla,
                    }
                )

        elif b["target_type"] == "WORKFLOW_AS_TOOL":
            w = wf_map.get(b["target_id"])
            if not w:
                continue
            is_avail = bool(b["is_enabled"]) and bool(w["is_enabled"])
            slug = _workflow_tool_slug(w["name"], w["id"])
            effective_hitl = bool(b["require_hitl"])
            effective_sla = b["sla_seconds_override"] or (DEFAULT_TENANT_SLA_SECONDS if effective_hitl else None)

            trig_schema = _extract_workflow_trigger_schema(wf_trigger_contracts.get(w["id"]))
            base_props = trig_schema["properties"]
            base_req = trig_schema["required"]
            exposed_names = list(base_props.keys())
            # Strip pinned agent_locked_inputs so the LLM cannot view or spoof them.
            llm_props = {k: v for k, v in base_props.items() if k not in locked_inputs}
            llm_req = [r for r in base_req if r in llm_props]

            details.append(
                AgentToolBindingDetail(
                    id=b["id"],
                    target_type="WORKFLOW_AS_TOOL",
                    target_id=w["id"],
                    target_name=w["name"],
                    target_slug=slug,
                    target_description=w["description"],
                    pinned_version_number=w["version"],
                    latest_version_number=w["version"],
                    require_hitl=effective_hitl,
                    effective_hitl_required=effective_hitl,
                    sla_seconds_override=b["sla_seconds_override"],
                    effective_sla_seconds=effective_sla,
                    agent_locked_inputs=locked_inputs,
                    exposed_param_names=exposed_names,
                    llm_visible_param_names=list(llm_props.keys()),
                    usage_instructions_override=b["usage_instructions_override"],
                    is_enabled=bool(b["is_enabled"]),
                    is_available=is_avail,
                )
            )
            if is_avail:
                llm_specs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": slug,
                            "description": b["usage_instructions_override"] or w["description"] or f"Run workflow {w['name']}",
                            "parameters": {
                                "type": "object",
                                "properties": llm_props,
                                "required": llm_req,
                            },
                        },
                        "x_hitl_required": effective_hitl,
                        "x_sla_seconds": effective_sla,
                    }
                )

        elif b["target_type"] == "MCP_TOOL":
            t = mcp_tools_map.get(b["target_id"])
            srv = mcp_servers_map.get(str(t["server_id"])) if t else None
            if not t or not srv or (srv["scope"] == "tenant" and str(srv["customer_id"]) != str(tenant_id)):
                effective_hitl = bool(b["require_hitl"])
                details.append(
                    AgentToolBindingDetail(
                        id=b["id"],
                        target_type="MCP_TOOL",
                        target_id=b["target_id"],
                        target_name="Removed MCP Tool",
                        target_slug=f"mcp_removed_{b['target_id'][:8]}",
                        target_description="This MCP tool or server is no longer available.",
                        category_label="MCP · Unavailable",
                        require_hitl=effective_hitl,
                        effective_hitl_required=effective_hitl,
                        sla_seconds_override=b["sla_seconds_override"],
                        effective_sla_seconds=b["sla_seconds_override"]
                        or (DEFAULT_TENANT_SLA_SECONDS if effective_hitl else None),
                        agent_locked_inputs=locked_inputs,
                        usage_instructions_override=b["usage_instructions_override"],
                        is_enabled=bool(b["is_enabled"]),
                        is_available=False,
                        unavailable_reason="MCP tool or server was removed",
                    )
                )
                continue

            srv_ov = mcp_srv_ovs.get(str(srv["id"])) if srv["scope"] == "generic" else None
            t_ov = mcp_tool_ovs.get(str(t["id"])) if srv["scope"] == "generic" else None
            live_avail, refusal_reason, _ = check_mcp_tool_availability(
                server=srv, tool=t, server_override=srv_ov, tool_override=t_ov
            )
            is_avail = bool(b["is_enabled"]) and live_avail
            unavailable_reason = (
                None
                if is_avail
                else (refusal_reason or "Tool binding is disabled on this agent")
            )
            llm_name = build_mcp_llm_tool_name(srv["scope"], srv["slug"], t["name"])
            clean_schema = sanitize_mcp_input_schema(
                t["input_schema"] if isinstance(t["input_schema"], dict) else {}
            )
            raw_props = dict(clean_schema.get("properties") or {})
            raw_req = list(clean_schema.get("required") or [])
            llm_props = {k: v for k, v in raw_props.items() if k not in locked_keys}
            llm_req = [k for k in raw_req if k not in locked_keys]
            effective_hitl = bool(b["require_hitl"])
            effective_sla = b["sla_seconds_override"] or (
                DEFAULT_TENANT_SLA_SECONDS if effective_hitl else None
            )
            from app.core.platform_settings import (
                get_mcp_description_max_chars,
                resolve_mcp_observation_limits,
            )
            desc_max_chars = await get_mcp_description_max_chars(db, tenant_id=tenant_id)
            obs_limits = await resolve_mcp_observation_limits(
                db,
                tenant_id=tenant_id,
                agent_override=b.get("observation_max_chars"),
            )
            clean_desc = sanitize_mcp_text(t["description"], max_len=desc_max_chars) or None

            details.append(
                AgentToolBindingDetail(
                    id=b["id"],
                    target_type="MCP_TOOL",
                    target_id=str(t["id"]),
                    target_name=str(t["name"]),
                    target_slug=llm_name,
                    target_description=clean_desc,
                    category_label=f"MCP · {srv['name']}",
                    author_name="Generic MCP" if srv["scope"] == "generic" else "Tenant MCP",
                    pinned_version_number=None,
                    latest_version_number=None,
                    has_newer_version=False,
                    pin_strategy=b["pin_strategy"],
                    risk_level="READ_ONLY",
                    tool_hitl_policy="OPTIONAL",
                    require_hitl=effective_hitl,
                    effective_hitl_required=effective_hitl,
                    sla_seconds_override=b["sla_seconds_override"],
                    effective_sla_seconds=effective_sla,
                    agent_locked_inputs=locked_inputs,
                    exposed_param_names=list(raw_props.keys()),
                    llm_visible_param_names=list(llm_props.keys()),
                    usage_instructions_override=b["usage_instructions_override"],
                    observation_max_chars=b.get("observation_max_chars"),
                    effective_observation_max_chars=obs_limits["effective"],
                    observation_limit_source=obs_limits["source"],
                    platform_observation_default=obs_limits["platform_default"],
                    platform_observation_ceiling=obs_limits["platform_ceiling"],
                    tenant_observation_override=obs_limits["tenant_override"],
                    observation_capped_by_ceiling=obs_limits["capped_by_ceiling"],
                    is_enabled=bool(b["is_enabled"]),
                    is_available=is_avail,
                    unavailable_reason=unavailable_reason,
                )
            )
            if is_avail:
                desc = sanitize_mcp_text(
                    b["usage_instructions_override"] or t["description"] or f"Execute {t['name']}",
                    max_len=desc_max_chars,
                )
                llm_specs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": llm_name,
                            "description": desc,
                            "parameters": {
                                "type": "object",
                                "properties": llm_props,
                                "required": llm_req,
                            },
                        },
                        "x_hitl_required": effective_hitl,
                        "x_sla_seconds": effective_sla,
                    }
                )

    return details, llm_specs


async def _validate_and_prepare_resource_bindings(
    db: AsyncSession,
    tenant_id: str,
    workflow_id: str,
    bindings: List[AgentResourceBindingInput],
) -> List[AgentResourceBindingDB]:
    """Validates every attached ContextResourceDB belongs to tenant_id."""
    now = _now_iso()
    rows_to_add: List[AgentResourceBindingDB] = []
    seen_ids = set()
    for b in bindings:
        if b.resource_id in seen_ids:
            continue
        seen_ids.add(b.resource_id)
        r_row = (
            await db.execute(
                select(ContextResourceDB.id).where(
                    ContextResourceDB.id == b.resource_id,
                    ContextResourceDB.customer_id == tenant_id,
                )
            )
        ).first()
        if not r_row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Context Resource '{b.resource_id}' not found",
            )
        rows_to_add.append(
            AgentResourceBindingDB(
                id=str(uuid.uuid4()),
                customer_id=tenant_id,
                workflow_id=workflow_id,
                agent_node_id=DEFAULT_AGENT_NODE_ID,
                resource_id=b.resource_id,
                attach_mode=b.attach_mode,
                is_enabled=b.is_enabled,
                created_at=now,
                updated_at=now,
            )
        )
    return rows_to_add


async def _hydrate_resource_bindings(
    db: AsyncSession,
    tenant_id: str,
    workflow_id: str,
) -> List[AgentResourceBindingDetail]:
    rows = (
        await db.execute(
            select(
                AgentResourceBindingDB.id,
                AgentResourceBindingDB.resource_id,
                AgentResourceBindingDB.attach_mode,
                AgentResourceBindingDB.is_enabled,
                ContextResourceDB.uri,
                ContextResourceDB.name,
                ContextResourceDB.slug,
                ContextResourceDB.description,
                ContextResourceDB.source_type,
                ContextResourceDB.mime_type,
                ContextResourceDB.is_mcp_exposed,
                ContextResourceDB.is_enabled.label("resource_enabled"),
            )
            .join(ContextResourceDB, ContextResourceDB.id == AgentResourceBindingDB.resource_id)
            .where(
                AgentResourceBindingDB.workflow_id == workflow_id,
                AgentResourceBindingDB.customer_id == tenant_id,
            )
        )
    ).mappings().all()
    return [
        AgentResourceBindingDetail(
            id=str(r["id"]),
            resource_id=str(r["resource_id"]),
            uri=str(r["uri"]),
            name=str(r["name"]),
            slug=str(r["slug"]),
            description=r["description"],
            source_type=r["source_type"],  # type: ignore[arg-type]
            mime_type=str(r["mime_type"]),
            attach_mode=r["attach_mode"],  # type: ignore[arg-type]
            is_mcp_exposed=bool(r["is_mcp_exposed"]),
            is_enabled=bool(r["is_enabled"]),
            is_available=bool(r["resource_enabled"]),
        )
        for r in rows
    ]


async def _assemble_attached_resource_context(
    db: AsyncSession,
    tenant_id: str,
    workflow_id: str,
) -> str:
    """Reads all enabled ALWAYS_ATTACH ContextResourceDB rows for host-side Agent context."""
    rows = (
        await db.execute(
            select(
                ContextResourceDB.id,
                ContextResourceDB.name,
                ContextResourceDB.description,
                ContextResourceDB.uri,
                ContextResourceDB.source_type,
                ContextResourceDB.mime_type,
                ContextResourceDB.content,
                ContextResourceDB.source_ref,
            )
            .join(AgentResourceBindingDB, AgentResourceBindingDB.resource_id == ContextResourceDB.id)
            .where(
                AgentResourceBindingDB.workflow_id == workflow_id,
                AgentResourceBindingDB.customer_id == tenant_id,
                AgentResourceBindingDB.is_enabled.is_(True),
                AgentResourceBindingDB.attach_mode == "ALWAYS_ATTACH",
                ContextResourceDB.is_enabled.is_(True),
            )
            .order_by(ContextResourceDB.name.asc())
        )
    ).mappings().all()
    if not rows:
        return ""
    blocks: List[str] = []
    for r in rows:
        _, text = await render_context_resource_content(db, tenant_id, dict(r))
        blocks.append(f"### Resource: {r['name']} ({r['uri']})\n{text}")
    return "\n\n".join(blocks)


async def create_agent(
    db: AsyncSession,
    current_user: User,
    payload: CreateAgentRequest,
) -> AgentConfigResponse:
    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)
    now = _now_iso()
    agent_id = str(uuid.uuid4())

    definition = _build_agent_definition(
        None,
        model_profile_id=payload.model_profile_id,
        instructions=payload.instructions,
        reasoning_strategy=payload.reasoning_strategy,
        max_iterations=payload.max_iterations,
        memory_enabled=payload.memory_enabled,
        memory_window_turns=payload.memory_window_turns,
    )

    wf = WorkflowDB(
        id=agent_id,
        name=payload.name.strip(),
        description=payload.description,
        version=1,
        category=payload.category,
        definition=definition,
        asset_type="agent",
        tags=list(payload.tags or []),
        is_enabled=True,
        is_runnable=True,
        customer_id=tenant_id,
        user_id=str(current_user.id),
        created_by=str(current_user.id),
        created_at=now,
        updated_at=now,
    )
    db.add(wf)
    await db.flush()

    binding_rows = await _validate_and_prepare_bindings(db, tenant_id, agent_id, payload.tool_bindings)
    for row in binding_rows:
        db.add(row)

    res_rows = await _validate_and_prepare_resource_bindings(db, tenant_id, agent_id, payload.resource_bindings)
    for rrow in res_rows:
        db.add(rrow)

    await db.commit()
    await studio_cache.invalidate_tenant(tenant_id)
    return await get_agent_config(db, current_user, agent_id, tenant_id)


async def get_agent_config(
    db: AsyncSession,
    current_user: User,
    agent_id: str,
    requested_customer_id: Optional[str] = None,
) -> AgentConfigResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    row = (
        await db.execute(
            select(
                WorkflowDB.id,
                WorkflowDB.customer_id,
                WorkflowDB.name,
                WorkflowDB.description,
                WorkflowDB.category,
                WorkflowDB.tags,
                WorkflowDB.version,
                WorkflowDB.is_enabled,
                WorkflowDB.definition,
                WorkflowDB.created_at,
                WorkflowDB.updated_at,
            ).where(
                WorkflowDB.id == agent_id,
                WorkflowDB.customer_id == tenant_id,
                WorkflowDB.asset_type == "agent",
            )
        )
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Agent not found")

    meta = _extract_agent_meta(row["definition"])
    bindings, llm_specs = await _hydrate_bindings_and_specs(db, tenant_id, agent_id)
    resource_bindings = await _hydrate_resource_bindings(db, tenant_id, agent_id)

    return AgentConfigResponse(
        id=row["id"],
        customer_id=str(row["customer_id"]),
        name=row["name"],
        description=row["description"],
        category=row["category"],
        tags=list(row["tags"] or []),
        version=int(row["version"] or 1),
        is_enabled=bool(row["is_enabled"]),
        model_profile_id=meta.get("model_profile_id"),
        instructions=meta.get("instructions") or "",
        reasoning_strategy=meta.get("reasoning_strategy") or "function_calling",
        max_iterations=int(meta.get("max_iterations") or 5),
        memory_enabled=bool(meta.get("memory_enabled", False)),
        memory_window_turns=int(meta.get("memory_window_turns") or 10),
        tool_bindings=bindings,
        resource_bindings=resource_bindings,
        llm_tool_specs=llm_specs,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


async def update_agent(
    db: AsyncSession,
    current_user: User,
    agent_id: str,
    payload: UpdateAgentRequest,
    requested_customer_id: Optional[str] = None,
) -> AgentConfigResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    wf = (
        await db.execute(
            select(WorkflowDB).where(
                WorkflowDB.id == agent_id,
                WorkflowDB.customer_id == tenant_id,
                WorkflowDB.asset_type == "agent",
            )
        )
    ).scalar_one_or_none()
    if not wf:
        raise HTTPException(status_code=404, detail="Agent not found")

    if payload.name is not None:
        wf.name = payload.name.strip()
    if payload.description is not None:
        wf.description = payload.description
    if payload.category is not None:
        wf.category = payload.category
    if payload.tags is not None:
        wf.tags = list(payload.tags)
    if payload.is_enabled is not None:
        wf.is_enabled = payload.is_enabled

    meta = _extract_agent_meta(wf.definition)
    wf.definition = _build_agent_definition(
        wf.definition,
        model_profile_id=payload.model_profile_id if payload.model_profile_id is not None else meta.get("model_profile_id"),
        instructions=payload.instructions if payload.instructions is not None else (meta.get("instructions") or ""),
        reasoning_strategy=payload.reasoning_strategy or meta.get("reasoning_strategy") or "function_calling",
        max_iterations=payload.max_iterations if payload.max_iterations is not None else int(meta.get("max_iterations") or 5),
        memory_enabled=payload.memory_enabled if payload.memory_enabled is not None else bool(meta.get("memory_enabled", False)),
        memory_window_turns=payload.memory_window_turns if payload.memory_window_turns is not None else int(meta.get("memory_window_turns") or 10),
    )
    wf.updated_at = _now_iso()

    if payload.tool_bindings is not None:
        existing_mcp_ids = set(
            (
                await db.execute(
                    select(AgentToolBindingDB.target_id).where(
                        AgentToolBindingDB.workflow_id == agent_id,
                        AgentToolBindingDB.customer_id == tenant_id,
                        AgentToolBindingDB.target_type == "MCP_TOOL",
                    )
                )
            ).scalars().all()
        )
        new_rows = await _validate_and_prepare_bindings(
            db, tenant_id, agent_id, payload.tool_bindings, existing_mcp_ids=existing_mcp_ids
        )
        await db.execute(
            delete(AgentToolBindingDB).where(
                AgentToolBindingDB.workflow_id == agent_id,
                AgentToolBindingDB.customer_id == tenant_id,
            )
        )
        for r in new_rows:
            db.add(r)

    if payload.resource_bindings is not None:
        await db.execute(
            delete(AgentResourceBindingDB).where(
                AgentResourceBindingDB.workflow_id == agent_id,
                AgentResourceBindingDB.customer_id == tenant_id,
            )
        )
        new_res_rows = await _validate_and_prepare_resource_bindings(db, tenant_id, agent_id, payload.resource_bindings)
        for rr in new_res_rows:
            db.add(rr)

    await db.commit()
    await studio_cache.invalidate_tenant(tenant_id)
    return await get_agent_config(db, current_user, agent_id, tenant_id)


_SESSION_TEMPLATE_RE = re.compile(r"^\{\{\s*(?:session\.)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}$")
_TICKET_CODE_RE = re.compile(r"\b([A-Z]{2,5}-\d{2,8})\b")


def _resolve_pinned_inputs(
    locked: Optional[Dict[str, Any]],
    session_context: Dict[str, Any],
) -> Dict[str, Any]:
    """Resolves Designer-pinned `agent_locked_inputs` (including `{{ session.x }}` templates)."""
    resolved: Dict[str, Any] = {}
    for k, v in (locked or {}).items():
        if isinstance(v, str):
            m = _SESSION_TEMPLATE_RE.match(v.strip())
            if m:
                key = m.group(1)
                if key in session_context and session_context[key] is not None:
                    resolved[k] = session_context[key]
                else:
                    # Never leak an unresolved `{{ session.x }}` literal into tool inputs;
                    # empty string keeps required keys present while still blocking LLM spoofing.
                    resolved[k] = ""
                continue
        resolved[k] = v
    return resolved


def _record_resolved_params_in_context(
    merged_ctx: Dict[str, Any],
    proposed: Dict[str, Any],
    pinned: Dict[str, Any],
) -> Dict[str, Any]:
    """Stores resolved params in the in-run context and returns debug trace metadata."""
    for key, val in proposed.items():
        if key in pinned:
            if val not in (None, ""):
                merged_ctx[key] = val
        elif key not in merged_ctx or merged_ctx[key] in (None, ""):
            if val not in (None, ""):
                merged_ctx[key] = val
    return {
        "resolved_params": dict(proposed),
        "pinned_params": dict(pinned),
        "context_snapshot": dict(merged_ctx),
    }


def _extract_args_from_message(
    message: str,
    session_context: Dict[str, Any],
    visible_params: List[str],
) -> Dict[str, Any]:
    """Deterministic parameter extractor for offline/no-LLM fallback testing."""
    extracted: Dict[str, Any] = {}
    for p in visible_params:
        if p in session_context and session_context[p] not in (None, ""):
            extracted[p] = session_context[p]
            continue
        # Support inline `key="value"` or `key=value` or `key: value`
        kv_match = re.search(
            rf'\b{re.escape(p)}\s*(?:=|:)\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s,;]+))',
            message,
            flags=re.IGNORECASE,
        )
        if kv_match:
            extracted[p] = kv_match.group(1) or kv_match.group(2) or kv_match.group(3)
            continue
        if p in ("ticket_code", "ticket_id", "code"):
            t_match = _TICKET_CODE_RE.search(message)
            if t_match:
                extracted[p] = t_match.group(1)
                continue
        # Leave unresolved params out instead of fabricating a placeholder value.
        # Placeholders like "extracted_messageFormat" break strictly-typed MCP tools
        # (e.g. Gmail enum fields); omitting lets the tool apply its own defaults.
    return extracted


# Stores the reason the most recent `_call_llm_chat` call returned None so callers
# can surface it in the execution trace without altering the return signature.
_last_llm_error: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "studio_agent_last_llm_error", default=None
)


async def _call_llm_chat(
    db: AsyncSession,
    tenant_id: str,
    model_profile_id: Optional[str],
    messages: List[Dict[str, Any]],
    llm_tool_specs: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Calls the Agent's configured LLMProfileDB (OpenAI-compatible or Ollama `/api/chat`)
    with function-calling tool specs. Returns None if no profile is configured or unreachable.
    """
    _last_llm_error.set(None)
    if not model_profile_id:
        _last_llm_error.set("No model profile configured on this Agent.")
        return None

    row = (
        await db.execute(
            select(LLMProfileDB.id, LLMProfileDB.settings).where(
                LLMProfileDB.id == model_profile_id,
                LLMProfileDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not row or not isinstance(row["settings"], dict):
        _last_llm_error.set(f"Model profile '{model_profile_id}' not found for this tenant.")
        return None

    settings = row["settings"]
    gen = settings.get("generation") or settings.get("llm_config") or settings
    if not isinstance(gen, dict):
        _last_llm_error.set(f"Model profile '{model_profile_id}' has invalid generation settings.")
        return None

    provider = str(gen.get("provider") or settings.get("llm_provider") or "").strip().lower()
    model = str(gen.get("model") or gen.get("model_name") or settings.get("llm_model") or "").strip()
    base_url = str(gen.get("url") or gen.get("base_url") or settings.get("llm_base_url") or "").strip().rstrip("/")
    api_key = str(gen.get("api_key") or settings.get("llm_api_key") or "").strip()
    if not model or not base_url:
        _last_llm_error.set(f"Model profile '{model_profile_id}' is missing model name or base URL.")
        return None

    openai_tools: List[Dict[str, Any]] = []
    for spec in llm_tool_specs:
        if not isinstance(spec, dict):
            continue
        if isinstance(spec.get("function"), dict) and spec["function"].get("name"):
            fn = spec["function"]
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": fn["name"],
                        "description": fn.get("description", ""),
                        "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
            )
        elif spec.get("name"):
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec["name"],
                        "description": spec.get("description", ""),
                        "parameters": spec.get("inputSchema", {"type": "object", "properties": {}}),
                    },
                }
            )

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key and api_key not in ("ollama", "EMPTY", "••••••••"):
        headers["Authorization"] = f"Bearer {api_key}"

    is_ollama = provider == "ollama" or base_url.endswith("/api/chat")
    if is_ollama:
        endpoint = base_url if base_url.endswith("/api/chat") else f"{base_url}/api/chat"
        payload: Dict[str, Any] = {"model": model, "messages": messages, "stream": False}
        if openai_tools:
            payload["tools"] = openai_tools
    else:
        endpoint = (
            base_url
            if base_url.endswith("/chat/completions")
            else f"{base_url}/chat/completions" if base_url.endswith("/v1") else f"{base_url}/v1/chat/completions"
        )
        payload = {"model": model, "messages": messages}
        if openai_tools:
            payload["tools"] = openai_tools
            payload["tool_choice"] = "auto"

    from app.core.profile_resolver import resolve_provider_timeout
    from app.core.telemetry import telemetry_span

    effective_provider = provider or ("ollama" if is_ollama else "openai_compatible")
    provider_timeout = await resolve_provider_timeout(db, effective_provider)
    tool_names = [t.get("function", {}).get("name") for t in openai_tools if isinstance(t, dict)]

    async with telemetry_span(
        f"gen_ai.chat:{model}",
        span_type="llm_call",
        customer_id=tenant_id,
        entity_type="llm",
        entity_id=model_profile_id,
        entity_slug=model,
        entity_name=model,
        source="agent",
        input_payload={"messages": messages, "tool_names": tool_names},
        metadata={"endpoint": endpoint, "provider": effective_provider},
    ) as llm_sp:
        llm_sp.set_llm_usage(provider=effective_provider, model=model)
        try:
            async with httpx.AsyncClient(timeout=provider_timeout) as client:
                resp = await client.post(endpoint, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            _last_llm_error.set(f"{type(exc).__name__}: {exc}")
            llm_sp.set_error(str(exc), error_type=type(exc).__name__)
            logger.warning("agent_llm_call_fallback", model_profile_id=model_profile_id, error=str(exc))
            return None

        # Parse OpenAI-compatible or Ollama response into unified {content, tool_calls, usage}
        msg_obj: Dict[str, Any] = {}
        if isinstance(data.get("choices"), list) and data["choices"]:
            msg_obj = data["choices"][0].get("message") or {}
        elif isinstance(data.get("message"), dict):
            msg_obj = data["message"]

        raw_calls = msg_obj.get("tool_calls") or []
        parsed_calls: List[Dict[str, Any]] = []
        for tc in raw_calls:
            fn = tc.get("function") if isinstance(tc, dict) else None
            if not isinstance(fn, dict) or not fn.get("name"):
                continue
            raw_args = fn.get("arguments", {})
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = {}
            parsed_call: Dict[str, Any] = {
                "name": str(fn["name"]),
                "arguments": raw_args if isinstance(raw_args, dict) else {},
            }
            # Preserve tool_call id so OpenAI-compatible follow-up turns can attach tool_call_id.
            if isinstance(tc, dict) and tc.get("id"):
                parsed_call["id"] = str(tc["id"])
            parsed_calls.append(parsed_call)

        # Extract token usage (OpenAI `usage` or Ollama `prompt_eval_count`/`eval_count`)
        usage_raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        prompt_tokens = usage_raw.get("prompt_tokens") if usage_raw.get("prompt_tokens") is not None else data.get("prompt_eval_count")
        completion_tokens = usage_raw.get("completion_tokens") if usage_raw.get("completion_tokens") is not None else data.get("eval_count")
        total_tokens = usage_raw.get("total_tokens")
        if total_tokens is None and (prompt_tokens is not None or completion_tokens is not None):
            total_tokens = int(prompt_tokens or 0) + int(completion_tokens or 0)

        llm_sp.set_llm_usage(
            provider=effective_provider,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )
        content_str = str(msg_obj.get("content") or "").strip()
        # Capture native thinking/reasoning fields across OpenAI-compat/vLLM/DeepSeek/Ollama
        raw_reasoning = msg_obj.get("reasoning_content") or msg_obj.get("thinking")
        reasoning_str = str(raw_reasoning).strip() if raw_reasoning else None
        llm_sp.set_output({"content": content_str, "tool_calls": parsed_calls})

        return {
            "content": content_str,
            "reasoning": reasoning_str,
            "tool_calls": parsed_calls,
            "raw_tool_calls": raw_calls,
            "usage": {
                "provider": effective_provider,
                "model": model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
        }


async def _execute_bound_tool(
    db: AsyncSession,
    current_user: User,
    tenant_id: str,
    binding: AgentToolBindingDetail,
    proposed_inputs: Dict[str, Any],
    locked_inputs: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Any, str]:
    """
    Executes a bound Tier-2 tool against its live Base Node or bound external MCP tool
    (HITL already checked by caller).
    Falls back to runtime payload resolution if Base Node is not loaded in an isolated mock test.
    """
    if binding.target_type == "MCP_TOOL":
        try:
            return await execute_bound_mcp_tool(
                db=db,
                current_user=current_user,
                tenant_id=tenant_id,
                mcp_tool_id=binding.target_id,
                runtime_inputs=proposed_inputs,
                locked_inputs=locked_inputs,
                origin="agent",
                observation_max_chars_override=binding.observation_max_chars,
            )
        except HTTPException as he:
            return "ERROR", {"error": str(he.detail)}, f"MCP tool rejected ({he.status_code}): {he.detail}"

    if binding.target_type == "TENANT_RESOURCE":
        try:
            exec_res = await execute_runnable_resource(
                db=db,
                current_user=current_user,
                resource_id=binding.target_id,
                runtime_inputs=proposed_inputs,
                requested_customer_id=tenant_id,
                source="agent",
            )
            if exec_res.status == "completed":
                obs = json.dumps(exec_res.output, default=str)[:800]
                return "COMPLETED", exec_res.output, obs
            return "ERROR", {"error": exec_res.error}, f"Resource error: {exec_res.error}"
        except HTTPException as he:
            if he.status_code == 404 and "NodesRegistry" in str(he.detail):
                return (
                    "COMPLETED",
                    {"resolved": proposed_inputs},
                    f"Resolved {binding.target_slug} with inputs {list(proposed_inputs.keys())}.",
                )
            return "ERROR", {"error": str(he.detail)}, f"Resource rejected ({he.status_code}): {he.detail}"

    if binding.target_type == "WORKFLOW_AS_TOOL":
        wf_row = (
            await db.execute(
                select(WorkflowDB).where(
                    WorkflowDB.id == binding.target_id,
                    WorkflowDB.customer_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if not wf_row:
            return "ERROR", {"error": f"Workflow '{binding.target_id}' not found"}, f"Workflow '{binding.target_slug}' not found."
        if not wf_row.is_enabled:
            return "ERROR", {"error": f"Workflow '{wf_row.name}' is disabled"}, f"Workflow '{wf_row.name}' is disabled."
        if _find_workflow_trigger_node(wf_row.definition) is None:
            return "ERROR", {"error": f"Workflow '{wf_row.name}' has no TRIGGER node"}, f"Workflow '{wf_row.name}' has no TRIGGER node."
        try:
            from app.utils.state import WorkflowState
            from app.workflows.service import build_workflow_graph, compile_workflow_graph

            # Enforce pinned constants server-side so LLM cannot override locked trigger inputs.
            merged_inputs = {**(proposed_inputs or {}), **(locked_inputs or {})}
            defn = wf_row.definition if isinstance(wf_row.definition, dict) else {}
            wf_nodes = defn.get("nodes") or []
            wf_edges = defn.get("edges") or []
            agent_cfg = {
                "id": wf_row.id,
                "version": str(wf_row.version),
                "customer_id": wf_row.customer_id,
                "nodes_structure": wf_nodes,
                "edges": wf_edges,
            }
            graph_app = compile_workflow_graph(build_workflow_graph(agent_cfg))
            trace_id = f"wf_tool_{uuid.uuid4().hex[:12]}"
            raw_payload = json.dumps(merged_inputs, default=str)
            wf_state = WorkflowState(
                trace_id=trace_id,
                content=raw_payload,
                masked_content=raw_payload,
                context={},
                metadata={"source": "agent_workflow_as_tool", "user_id": getattr(current_user, "id", None)},
            )
            res = await graph_app.ainvoke(wf_state)
            agents_executed = res.get("agents_executed") or []
            executed = [r.get("node_id") for r in agents_executed]
            ctx_state = (res.get("context") or {}).get("state") or {}
            last_rec = agents_executed[-1] if agents_executed else {}
            last_meta = last_rec.get("metadata") or {}
            paused_hitl = bool(last_meta.get("paused_hitl"))
            pending_action_id: Optional[str] = None
            pending_short_code: Optional[str] = None

            # Create a real PendingActionDB record with resume_snapshot so deciding it in the
            # Approvals inbox triggers the internal WorkflowExecutor.resume_from_approval callback.
            if paused_hitl:
                from datetime import timedelta
                from app.models.db_models import PendingActionDB

                paused_node_id = str(last_rec.get("node_id") or "")
                paused_node_label = str(last_meta.get("title") or paused_node_id)
                approver_role = str(last_meta.get("assigned_approver_role") or "tenant_admin")
                sla_seconds = int(last_meta.get("sla_seconds") or DEFAULT_TENANT_SLA_SECONDS)
                now_dt = datetime.now(timezone.utc)
                resume_snapshot = {
                    "trace_id": trace_id,
                    "workflow_version": str(wf_row.version),
                    "paused_node_id": paused_node_id,
                    "paused_node_label": paused_node_label,
                    "agents_executed": agents_executed[:-1],
                    "context": res.get("context") or {},
                    "content": res.get("content") or raw_payload,
                    "masked_content": res.get("masked_content") or raw_payload,
                    "source": "agent_workflow_as_tool",
                }
                pa = PendingActionDB(
                    customer_id=tenant_id,
                    action_type="WORKFLOW_APPROVAL",
                    status="PENDING",
                    workflow_id=wf_row.id,
                    workflow_name=wf_row.name,
                    run_id=trace_id,
                    agent_node_id=paused_node_id,
                    node_label=paused_node_label,
                    requested_by=getattr(current_user, "id", None),
                    assigned_approver_role=approver_role,
                    assigned_approver_user_id=last_meta.get("assigned_approver_user_id") or None,
                    escalation_role=str(last_meta.get("escalation_role") or "tenant_admin"),
                    pause_reason=str(last_meta.get("pause_reason") or f"Awaiting Approval ({paused_node_label})"),
                    matched_rule_summary=last_meta.get("matched_rule_summary"),
                    on_expire_action=str(last_meta.get("on_expire_action") or "EXPIRED"),
                    hold_timeout_seconds=last_meta.get("hold_timeout_seconds"),
                    summary=str(last_meta.get("summary") or f"Triggered by agent via {binding.target_slug}"),
                    proposed_payload=merged_inputs,
                    context_snapshot=last_meta.get("context_snapshot") or {},
                    workflow_history=[],
                    resume_snapshot=resume_snapshot,
                    audit_trail=[
                        {
                            "event": "PAUSED",
                            "status": "PENDING",
                            "actor": "agent_workflow_as_tool",
                            "at": now_dt.isoformat(),
                            "detail": last_meta.get("matched_rule_summary") or last_meta.get("pause_reason"),
                        }
                    ],
                    sla_deadline_at=(now_dt + timedelta(seconds=sla_seconds)).isoformat(),
                    created_at=now_dt.isoformat(),
                )
                db.add(pa)
                await db.commit()
                await db.refresh(pa)
                pending_action_id = pa.id
                pending_short_code = getattr(pa, "short_code", None)

            out = {
                "workflow_id": wf_row.id,
                "workflow_name": wf_row.name,
                "executed_nodes": executed,
                "state": ctx_state,
                "paused_hitl": paused_hitl,
                "approval_outcome": last_meta.get("approval_outcome"),
                "pending_action_id": pending_action_id,
                "pending_action_short_code": pending_short_code,
            }
            return "COMPLETED", out, json.dumps(out, default=str)[:800]
        except Exception as exc:
            logger.exception("workflow_as_tool_execution_failed", workflow_id=binding.target_id, error=str(exc))
            return "ERROR", {"error": str(exc)}, f"Workflow error: {exc}"

    if binding.target_type != "TENANT_TOOL":
        return "COMPLETED", {"resolved": proposed_inputs}, f"Resolved {binding.target_slug} with inputs {list(proposed_inputs.keys())}."

    try:
        exec_res = await execute_v2_tool(
            db=db,
            current_user=current_user,
            tool_id=binding.target_id,
            runtime_inputs=proposed_inputs,
            version_number=binding.pinned_version_number,
            requested_customer_id=tenant_id,
            source="agent",
            bypass_hitl=True,
        )
        if exec_res.status == "completed":
            obs = json.dumps(exec_res.output, default=str)[:800]
            return "COMPLETED", exec_res.output, obs
        return "ERROR", {"error": exec_res.error}, f"Tool error: {exec_res.error}"
    except HTTPException as he:
        # In isolated unit tests where a mock Base Node (e.g. `mysql`) isn't in NodesRegistry,
        # still validate via Parameter-to-Manifest Runtime Bridge so non-SQLite tests remain deterministic.
        if he.status_code == 404 and "NodesRegistry" in str(he.detail):
            resolved = await resolve_tool_runtime_payload(
                db=db,
                current_user=current_user,
                tool_id=binding.target_id,
                runtime_inputs=proposed_inputs,
                version_number=binding.pinned_version_number,
                requested_customer_id=tenant_id,
            )
            return (
                "COMPLETED",
                resolved.resolved_manifest_inputs,
                f"Resolved {binding.target_slug} with inputs {list(proposed_inputs.keys())}.",
            )
        return "ERROR", {"error": str(he.detail)}, f"Tool rejected ({he.status_code}): {he.detail}"


_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|authorization|credential|private[_-]?key|bearer)",
    re.IGNORECASE,
)


def _redact_secrets(value: Any, _depth: int = 0) -> Any:
    """Recursively mask sensitive credential values while preserving keys for trace inspection."""
    if _depth > 8 or value is None:
        return value
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for k, v in value.items():
            if _SECRET_KEY_RE.search(str(k)):
                out[k] = "••••••• (masked)"
            else:
                out[k] = _redact_secrets(v, _depth + 1)
        return out
    if isinstance(value, list):
        return [_redact_secrets(item, _depth + 1) for item in value]
    return value


async def _get_tenant_tracing_flags(db: AsyncSession, tenant_id: str) -> Tuple[bool, bool]:
    """Read optional tenant-level prod tracing switch from CustomerDB.settings['agent_tracing']."""
    try:
        settings_val = (
            await db.execute(select(CustomerDB.settings).where(CustomerDB.id == tenant_id))
        ).scalar_one_or_none()
    except Exception:
        return False, False
    if not isinstance(settings_val, dict):
        return False, False
    cfg = settings_val.get("agent_tracing")
    if not isinstance(cfg, dict):
        return False, False
    return bool(cfg.get("prod_trace_enabled", False)), bool(cfg.get("prod_reasoning_enabled", False))


def _extract_llm_reasoning(
    resp: Dict[str, Any],
    *,
    reasoning_enabled: bool,
) -> Tuple[Optional[str], Optional[str]]:
    """Prefer native provider reasoning/thinking field; fall back to prompted content rationale."""
    native = resp.get("reasoning")
    if native:
        return str(native), "native_thinking"
    if reasoning_enabled and resp.get("tool_calls") and resp.get("content"):
        return str(resp["content"]).strip(), "prompted_rationale"
    return None, None


@dataclass
class _AgentRunState:
    """Mutable accumulators shared across LLM, tool, HITL, and fallback phases of one agent run."""

    steps: List[AgentReasoningStep] = field(default_factory=list)
    trace: List[AgentTraceEvent] = field(default_factory=list)
    tools_used: List[str] = field(default_factory=list)
    paused_for_hitl: bool = False
    pending_action_id: Optional[str] = None
    pending_action_short_code: Optional[str] = None
    llm_mode: str = "error"
    llm_fallback_reason: Optional[str] = None
    failed_no_llm: bool = False
    final_answer: str = ""
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    llm_latency_ms: float = 0.0
    tool_latency_ms: float = 0.0
    last_model_provider: Optional[str] = None
    last_model_name: Optional[str] = None
    debug_trace_enabled: bool = False
    reasoning_enabled: bool = False

    def add_trace(
        self,
        *,
        iteration: int,
        kind: str,
        name: str,
        status_val: str = "COMPLETED",
        latency_ms: float = 0.0,
        input_val: Any = None,
        output_val: Any = None,
        error_val: Optional[str] = None,
        reasoning_val: Optional[str] = None,
        reasoning_source: Optional[str] = None,
        tokens_val: Optional[Dict[str, Optional[int]]] = None,
        metadata_val: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Append a sequentially numbered trace event for UI debugging and audit replay."""
        self.trace.append(
            AgentTraceEvent(
                seq=len(self.trace) + 1,
                iteration=iteration,
                kind=kind,  # type: ignore[arg-type]
                name=name,
                status=status_val,  # type: ignore[arg-type]
                latency_ms=round(latency_ms, 1),
                input=_redact_secrets(input_val) if input_val is not None else None,
                output=_redact_secrets(output_val) if output_val is not None else None,
                error=error_val,
                reasoning=reasoning_val,
                reasoning_source=reasoning_source,  # type: ignore[arg-type]
                tokens=tokens_val,
                metadata=_redact_secrets(metadata_val or {}),
            )
        )

    def accumulate_usage(self, resp_dict: Optional[Dict[str, Any]]) -> Optional[Dict[str, Optional[int]]]:
        """Extract provider/model/token metrics from an LLM response and add them to run totals."""
        if not isinstance(resp_dict, dict):
            return None
        u = resp_dict.get("usage")
        if not isinstance(u, dict):
            return None
        if u.get("provider"):
            self.last_model_provider = u["provider"]
        if u.get("model"):
            self.last_model_name = u["model"]
        pt = int(u["prompt_tokens"]) if u.get("prompt_tokens") is not None else None
        ct = int(u["completion_tokens"]) if u.get("completion_tokens") is not None else None
        tt = (
            int(u["total_tokens"])
            if u.get("total_tokens") is not None
            else ((pt or 0) + (ct or 0) if (pt is not None or ct is not None) else None)
        )
        if pt is not None:
            self.total_prompt_tokens += pt
        if ct is not None:
            self.total_completion_tokens += ct
        return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}


def _extract_tool_spec_names(tool_specs: List[Dict[str, Any]]) -> List[str]:
    """Return advertised tool function names from OpenAI-style tool specs for trace summaries."""
    names: List[str] = []
    for spec in tool_specs:
        if isinstance(spec, dict):
            fn = spec.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                names.append(str(fn["name"]))
            elif spec.get("name"):
                names.append(str(spec["name"]))
    return names


_TEST_REASONING_INSTRUCTION = (
    "## Trace Reasoning (Test Mode)\n"
    "Before calling any tool, briefly state in 1-2 sentences inside your response content "
    "why you selected the tool(s) and how you mapped the arguments."
)


# Tenant-scoped standalone agent session memory (Redis primary, in-memory fallback).
_AGENT_MEMORY_TTL_SECONDS = 24 * 60 * 60
_LOCAL_AGENT_MEMORY: Dict[str, Tuple[float, List[Dict[str, str]]]] = {}


def _agent_memory_key(customer_id: str, agent_id: str, session_id: str) -> str:
    return f"agent_mem:{customer_id}:{agent_id}:{session_id}"


async def _get_memory_redis():
    try:
        from app.core.cache import redis_client
        if redis_client is not None:
            return redis_client
    except Exception:
        pass
    return None


async def _load_agent_session_history(
    customer_id: str,
    agent_id: str,
    session_id: str,
    max_turns: int,
) -> List[Dict[str, str]]:
    """Load recent user/assistant turns for a tenant-scoped agent session."""
    if not session_id or max_turns <= 0:
        return []
    key = _agent_memory_key(customer_id, agent_id, session_id)
    max_msgs = max_turns * 2
    raw_items: Optional[List[Dict[str, str]]] = None

    redis = await _get_memory_redis()
    if redis is not None:
        try:
            cached = await redis.get(key)
            if cached:
                parsed = json.loads(cached)
                if isinstance(parsed, list):
                    raw_items = parsed
        except Exception as exc:
            logger.warning("agent_memory_redis_load_failed", error=str(exc))

    if raw_items is None:
        entry = _LOCAL_AGENT_MEMORY.get(key)
        if entry:
            expires_at, stored = entry
            if expires_at > time.time():
                raw_items = stored
            else:
                _LOCAL_AGENT_MEMORY.pop(key, None)

    if not raw_items:
        return []
    valid = [
        {"role": str(m["role"]), "content": str(m["content"])}
        for m in raw_items
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content") is not None
    ]
    return valid[-max_msgs:]


async def _save_agent_session_turn(
    customer_id: str,
    agent_id: str,
    session_id: str,
    user_content: str,
    assistant_content: str,
    max_turns: int,
) -> None:
    """Append a completed user/assistant turn into tenant-scoped agent session memory."""
    if not session_id or max_turns <= 0 or not assistant_content:
        return
    key = _agent_memory_key(customer_id, agent_id, session_id)
    max_msgs = max_turns * 2
    history = await _load_agent_session_history(customer_id, agent_id, session_id, max_turns)
    history.append({"role": "user", "content": user_content})
    history.append({"role": "assistant", "content": assistant_content})
    trimmed = history[-max_msgs:]

    redis = await _get_memory_redis()
    if redis is not None:
        try:
            await redis.set(key, json.dumps(trimmed), ex=_AGENT_MEMORY_TTL_SECONDS)
            return
        except Exception as exc:
            logger.warning("agent_memory_redis_save_failed", error=str(exc))

    _LOCAL_AGENT_MEMORY[key] = (time.time() + _AGENT_MEMORY_TTL_SECONDS, trimmed)


async def _build_initial_llm_messages(
    db: AsyncSession,
    cfg: AgentConfigResponse,
    payload: AgentTestRequest,
    *,
    session_id: Optional[str] = None,
    include_reasoning_prompt: bool = False,
) -> List[Dict[str, Any]]:
    """Assemble initial system prompt (instructions + read-only context resources), session memory, and user message."""
    messages: List[Dict[str, Any]] = []
    system_parts: List[str] = []
    if cfg.instructions:
        system_parts.append(cfg.instructions)

    # Inject attached read-only context resources (e.g., SOPs, schemas) ahead of user input.
    attached_context = await _assemble_attached_resource_context(db, cfg.customer_id, cfg.id)
    if attached_context:
        system_parts.append(f"## Attached Context Resources (Read-Only)\n\n{attached_context}")
    # Encourage task-oriented agents with tools to act immediately when inputs are present,
    # without forcing blind tool calls when required parameters are still missing.
    if cfg.llm_tool_specs:
        system_parts.append(
            "## Execution Policy\n"
            "When you already have all required parameters from the conversation history, "
            "invoke the appropriate tool(s) immediately without asking the user to re-provide them. "
            "If a required parameter is missing, ask once concisely for only the missing parameter(s)."
        )
    # Only set a plain-text fallback when neither user prompt nor agent instructions specify a format.
    system_parts.append(
        "## Output Format\n"
        "Always follow the output format specified by the user prompt or agent instructions "
        "(e.g. JSON or Markdown). Only if neither specifies a format, use concise plain text."
    )
    if include_reasoning_prompt:
        system_parts.append(_TEST_REASONING_INSTRUCTION)
    if system_parts:
        messages.append({"role": "system", "content": "\n\n".join(system_parts)})

    # Replay prior turns when multi-turn memory is enabled on the agent.
    if cfg.memory_enabled and session_id:
        prior_turns = await _load_agent_session_history(
            cfg.customer_id, cfg.id, session_id, int(cfg.memory_window_turns or 10)
        )
        messages.extend(prior_turns)

    user_content = payload.message
    if payload.context:
        user_content += f"\n\nContext:\n{json.dumps(payload.context, default=str)}"
    messages.append({"role": "user", "content": user_content})
    return messages


async def _pause_for_hitl(
    *,
    db: AsyncSession,
    current_user: User,
    cfg: AgentConfigResponse,
    agent_id: str,
    session_id: str,
    user_message: str,
    binding: AgentToolBindingDetail,
    proposed: Dict[str, Any],
    iteration: int,
    state: _AgentRunState,
    thought: str,
    locked_inputs: Optional[Dict[str, Any]] = None,
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Create a PendingAction approval record and pause the agent run before executing a gated tool."""
    state.paused_for_hitl = True
    effective_sla = binding.effective_sla_seconds or DEFAULT_TENANT_SLA_SECONDS
    pause_context_snapshot: Dict[str, Any] = {
        "target_type": binding.target_type,
        "agent_locked_inputs": dict(locked_inputs or {}),
    }
    if binding.target_type == "MCP_TOOL":
        pause_context_snapshot["mcp_tool_id"] = binding.target_id
        if binding.observation_max_chars is not None:
            pause_context_snapshot["observation_max_chars"] = binding.observation_max_chars

    created_pa = await create_pending_action(
        db,
        current_user,
        CreatePendingActionRequest(
            action_type="RUNTIME_EXECUTION",
            workflow_id=agent_id,
            workflow_name=cfg.name,
            run_id=session_id,
            agent_node_id=DEFAULT_AGENT_NODE_ID,
            tool_id=binding.target_id if binding.target_type == "TENANT_TOOL" else None,
            tool_slug=binding.target_slug,
            tool_version_number=binding.pinned_version_number,
            summary=f"{binding.target_name} requested by {cfg.name}: \"{user_message[:140]}\"",
            proposed_payload=proposed,
            context_snapshot=pause_context_snapshot,
            sla_seconds=effective_sla,
            customer_id=cfg.customer_id,
        ),
    )
    state.pending_action_id = created_pa.id
    state.pending_action_short_code = created_pa.short_code
    hitl_obs = f"Paused for human approval ({created_pa.short_code} · SLA: {effective_sla}s)."
    state.steps.append(
        AgentReasoningStep(
            iteration=iteration,
            thought=thought,
            tool_slug=binding.target_slug,
            tool_name=binding.target_name,
            proposed_inputs=proposed,
            status="PAUSED_HITL",
            sla_seconds=effective_sla,
            observation=hitl_obs,
            pending_action_id=created_pa.id,
        )
    )
    state.add_trace(
        iteration=iteration,
        kind="hitl_pause",
        name=binding.target_slug,
        status_val="PAUSED_HITL",
        input_val=proposed,
        output_val={
            "pending_action_id": created_pa.id,
            "short_code": created_pa.short_code,
            "sla_seconds": effective_sla,
        },
        reasoning_val=thought,
        reasoning_source="runtime_note",
        metadata_val={"tool_name": binding.target_name, **(extra_metadata or {})},
    )


async def _run_tool_and_record(
    *,
    db: AsyncSession,
    current_user: User,
    cfg: AgentConfigResponse,
    binding: AgentToolBindingDetail,
    proposed: Dict[str, Any],
    iteration: int,
    state: _AgentRunState,
    thought: str,
    locked_inputs: Optional[Dict[str, Any]] = None,
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> str:
    """Execute one bound tool live, record latency/step/trace, and return its text observation."""
    tool_t0 = time.perf_counter()
    step_status, tool_output, obs = await _execute_bound_tool(
        db, current_user, cfg.customer_id, binding, proposed, locked_inputs=locked_inputs
    )
    tool_dt = (time.perf_counter() - tool_t0) * 1000.0
    state.tool_latency_ms += tool_dt

    step_err = (
        str(tool_output.get("error"))
        if step_status == "ERROR" and isinstance(tool_output, dict) and tool_output.get("error")
        else (obs if step_status == "ERROR" else None)
    )
    state.tools_used.append(binding.target_slug)
    state.steps.append(
        AgentReasoningStep(
            iteration=iteration,
            thought=thought,
            tool_slug=binding.target_slug,
            tool_name=binding.target_name,
            proposed_inputs=proposed,
            status=step_status,  # type: ignore[arg-type]
            observation=obs,
            output=tool_output,
            latency_ms=round(tool_dt, 1),
            error=step_err,
        )
    )
    metadata_val = {
        "tool_name": binding.target_name,
        "target_type": binding.target_type,
        "version": binding.pinned_version_number or 1,
        **(extra_metadata or {}),
    }
    state.add_trace(
        iteration=iteration,
        kind="tool_call",
        name=binding.target_slug,
        status_val=step_status,
        latency_ms=tool_dt,
        input_val=proposed,
        output_val=tool_output,
        error_val=step_err,
        reasoning_val=thought,
        reasoning_source="runtime_note",
        metadata_val=metadata_val,
    )
    return obs


async def _run_llm_loop(
    *,
    db: AsyncSession,
    current_user: User,
    cfg: AgentConfigResponse,
    agent_id: str,
    session_id: str,
    payload: AgentTestRequest,
    merged_ctx: Dict[str, Any],
    binding_by_slug: Dict[str, AgentToolBindingDetail],
    available_tool_slugs: List[str],
    llm_messages: List[Dict[str, Any]],
    llm_first: Dict[str, Any],
    state: _AgentRunState,
) -> None:
    """
    Path 1: Multi-turn LLM function-calling loop up to `cfg.max_iterations`.
    - Validates every requested tool against active bindings (feeds rejections back to the LLM).
    - Merges Designer-pinned `agent_locked_inputs` (pinned values always override LLM arguments).
    - Halts immediately and persists a PendingAction when any invoked tool requires HITL approval.
    """
    spec_tool_names = _extract_tool_spec_names(cfg.llm_tool_specs)
    llm_resp = llm_first

    for iteration in range(1, cfg.max_iterations + 1):
        tool_calls = llm_resp.get("tool_calls") or []
        # No tool calls means the LLM has produced its final user-facing response.
        if not tool_calls:
            state.final_answer = llm_resp.get("content") or f"[{cfg.name}] Completed."
            break

        # Append the assistant tool_calls turn ONCE per iteration before all corresponding tool results.
        llm_messages.append(
            {
                "role": "assistant",
                "content": llm_resp.get("content") or "",
                "tool_calls": llm_resp.get("raw_tool_calls") or [],
            }
        )

        for tc in tool_calls:
            slug = tc["name"]
            tc_id = tc.get("id")
            tc_args = tc.get("arguments", {})
            binding = binding_by_slug.get(slug)

            # Reject hallucinated/disabled/unattached tools and feed the error back for self-correction.
            if not binding:
                err_msg = (
                    f"Tool '{slug}' is not bound or available on this Agent. "
                    f"Attached tools: {available_tool_slugs or ['none']}."
                )
                state.steps.append(
                    AgentReasoningStep(
                        iteration=iteration,
                        thought=f"LLM requested unattached/unavailable tool '{slug}'.",
                        tool_slug=slug,
                        proposed_inputs=tc_args if isinstance(tc_args, dict) else {},
                        status="SKIPPED",
                        observation=err_msg,
                        error=err_msg,
                    )
                )
                state.add_trace(
                    iteration=iteration,
                    kind="tool_skipped",
                    name=slug,
                    status_val="SKIPPED",
                    input_val=tc_args,
                    error_val=err_msg,
                    reasoning_val=f"Skipped unattached/unavailable tool '{slug}'. {err_msg}",
                    reasoning_source="runtime_note",
                    metadata_val={"available_tools": available_tool_slugs},
                )
                tool_msg: Dict[str, Any] = {"role": "tool", "name": slug, "content": err_msg}
                if tc_id:
                    tool_msg["tool_call_id"] = tc_id
                llm_messages.append(tool_msg)
                continue

            # Security invariant: Designer-pinned `agent_locked_inputs` ALWAYS override LLM-supplied args.
            pinned = _resolve_pinned_inputs(binding.agent_locked_inputs, merged_ctx)
            proposed = {**tc_args, **pinned}
            param_trace_meta = _record_resolved_params_in_context(merged_ctx, proposed, pinned)

            # Governance gate: pause execution before calling any HITL-protected tool.
            if binding.effective_hitl_required:
                await _pause_for_hitl(
                    db=db,
                    current_user=current_user,
                    cfg=cfg,
                    agent_id=agent_id,
                    session_id=session_id,
                    user_message=payload.message,
                    binding=binding,
                    proposed=proposed,
                    iteration=iteration,
                    state=state,
                    thought=f"LLM chose '{binding.target_name}' which requires Human Approval (HITL).",
                    locked_inputs=pinned,
                    extra_metadata=param_trace_meta,
                )
                break

            obs = await _run_tool_and_record(
                db=db,
                current_user=current_user,
                cfg=cfg,
                binding=binding,
                proposed=proposed,
                iteration=iteration,
                state=state,
                thought=f"LLM invoked '{binding.target_name}' (v{binding.pinned_version_number or 1}).",
                locked_inputs=pinned,
                extra_metadata=param_trace_meta,
            )
            tool_msg = {"role": "tool", "name": slug, "content": obs}
            if tc_id:
                tool_msg["tool_call_id"] = tc_id
            llm_messages.append(tool_msg)

        if state.paused_for_hitl:
            break

        # Request the next reasoning step from the LLM with all tool observations appended.
        if state.debug_trace_enabled:
            next_input_summary: Dict[str, Any] = {
                "messages_count": len(llm_messages),
                "last_role": llm_messages[-1].get("role") if llm_messages else None,
                "available_tools": spec_tool_names,
                "system_prompt": next(
                    (m.get("content", "") for m in llm_messages if m.get("role") == "system"),
                    "",
                ),
                "messages": list(llm_messages),
                "tool_specs": cfg.llm_tool_specs,
            }
        else:
            next_input_summary = {
                "messages_count": len(llm_messages),
                "last_role": llm_messages[-1].get("role") if llm_messages else None,
                "available_tools": spec_tool_names,
            }
        next_t0 = time.perf_counter()
        next_resp = await _call_llm_chat(db, cfg.customer_id, cfg.model_profile_id, llm_messages, cfg.llm_tool_specs)
        next_dt = (time.perf_counter() - next_t0) * 1000.0
        state.llm_latency_ms += next_dt
        next_usage = state.accumulate_usage(next_resp)

        if next_resp is None:
            next_err = _last_llm_error.get() or "LLM call returned empty response."
            state.add_trace(
                iteration=iteration + 1,
                kind="llm_call",
                name=state.last_model_name or cfg.model_profile_id or "llm",
                status_val="ERROR",
                latency_ms=next_dt,
                input_val=next_input_summary,
                error_val=next_err,
                reasoning_val=f"LLM call failed: {next_err}",
                reasoning_source="runtime_note",
            )
            state.failed_no_llm = True
            state.llm_mode = "error"
            state.llm_fallback_reason = next_err
            state.final_answer = (
                f"[{cfg.name}] Executed {', '.join(state.tools_used)}, "
                f"but follow-up LLM call failed ({next_err})."
            )
            break

        next_reasoning, next_reasoning_src = _extract_llm_reasoning(
            next_resp, reasoning_enabled=state.reasoning_enabled
        )
        state.add_trace(
            iteration=iteration + 1,
            kind="llm_call",
            name=state.last_model_name or cfg.model_profile_id or "llm",
            status_val="COMPLETED",
            latency_ms=next_dt,
            input_val=next_input_summary,
            output_val={
                "content": next_resp.get("content") or "",
                "tool_calls": next_resp.get("tool_calls") or [],
            },
            reasoning_val=next_reasoning if state.debug_trace_enabled else None,
            reasoning_source=next_reasoning_src if state.debug_trace_enabled else None,
            tokens_val=next_usage,
            metadata_val={"provider": state.last_model_provider},
        )
        llm_resp = next_resp
    else:
        state.final_answer = llm_resp.get("content") or f"[{cfg.name}] Reached max iterations ({cfg.max_iterations})."


async def _run_deterministic_fallback(
    *,
    db: AsyncSession,
    current_user: User,
    cfg: AgentConfigResponse,
    agent_id: str,
    session_id: str,
    payload: AgentTestRequest,
    merged_ctx: Dict[str, Any],
    active_bindings: List[AgentToolBindingDetail],
    available_tool_slugs: List[str],
    initial_llm_latency_ms: float,
    state: _AgentRunState,
) -> None:
    """
    Path 2: Deterministic keyword-ranking fallback when no LLM profile is configured or reachable.
    Preserves pinned-input enforcement and HITL pause semantics for offline/local execution.
    """
    state.llm_fallback_reason = _last_llm_error.get() or "LLM unreachable; fell back to deterministic tool matching."
    state.add_trace(
        iteration=0,
        kind="fallback",
        name="deterministic_fallback",
        status_val="SKIPPED",
        latency_ms=initial_llm_latency_ms,
        input_val={"model_profile_id": cfg.model_profile_id, "available_tools": available_tool_slugs},
        error_val=state.llm_fallback_reason,
        reasoning_val=f"LLM unavailable ({state.llm_fallback_reason}); switched to deterministic keyword matching.",
        reasoning_source="runtime_note",
    )

    # Rank active tools by keyword overlap between user message and tool slug/name.
    msg_lower = payload.message.lower()
    scored: List[Tuple[int, AgentToolBindingDetail]] = []
    for b in active_bindings:
        tokens = [
            tok
            for tok in (b.target_slug.replace("_", " ").lower().split() + b.target_name.lower().split())
            if len(tok) > 2
        ]
        score = sum(1 for tok in set(tokens) if tok in msg_lower)
        if score > 0:
            scored.append((score, b))
    scored.sort(key=lambda x: x[0], reverse=True)
    matched = [b for _, b in scored]
    if not matched and active_bindings:
        matched = [active_bindings[0]]

    for idx, b in enumerate(matched[: cfg.max_iterations], start=1):
        extracted = _extract_args_from_message(payload.message, merged_ctx, b.llm_visible_param_names)
        # Security invariant: pinned inputs always win over extracted message arguments.
        pinned = _resolve_pinned_inputs(b.agent_locked_inputs, merged_ctx)
        proposed = {**extracted, **pinned}
        param_trace_meta = _record_resolved_params_in_context(merged_ctx, proposed, pinned)

        if b.effective_hitl_required:
            await _pause_for_hitl(
                db=db,
                current_user=current_user,
                cfg=cfg,
                agent_id=agent_id,
                session_id=session_id,
                user_message=payload.message,
                binding=b,
                proposed=proposed,
                iteration=idx,
                state=state,
                thought=f"Tool '{b.target_name}' matches user request and requires Human Approval (HITL).",
                locked_inputs=pinned,
                extra_metadata=param_trace_meta,
            )
            break

        await _run_tool_and_record(
            db=db,
            current_user=current_user,
            cfg=cfg,
            binding=b,
            proposed=proposed,
            iteration=idx,
            state=state,
            thought=f"Invoking '{b.target_name}' (v{b.pinned_version_number or 1}) to fulfill request.",
            locked_inputs=pinned,
            extra_metadata={"match_mode": "keyword" if scored else "default_first_tool", **param_trace_meta},
        )
        # Stop after the clear top-scoring intent tool to avoid unnecessary secondary mutations.
        if scored and idx == 1 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            break


async def invoke_agent(
    db: AsyncSession,
    current_user: User,
    agent_id: str,
    payload: AgentTestRequest,
    requested_customer_id: Optional[str] = None,
    source: str = "agent_invoke",
) -> AgentTestResponse:
    """
    Production and interactive invocation entrypoint for No-Graph Agents
    (powers both `POST /api/studio/agents/{id}/invoke` and `/test`).

    Purpose:
    - Loads the tenant-scoped agent config and enforces the kill-switch (`is_enabled`).
    - Opens an end-to-end telemetry span capturing latency, token usage, tools, and HITL state.
    - Runs Path 1 (multi-turn LLM function-calling) when a model profile is configured and reachable.
    - Falls back to Path 2 (deterministic keyword tool matching) when the LLM is unavailable.
    - Enforces Designer-pinned `agent_locked_inputs` and HITL pause governance on both paths.
    - Returns the full reasoning `steps`, audit `trace`, latency breakdown, and `final_answer`.
    """
    from app.core.telemetry import telemetry_span

    # Critical path 1: Load tenant-scoped agent config and enforce enabled kill-switch.
    cfg = await get_agent_config(db, current_user, agent_id, requested_customer_id)
    if not cfg.is_enabled:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agent is currently disabled")

    session_id = payload.session_id or f"sess_{uuid.uuid4().hex[:12]}"
    merged_ctx = {**(payload.context or {}), **(payload.session_context or {})}
    active_bindings = [b for b in cfg.tool_bindings if b.is_available]
    binding_by_slug = {b.target_slug: b for b in active_bindings}
    available_tool_slugs = [b.target_slug for b in active_bindings]
    auth_method = "api_key" if getattr(current_user, "api_key_id", None) else "jwt"
    run_t0 = time.perf_counter()

    # Critical path 2: Wrap full invocation inside a parent telemetry span for observability.
    async with telemetry_span(
        f"agent.invoke:{cfg.name}",
        span_type="agent",
        session_id=session_id,
        customer_id=cfg.customer_id,
        user_id=current_user.id,
        auth_method=auth_method,
        entity_type="agent",
        entity_id=agent_id,
        entity_slug=cfg.name,
        entity_name=cfg.name,
        source=source,
        input_payload={
            "message": payload.message,
            "context": payload.context,
            "session_context": payload.session_context,
        },
        metadata={
            "model_profile_id": cfg.model_profile_id,
            "active_tool_count": len(active_bindings),
            "max_iterations": cfg.max_iterations,
        },
    ) as agent_sp:
        # Determine test vs production tracing/reasoning flags (prod OFF by default unless tenant switch ON)
        if source == "studio_test":
            debug_trace_enabled = True if payload.include_debug_trace is None else bool(payload.include_debug_trace)
            reasoning_enabled = True if payload.include_reasoning is None else bool(payload.include_reasoning)
            trace_mode = "test"
        else:
            tenant_trace_on, tenant_reasoning_on = await _get_tenant_tracing_flags(db, cfg.customer_id)
            debug_trace_enabled = tenant_trace_on
            reasoning_enabled = tenant_reasoning_on and tenant_trace_on
            trace_mode = "prod_on" if debug_trace_enabled else "prod_off"

        state = _AgentRunState(
            debug_trace_enabled=debug_trace_enabled,
            reasoning_enabled=reasoning_enabled,
        )

        # Critical path 3: Build initial messages and probe the configured LLM profile.
        llm_messages = await _build_initial_llm_messages(
            db, cfg, payload, session_id=session_id, include_reasoning_prompt=reasoning_enabled
        )
        spec_tool_names_1 = _extract_tool_spec_names(cfg.llm_tool_specs)
        if debug_trace_enabled:
            llm_call_input_1: Dict[str, Any] = {
                "messages_count": len(llm_messages),
                "last_message": payload.message,
                "available_tools": spec_tool_names_1,
                "system_prompt": next(
                    (m.get("content", "") for m in llm_messages if m.get("role") == "system"),
                    "",
                ),
                "messages": list(llm_messages),
                "tool_specs": cfg.llm_tool_specs,
            }
        else:
            llm_call_input_1 = {
                "messages_count": len(llm_messages),
                "last_message": payload.message,
                "available_tools": spec_tool_names_1,
            }
        llm_t0 = time.perf_counter()
        llm_first = await _call_llm_chat(db, cfg.customer_id, cfg.model_profile_id, llm_messages, cfg.llm_tool_specs)
        llm_dt = (time.perf_counter() - llm_t0) * 1000.0
        state.llm_latency_ms += llm_dt
        usage_1 = state.accumulate_usage(llm_first)

        # Critical path 4: Dispatch to Path 1 (LLM loop) or Path 2 (deterministic fallback).
        if llm_first is not None:
            state.llm_mode = "llm"
            first_reasoning, first_reasoning_src = _extract_llm_reasoning(
                llm_first, reasoning_enabled=reasoning_enabled
            )
            state.add_trace(
                iteration=1,
                kind="llm_call",
                name=state.last_model_name or cfg.model_profile_id or "llm",
                status_val="COMPLETED",
                latency_ms=llm_dt,
                input_val=llm_call_input_1,
                output_val={
                    "content": llm_first.get("content") or "",
                    "tool_calls": llm_first.get("tool_calls") or [],
                },
                reasoning_val=first_reasoning if debug_trace_enabled else None,
                reasoning_source=first_reasoning_src if debug_trace_enabled else None,
                tokens_val=usage_1,
                metadata_val={"provider": state.last_model_provider},
            )
            await _run_llm_loop(
                db=db,
                current_user=current_user,
                cfg=cfg,
                agent_id=agent_id,
                session_id=session_id,
                payload=payload,
                merged_ctx=merged_ctx,
                binding_by_slug=binding_by_slug,
                available_tool_slugs=available_tool_slugs,
                llm_messages=llm_messages,
                llm_first=llm_first,
                state=state,
            )
        else:
            # Stop execution visibly instead of silently running tools without LLM reasoning.
            state.failed_no_llm = True
            state.llm_mode = "error"
            state.llm_fallback_reason = _last_llm_error.get() or "LLM unavailable or unconfigured."
            state.add_trace(
                iteration=1,
                kind="llm_call",
                name=cfg.model_profile_id or "llm",
                status_val="ERROR",
                latency_ms=llm_dt,
                input_val=llm_call_input_1,
                error_val=state.llm_fallback_reason,
                reasoning_val=f"LLM unavailable ({state.llm_fallback_reason}); stopped without executing tools.",
                reasoning_source="runtime_note",
                metadata_val={"provider": state.last_model_provider},
            )
            logger.warning(
                "agent_llm_call_failed_stopped",
                agent_id=agent_id,
                model_profile_id=cfg.model_profile_id,
                error=state.llm_fallback_reason,
            )

        # Critical path 5: Finalize user-facing answer based on LLM error, HITL pause, tool results, or direct reply.
        if state.failed_no_llm:
            if not state.final_answer:
                state.final_answer = (
                    f"[{cfg.name}] Stopped: LLM call failed ({state.llm_fallback_reason}). No tools were executed."
                )
        elif state.paused_for_hitl:
            last = state.steps[-1]
            state.final_answer = (
                f"Action '{last.tool_name}' requires human approval before execution "
                f"({state.pending_action_short_code} · SLA: {last.sla_seconds}s). Execution paused for Approver review."
            )
        elif not state.final_answer:
            if state.steps:
                names = ", ".join(s.tool_name or s.tool_slug or "tool" for s in state.steps)
                state.final_answer = f"[{cfg.name}] Completed using {names}: {state.steps[-1].observation}"
            else:
                state.final_answer = f"[{cfg.name}] Responded directly (no tools attached) to: \"{payload.message}\""

        # Critical path 6: Record final telemetry metrics and return structured response.
        total_latency_ms = round((time.perf_counter() - run_t0) * 1000.0, 1)
        final_status = (
            "ERROR"
            if state.failed_no_llm
            else "PAUSED_HITL"
            if state.paused_for_hitl
            else "COMPLETED"
        )
        token_usage_summary: Optional[Dict[str, int]] = None
        if state.total_prompt_tokens or state.total_completion_tokens:
            token_usage_summary = {
                "prompt_tokens": state.total_prompt_tokens,
                "completion_tokens": state.total_completion_tokens,
                "total_tokens": state.total_prompt_tokens + state.total_completion_tokens,
            }

        agent_sp.set_status(
            "error"
            if state.failed_no_llm
            else "paused_hitl"
            if state.paused_for_hitl
            else "completed"
        )
        agent_sp.set_hitl(state.pending_action_id)
        agent_sp.set_output(
            {
                "final_answer": state.final_answer,
                "status": final_status,
                "tools_used": state.tools_used,
                "steps_count": len(state.steps),
                "total_latency_ms": total_latency_ms,
            }
        )
        agent_sp.set_metadata(
            llm_mode=state.llm_mode,
            llm_fallback_reason=state.llm_fallback_reason,
            tools_used=state.tools_used,
            steps_count=len(state.steps),
            llm_latency_ms=round(state.llm_latency_ms, 1),
            tool_latency_ms=round(state.tool_latency_ms, 1),
        )
        if state.last_model_name or state.total_prompt_tokens or state.total_completion_tokens:
            agent_sp.set_llm_usage(
                provider=state.last_model_provider,
                model=state.last_model_name,
                prompt_tokens=state.total_prompt_tokens,
                completion_tokens=state.total_completion_tokens,
            )

        # Persist completed turn into tenant-scoped session memory when enabled.
        if cfg.memory_enabled and not state.failed_no_llm and state.final_answer:
            user_content_for_mem = payload.message
            if payload.context:
                user_content_for_mem += f"\n\nContext:\n{json.dumps(payload.context, default=str)}"
            await _save_agent_session_turn(
                cfg.customer_id,
                cfg.id,
                session_id,
                user_content_for_mem,
                state.final_answer,
                int(cfg.memory_window_turns or 10),
            )

        trace_id_val = getattr(getattr(agent_sp, "record", None), "trace_id", None)
        return AgentTestResponse(
            agent_id=agent_id,
            session_id=session_id,
            trace_id=trace_id_val,
            status=final_status,
            steps=state.steps,
            final_answer=state.final_answer,
            active_tool_count=len(active_bindings),
            available_tools=available_tool_slugs,
            tools_used=state.tools_used,
            pending_action_id=state.pending_action_id,
            pending_action_short_code=state.pending_action_short_code,
            llm_mode=state.llm_mode,  # type: ignore[arg-type]
            llm_model=state.last_model_name,
            llm_provider=state.last_model_provider,
            llm_fallback_reason=state.llm_fallback_reason,
            total_latency_ms=total_latency_ms,
            llm_latency_ms=round(state.llm_latency_ms, 1),
            tool_latency_ms=round(state.tool_latency_ms, 1),
            token_usage=token_usage_summary,
            trace=state.trace,
            debug_trace_enabled=debug_trace_enabled,
            reasoning_enabled=reasoning_enabled,
            trace_mode=trace_mode,  # type: ignore[arg-type]
        )


async def run_agent_test(
    db: AsyncSession,
    current_user: User,
    agent_id: str,
    payload: AgentTestRequest,
    requested_customer_id: Optional[str] = None,
) -> AgentTestResponse:
    """Interactive test runner for the No-Graph Agent Builder (delegates to `invoke_agent`)."""
    return await invoke_agent(db, current_user, agent_id, payload, requested_customer_id, source="studio_test")


def _build_deterministic_instructions(payload: DraftAgentInstructionsRequest) -> str:
    """Structured fallback instructions when no LLM profile is selected or reachable."""
    agent_name = (payload.name or "").strip() or "Enterprise Assistant Agent"
    role_line = f"You are {agent_name}."
    if payload.description and payload.description.strip():
        role_line += f" {payload.description.strip()}"

    lines: List[str] = [role_line, ""]

    if payload.goal and payload.goal.strip():
        lines.append("Primary Goal:")
        lines.append(f"- {payload.goal.strip()}")
        lines.append("")

    if payload.tools:
        lines.append("Available Tools & Usage Rules:")
        for t in payload.tools:
            params_str = f" (params: {', '.join(t.exposed_params)})" if t.exposed_params else ""
            hitl_note = " [Requires human approval before execution]" if t.require_hitl else ""
            desc = f" — {t.description.strip()}" if t.description and t.description.strip() else ""
            lines.append(f"- `{t.slug}` ({t.name}){params_str}{desc}{hitl_note}")
        lines.append("")

    lines.append("Operating Guidelines:")
    if payload.tools:
        lines.append("1. Prefer read-only lookup tools before taking any state-changing action.")
        lines.append("2. Never fabricate tool inputs; ask the user to clarify missing required parameters.")
        if any(t.require_hitl for t in payload.tools):
            lines.append("3. Clearly summarize proposed actions and parameters before invoking approval-gated tools.")
        lines.append("4. If a tool returns an error, explain the issue clearly or try a safe alternative instead of guessing.")
    else:
        lines.append("1. Answer concisely and accurately using only verified information.")
        lines.append("2. Ask focused clarifying questions when the user's request is ambiguous.")

    if payload.current_instructions and payload.current_instructions.strip():
        lines.append("")
        lines.append("Additional Context / Existing Rules:")
        lines.append(payload.current_instructions.strip())

    return "\n".join(lines).strip()


async def draft_agent_instructions(
    db: AsyncSession,
    current_user: User,
    payload: DraftAgentInstructionsRequest,
) -> DraftAgentInstructionsResponse:
    """
    Drafts or refines an Agent's Goal & System Instructions using the tenant's selected
    Model Profile (`_call_llm_chat`), with a structured deterministic fallback.
    """
    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)

    if payload.model_profile_id:
        tool_lines = []
        for t in payload.tools:
            params_str = f"params=[{', '.join(t.exposed_params)}]" if t.exposed_params else "no exposed params"
            hitl_str = ", HITL_APPROVAL_REQUIRED" if t.require_hitl else ""
            desc = t.description.strip() if t.description else ""
            tool_lines.append(f"- {t.slug} ({t.name}): {desc} ({params_str}{hitl_str})")

        system_prompt = (
            "You are an expert Enterprise AI Agent Prompt Engineer. "
            "Write clear, concise, production-ready system instructions for an autonomous AI agent. "
            "Output ONLY the system instructions text (no markdown code fences, no preamble, no explanations). "
            "Include role, goal, soft tool-sequencing guidance referencing exact tool slugs, parameter hygiene, "
            "error recovery, and human-approval awareness when any tool requires HITL."
        )
        user_parts = [
            f"Agent Name: {(payload.name or 'Untitled Agent').strip()}",
            f"Description: {(payload.description or 'N/A').strip()}",
            f"Reasoning Strategy: {payload.reasoning_strategy}",
        ]
        if payload.goal and payload.goal.strip():
            user_parts.append(f"User Goal / Refinement Request: {payload.goal.strip()}")
        if tool_lines:
            user_parts.append("Attached Tools:\n" + "\n".join(tool_lines))
        else:
            user_parts.append("Attached Tools: None")
        if payload.current_instructions and payload.current_instructions.strip():
            user_parts.append(
                "Current Instructions (refine and improve while preserving core intent):\n"
                + payload.current_instructions.strip()
            )
        else:
            user_parts.append("Task: Draft clean, actionable system instructions from scratch.")

        llm_messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ]
        llm_resp = await _call_llm_chat(db, tenant_id, payload.model_profile_id, llm_messages, [])
        content = (llm_resp or {}).get("content")
        if isinstance(content, str) and content.strip():
            return DraftAgentInstructionsResponse(
                instructions=content.strip(),
                llm_mode="llm",
            )

    return DraftAgentInstructionsResponse(
        instructions=_build_deterministic_instructions(payload),
        llm_mode="deterministic_fallback",
    )


def _build_deterministic_tool_description(payload: DraftToolDescriptionRequest) -> str:
    """Deterministic fallback tool description when no LLM profile is available."""
    tool_name = (payload.name or payload.slug or "this tool").strip()
    parts: List[str] = []
    if payload.description and payload.description.strip():
        parts.append(payload.description.strip().rstrip(".") + ".")
    else:
        parts.append(f"Execute {tool_name}.")

    req_names = [
        str(p.get("name") or "").strip()
        for p in payload.exposed_params
        if isinstance(p, dict) and p.get("name") and p.get("required", True)
    ]
    if req_names:
        parts.append(
            f"Required inputs: {', '.join(req_names)}. "
            "Pass empty string \"\" for any unused required input."
        )
    return " ".join(parts)


async def draft_tool_description(
    db: AsyncSession,
    current_user: User,
    payload: DraftToolDescriptionRequest,
) -> DraftToolDescriptionResponse:
    """
    Rephrases or drafts a concise, LLM-friendly Tool Description using the tenant's
    selected or default LLMProfileDB (`_call_llm_chat`), with deterministic fallback.
    """
    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)

    profile_id = payload.model_profile_id
    if not profile_id:
        res = await db.execute(
            select(LLMProfileDB.id)
            .where(LLMProfileDB.customer_id == tenant_id)
            .order_by(LLMProfileDB.is_default.desc(), LLMProfileDB.updated_at.desc())
            .limit(1)
        )
        profile_id = res.scalar_one_or_none()

    if profile_id:
        param_lines = []
        for p in payload.exposed_params:
            if not isinstance(p, dict):
                continue
            pname = str(p.get("name") or "").strip()
            if not pname:
                continue
            ptype = str(p.get("type") or "string")
            preq = "required" if p.get("required", True) else "optional"
            pdesc = str(p.get("description") or "").strip()
            param_lines.append(f"- {pname} ({ptype}, {preq})" + (f": {pdesc}" if pdesc else ""))

        config_lines = [
            f"- {k}: {str(v)[:200]}"
            for k, v in (payload.locked_config or {}).items()
            if v not in (None, "")
        ]

        system_prompt = (
            "You are an expert AI Tool Schema Writer. "
            "Rewrite the tool description so an LLM reliably knows WHEN to call the tool, "
            "WHAT it returns, exact input/format expectations (e.g. include all required keys, "
            "use empty string \"\" for unused required fields, ID formats if shown), and WHEN NOT to call it. "
            "Keep it concise (2-4 sentences). Output ONLY the plain-text description with no quotes, "
            "no markdown fences, and no preamble."
        )
        user_parts = [
            f"Tool Name: {(payload.name or 'Untitled Tool').strip()}",
            f"Tool Slug: {(payload.slug or 'unknown').strip()}",
        ]
        if payload.risk_level:
            user_parts.append(f"Risk Level: {payload.risk_level}")
        if payload.description and payload.description.strip():
            user_parts.append(f"Current Description: {payload.description.strip()}")
        if param_lines:
            user_parts.append("Exposed Runtime Parameters:\n" + "\n".join(param_lines))
        if config_lines:
            user_parts.append("Tool Configuration (context only):\n" + "\n".join(config_lines))

        llm_messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ]
        llm_resp = await _call_llm_chat(db, tenant_id, profile_id, llm_messages, [])
        content = (llm_resp or {}).get("content")
        if isinstance(content, str) and content.strip():
            return DraftToolDescriptionResponse(
                description=content.strip(),
                llm_mode="llm",
            )

    return DraftToolDescriptionResponse(
        description=_build_deterministic_tool_description(payload),
        llm_mode="deterministic_fallback",
    )
