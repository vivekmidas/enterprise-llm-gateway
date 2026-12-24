import time
import json
from fastapi import APIRouter, Query, Depends, Request
from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.models.db_models import KnowledgeBaseDB, KnowledgeDocumentDB, KnowledgeChunkDB
from app.core.cache import trace_store
from app.api.auth.dependencies import get_current_user, dynamic_api_guard
from app.core.types.users import User

router = APIRouter(prefix="/api/observability", dependencies=[Depends(dynamic_api_guard)])

def _is_sysadmin(user: User) -> bool:
    return (user.role or "").lower() == "system_admin" or (getattr(user, "role_type", None) or "").lower() == "system_admin"


def _is_tenant_admin(user: User) -> bool:
    return (user.role or "").lower() in ("admin", "tenant_admin") or (getattr(user, "role_type", None) or "").lower() == "tenant_admin"


@router.get("/traces")
async def get_traces(
    minutes: int = Query(default=30, ge=1, le=1440),
    workflow_id: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    limit: int = Query(default=100, ge=1, le=200),
    current_user: User = Depends(get_current_user)
):
    """Fetch recent traces and calculate summary metrics for the dashboard, scoped by tenant/user and workflow."""
    start_time = time.time() - (minutes * 60)

    # Enforce role-based isolation scope (STORY-AGENT-001: UUID customer_id + tenant_admin support)
    target_customer_id = None
    user_id = None

    if _is_sysadmin(current_user):
        target_customer_id = customer_id if customer_id not in (None, "", "all", "null", "undefined") else None
    elif _is_tenant_admin(current_user):
        target_customer_id = str(current_user.customer_id) if current_user.customer_id is not None else None
    else:
        user_id = current_user.id  # Owner/Creator visibility

    traces = await trace_store.get_traces_in_range(
        start_time=start_time,
        limit=limit,
        customer_id=target_customer_id,
        user_id=user_id,
        workflow_id=workflow_id
    )
    
    total_requests = len(traces)
    if total_requests > 0:
        avg_latency = sum(t.get("latency_ms", 0) for t in traces) / total_requests
        error_count = sum(
            1
            for t in traces
            if t.get("violations")
            or any(tok in str(t.get("status", "")).lower() for tok in ("error", "fail", "exception"))
        )
    else:
        avg_latency = 0
        error_count = 0

    # Group traces by workflow_id for a chart
    workflow_distribution = {}
    for t in traces:
        wid = t.get("workflow_id") or t.get("workflow_name") or "unknown"
        workflow_distribution[wid] = workflow_distribution.get(wid, 0) + 1

    return {
        "summary": {
            "total_requests": total_requests,
            "avg_latency_ms": round(avg_latency, 2),
            "error_rate": round((error_count / total_requests * 100), 2) if total_requests > 0 else 0,
            "time_range_min": minutes
        },
        "traces": traces,
        "workflow_distribution": [{"name": k, "value": v} for k, v in workflow_distribution.items()]
    }

@router.get("/traces/{trace_id}")
async def get_trace_details(
    trace_id: str,
    current_user: User = Depends(get_current_user)
):
    """Retrieve full detail for a single trace log, scoped by permissions."""
    trace_data = await trace_store.client.get(f"trace:{trace_id}")
    if not trace_data:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Trace execution not found")
        
    trace_dict = json.loads(trace_data)
    
    # Enforce role-based isolation scope
    if not _is_sysadmin(current_user):
        if _is_tenant_admin(current_user) and str(trace_dict.get("customer_id")) != str(current_user.customer_id):
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Forbidden: You cannot access execution logs of other tenants")
        elif not _is_tenant_admin(current_user) and str(trace_dict.get("user_id")) != str(current_user.id):
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Forbidden: You cannot access other users' execution logs")
            
    return trace_dict

@router.post("/traces/{trace_id}/stop")
async def stop_trace(
    trace_id: str,
    current_user: User = Depends(get_current_user)
):
    """Stop/cancel a running workflow execution task."""
    from app.workflows.executor import WorkflowExecutor
    from fastapi import HTTPException
    
    # 1. Fetch trace to verify permissions
    trace_data = await trace_store.client.get(f"trace:{trace_id}")
    if not trace_data:
        raise HTTPException(status_code=404, detail="Trace execution not found")
        
    trace_dict = json.loads(trace_data)
    
    # Enforce role-based isolation scope
    if not _is_sysadmin(current_user):
        if _is_tenant_admin(current_user) and str(trace_dict.get("customer_id")) != str(current_user.customer_id):
            raise HTTPException(status_code=403, detail="Forbidden: You cannot stop executions of other tenants")
        elif not _is_tenant_admin(current_user) and str(trace_dict.get("user_id")) != str(current_user.id):
            raise HTTPException(status_code=403, detail="Forbidden: You cannot stop other users' executions")
            
    # 2. Check if trace task is active in registry
    task = WorkflowExecutor.active_tasks.get(trace_id)
    if not task:
        raise HTTPException(status_code=400, detail="Trace is not currently running or has already finished")
        
    # 3. Cancel task
    task.cancel()
    return {"message": f"Stop signal sent to execution trace {trace_id}"}

@router.post("/traces/{trace_id}/restart")
async def restart_trace(
    trace_id: str,
    http_request: Request,
    current_user: User = Depends(get_current_user)
):
    """Restart a workflow execution using the original inputs."""
    import uuid
    from fastapi import HTTPException
    from app.workflows.executor import execute_dynamic_agent
    from app.workflows.service import get_workflow
    
    # 1. Fetch trace to retrieve inputs & configs
    trace_data = await trace_store.client.get(f"trace:{trace_id}")
    if not trace_data:
        raise HTTPException(status_code=404, detail="Trace execution not found")
        
    trace_dict = json.loads(trace_data)
    
    # Enforce role-based isolation scope
    if not _is_sysadmin(current_user):
        if _is_tenant_admin(current_user) and str(trace_dict.get("customer_id")) != str(current_user.customer_id):
            raise HTTPException(status_code=403, detail="Forbidden: You cannot restart executions of other tenants")
        elif not _is_tenant_admin(current_user) and str(trace_dict.get("user_id")) != str(current_user.id):
            raise HTTPException(status_code=403, detail="Forbidden: You cannot restart other users' executions")
            
    # 2. Extract inputs, workflow_id
    workflow_id = trace_dict.get("workflow_id")
    input_content = trace_dict.get("input")
    context = trace_dict.get("context", {})
    
    if not workflow_id:
        raise HTTPException(status_code=400, detail="Cannot restart trace: missing workflow_id in trace details")
        
    # 3. Load active workflow definition from store to get latest configs
    try:
        workflow_def = await get_workflow(workflow_id)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Target workflow not found: {str(e)}")
        
    # 4. Generate new trace_id for restarted execution
    # DESIGN CHANGE: trace_id is a plain uuid4 (consistent across all entry points)
    new_trace_id = str(uuid.uuid4())
    
    # Add restart lineage metadata and user context
    if "metadata" not in context:
        context["metadata"] = {}
    context["metadata"]["restarted_from_trace_id"] = trace_id
    
    user_data = {
        "user_id": current_user.id if current_user else None,
        "customer_id": current_user.customer_id if current_user else None,
        "role": current_user.role if current_user else None
    }
    context["user_data"] = user_data

    # DESIGN CHANGE (inbound request capture, all endpoints): the restart call's
    # own request snapshot replaces the original one (original stays in its trace).
    from app.utils.request_utils import extract_request_info
    context["request"] = extract_request_info(
        http_request,
        source="trace_restart",
        trace_id=new_trace_id,
        extra={
            "workflow_id": workflow_id,
            "restarted_from_trace_id": trace_id,
            "user_id": user_data["user_id"],
            "tenant_id": user_data["customer_id"],
            "role": user_data["role"],
        },
    )

    # 5. Execute dynamic agent in background
    import asyncio
    asyncio.create_task(
        execute_dynamic_agent(
            agent_config=workflow_def.model_dump(),
            input_content=input_content,
            trace_id=new_trace_id,
            context=context
        )
    )
    
    return {
        "message": f"Execution trace {trace_id} successfully restarted.",
        "new_trace_id": new_trace_id
    }


@router.get("/knowledge-metrics")
async def get_knowledge_metrics(
    customer_id: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Fetch counts and metadata statistics of knowledge bases, documents, chunks, and storage size."""
    # Enforce role-based isolation scope
    target_customer_id = None
    if _is_sysadmin(current_user):
        target_customer_id = customer_id if customer_id not in (None, "", "all", "null", "undefined") else None
    else:
        target_customer_id = current_user.customer_id # Admins & users are restricted to their tenant
        
    from sqlalchemy import select, func
    
    # 1. Active Knowledge Bases count
    kb_query = select(func.count(KnowledgeBaseDB.id)).where(KnowledgeBaseDB.status == "active")
    if target_customer_id is not None:
        kb_query = kb_query.where(KnowledgeBaseDB.customer_id == target_customer_id)
    kb_res = await db.execute(kb_query)
    total_kbs = kb_res.scalar() or 0
    
    # 2. Documents count grouped by status
    doc_query = select(KnowledgeDocumentDB.status, func.count(KnowledgeDocumentDB.id))
    if target_customer_id is not None:
        doc_query = doc_query.where(KnowledgeDocumentDB.customer_id == target_customer_id)
    doc_query = doc_query.group_by(KnowledgeDocumentDB.status)
    doc_res = await db.execute(doc_query)
    
    doc_stats = {"completed": 0, "pending": 0, "failed": 0, "archived": 0}
    total_docs = 0
    for status_str, count in doc_res.all():
        if status_str in doc_stats:
            doc_stats[status_str] = count
        total_docs += count
        
    # 3. Total chunks/vectors count
    chunk_query = select(func.count(KnowledgeChunkDB.id))
    if target_customer_id is not None:
        chunk_query = chunk_query.where(KnowledgeChunkDB.customer_id == target_customer_id)
    chunk_res = await db.execute(chunk_query)
    total_chunks = chunk_res.scalar() or 0
    
    # 4. Total storage size (sum of file_size)
    storage_query = select(func.sum(KnowledgeDocumentDB.file_size))
    if target_customer_id is not None:
        storage_query = storage_query.where(KnowledgeDocumentDB.customer_id == target_customer_id)
    storage_query = storage_query.where(KnowledgeDocumentDB.status != "archived")
    storage_res = await db.execute(storage_query)
    total_bytes = storage_res.scalar() or 0
    
    return {
        "total_kbs": total_kbs,
        "total_docs": total_docs,
        "documents_by_status": doc_stats,
        "total_chunks": total_chunks,
        "total_bytes": int(total_bytes)
    }


@router.get(
    "/metrics-kpi",
    response_model=__import__("app.api.observability.metrics_schemas", fromlist=["MetricsKpiResponse"]).MetricsKpiResponse,
)
async def get_metrics_kpi(
    range_preset: str = Query(default="24h", alias="range", pattern="^(30m|1h|6h|12h|18h|24h)$"),
    customer_id: Optional[str] = Query(default=None),
    workflow_id: Optional[str] = Query(default=None),
    agent_id: Optional[str] = Query(default=None),
    tools: Optional[List[str]] = Query(default=None),
    status: Optional[str] = Query(default=None),
    environment: Optional[str] = Query(default=None),
    dimension: str = Query(default="tool", pattern="^(tool|agent)$"),
    percentile: str = Query(default="p95", pattern="^(p50|p95)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Role-scoped Metrics / KPI timeseries aggregation backed by MySQL telemetry tables
    (EPIC-DASHBOARD-001 / DASH-P1-02 / #44).
    """
    import structlog
    from fastapi import HTTPException
    from app.api.observability.metrics_service import check_rate_limit, query_metrics_kpi

    is_sys = _is_sysadmin(current_user)
    is_tadmin = _is_tenant_admin(current_user)
    if not is_sys and not is_tadmin:
        raise HTTPException(status_code=403, detail="Forbidden: Admin role required for Metrics / KPI")

    # Sliding-window read rate limit to protect MySQL during auto-refresh polling (DASH-012)
    caller_key = f"metrics_kpi:{current_user.id}"
    retry_after = check_rate_limit(caller_key)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many Metrics / KPI requests. Please retry shortly.",
            headers={"Retry-After": str(retry_after)},
        )

    normalized_customer = None if customer_id in (None, "", "all", "null", "undefined") else str(customer_id)
    if is_sys:
        target_customer_id = normalized_customer
        if target_customer_id is not None:
            # Cross-tenant system_admin drill-down audit log (DASH-011)
            structlog.get_logger("enterprise_llm_gateway.audit").info(
                "system_admin_cross_tenant_metrics_view",
                actor_user_id=str(current_user.id),
                target_customer_id=target_customer_id,
                range_preset=range_preset,
            )
    else:
        own_customer = str(current_user.customer_id) if current_user.customer_id is not None else None
        if normalized_customer is not None and normalized_customer != own_customer:
            raise HTTPException(
                status_code=403,
                detail="Forbidden: Tenant admins cannot access another tenant's metrics",
            )
        target_customer_id = own_customer

    try:
        return await query_metrics_kpi(
            db,
            range_preset=range_preset,  # type: ignore[arg-type]
            target_customer_id=target_customer_id,
            include_fleet=is_sys,
            workflow_id=workflow_id,
            agent_id=agent_id,
            tools=tools,
            status=status,
            environment=environment,
            dimension=dimension,  # type: ignore[arg-type]
            latency_percentile=percentile,  # type: ignore[arg-type]
            redis_client=getattr(trace_store, "client", None),
        )
    except HTTPException:
        raise
    except Exception as exc:
        structlog.get_logger("enterprise_llm_gateway.metrics_kpi").error(
            "metrics_kpi_query_failed",
            error=str(exc),
        )
        raise HTTPException(
            status_code=503,
            detail="Telemetry storage temporarily unavailable. Please retry.",
        )