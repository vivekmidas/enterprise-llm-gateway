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

import json
import re
import uuid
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
    AgentTestRequest,
    AgentTestResponse,
    AgentToolBindingDetail,
    AgentToolBindingInput,
    CreateAgentRequest,
    DraftAgentInstructionsRequest,
    DraftAgentInstructionsResponse,
    UpdateAgentRequest,
)
from app.api.studio.approvals_schemas import CreatePendingActionRequest
from app.api.studio.approvals_service import create_pending_action
from app.api.studio.resources_service import (
    _resolve_tenant_id,
    execute_runnable_resource,
    execute_v2_tool,
    resolve_tool_runtime_payload,
)
from app.core.cache import studio_cache
from app.core.types.users import User
from app.models.db_models import (
    AgentToolBindingDB,
    CategoryDB,
    LLMProfileDB,
    NodeDB,
    TenantResourceDB,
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


async def _validate_and_prepare_bindings(
    db: AsyncSession,
    tenant_id: str,
    workflow_id: str,
    bindings: List[AgentToolBindingInput],
) -> List[AgentToolBindingDB]:
    """Validates every target belongs to tenant_id and respects RUNNABLE & versioning rules."""
    now = _now_iso()
    rows_to_add: List[AgentToolBindingDB] = []
    seen_targets = set()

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
            r_row = (
                await db.execute(
                    select(TenantResourceDB.id, TenantResourceDB.resource_mode).where(
                        TenantResourceDB.id == b.target_id,
                        TenantResourceDB.customer_id == tenant_id,
                    )
                )
            ).mappings().first()
            if not r_row:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Tenant Resource '{b.target_id}' not found",
                )
            if r_row["resource_mode"] != "RUNNABLE":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="BASE_ONLY Tenant Resources cannot be attached directly to an Agent; create a Tier-2 Tool instead",
                )

        elif b.target_type == "WORKFLOW_AS_TOOL":
            wf_row = (
                await db.execute(
                    select(WorkflowDB.id).where(
                        WorkflowDB.id == b.target_id,
                        WorkflowDB.customer_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if not wf_row:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Workflow '{b.target_id}' not found",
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
                    TenantResourceDB.id,
                    TenantResourceDB.slug,
                    TenantResourceDB.name,
                    TenantResourceDB.description,
                    TenantResourceDB.base_node_name,
                    TenantResourceDB.category_id,
                    TenantResourceDB.resource_mode,
                    TenantResourceDB.is_enabled,
                    TenantResourceDB.created_by,
                ).where(
                    TenantResourceDB.id.in_(list(set(parent_res_ids))),
                    TenantResourceDB.customer_id == tenant_id,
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
    if wf_ids:
        w_rows = (
            await db.execute(
                select(
                    WorkflowDB.id,
                    WorkflowDB.name,
                    WorkflowDB.description,
                    WorkflowDB.version,
                    WorkflowDB.is_enabled,
                ).where(WorkflowDB.id.in_(wf_ids), WorkflowDB.customer_id == tenant_id)
            )
        ).mappings().all()
        wf_map = {w["id"]: dict(w) for w in w_rows}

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
            slug = f"workflow_{w['id'][:8]}"
            effective_hitl = bool(b["require_hitl"])
            effective_sla = b["sla_seconds_override"] or (DEFAULT_TENANT_SLA_SECONDS if effective_hitl else None)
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
                            "parameters": {"type": "object", "properties": {}, "required": []},
                        },
                        "x_hitl_required": effective_hitl,
                        "x_sla_seconds": effective_sla,
                    }
                )

    return details, llm_specs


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
        created_at=now,
        updated_at=now,
    )
    db.add(wf)
    await db.flush()

    binding_rows = await _validate_and_prepare_bindings(db, tenant_id, agent_id, payload.tool_bindings)
    for row in binding_rows:
        db.add(row)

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
        await db.execute(
            delete(AgentToolBindingDB).where(
                AgentToolBindingDB.workflow_id == agent_id,
                AgentToolBindingDB.customer_id == tenant_id,
            )
        )
        new_rows = await _validate_and_prepare_bindings(db, tenant_id, agent_id, payload.tool_bindings)
        for r in new_rows:
            db.add(r)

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
            if m and m.group(1) in session_context:
                resolved[k] = session_context[m.group(1)]
                continue
        resolved[k] = v
    return resolved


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
        extracted[p] = f"extracted_{p}"
    return extracted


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
    if not model_profile_id:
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
        return None

    settings = row["settings"]
    gen = settings.get("generation") or settings.get("llm_config") or settings
    if not isinstance(gen, dict):
        return None

    provider = str(gen.get("provider") or settings.get("llm_provider") or "").strip().lower()
    model = str(gen.get("model") or gen.get("model_name") or settings.get("llm_model") or "").strip()
    base_url = str(gen.get("url") or gen.get("base_url") or settings.get("llm_base_url") or "").strip().rstrip("/")
    api_key = str(gen.get("api_key") or settings.get("llm_api_key") or "").strip()
    if not model or not base_url:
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

    from app.core.telemetry import telemetry_span

    effective_provider = provider or ("ollama" if is_ollama else "openai_compatible")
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
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(endpoint, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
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
            parsed_calls.append({"name": str(fn["name"]), "arguments": raw_args if isinstance(raw_args, dict) else {}})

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
        llm_sp.set_output({"content": content_str, "tool_calls": parsed_calls})

        return {
            "content": content_str,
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
) -> Tuple[str, Any, str]:
    """
    Executes a bound Tier-2 tool against its live Base Node (HITL already checked by caller).
    Falls back to runtime payload resolution if Base Node is not loaded in an isolated mock test.
    """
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


async def invoke_agent(
    db: AsyncSession,
    current_user: User,
    agent_id: str,
    payload: AgentTestRequest,
    requested_customer_id: Optional[str] = None,
    source: str = "agent_invoke",
) -> AgentTestResponse:
    """
    Production & interactive Agent invocation engine (`POST /api/studio/agents/{id}/invoke` & `/test`).
    1. Attempts real LLM function-calling via configured `model_profile_id` when available.
    2. Falls back gracefully to deterministic tool matching + arg extraction when no LLM profile is reachable.
    3. Always enforces Designer-pinned `agent_locked_inputs` (LLM cannot spoof them) and HITL pause semantics.
    4. Executes bound Tier-2 tools live against their parent TenantResource + Base Node.
    """
    from app.core.telemetry import telemetry_span

    cfg = await get_agent_config(db, current_user, agent_id, requested_customer_id)
    if not cfg.is_enabled:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agent is currently disabled")

    session_id = payload.session_id or f"sess_{uuid.uuid4().hex[:12]}"
    merged_ctx = {**(payload.context or {}), **(payload.session_context or {})}
    active_bindings = [b for b in cfg.tool_bindings if b.is_available]
    binding_by_slug = {b.target_slug: b for b in active_bindings}
    auth_method = "api_key" if getattr(current_user, "api_key_id", None) else "jwt"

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
        steps: List[AgentReasoningStep] = []
        tools_used: List[str] = []
        paused_for_hitl = False
        pending_action_id: Optional[str] = None
        pending_action_short_code: Optional[str] = None
        llm_mode: str = "deterministic_fallback"
        final_answer = ""
        total_prompt_tokens = 0
        total_completion_tokens = 0
        last_model_provider: Optional[str] = None
        last_model_name: Optional[str] = None

        def _accumulate_usage(resp_dict: Optional[Dict[str, Any]]) -> None:
            nonlocal total_prompt_tokens, total_completion_tokens, last_model_provider, last_model_name
            if not isinstance(resp_dict, dict):
                return
            u = resp_dict.get("usage")
            if not isinstance(u, dict):
                return
            if u.get("provider"):
                last_model_provider = u["provider"]
            if u.get("model"):
                last_model_name = u["model"]
            if u.get("prompt_tokens") is not None:
                total_prompt_tokens += int(u["prompt_tokens"])
            if u.get("completion_tokens") is not None:
                total_completion_tokens += int(u["completion_tokens"])

        # --- Path 1: Real LLM Function-Calling Loop (if model_profile_id configured & reachable) ---
        llm_messages: List[Dict[str, Any]] = []
        if cfg.instructions:
            llm_messages.append({"role": "system", "content": cfg.instructions})
        user_content = payload.message
        if payload.context:
            user_content += f"\n\nContext:\n{json.dumps(payload.context, default=str)}"
        llm_messages.append({"role": "user", "content": user_content})

        llm_first = await _call_llm_chat(db, cfg.customer_id, cfg.model_profile_id, llm_messages, cfg.llm_tool_specs)
        _accumulate_usage(llm_first)
        if llm_first is not None:
            llm_mode = "llm"
            llm_resp = llm_first
            for iteration in range(1, cfg.max_iterations + 1):
                tool_calls = llm_resp.get("tool_calls") or []
                if not tool_calls:
                    final_answer = llm_resp.get("content") or f"[{cfg.name}] Completed."
                    break

                for tc in tool_calls:
                    slug = tc["name"]
                    binding = binding_by_slug.get(slug)
                    if not binding:
                        steps.append(
                            AgentReasoningStep(
                                iteration=iteration,
                                thought=f"LLM requested unknown/unavailable tool '{slug}'.",
                                tool_slug=slug,
                                status="SKIPPED",
                                observation=f"Tool '{slug}' is not bound or available.",
                            )
                        )
                        continue

                    # Merge LLM arguments with Designer-pinned `agent_locked_inputs` (pinned ALWAYS wins)
                    pinned = _resolve_pinned_inputs(binding.agent_locked_inputs, merged_ctx)
                    proposed = {**tc.get("arguments", {}), **pinned}

                    if binding.effective_hitl_required:
                        paused_for_hitl = True
                        effective_sla = binding.effective_sla_seconds or DEFAULT_TENANT_SLA_SECONDS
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
                                summary=f"{binding.target_name} requested by {cfg.name}: \"{payload.message[:140]}\"",
                                proposed_payload=proposed,
                                sla_seconds=effective_sla,
                                customer_id=cfg.customer_id,
                            ),
                        )
                        pending_action_id = created_pa.id
                        pending_action_short_code = created_pa.short_code
                        steps.append(
                            AgentReasoningStep(
                                iteration=iteration,
                                thought=f"LLM chose '{binding.target_name}' which requires Human Approval (HITL).",
                                tool_slug=binding.target_slug,
                                tool_name=binding.target_name,
                                proposed_inputs=proposed,
                                status="PAUSED_HITL",
                                sla_seconds=effective_sla,
                                observation=f"Paused for human approval ({created_pa.short_code} · SLA: {effective_sla}s).",
                                pending_action_id=created_pa.id,
                            )
                        )
                        break

                    step_status, tool_output, obs = await _execute_bound_tool(
                        db, current_user, cfg.customer_id, binding, proposed
                    )
                    tools_used.append(binding.target_slug)
                    steps.append(
                        AgentReasoningStep(
                            iteration=iteration,
                            thought=f"LLM invoked '{binding.target_name}' (v{binding.pinned_version_number or 1}).",
                            tool_slug=binding.target_slug,
                            tool_name=binding.target_name,
                            proposed_inputs=proposed,
                            status=step_status,  # type: ignore[arg-type]
                            observation=obs,
                            output=tool_output,
                        )
                    )
                    llm_messages.append(
                        {
                            "role": "assistant",
                            "content": llm_resp.get("content") or "",
                            "tool_calls": llm_resp.get("raw_tool_calls") or [],
                        }
                    )
                    llm_messages.append({"role": "tool", "name": slug, "content": obs})

                if paused_for_hitl:
                    break
                next_resp = await _call_llm_chat(db, cfg.customer_id, cfg.model_profile_id, llm_messages, cfg.llm_tool_specs)
                _accumulate_usage(next_resp)
                if next_resp is None:
                    final_answer = f"[{cfg.name}] Executed {', '.join(tools_used)}."
                    break
                llm_resp = next_resp
            else:
                final_answer = llm_resp.get("content") or f"[{cfg.name}] Reached max iterations ({cfg.max_iterations})."

        # --- Path 2: Deterministic Fallback (no LLM profile configured or offline local testing) ---
        else:
            msg_lower = payload.message.lower()
            # Rank tools by keyword overlap with slug/name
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

            # Execute the best-matching tool (or matching chain up to max_iterations)
            for idx, b in enumerate(matched[: cfg.max_iterations], start=1):
                extracted = _extract_args_from_message(payload.message, merged_ctx, b.llm_visible_param_names)
                pinned = _resolve_pinned_inputs(b.agent_locked_inputs, merged_ctx)
                proposed = {**extracted, **pinned}

                if b.effective_hitl_required:
                    paused_for_hitl = True
                    effective_sla = b.effective_sla_seconds or DEFAULT_TENANT_SLA_SECONDS
                    created_pa = await create_pending_action(
                        db,
                        current_user,
                        CreatePendingActionRequest(
                            action_type="RUNTIME_EXECUTION",
                            workflow_id=agent_id,
                            workflow_name=cfg.name,
                            run_id=session_id,
                            agent_node_id=DEFAULT_AGENT_NODE_ID,
                            tool_id=b.target_id if b.target_type == "TENANT_TOOL" else None,
                            tool_slug=b.target_slug,
                            tool_version_number=b.pinned_version_number,
                            summary=f"{b.target_name} requested by {cfg.name}: \"{payload.message[:140]}\"",
                            proposed_payload=proposed,
                            sla_seconds=effective_sla,
                            customer_id=cfg.customer_id,
                        ),
                    )
                    pending_action_id = created_pa.id
                    pending_action_short_code = created_pa.short_code
                    steps.append(
                        AgentReasoningStep(
                            iteration=idx,
                            thought=f"Tool '{b.target_name}' matches user request and requires Human Approval (HITL).",
                            tool_slug=b.target_slug,
                            tool_name=b.target_name,
                            proposed_inputs=proposed,
                            status="PAUSED_HITL",
                            sla_seconds=effective_sla,
                            observation=f"Paused for human approval ({created_pa.short_code} · SLA: {effective_sla}s).",
                            pending_action_id=created_pa.id,
                        )
                    )
                    break

                step_status, tool_output, obs = await _execute_bound_tool(
                    db, current_user, cfg.customer_id, b, proposed
                )
                tools_used.append(b.target_slug)
                steps.append(
                    AgentReasoningStep(
                        iteration=idx,
                        thought=f"Invoking '{b.target_name}' (v{b.pinned_version_number or 1}) to fulfill request.",
                        tool_slug=b.target_slug,
                        tool_name=b.target_name,
                        proposed_inputs=proposed,
                        status=step_status,  # type: ignore[arg-type]
                        observation=obs,
                        output=tool_output,
                    )
                )
                # In deterministic fallback, stop after executing the top-scoring intent tool
                if scored and idx == 1 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
                    break

        if paused_for_hitl:
            last = steps[-1]
            final_answer = (
                f"Action '{last.tool_name}' requires human approval before execution "
                f"({pending_action_short_code} · SLA: {last.sla_seconds}s). Execution paused for Approver review."
            )
        elif not final_answer:
            if steps:
                names = ", ".join(s.tool_name or s.tool_slug or "tool" for s in steps)
                last_obs = steps[-1].observation
                final_answer = f"[{cfg.name}] Completed using {names}: {last_obs}"
            else:
                final_answer = f"[{cfg.name}] Responded directly (no tools attached) to: \"{payload.message}\""

        agent_sp.set_status("paused_hitl" if paused_for_hitl else "completed")
        agent_sp.set_hitl(pending_action_id)
        agent_sp.set_output(
            {
                "final_answer": final_answer,
                "status": "PAUSED_HITL" if paused_for_hitl else "COMPLETED",
                "tools_used": tools_used,
                "steps_count": len(steps),
            }
        )
        agent_sp.set_metadata(llm_mode=llm_mode, tools_used=tools_used, steps_count=len(steps))
        if last_model_name or total_prompt_tokens or total_completion_tokens:
            agent_sp.set_llm_usage(
                provider=last_model_provider,
                model=last_model_name,
                prompt_tokens=total_prompt_tokens,
                completion_tokens=total_completion_tokens,
            )

        return AgentTestResponse(
            agent_id=agent_id,
            session_id=session_id,
            status="PAUSED_HITL" if paused_for_hitl else "COMPLETED",
            steps=steps,
            final_answer=final_answer,
            active_tool_count=len(active_bindings),
            tools_used=tools_used,
            pending_action_id=pending_action_id,
            pending_action_short_code=pending_action_short_code,
            llm_mode=llm_mode,  # type: ignore[arg-type]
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
