"""
Service layer for the Unified Studio Control Panel (STORY-AGENT-001).

Engineering guarantees:
- Strict tenant isolation: non-system_admin callers are always locked to `current_user.customer_id`.
- Explicit SQLAlchemy column projection: zero `SELECT *` and zero full ORM graph hydration on list views.
- Zero secret leakage: strips `secret_to_non_admin` and sensitive keys from tool metadata.
- Tenant-scoped Redis caching with version-token invalidation and graceful degradation on Redis errors.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import structlog
from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.schemas import (
    PinAssetResponse,
    StudioAssetListResponse,
    StudioAssetProfileMetrics,
    StudioAssetProfileResponse,
    StudioAssetSummary,
    StudioAttachedToolRef,
    StudioBaseToolSummary,
    StudioKpiSummary,
    StudioMcpServerSummary,
    StudioOverviewResponse,
    StudioRunsListResponse,
    StudioRunSummary,
    StudioSearchItem,
    StudioSearchResponse,
    StudioToolsCatalogResponse,
    StudioToolUtilization,

)
from app.core.cache import studio_cache, trace_store
from app.core.types.users import User
from app.models.db_models import (
    AgentToolBindingDB,
    CustomerDB,
    CustomerNodeDB,
    LLMProfileDB,
    McpServerToolDB,
    NodeDB,
    TenantToolDB,
    UserPinnedAssetDB,
    WorkflowDB,
    WorkflowNodeDB,
    WorkflowNodePropertyDB,
)
from app.nodes.properties import get_secret_non_admin_keys

logger = structlog.get_logger(__name__)

MAX_PINS_PER_USER = 8


def is_system_admin(user: User) -> bool:
    return (
        ((user.role or "").lower() == "system_admin" or (getattr(user, "role_type", None) or "").lower() == "system_admin")
        and not getattr(user, "api_key_id", None)
    )


def is_tenant_admin(user: User) -> bool:
    return (
        (user.role or "").lower() in ("tenant_admin", "admin")
        or (getattr(user, "role_type", None) or "").lower() == "tenant_admin"
    )


def resolve_tenant_scope(current_user: User, requested_customer_id: Optional[str]) -> Optional[str]:
    """Derive authoritative tenant boundary. Non-system_admins can never escape their own customer_id."""
    cleaned_req = (
        str(requested_customer_id).strip()
        if requested_customer_id is not None
        and str(requested_customer_id).strip() not in ("", "all", "null", "undefined", "NaN")
        else None
    )
    if is_system_admin(current_user):
        return cleaned_req
    return str(current_user.customer_id) if current_user.customer_id is not None else None


def _normalize_trace_status(raw_status: Any, violations: Any = None) -> str:
    s = str(raw_status or "").lower().strip()
    if s in ("running", "in_progress", "pending"):
        return "running"
    if violations or "error" in s or "fail" in s or "exception" in s or s == "cancelled":
        return "failed"
    if s in ("completed", "success", "ok", "finished"):
        return "completed"
    return s or "completed"


def _extract_trace_tokens(trace: Dict[str, Any]) -> int:
    total = 0
    for step in trace.get("agents_executed") or []:
        if not isinstance(step, dict):
            continue
        meta = step.get("metadata") or {}
        usage = meta.get("usage") or (step.get("output") or {}).get("usage") if isinstance(step.get("output"), dict) else meta.get("usage")
        if isinstance(usage, dict):
            step_total = usage.get("total_tokens")
            if isinstance(step_total, (int, float)):
                total += int(step_total)
            else:
                pt = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
                ct = usage.get("completion_tokens") or usage.get("output_tokens") or 0
                if isinstance(pt, (int, float)) and isinstance(ct, (int, float)):
                    total += int(pt + ct)
    return total


def _trace_to_run_summary(
    trace: Dict[str, Any],
    workflow_meta_map: Dict[str, Tuple[str, str]],
) -> StudioRunSummary:
    wid = trace.get("workflow_id")
    wf_name, wf_type = workflow_meta_map.get(
        str(wid or ""),
        (str(trace.get("workflow_name") or wid or "Unknown"), "workflow"),
    )
    ts = trace.get("timestamp") or trace.get("start_time")
    ts_float = float(ts) if isinstance(ts, (int, float)) else None
    ts_iso = (
        datetime.fromtimestamp(ts_float, tz=timezone.utc).isoformat()
        if ts_float is not None
        else trace.get("timestamp_iso")
    )
    req_meta = (trace.get("context") or {}).get("request") or {}
    ctx_meta = (trace.get("context") or {}).get("metadata") or {}
    source = str(trace.get("source") or req_meta.get("source") or ctx_meta.get("source") or "api")
    steps = trace.get("agents_executed") or []
    tokens = _extract_trace_tokens(trace)
    error_msg = trace.get("error_message") or trace.get("error")
    if not error_msg and trace.get("violations"):
        error_msg = "Guardrail violation"

    return StudioRunSummary(
        trace_id=str(trace.get("trace_id") or ""),
        workflow_id=str(wid) if wid else None,
        workflow_name=wf_name,
        asset_type="agent" if wf_type == "agent" else "workflow",
        status=_normalize_trace_status(trace.get("status"), trace.get("violations")),
        source=source,
        latency_ms=round(float(trace.get("latency_ms") or 0.0), 2),
        nodes_executed=len(steps) if isinstance(steps, list) else 0,
        total_tokens=tokens if tokens > 0 else None,
        user_id=str(trace.get("user_id")) if trace.get("user_id") is not None else None,
        customer_id=str(trace.get("customer_id")) if trace.get("customer_id") is not None else None,
        timestamp=ts_float,
        timestamp_iso=ts_iso,
        error=str(error_msg) if error_msg else None,
    )


def _compute_percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
    return round(float(sorted_vals[idx]), 2)


def _classify_node_taxonomy(node_type: str, category: Optional[str], group: Optional[str], name: str) -> str:
    nt = (node_type or "").upper()
    cat = f"{category or ''} {group or ''} {name or ''}".lower()
    if nt == "TRIGGER" or "trigger" in cat or "webhook" in cat or "cron" in cat or "start" in cat:
        return "triggers"
    if nt == "AGENT" or "agent" in cat or "guard" in cat or "condition" in cat or "router" in cat:
        return "agents"
    if "llm" in cat or "openai" in cat or "gemini" in cat or "anthropic" in cat or "ollama" in cat or "model" in cat:
        return "models"
    return "tools"


async def _fetch_scoped_traces(
    current_user: User,
    target_tenant_id: Optional[str],
    minutes: int = 1440,
    workflow_id: Optional[str] = None,
    limit: int = 500,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Fetch bounded traces respecting role scope; returns (traces, degraded_flag)."""
    start_time = time.time() - (minutes * 60)
    try:
        if is_system_admin(current_user):
            traces = await trace_store.get_traces_in_range(
                start_time=start_time,
                limit=limit,
                customer_id=target_tenant_id,
                workflow_id=workflow_id,
            )
        elif is_tenant_admin(current_user):
            traces = await trace_store.get_traces_in_range(
                start_time=start_time,
                limit=limit,
                customer_id=target_tenant_id,
                workflow_id=workflow_id,
            )
        else:
            # Workflow designers view tenant traces for workflows they have access to
            traces = await trace_store.get_traces_in_range(
                start_time=start_time,
                limit=limit,
                customer_id=target_tenant_id,
                user_id=None if target_tenant_id else current_user.id,
                workflow_id=workflow_id,
            )
        return traces or [], False
    except Exception as e:
        logger.warning("studio_traces_degraded", error=str(e))
        return [], True


async def _load_workflow_enrichment_maps(
    db: AsyncSession,
    workflow_ids: List[str],
    target_tenant_id: Optional[str],
) -> Tuple[
    Dict[str, List[str]],
    Dict[str, Tuple[Optional[str], Optional[str]]],
    Dict[str, List[StudioAttachedToolRef]],
    Dict[str, Optional[str]],
]:
    """
    Returns:
      - tools_by_wf: {workflow_id: [agent_name_or_tool_name, ...]}
      - model_by_wf: {workflow_id: (profile_id, model_display_label)}
      - tool_details_by_wf: {workflow_id: [StudioAttachedToolRef(id, name, target_type), ...]}
      - profile_names_by_wf: {workflow_id: profile_name}
    Uses explicit column projection only.
    """
    tools_by_wf: Dict[str, List[str]] = {}
    model_by_wf: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    tool_details_by_wf: Dict[str, List[StudioAttachedToolRef]] = {}
    profile_names_by_wf: Dict[str, Optional[str]] = {}
    if not workflow_ids:
        return tools_by_wf, model_by_wf, tool_details_by_wf, profile_names_by_wf

    # 1. Node names per workflow
    wn_res = await db.execute(
        select(WorkflowNodeDB.workflow_id, WorkflowNodeDB.agent_name).where(
            WorkflowNodeDB.workflow_id.in_(workflow_ids)
        )
    )
    for wf_id, agent_name in wn_res.all():
        if wf_id and agent_name:
            lst = tools_by_wf.setdefault(wf_id, [])
            if agent_name not in lst:
                lst.append(agent_name)

    # 1b. Standalone Agent tool bindings (`agent_tool_bindings`) for workflows without graph nodes
    # (No-graph Studio Agents store tools here rather than in `WorkflowNodeDB`.)
    agent_binding_stmt = select(
        AgentToolBindingDB.workflow_id,
        AgentToolBindingDB.target_type,
        AgentToolBindingDB.target_id,
    ).where(
        AgentToolBindingDB.workflow_id.in_(workflow_ids),
        AgentToolBindingDB.is_enabled == True,
    )
    if target_tenant_id:
        agent_binding_stmt = agent_binding_stmt.where(AgentToolBindingDB.customer_id == target_tenant_id)
    binding_rows = (await db.execute(agent_binding_stmt)).all()
    if binding_rows:
        tenant_tool_ids = {str(tid) for _, ttype, tid in binding_rows if ttype == "TENANT_TOOL" and tid}
        mcp_tool_ids = {str(tid) for _, ttype, tid in binding_rows if ttype == "MCP_TOOL" and tid}
        wf_tool_ids = {str(tid) for _, ttype, tid in binding_rows if ttype == "WORKFLOW_AS_TOOL" and tid}

        tool_names: Dict[Tuple[str, str], str] = {}
        if tenant_tool_ids:
            tt_stmt = select(TenantToolDB.id, TenantToolDB.name).where(TenantToolDB.id.in_(tenant_tool_ids))
            if target_tenant_id:
                tt_stmt = tt_stmt.where(TenantToolDB.customer_id == target_tenant_id)
            for tid, tname in (await db.execute(tt_stmt)).all():
                if tid and tname:
                    tool_names[("TENANT_TOOL", str(tid))] = str(tname)
        if mcp_tool_ids:
            mt_stmt = select(McpServerToolDB.id, McpServerToolDB.name).where(McpServerToolDB.id.in_(mcp_tool_ids))
            for tid, tname in (await db.execute(mt_stmt)).all():
                if tid and tname:
                    tool_names[("MCP_TOOL", str(tid))] = str(tname)
        if wf_tool_ids:
            wt_stmt = select(WorkflowDB.id, WorkflowDB.name).where(WorkflowDB.id.in_(wf_tool_ids))
            if target_tenant_id:
                wt_stmt = wt_stmt.where(WorkflowDB.customer_id == target_tenant_id)
            for tid, tname in (await db.execute(wt_stmt)).all():
                if tid and tname:
                    tool_names[("WORKFLOW_AS_TOOL", str(tid))] = str(tname)

        for wf_id, ttype, tid in binding_rows:
            if not wf_id or not tid:
                continue
            tid_s = str(tid)
            ttype_s = str(ttype)
            label = tool_names.get((ttype_s, tid_s), tid_s)
            lst = tools_by_wf.setdefault(wf_id, [])
            if label not in lst:
                lst.append(label)
            d_lst = tool_details_by_wf.setdefault(wf_id, [])
            if not any(d.id == tid_s and d.target_type == ttype_s for d in d_lst):
                d_lst.append(StudioAttachedToolRef(id=tid_s, name=label, target_type=ttype_s))

    # 2. Bound LLM profile / model lookup via WorkflowNodePropertyDB (projected columns)
    prop_res = await db.execute(
        select(WorkflowNodePropertyDB.workflow_id, WorkflowNodePropertyDB.properties).where(
            WorkflowNodePropertyDB.workflow_id.in_(workflow_ids)
        )
    )
    wf_profile_refs: Dict[str, str] = {}
    wf_direct_models: Dict[str, str] = {}
    for wf_id, props in prop_res.all():
        if not isinstance(props, dict) or wf_id in wf_profile_refs:
            continue
        # Support canonical and legacy profile binding property keys
        pid = (
            props.get("llm_profile_id")
            or props.get("llm_profile")
            or props.get("profile_id")
            or props.get("profile_name")
        )
        if pid and str(pid).strip():
            wf_profile_refs[wf_id] = str(pid).strip()
        elif props.get("model") and str(props.get("model")).strip():
            wf_direct_models[wf_id] = str(props.get("model")).strip()

    # 2b. Standalone Agent model profile (`definition["agent_config"]["model_profile_id"]`)
    missing_model_ids = [wf_id for wf_id in workflow_ids if wf_id not in wf_profile_refs and wf_id not in wf_direct_models]
    if missing_model_ids:
        def_stmt = select(WorkflowDB.id, WorkflowDB.definition).where(WorkflowDB.id.in_(missing_model_ids))
        if target_tenant_id:
            def_stmt = def_stmt.where(WorkflowDB.customer_id == target_tenant_id)
        for wf_id, defn in (await db.execute(def_stmt)).all():
            if not isinstance(defn, dict):
                continue
            agent_cfg = defn.get("agent_config")
            if isinstance(agent_cfg, dict):
                pid = agent_cfg.get("model_profile_id")
                if pid and str(pid).strip():
                    wf_profile_refs[str(wf_id)] = str(pid).strip()

    # Resolve LLMProfileDB names/models for referenced profile IDs without leaking raw UUIDs
    profile_label_map: Dict[str, Tuple[str, Optional[str]]] = {}
    profile_name_map: Dict[str, Optional[str]] = {}
    if wf_profile_refs:
        prof_stmt = select(LLMProfileDB.id, LLMProfileDB.name, LLMProfileDB.settings)
        if target_tenant_id:
            prof_stmt = prof_stmt.where(LLMProfileDB.customer_id == target_tenant_id)
        prof_res = await db.execute(prof_stmt)
        for pid, pname, psettings in prof_res.all():
            model_name = None
            if isinstance(psettings, dict):
                gen = psettings.get("generation")
                llm_cfg = psettings.get("llm_config")
                if isinstance(gen, dict) and gen.get("model"):
                    model_name = str(gen.get("model")).strip()
                elif isinstance(llm_cfg, dict) and llm_cfg.get("model"):
                    model_name = str(llm_cfg.get("model")).strip()
                elif psettings.get("model"):
                    model_name = str(psettings.get("model")).strip()
            pname_clean = str(pname).strip() if pname else None
            # Never fall back to raw profile UUID when both model_name and pname are absent
            display = model_name or pname_clean
            profile_label_map[str(pid)] = (str(pid), display)
            profile_name_map[str(pid)] = pname_clean
            if pname:
                profile_label_map[str(pname)] = (str(pid), display)
                profile_name_map[str(pname)] = pname_clean

    for wf_id in workflow_ids:
        if wf_id in wf_profile_refs:
            ref = wf_profile_refs[wf_id]
            if ref in profile_label_map:
                model_by_wf[wf_id] = profile_label_map[ref]
                profile_names_by_wf[wf_id] = profile_name_map.get(ref)
            else:
                # Keep bound_profile_id for internal reference, omit raw unresolved UUID from display
                model_by_wf[wf_id] = (ref, None)
        elif wf_id in wf_direct_models:
            model_by_wf[wf_id] = (None, wf_direct_models[wf_id])

    return tools_by_wf, model_by_wf, tool_details_by_wf, profile_names_by_wf


async def _load_user_pinned_ids(db: AsyncSession, user_id: str) -> set[str]:
    res = await db.execute(
        select(UserPinnedAssetDB.workflow_id).where(UserPinnedAssetDB.user_id == user_id)
    )
    return {str(row[0]) for row in res.all() if row[0]}


def _aggregate_trace_stats_by_workflow(traces: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    stats: Dict[str, Dict[str, Any]] = {}
    for t in traces:
        wid = str(t.get("workflow_id") or "")
        if not wid:
            continue
        entry = stats.setdefault(
            wid,
            {
                "count": 0,
                "latency_sum": 0.0,
                "last_status": None,
                "last_ts": -1.0,
            },
        )
        entry["count"] += 1
        entry["latency_sum"] += float(t.get("latency_ms") or 0.0)
        ts = float(t.get("timestamp") or t.get("start_time") or 0.0)
        if ts >= entry["last_ts"]:
            entry["last_ts"] = ts
            entry["last_status"] = _normalize_trace_status(t.get("status"), t.get("violations"))
    return stats


def _row_to_asset_summary(
    row: Any,
    tools_by_wf: Dict[str, List[str]],
    model_by_wf: Dict[str, Tuple[Optional[str], Optional[str]]],
    pinned_ids: set[str],
    trace_stats: Dict[str, Dict[str, Any]],
    tool_details_by_wf: Optional[Dict[str, List[StudioAttachedToolRef]]] = None,
    profile_names_by_wf: Optional[Dict[str, Optional[str]]] = None,
) -> StudioAssetSummary:
    wid = str(row["id"])
    attached = tools_by_wf.get(wid, [])
    attached_detail = (tool_details_by_wf or {}).get(wid, [])
    prof_id, model_label = model_by_wf.get(wid, (None, None))
    prof_name = (profile_names_by_wf or {}).get(wid)
    tstat = trace_stats.get(wid)
    avg_lat = round(tstat["latency_sum"] / tstat["count"], 2) if tstat and tstat["count"] > 0 else None
    last_iso = (
        datetime.fromtimestamp(tstat["last_ts"], tz=timezone.utc).isoformat()
        if tstat and tstat["last_ts"] > 0
        else None
    )
    raw_type = str(row["asset_type"] or "workflow").lower()
    asset_type = "agent" if raw_type == "agent" else "workflow"

    return StudioAssetSummary(
        id=wid,
        name=row["name"] or wid,
        description=row["description"] or "",
        asset_type=asset_type,
        version=int(row["version"] or 1),
        is_enabled=bool(row["is_enabled"]),
        is_runnable=bool(row["is_runnable"]) if row["is_runnable"] is not None else True,
        category=row["category"] or "default",
        tags=list(row["tags"] or []) if isinstance(row["tags"], list) else [],
        customer_id=str(row["customer_id"]) if row["customer_id"] is not None else None,
        user_id=str(row["user_id"]) if row["user_id"] is not None else None,
        updated_at=row["updated_at"],
        created_at=row["created_at"],
        bound_model=model_label,
        bound_profile_id=prof_id,
        bound_profile_name=prof_name,
        attached_tools=attached,
        attached_tools_detail=attached_detail,
        attached_tools_count=len(attached),
        is_pinned=wid in pinned_ids,
        last_run_status=tstat["last_status"] if tstat else None,
        last_run_at=last_iso,
        avg_latency_ms_24h=avg_lat,
        runs_24h=tstat["count"] if tstat else 0,
    )


async def get_studio_overview(
    db: AsyncSession,
    current_user: User,
    requested_customer_id: Optional[str] = None,
) -> StudioOverviewResponse:
    target_tenant_id = resolve_tenant_scope(current_user, requested_customer_id)
    cache_scope = target_tenant_id or "all"
    cache_entity = f"u:{current_user.id}"

    cached = await studio_cache.get_json("overview", cache_scope, cache_entity)
    if cached:
        return StudioOverviewResponse.model_validate(cached)

    # Tenant metadata (explicit projection)
    tenant_name: Optional[str] = None
    tenant_domain: Optional[str] = None
    if target_tenant_id:
        t_res = await db.execute(
            select(CustomerDB.name, CustomerDB.domain).where(CustomerDB.id == target_tenant_id)
        )
        t_row = t_res.first()
        if t_row:
            tenant_name, tenant_domain = t_row[0], t_row[1]

    # Projected workflow list (zero definition JSON / edges blob)
    wf_stmt = select(
        WorkflowDB.id,
        WorkflowDB.name,
        WorkflowDB.description,
        WorkflowDB.version,
        WorkflowDB.category,
        WorkflowDB.is_enabled,
        WorkflowDB.is_runnable,
        WorkflowDB.asset_type,
        WorkflowDB.tags,
        WorkflowDB.customer_id,
        WorkflowDB.user_id,
        WorkflowDB.updated_at,
        WorkflowDB.created_at,
    )
    if target_tenant_id is not None:
        wf_stmt = wf_stmt.where(WorkflowDB.customer_id == target_tenant_id)
    wf_rows = (await db.execute(wf_stmt)).mappings().all()

    active_agents = total_agents = active_workflows = total_workflows = 0
    wf_meta_map: Dict[str, Tuple[str, str]] = {}
    for r in wf_rows:
        atype = "agent" if str(r["asset_type"] or "workflow").lower() == "agent" else "workflow"
        wf_meta_map[str(r["id"])] = (r["name"] or str(r["id"]), atype)
        if atype == "agent":
            total_agents += 1
            if r["is_enabled"]:
                active_agents += 1
        else:
            total_workflows += 1
            if r["is_enabled"]:
                active_workflows += 1

    # Entitled base tools count
    base_tools_count = await _count_entitled_base_tools(db, current_user, target_tenant_id)
    # Unified Tools KPI: count v2 TenantToolDB tools (+ RUNNABLE TenantNodeConfigDB) for this tenant
    from app.models.db_models import TenantNodeConfigDB, TenantToolDB

    v2_tool_q = select(func.count()).select_from(TenantToolDB)
    runnable_res_q = select(func.count()).select_from(TenantNodeConfigDB).where(
        TenantNodeConfigDB.resource_mode == "RUNNABLE"
    )
    if target_tenant_id != "all":
        v2_tool_q = v2_tool_q.where(TenantToolDB.customer_id == target_tenant_id)
        runnable_res_q = runnable_res_q.where(TenantNodeConfigDB.customer_id == target_tenant_id)
    v2_tools_count = int((await db.execute(v2_tool_q)).scalar_one() or 0)
    runnable_res_count = int((await db.execute(runnable_res_q)).scalar_one() or 0)
    configured_tools_count = v2_tools_count + runnable_res_count

    # 24h traces (batched Redis MGET)
    traces, degraded = await _fetch_scoped_traces(current_user, target_tenant_id, minutes=1440, limit=500)
    runs_24h = len(traces)
    success_24h = sum(
        1 for t in traces if _normalize_trace_status(t.get("status"), t.get("violations")) == "completed"
    )
    success_rate = round((success_24h / runs_24h) * 100.0, 1) if runs_24h > 0 else None
    avg_lat = round(sum(float(t.get("latency_ms") or 0.0) for t in traces) / runs_24h, 2) if runs_24h > 0 else 0.0

    trace_stats = _aggregate_trace_stats_by_workflow(traces)
    pinned_ids = await _load_user_pinned_ids(db, current_user.id)

    # Build Quick Launch: pinned first, backfilled with most recently run/updated up to 4 items
    def _sort_key(r: Any) -> Tuple[int, float, str]:
        wid = str(r["id"])
        is_pin = 1 if wid in pinned_ids else 0
        last_ts = trace_stats.get(wid, {}).get("last_ts", 0.0)
        upd = str(r["updated_at"] or "")
        return (is_pin, last_ts, upd)

    sorted_rows = sorted(wf_rows, key=_sort_key, reverse=True)[:4]
    quick_ids = [str(r["id"]) for r in sorted_rows]
    tools_by_wf, model_by_wf, tool_details_by_wf, profile_names_by_wf = await _load_workflow_enrichment_maps(db, quick_ids, target_tenant_id)
    quick_launch = [
        _row_to_asset_summary(r, tools_by_wf, model_by_wf, pinned_ids, trace_stats, tool_details_by_wf, profile_names_by_wf)
        for r in sorted_rows
    ]

    # Sort strictly in reverse chronological order before taking top 10 recent executions
    all_overview_runs = sorted(
        (_trace_to_run_summary(t, wf_meta_map) for t in traces),
        key=lambda r: r.timestamp or 0.0,
        reverse=True,
    )
    recent_runs = all_overview_runs[:10]

    from app.api.studio import mcp_servers_service

    mcp_servers_count = await mcp_servers_service.count_effective_mcp_servers(
        db, current_user, target_tenant_id
    )

    response = StudioOverviewResponse(
        tenant_id=target_tenant_id,
        tenant_name=tenant_name,
        tenant_domain=tenant_domain,
        kpis=StudioKpiSummary(
            active_agents=active_agents,
            total_agents=total_agents,
            active_workflows=active_workflows,
            total_workflows=total_workflows,
            base_tools_count=base_tools_count,
            configured_tools_count=configured_tools_count,
            mcp_servers_count=mcp_servers_count,
            runs_24h=runs_24h,
            success_rate_24h=success_rate,
            avg_latency_ms_24h=avg_lat,
        ),
        quick_launch=quick_launch,
        recent_runs=recent_runs,
        traces_degraded=degraded,
    )
    await studio_cache.set_json("overview", cache_scope, cache_entity, response.model_dump(), ttl_seconds=30)
    return response


async def list_studio_assets(
    db: AsyncSession,
    current_user: User,
    asset_type: str = "all",
    scope: str = "all",
    status_filter: str = "all",
    model_profile_id: Optional[str] = None,
    q: Optional[str] = None,
    requested_customer_id: Optional[str] = None,
    limit: int = 24,
    offset: int = 0,
) -> StudioAssetListResponse:
    target_tenant_id = resolve_tenant_scope(current_user, requested_customer_id)

    stmt = select(
        WorkflowDB.id,
        WorkflowDB.name,
        WorkflowDB.description,
        WorkflowDB.version,
        WorkflowDB.category,
        WorkflowDB.is_enabled,
        WorkflowDB.is_runnable,
        WorkflowDB.asset_type,
        WorkflowDB.tags,
        WorkflowDB.customer_id,
        WorkflowDB.user_id,
        WorkflowDB.updated_at,
        WorkflowDB.created_at,
    )
    if target_tenant_id is not None:
        stmt = stmt.where(WorkflowDB.customer_id == target_tenant_id)
    if asset_type in ("agent", "workflow"):
        stmt = stmt.where(WorkflowDB.asset_type == asset_type)
    if scope == "mine":
        stmt = stmt.where(WorkflowDB.user_id == current_user.id)
    if status_filter == "enabled":
        stmt = stmt.where(WorkflowDB.is_enabled == True)
    elif status_filter == "disabled":
        stmt = stmt.where(WorkflowDB.is_enabled == False)

    stmt = stmt.order_by(WorkflowDB.updated_at.desc(), WorkflowDB.name.asc())
    all_rows = (await db.execute(stmt)).mappings().all()

    # Optional text search across name, description, and JSON tags
    q_norm = (q or "").strip().lower()
    if q_norm:
        filtered_rows = []
        for r in all_rows:
            haystack = " ".join(
                [
                    str(r["name"] or ""),
                    str(r["description"] or ""),
                    " ".join(str(t) for t in (r["tags"] or []) if isinstance(r["tags"], list)),
                ]
            ).lower()
            if q_norm in haystack:
                filtered_rows.append(r)
        all_rows = filtered_rows

    all_ids = [str(r["id"]) for r in all_rows]
    tools_by_wf, model_by_wf, tool_details_by_wf, profile_names_by_wf = await _load_workflow_enrichment_maps(db, all_ids, target_tenant_id)

    # Filter by model_profile_id if requested
    if model_profile_id and model_profile_id not in ("all", "null", "undefined"):
        all_rows = [
            r
            for r in all_rows
            if model_by_wf.get(str(r["id"]), (None, None))[0] == model_profile_id
            or model_by_wf.get(str(r["id"]), (None, None))[1] == model_profile_id
        ]

    total = len(all_rows)
    page_rows = all_rows[offset : offset + limit]

    pinned_ids = await _load_user_pinned_ids(db, current_user.id)
    traces, _ = await _fetch_scoped_traces(current_user, target_tenant_id, minutes=1440, limit=500)
    trace_stats = _aggregate_trace_stats_by_workflow(traces)

    items = [
        _row_to_asset_summary(r, tools_by_wf, model_by_wf, pinned_ids, trace_stats, tool_details_by_wf, profile_names_by_wf)
        for r in page_rows
    ]

    # Fetch available LLM profiles for the filter dropdown (projected columns only)
    prof_stmt = select(LLMProfileDB.id, LLMProfileDB.name)
    if target_tenant_id is not None:
        prof_stmt = prof_stmt.where(LLMProfileDB.customer_id == target_tenant_id)
    prof_stmt = prof_stmt.order_by(LLMProfileDB.name.asc()).limit(100)
    available_models = [
        {"id": str(pid), "name": str(pname)}
        for pid, pname in (await db.execute(prof_stmt)).all()
    ]

    return StudioAssetListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        available_models=available_models,
    )


async def get_studio_asset_profile(
    db: AsyncSession,
    current_user: User,
    workflow_id: str,
    minutes: int = 1440,
    limit: int = 25,
    offset: int = 0,
) -> StudioAssetProfileResponse:
    wf_stmt = select(
        WorkflowDB.id,
        WorkflowDB.name,
        WorkflowDB.description,
        WorkflowDB.version,
        WorkflowDB.category,
        WorkflowDB.is_enabled,
        WorkflowDB.is_runnable,
        WorkflowDB.asset_type,
        WorkflowDB.tags,
        WorkflowDB.customer_id,
        WorkflowDB.user_id,
        WorkflowDB.updated_at,
        WorkflowDB.created_at,
    ).where(WorkflowDB.id == workflow_id)
    if not is_system_admin(current_user):
        wf_stmt = wf_stmt.where(WorkflowDB.customer_id == current_user.customer_id)

    row = (await db.execute(wf_stmt)).mappings().one_or_none()
    if not row:
        # Uniform 404 prevents cross-tenant existence disclosure (IDOR protection)
        raise HTTPException(status_code=404, detail="Workflow or Agent not found")

    tenant_scope = str(row["customer_id"]) if row["customer_id"] is not None else None
    tools_by_wf, model_by_wf, tool_details_by_wf, profile_names_by_wf = await _load_workflow_enrichment_maps(db, [workflow_id], tenant_scope)
    pinned_ids = await _load_user_pinned_ids(db, current_user.id)

    traces, degraded = await _fetch_scoped_traces(
        current_user,
        tenant_scope,
        minutes=minutes,
        workflow_id=workflow_id,
        limit=500,
    )
    trace_stats = _aggregate_trace_stats_by_workflow(traces)
    asset = _row_to_asset_summary(row, tools_by_wf, model_by_wf, pinned_ids, trace_stats, tool_details_by_wf, profile_names_by_wf)

    latencies = sorted(float(t.get("latency_ms") or 0.0) for t in traces)
    total_runs = len(traces)
    success_count = sum(
        1 for t in traces if _normalize_trace_status(t.get("status"), t.get("violations")) == "completed"
    )
    running_count = sum(
        1 for t in traces if _normalize_trace_status(t.get("status"), t.get("violations")) == "running"
    )
    failure_count = total_runs - success_count - running_count
    total_tokens = sum(_extract_trace_tokens(t) for t in traces)

    # Per-node / tool utilization breakdown across all traces in window
    tool_acc: Dict[str, Dict[str, Any]] = {}
    iterations_sum = 0
    for t in traces:
        steps = t.get("agents_executed") or []
        if isinstance(steps, list):
            iterations_sum += max(1, len(steps))
            for step in steps:
                if not isinstance(step, dict):
                    continue
                n_name = str(step.get("agent_name") or step.get("node_id") or "unknown")
                n_label = str(step.get("label") or n_name)
                meta = step.get("metadata") or {}
                s_lat = float(meta.get("latency_ms") or 0.0)
                s_status = str(step.get("status") or meta.get("status") or "success").lower()
                is_fail = s_status in ("failure", "exception", "error", "failed")
                acc = tool_acc.setdefault(
                    n_name,
                    {"label": n_label, "calls": 0, "latency_sum": 0.0, "failures": 0},
                )
                acc["calls"] += 1
                acc["latency_sum"] += s_lat
                if is_fail:
                    acc["failures"] += 1

    tool_utilization = sorted(
        [
            StudioToolUtilization(
                node_name=name,
                label=data["label"],
                calls=data["calls"],
                avg_latency_ms=round(data["latency_sum"] / data["calls"], 2) if data["calls"] else 0.0,
                failure_count=data["failures"],
                failure_rate_pct=round((data["failures"] / data["calls"]) * 100.0, 1) if data["calls"] else 0.0,
            )
            for name, data in tool_acc.items()
        ],
        key=lambda x: (-x.calls, x.node_name),
    )

    wf_meta_map = {workflow_id: (asset.name, asset.asset_type)}
    sorted_profile_runs = sorted(
        (_trace_to_run_summary(t, wf_meta_map) for t in traces),
        key=lambda r: r.timestamp or 0.0,
        reverse=True,
    )
    page_runs = sorted_profile_runs[offset : offset + limit]

    metrics = StudioAssetProfileMetrics(
        total_runs=total_runs,
        success_count=success_count,
        failure_count=failure_count,
        running_count=running_count,
        success_rate_pct=round((success_count / total_runs) * 100.0, 1) if total_runs > 0 else None,
        avg_latency_ms=round(sum(latencies) / total_runs, 2) if total_runs > 0 else 0.0,
        p95_latency_ms=_compute_percentile(latencies, 95.0),
        total_tokens=total_tokens,
        avg_tokens_per_run=round(total_tokens / total_runs, 1) if total_runs > 0 else 0.0,
        avg_iterations=round(iterations_sum / total_runs, 2) if total_runs > 0 else 1.0,
        window_minutes=minutes,
    )

    return StudioAssetProfileResponse(
        asset=asset,
        metrics=metrics,
        tool_utilization=tool_utilization,
        runs=page_runs,
        total_runs_count=total_runs,
        limit=limit,
        offset=offset,
        traces_degraded=degraded,
    )


async def _count_entitled_base_tools(
    db: AsyncSession,
    current_user: User,
    target_tenant_id: Optional[str],
) -> int:
    node_stmt = select(NodeDB.name, NodeDB.customer_id).where(
        NodeDB.is_configured_tool == False,  # noqa: E712
        NodeDB.available_for_end_user == True,  # noqa: E712
    )
    node_rows = (await db.execute(node_stmt)).all()
    disabled_names: set[str] = set()
    if target_tenant_id is not None:
        cn_res = await db.execute(
            select(CustomerNodeDB.node_name, CustomerNodeDB.is_enabled).where(
                CustomerNodeDB.customer_id == target_tenant_id
            )
        )
        disabled_names = {str(name) for name, enabled in cn_res.all() if enabled is False}

    count = 0
    for name, node_cid in node_rows:
        if target_tenant_id is not None and node_cid is not None and str(node_cid) != str(target_tenant_id):
            continue
        if name in disabled_names:
            continue
        count += 1
    return count


async def list_studio_tools(
    db: AsyncSession,
    current_user: User,
    tab: str = "all",
    taxonomy: str = "all",
    q: Optional[str] = None,
    requested_customer_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> StudioToolsCatalogResponse:
    target_tenant_id = resolve_tenant_scope(current_user, requested_customer_id)
    is_sys = is_system_admin(current_user)

    from app.api.studio.tools_service import load_categories_list
    categories, cat_map = await load_categories_list(db)

    base_tools: List[StudioBaseToolSummary] = []
    if tab in ("all", "base"):
        # Projected NodeDB query (excludes secret values by stripping them before returning parameter names)
        node_stmt = select(
            NodeDB.name,
            NodeDB.label,
            NodeDB.description,
            NodeDB.node_type,
            NodeDB.category,
            NodeDB.group,
            NodeDB.icon,
            NodeDB.color,
            NodeDB.version,
            NodeDB.customer_id,
            NodeDB.input_contract,
            NodeDB.output_contract,
            NodeDB.user_properties,
            NodeDB.system_properties,
        ).where(
            NodeDB.is_configured_tool == False,  # noqa: E712
            NodeDB.available_for_end_user == True,  # noqa: E712
        ).order_by(NodeDB.label.asc(), NodeDB.name.asc())
        node_rows = (await db.execute(node_stmt)).mappings().all()

        # Tenant entitlement overrides (+ allow_node_testing flag for Create/Test gating)
        cust_node_map: Dict[str, bool] = {}
        cust_testing_map: Dict[str, bool] = {}
        if target_tenant_id is not None:
            cn_res = await db.execute(
                select(CustomerNodeDB.node_name, CustomerNodeDB.is_enabled, CustomerNodeDB.properties).where(
                    CustomerNodeDB.customer_id == target_tenant_id
                )
            )
            for n, en, props in cn_res.all():
                cust_node_map[str(n)] = bool(en)
                if isinstance(props, dict) and "allow_node_testing" in props:
                    cust_testing_map[str(n)] = bool(props.get("allow_node_testing"))

        # Usage counts across tenant workflows (single GROUP BY query)
        usage_stmt = (
            select(WorkflowNodeDB.agent_name, func.count(func.distinct(WorkflowNodeDB.workflow_id)))
            .join(WorkflowDB, WorkflowDB.id == WorkflowNodeDB.workflow_id)
            .group_by(WorkflowNodeDB.agent_name)
        )
        if target_tenant_id is not None:
            usage_stmt = usage_stmt.where(WorkflowDB.customer_id == target_tenant_id)
        usage_map = {str(name): int(cnt) for name, cnt in (await db.execute(usage_stmt)).all() if name}

        q_norm = (q or "").strip().lower()
        for r in node_rows:
            name = str(r["name"] or "")
            node_cid = r["customer_id"]
            if target_tenant_id is not None and node_cid is not None and str(node_cid) != str(target_tenant_id):
                continue
            enabled = cust_node_map.get(name, True)
            if not is_sys and not enabled:
                continue

            tax = _classify_node_taxonomy(r["node_type"], r["category"], r["group"], name)
            if taxonomy in ("triggers", "models", "tools", "agents") and tax != taxonomy:
                continue

            label = str(r["label"] or name)
            desc = str(r["description"] or "")
            if q_norm and q_norm not in f"{name} {label} {desc} {r['category'] or ''}".lower():
                continue

            # Expose only non-secret parameter names (zero secret values)
            hidden_keys = set() if is_sys else get_secret_non_admin_keys(r["system_properties"])
            param_names: List[str] = []
            for prop_bag in (r["user_properties"],):
                if isinstance(prop_bag, list):
                    for entry in prop_bag:
                        if isinstance(entry, dict) and entry.get("key"):
                            pk = str(entry["key"])
                            if pk not in hidden_keys and pk not in ("allow_node_testing", "show_in_palette"):
                                param_names.append(pk)

            cat_opt = cat_map.get(str(r["category"] or ""))
            node_type_up = str(r["node_type"] or "NODE").upper()
            base_tools.append(
                StudioBaseToolSummary(
                    name=name,
                    label=label,
                    description=desc,
                    node_type=node_type_up,
                    taxonomy=tax,  # type: ignore[arg-type]
                    category=r["category"],
                    category_label=cat_opt.label if cat_opt else None,
                    category_color=cat_opt.color if cat_opt else None,
                    can_create_tool=node_type_up != "TRIGGER" and enabled,
                    allow_node_testing=cust_testing_map.get(name, False),
                    group=r["group"],
                    icon=r["icon"],
                    color=r["color"],
                    version=r["version"],
                    is_enabled=enabled,
                    usage_count=usage_map.get(name, 0),
                    input_contract=r["input_contract"] if isinstance(r["input_contract"], dict) else {},
                    output_contract=r["output_contract"] if isinstance(r["output_contract"], dict) else {},
                    parameter_names=param_names,
                )
            )

    total_base = len(base_tools)
    paged_base = base_tools[offset : offset + limit]

    configured: List[Any] = []
    if tab in ("all", "configured"):
        from app.api.studio.tools_service import list_configured_tool_summaries
        configured = await list_configured_tool_summaries(
            db=db,
            current_user=current_user,
            target_tenant_id=target_tenant_id,
            q=q,
            cat_map=cat_map,
        )

    from app.api.studio import mcp_servers_service

    mcp_list = await mcp_servers_service.list_mcp_servers(
        db, current_user, scope="all", requested_customer_id=target_tenant_id
    )
    mcp_summaries = [
        StudioMcpServerSummary(
            id=m.id,
            name=m.name,
            endpoint_url=m.endpoint_url,
            health_status=m.tenant_health_status or m.health_status,
            discovered_tools_count=0,
            is_enabled=m.effective_enabled,
        )
        for m in mcp_list.items
    ]

    return StudioToolsCatalogResponse(
        base_tools=paged_base,
        base_tools_total=total_base,
        configured_tools=configured,
        configured_tools_total=len(configured),
        configured_tools_feature_ready=True,
        categories=categories,
        mcp_servers=mcp_summaries,
        mcp_servers_feature_ready=True,
        mcp_endpoint_path="/api/mcp",
        limit=limit,
        offset=offset,
    )


async def list_studio_runs(
    db: AsyncSession,
    current_user: User,
    minutes: int = 1440,
    workflow_id: Optional[str] = None,
    asset_type: str = "all",
    status_filter: str = "all",
    scope: str = "all",
    requested_customer_id: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> StudioRunsListResponse:
    target_tenant_id = resolve_tenant_scope(current_user, requested_customer_id)

    # Projected workflow lookup for asset names/types & filter options
    wf_stmt = select(WorkflowDB.id, WorkflowDB.name, WorkflowDB.asset_type)
    if target_tenant_id is not None:
        wf_stmt = wf_stmt.where(WorkflowDB.customer_id == target_tenant_id)
    wf_stmt = wf_stmt.order_by(WorkflowDB.name.asc())
    wf_rows = (await db.execute(wf_stmt)).all()
    wf_meta_map: Dict[str, Tuple[str, str]] = {
        str(wid): (str(wname or wid), "agent" if str(wtype or "").lower() == "agent" else "workflow")
        for wid, wname, wtype in wf_rows
    }

    traces, degraded = await _fetch_scoped_traces(
        current_user,
        target_tenant_id,
        minutes=minutes,
        workflow_id=workflow_id if workflow_id not in (None, "", "all") else None,
        limit=500,
    )

    runs = [_trace_to_run_summary(t, wf_meta_map) for t in traces]
    if asset_type in ("agent", "workflow"):
        runs = [r for r in runs if r.asset_type == asset_type]
    if status_filter in ("completed", "failed", "running"):
        runs = [r for r in runs if r.status == status_filter]
    if scope == "mine":
        runs = [r for r in runs if r.user_id == current_user.id]

    # Enforce strict reverse chronological ordering across filtered runs
    runs.sort(key=lambda r: r.timestamp or 0.0, reverse=True)

    total = len(runs)
    latencies = sorted(r.latency_ms for r in runs)
    success_count = sum(1 for r in runs if r.status == "completed")
    running_count = sum(1 for r in runs if r.status == "running")
    failure_count = total - success_count - running_count
    total_tokens = sum(r.total_tokens or 0 for r in runs)

    summary = StudioAssetProfileMetrics(
        total_runs=total,
        success_count=success_count,
        failure_count=failure_count,
        running_count=running_count,
        success_rate_pct=round((success_count / total) * 100.0, 1) if total > 0 else None,
        avg_latency_ms=round(sum(latencies) / total, 2) if total > 0 else 0.0,
        p95_latency_ms=_compute_percentile(latencies, 95.0),
        total_tokens=total_tokens,
        avg_tokens_per_run=round(total_tokens / total, 1) if total > 0 else 0.0,
        avg_iterations=1.0,
        window_minutes=minutes,
    )

    filter_options = [
        {"id": str(wid), "name": str(wname or wid), "asset_type": "agent" if str(wtype or "").lower() == "agent" else "workflow"}
        for wid, wname, wtype in wf_rows
    ]

    return StudioRunsListResponse(
        items=runs[offset : offset + limit],
        total=total,
        limit=limit,
        offset=offset,
        summary=summary,
        assets_filter_options=filter_options,
        traces_degraded=degraded,
    )


async def search_studio(
    db: AsyncSession,
    current_user: User,
    q: str,
    requested_customer_id: Optional[str] = None,
) -> StudioSearchResponse:
    target_tenant_id = resolve_tenant_scope(current_user, requested_customer_id)
    q_norm = q.strip().lower()

    wf_stmt = select(
        WorkflowDB.id,
        WorkflowDB.name,
        WorkflowDB.description,
        WorkflowDB.asset_type,
        WorkflowDB.is_enabled,
        WorkflowDB.tags,
    )
    if target_tenant_id is not None:
        wf_stmt = wf_stmt.where(WorkflowDB.customer_id == target_tenant_id)
    wf_rows = (await db.execute(wf_stmt)).mappings().all()

    agents: List[StudioSearchItem] = []
    workflows: List[StudioSearchItem] = []
    for r in wf_rows:
        haystack = " ".join(
            [
                str(r["name"] or ""),
                str(r["description"] or ""),
                " ".join(str(t) for t in (r["tags"] or []) if isinstance(r["tags"], list)),
            ]
        ).lower()
        if q_norm not in haystack:
            continue
        is_agent = str(r["asset_type"] or "workflow").lower() == "agent"
        item = StudioSearchItem(
            id=str(r["id"]),
            name=str(r["name"] or r["id"]),
            description=str(r["description"] or ""),
            kind="agent" if is_agent else "workflow",
            is_enabled=bool(r["is_enabled"]),
        )
        if is_agent and len(agents) < 5:
            agents.append(item)
        elif not is_agent and len(workflows) < 5:
            workflows.append(item)

    tools_res = await list_studio_tools(
        db=db,
        current_user=current_user,
        tab="all",
        q=q,
        requested_customer_id=requested_customer_id,
        limit=5,
        offset=0,
    )
    tools: List[StudioSearchItem] = [
        StudioSearchItem(
            id=ct.id,
            name=ct.name,
            description=ct.description,
            kind="tool",
            is_enabled=ct.is_enabled,
            subtitle="Configured Tool",
        )
        for ct in tools_res.configured_tools[:5]
    ]
    for t in tools_res.base_tools:
        if len(tools) >= 5:
            break
        tools.append(
            StudioSearchItem(
                id=t.name,
                name=t.label,
                description=t.description,
                kind="tool",
                is_enabled=t.is_enabled,
                subtitle=t.taxonomy.title(),
            )
        )

    return StudioSearchResponse(query=q.strip(), agents=agents, workflows=workflows, tools=tools)


async def pin_studio_asset(
    db: AsyncSession,
    current_user: User,
    workflow_id: str,
) -> PinAssetResponse:
    # Verify workflow exists and belongs to caller's tenant (IDOR check)
    wf_stmt = select(WorkflowDB.id, WorkflowDB.customer_id).where(WorkflowDB.id == workflow_id)
    if not is_system_admin(current_user):
        wf_stmt = wf_stmt.where(WorkflowDB.customer_id == current_user.customer_id)
    wf_row = (await db.execute(wf_stmt)).first()
    if not wf_row:
        raise HTTPException(status_code=404, detail="Workflow or Agent not found")

    wf_tenant_id = str(wf_row[1]) if wf_row[1] is not None else current_user.customer_id

    existing_stmt = select(UserPinnedAssetDB.id, UserPinnedAssetDB.pinned_at).where(
        UserPinnedAssetDB.user_id == current_user.id,
        UserPinnedAssetDB.workflow_id == workflow_id,
    )
    existing = (await db.execute(existing_stmt)).first()
    if existing:
        return PinAssetResponse(workflow_id=workflow_id, is_pinned=True, pinned_at=existing[1])

    count_res = await db.execute(
        select(func.count(UserPinnedAssetDB.id)).where(UserPinnedAssetDB.user_id == current_user.id)
    )
    current_count = int(count_res.scalar() or 0)
    if current_count >= MAX_PINS_PER_USER:
        raise HTTPException(
            status_code=400,
            detail=f"You can pin at most {MAX_PINS_PER_USER} assets to Quick Launch.",
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    pin = UserPinnedAssetDB(
        user_id=current_user.id,
        customer_id=wf_tenant_id,
        workflow_id=workflow_id,
        pinned_at=now_iso,
    )
    db.add(pin)
    await db.commit()
    await studio_cache.invalidate_tenant(wf_tenant_id)
    return PinAssetResponse(workflow_id=workflow_id, is_pinned=True, pinned_at=now_iso)


async def unpin_studio_asset(
    db: AsyncSession,
    current_user: User,
    workflow_id: str,
) -> PinAssetResponse:
    await db.execute(
        delete(UserPinnedAssetDB).where(
            UserPinnedAssetDB.user_id == current_user.id,
            UserPinnedAssetDB.workflow_id == workflow_id,
        )
    )
    await db.commit()
    await studio_cache.invalidate_tenant(current_user.customer_id)
    return PinAssetResponse(workflow_id=workflow_id, is_pinned=False, pinned_at=None)
