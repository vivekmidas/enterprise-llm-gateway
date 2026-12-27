from fastapi import APIRouter, HTTPException, Response, status, Depends, Request, Path, Query, Body
from typing import Optional, List, Tuple, Any, Dict
import json
import time
import uuid
import re
from datetime import datetime, timezone
import structlog
from app.core.types.users import User
from app.api.workflows.schemas import (
    WorkflowSaveRequest,
    WorkflowExecutionRequest,
    WorkflowExecutionResponse,
    WorkflowExportRequest,
)
from app.nodes.registry import NodesRegistry
from app.nodes.contracts import normalize_contract
from app.utils.json_sample_generator import generate_sample_json
from app.workflows.store import update_node_tokens_in_db,get_workflow_node_properties,_get_workflow_node_details
from pydantic import BaseModel, Field
from app.workflows.store import (
    load_workflow_from_store,
    list_workflows_from_store,
    update_workflow_node_properties,
    toggle_workflow_in_store,
)
from sqlalchemy import select

from app.workflows.service import save_workflow, delete_workflow, get_workflow, get_workflow_by_identifier, get_workflow_user_customer_id
from app.workflows.executor import execute_dynamic_agent, run_workflow_execution
from app.core.cache import trace_store, studio_cache
from app.workflows.class_models import WorkflowDefinition
from app.api.auth.dependencies import get_current_user, require_resource_access, dynamic_api_guard

router = APIRouter(prefix="/workflows", tags=["workflows"])
run_workflows_router = APIRouter(prefix="/run/workflows", tags=["Workflow Runs"])

logger = structlog.get_logger(__name__)


# ==============================================================================
# BLOCK COMMENT: WORKFLOW INVOCATION SPEC & SAMPLE PAYLOAD GENERATOR
# Reference: EPIC-WORKFLOW-ENDPOINT-001 / STORY-WF-INVOKE-SPEC
# Description:
#   Resolves the workflow execution URL path (/run/workflows/{customer_id}/{workflow_id}),
#   optional webhook trigger path (/webhooks/run/{base_path}), required authentication
#   headers, entry input_contract (resolved from trigger output_contract/input_contract
#   or first downstream node input_contract), and generates a ready-to-test sample JSON
#   payload from the contract.
# ==============================================================================
def _sample_from_normalized_schema(schema: Dict[str, Any]) -> Any:
    if not isinstance(schema, dict) or not schema:
        return {}
    if "default" in schema and schema["default"] is not None:
        return schema["default"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]

    fmt = str(schema.get("format") or "").lower()
    if fmt == "email":
        return "user@example.com"
    if fmt == "phone":
        return "+1-555-123-4567"
    if fmt == "credit_card":
        return "4111111111111111"
    if fmt == "uuid":
        return "550e8400-e29b-41d4-a716-446655440000"
    if fmt == "date":
        return "2026-10-19"
    if fmt == "datetime":
        return "2026-10-19T00:00:00Z"
    if fmt == "url":
        return "https://example.com"

    field_type = schema.get("type", "object")
    if isinstance(field_type, list):
        field_type = next((t for t in field_type if t != "null"), "string")

    if field_type == "object" or isinstance(schema.get("properties"), dict):
        props = schema.get("properties") or {}
        return {k: _sample_from_normalized_schema(v) for k, v in props.items()}
    if field_type == "array":
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            return [_sample_from_normalized_schema(items_schema)]
        return ["<item>"]
    if field_type in ("integer", "number"):
        return schema.get("minimum", 0)
    if field_type == "boolean":
        return True
    if field_type == "file":
        return "<file_path_or_base64>"
    return "<string>"


def _build_workflow_invocation_spec(workflow: WorkflowDefinition, fallback_customer_id: Optional[Any] = None) -> Dict[str, Any]:
    resolved_cid = workflow.customer_id if workflow.customer_id is not None else (fallback_customer_id if fallback_customer_id is not None else "default")
    nodes = workflow.nodes_structure or []
    edges = workflow.edges or []

    # Dedicated No-Graph Agents (EPIC-RESOURCE-001) have no ReactFlow nodes and are invoked via /api/studio/agents/{id}/invoke
    is_standalone_agent = (
        getattr(workflow, "asset_type", None) == "agent"
        and not nodes
        and (
            getattr(workflow, "mode", None) == "standalone_agent"
            or isinstance(getattr(workflow, "agent_config", None), dict)
        )
    )
    if is_standalone_agent:
        agent_contract = {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "User prompt or instruction for the agent"},
                "context": {"type": "object", "description": "Optional structured JSON context"},
            },
            "required": ["message"],
        }
        return {
            "method": "POST",
            "url_path": f"/api/studio/agents/{workflow.id}/invoke",
            "webhook_path": None,
            "customer_id": resolved_cid,
            "workflow_id": workflow.id,
            "workflow_name": workflow.name,
            "is_enabled": workflow.is_enabled,
            "headers": {
                "Content-Type": "application/json",
                "Authorization": "Bearer <JWT_TOKEN_OR_GW_LIVE_KEY>",
                "X-API-Key": "gw_live_<YOUR_API_KEY>",
            },
            "webhook_auth_hint": None,
            "input_contract": agent_contract,
            "normalized_contract": agent_contract,
            "sample_payload": {
                "message": "Hello, how can you help?",
                "context": {},
            },
        }

    url_path = f"/run/workflows/{resolved_cid}/{workflow.id}"
    webhook_path: Optional[str] = None
    custom_auth_header_hint: Optional[str] = None

    target_node_ids = {str(e.get("target")) for e in edges if isinstance(e, dict) and e.get("target")}

    # Locate trigger / entry node
    entry_node_dict: Optional[Dict[str, Any]] = None
    for n in nodes:
        nd = n if isinstance(n, dict) else n.model_dump()
        data = nd.get("data") or {}
        props = data.get("properties") or nd.get("properties") or {}
        node_type = str(data.get("node_type") or props.get("node_type") or nd.get("type") or "").upper()
        cat = str(data.get("category") or data.get("group") or "").upper()
        name = str(data.get("name") or nd.get("name") or "").lower()
        if node_type == "TRIGGER" or cat in ("TRIGGER", "START") or "webhook" in name or "trigger" in name:
            entry_node_dict = nd
            break

    if not entry_node_dict and nodes:
        for n in nodes:
            nd = n if isinstance(n, dict) else n.model_dump()
            if str(nd.get("id")) not in target_node_ids:
                entry_node_dict = nd
                break
        if not entry_node_dict:
            first = nodes[0]
            entry_node_dict = first if isinstance(first, dict) else first.model_dump()

    raw_contract: Dict[str, Any] = {}
    if entry_node_dict:
        e_data = entry_node_dict.get("data") or {}
        e_props = e_data.get("properties") or entry_node_dict.get("properties") or {}
        base_path = str(e_props.get("base_path") or "").strip("/")
        if base_path:
            webhook_path = f"/webhooks/run/{base_path}"

        in_c = e_data.get("input_contract") or entry_node_dict.get("input_contract") or {}
        out_c = e_data.get("output_contract") or entry_node_dict.get("output_contract") or {}
        # Trigger nodes define incoming request payload structure on output_contract (or input_contract)
        if isinstance(in_c, dict) and in_c and (in_c.get("rules") or in_c.get("properties") or any(k not in ("type", "required", "additionalProperties") for k in in_c)):
            raw_contract = in_c
        elif isinstance(out_c, dict) and out_c and (out_c.get("rules") or out_c.get("properties") or any(k not in ("type", "required", "additionalProperties") for k in out_c)):
            raw_contract = out_c

        # Fallback to first connected downstream node's input_contract
        if not raw_contract:
            entry_id = str(entry_node_dict.get("id"))
            first_edge = next((e for e in edges if isinstance(e, dict) and str(e.get("source")) == entry_id), None)
            if first_edge:
                next_id = str(first_edge.get("target"))
                for n in nodes:
                    nd = n if isinstance(n, dict) else n.model_dump()
                    if str(nd.get("id")) == next_id:
                        n_data = nd.get("data") or {}
                        cand = n_data.get("input_contract") or nd.get("input_contract") or {}
                        if isinstance(cand, dict) and cand:
                            raw_contract = cand
                        break

    normalized_schema = normalize_contract(raw_contract) if raw_contract else {}
    sample_payload: Dict[str, Any] = {}
    if isinstance(raw_contract, dict) and isinstance(raw_contract.get("rules"), list) and raw_contract["rules"]:
        try:
            sample_payload = generate_sample_json(raw_contract)
        except Exception:
            sample_payload = _sample_from_normalized_schema(normalized_schema)
    elif normalized_schema:
        sample_payload = _sample_from_normalized_schema(normalized_schema)

    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer <JWT_TOKEN_OR_GW_LIVE_KEY>",
        "X-API-Key": "gw_live_<YOUR_API_KEY>",
    }

    return {
        "method": "POST",
        "url_path": url_path,
        "webhook_path": webhook_path,
        "customer_id": resolved_cid,
        "workflow_id": workflow.id,
        "workflow_name": workflow.name,
        "is_enabled": workflow.is_enabled,
        "headers": headers,
        "webhook_auth_hint": custom_auth_header_hint,
        "input_contract": raw_contract or normalized_schema,
        "normalized_contract": normalized_schema,
        "sample_payload": sample_payload if isinstance(sample_payload, dict) else {},
    }


def _mask_sensitive_properties(properties: dict) -> dict:
    """
    ===========================================================================
    BLOCK COMMENT: MASK PROTECTED / PASSWORD PROPERTIES FOR NON-ADMIN USERS
    Reference: EPIC-PROPS-CONTRACT-001 / STORY-PROPS-001
    Description:
        Masks password/secret/token/api_key values as "••••••••" on read for
        standard workflow users while preserving non-sensitive property values.
    ===========================================================================
    """
    if not isinstance(properties, dict):
        return properties
    sensitive_tokens = (
        "password",
        "secret",
        "token",
        "api_key",
        "apikey",
        "auth_token",
        "secret_key",
        "private_key",
        "client_secret",
    )
    masked = {}
    for k, v in properties.items():
        kl = str(k or "").lower()
        if any(s in kl for s in sensitive_tokens):
            masked[k] = "••••••••" if v not in (None, "") else ""
        else:
            masked[k] = v
    return masked

# ==============================================================================
# BLOCK COMMENT: TENANT-SCOPED WORKFLOWS LIST ENDPOINT (DYNAMIC API GUARD)
# Reference: EPIC-RBAC-1TO1-001 / STORY-CANONICAL-ROUTE-PERMS-001
# Description:
#   Uses dynamic_api_guard + alias-aware require_permission("workflows:builder:view")
#   so roles with workflows:builder:view, admin:workflows:view, or workflows:view
#   are authorized for GET /workflows and GET /api/workflows.
# ==============================================================================
@router.get("", response_model=List[WorkflowDefinition])
async def get_workflows(
    customer_id: Optional[str] = Query(None, description="Filter workflows by customer_id"),
    current_user: User = Depends(dynamic_api_guard)
):
    if customer_id in ("NaN", "null", "undefined", ""):
        customer_id = None

    logger.info("get_workflows_request", tenant_id=current_user.customer_id, query_customer_id=customer_id)
    user_role = (current_user.role or "").lower()
    user_role_type = (getattr(current_user, "role_type", "") or "").lower()

    if user_role == "system_admin" or user_role_type == "system_admin":
        workflows = await list_workflows_from_store(customer_id=customer_id)
    else:
        target_cid = current_user.customer_id if current_user.customer_id is not None else customer_id
        workflows = await list_workflows_from_store(customer_id=target_cid)
    logger.info("get_workflows_response", count=len(workflows))
    return workflows


# =============================================================================
# BLOCK COMMENT: WORKFLOW TRACE OBSERVABILITY ENDPOINT (EPIC-ARCH-001)
# Allows decoupled domain plants (legal, education) and external clients to
# retrieve execution trace status, step transitions, latency, and output payload.
# Enforces tenant boundary isolation.
# Defined prior to GET /{workflow_id} to prevent path parameter collision.
# =============================================================================
@router.get("/traces/{trace_id}", response_model=dict, summary="Get workflow execution trace by ID [EPIC-ARCH-001]")
async def get_workflow_execution_trace(
    trace_id: str = Path(..., description="Trace identifier"),
    current_user: User = Depends(dynamic_api_guard)
):
    logger.info("get_workflow_trace_request", trace_id=trace_id, tenant_id=current_user.customer_id)
    trace_data = await trace_store.get_trace(trace_id)
    if not trace_data:
        raise HTTPException(status_code=404, detail=f"Trace '{trace_id}' not found")

    # Enforce tenant isolation on trace data
    trace_cust = trace_data.get("customer_id")
    if current_user.role != "system_admin" and trace_cust is not None and str(trace_cust) != str(current_user.customer_id):
        raise HTTPException(status_code=403, detail="Access denied to this trace")

    return trace_data


# =============================================================================
# BLOCK COMMENT: DOMAIN-AGNOSTIC WORKFLOW EXECUTION API (EPIC-ARCH-001)
# Main gateway execution entrypoint enabling external domain plants (e.g. Legal
# Plant, Education Plant) to execute workflows via REST API with arbitrary JSON
# input data in either synchronous or asynchronous mode.
# Validates tenant ownership, active workflow status, and returns trace IDs.
# =============================================================================
@router.post(
    "/{workflow_id}/execute",
    response_model=WorkflowExecutionResponse,
    summary="Execute workflow dynamically (Sync or Async) [EPIC-ARCH-001]"
)
async def execute_workflow_by_id(
    workflow_id: str = Path(..., description="Workflow ID, name, or slug"),
    request: Optional[WorkflowExecutionRequest] = None,
    current_user: User = Depends(dynamic_api_guard),
    http_request: Request = None,
):
    if request is None:
        request = WorkflowExecutionRequest()

    logger.info(
        "execute_workflow_request_received",
        workflow_id=workflow_id,
        tenant_id=current_user.customer_id,
        mode=request.execution_mode
    )

    # 1. Resolve workflow by ID, name, or slug
    workflow = await get_workflow_by_identifier(workflow_id)

    # 2. Delegate authorization, context capture, execution, and universal response
    #    formatting to the single core runner (PRD-EXEC-001 / FE-9).
    return await run_workflow_execution(
        workflow_dict=workflow.model_dump(),
        workflow_id=workflow.id,
        workflow_name=getattr(workflow, "name", None),
        workflow_customer_id=workflow.customer_id,
        workflow_is_enabled=workflow.is_enabled,
        input_data=request.input_data,
        current_user=current_user,
        http_request=http_request,
        execution_mode=request.execution_mode,
        trace_id=request.trace_id,
        metadata=request.metadata,
        source="api",
        executor_fn=execute_dynamic_agent,
    )


@router.post(
    "/run/{workflow_slug:path}",
    response_model=WorkflowExecutionResponse,
    deprecated=True,
    summary="[Deprecated] Alias to execute workflow by slug/name [EPIC-ARCH-001]"
)
async def execute_workflow_by_slug(
    workflow_slug: str = Path(..., description="Workflow slug or identifier"),
    request: Optional[WorkflowExecutionRequest] = None,
    current_user: User = Depends(dynamic_api_guard),
    http_request: Request = None,
):
    """Convenience alias route for decoupled domain plants invoking workflows by slug."""
    return await execute_workflow_by_id(
        workflow_id=workflow_slug.strip("/"),
        request=request,
        current_user=current_user,
        http_request=http_request,
    )


# ==============================================================================
# BLOCK COMMENT: TENANT-SCOPED DIRECT WORKFLOW EXECUTION ENDPOINT
# Reference: EPIC-WORKFLOW-ENDPOINT-001 / STORY-WF-INVOKE-URL
# Description:
#   Executes workflow via POST /run/workflows/{customer_id}/{workflow_id}.
#   1. Enforces tenant isolation (customer_id must match authenticated tenant
#      unless caller is system_admin).
#   2. Resolves workflow scoped to customer_id.
#   3. Dual payload mode: accepts either raw JSON matching the workflow's entry
#      contract directly OR a WorkflowExecutionRequest envelope.
# ==============================================================================
@run_workflows_router.post(
    "/{customer_id}/{workflow_id}",
    response_model=WorkflowExecutionResponse,
    summary="Execute tenant-scoped workflow with raw JSON payload or envelope [EPIC-WORKFLOW-ENDPOINT-001]"
)
async def execute_tenant_workflow_direct(
    customer_id: str = Path(..., description="Customer/Tenant ID"),
    workflow_id: str = Path(..., description="Workflow ID, name, or slug"),
    mode: Optional[str] = Query(None, description="Execution mode override: 'sync' or 'async'"),
    payload: Optional[Any] = Body(default=None),
    current_user: User = Depends(dynamic_api_guard),
    http_request: Request = None,
):
    # 1. Validate tenant boundary against path customer_id
    is_sysadmin = (
        (current_user.role == "system_admin" or current_user.role_type == "system_admin")
        and not current_user.api_key_id
    )
    if not is_sysadmin:
        if not current_user.customer_id:
            raise HTTPException(
                status_code=403,
                detail="Access denied: caller has no tenant association",
            )
        if customer_id != "default" and str(customer_id) != str(current_user.customer_id):
            raise HTTPException(
                status_code=403,
                detail="Access denied: path customer_id does not match authenticated tenant",
            )

    target_cid: Optional[str] = (
        str(customer_id)
        if customer_id and customer_id != "default"
        else (str(current_user.customer_id) if current_user.customer_id is not None else None)
    )

    # 2. Resolve workflow scoped to tenant
    workflow = await get_workflow_by_identifier(workflow_id, customer_id=target_cid)

    if not is_sysadmin and (
        workflow.customer_id is None
        or str(workflow.customer_id) != str(current_user.customer_id)
    ):
        raise HTTPException(status_code=403, detail="Access denied: workflow belongs to another tenant")

    # 3. Enforce API key workflow restrictions if configured
    if current_user.allowed_workflow_ids is not None:
        if workflow.id not in current_user.allowed_workflow_ids and getattr(workflow, "name", None) not in current_user.allowed_workflow_ids:
            raise HTTPException(status_code=403, detail=f"API Key is not authorized to execute workflow '{workflow.id}'")

    # 4. Check enabled status
    if not workflow.is_enabled:
        raise HTTPException(status_code=400, detail=f"Workflow '{workflow.id}' is disabled")

    # 5. Dual Payload Unwrapping: support both WorkflowExecutionRequest envelope and raw contract JSON
    envelope_keys = {"input_data", "execution_mode", "trace_id", "metadata"}
    if isinstance(payload, dict) and "input_data" in payload and set(payload.keys()).issubset(envelope_keys):
        exec_req = WorkflowExecutionRequest(
            input_data=payload.get("input_data", ""),
            execution_mode=mode or str(payload.get("execution_mode") or "sync"),
            trace_id=payload.get("trace_id"),
            metadata=payload.get("metadata") or {},
        )
    else:
        exec_req = WorkflowExecutionRequest(
            input_data=payload if payload is not None else {},
            execution_mode=mode or "sync",
        )

    return await execute_workflow_by_id(
        workflow_id=workflow.id,
        request=exec_req,
        current_user=current_user,
        http_request=http_request,
    )


# ==============================================================================
# BLOCK COMMENT: WORKFLOW BACKUP EXPORT & RESTORE/IMPORT ENDPOINTS
# Reference: EPIC-WORKFLOW-BACKUP-001
# Description:
#   Provides single and bulk workflow export into a portable JSON format.
#   Provides workflow import/restore with:
#   1. Automatic name collision handling (never overwrites; appends "(Copy)").
#   2. Fresh workflow ID assignment.
#   3. Strict tenant scoping (binds to active caller customer_id and user_id).
#   4. Node capabilities audit (marks is_runnable=False if node not permitted or unregistered).
# ==============================================================================
def _format_workflow_for_export(workflow: WorkflowDefinition) -> Dict[str, Any]:
    nodes_data = []
    for n in (workflow.nodes_structure or []):
        if hasattr(n, "model_dump"):
            nodes_data.append(n.model_dump(mode="json"))
        elif isinstance(n, dict):
            nodes_data.append(n)
        else:
            nodes_data.append(dict(n))

    return {
        "name": workflow.name,
        "description": workflow.description or "",
        "category": workflow.category or "default",
        "entry_point": workflow.entry_point or "input_guard",
        "is_enabled": workflow.is_enabled,
        "nodes": nodes_data,
        "edges": workflow.edges or [],
        "properties": workflow.properties or {},
    }


@router.post("/export", response_model=dict)
async def export_workflows(
    request: Optional[WorkflowExportRequest] = Body(default=None),
    current_user: User = Depends(dynamic_api_guard),
):
    target_cid = current_user.customer_id if current_user.role != "system_admin" else None
    selected_ids = request.workflow_ids if request and request.workflow_ids else None
    workflows_to_export: List[Dict[str, Any]] = []

    if selected_ids:
        for wid in selected_ids:
            try:
                wf = await get_workflow(wid)
                if current_user.role != "system_admin" and wf.customer_id is not None and wf.customer_id != current_user.customer_id:
                    continue
                workflows_to_export.append(_format_workflow_for_export(wf))
            except Exception as e:
                logger.warning("export_workflow_skip_failed", workflow_id=wid, error=str(e))
    else:
        all_wfs = await list_workflows_from_store(customer_id=target_cid)
        for basic_wf in all_wfs:
            try:
                full_wf = await get_workflow(basic_wf.id)
                workflows_to_export.append(_format_workflow_for_export(full_wf))
            except Exception as e:
                logger.warning("export_workflow_skip_failed", workflow_id=basic_wf.id, error=str(e))

    return {
        "version": "1.0",
        "export_type": "workflow_backup",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "count": len(workflows_to_export),
        "workflows": workflows_to_export,
    }


@router.post("/import", response_model=dict, status_code=status.HTTP_201_CREATED)
async def import_workflows(
    payload: Dict[str, Any] = Body(...),
    customer_id: Optional[str] = Query(default=None, description="Target customer/tenant ID (system_admin only)"),
    current_user: User = Depends(dynamic_api_guard),
):
    raw_items = []
    if isinstance(payload.get("workflows"), list):
        raw_items = payload["workflows"]
    elif payload.get("nodes") or payload.get("nodes_structure"):
        raw_items = [payload]
    else:
        raise HTTPException(status_code=400, detail="Invalid import payload: no workflows found.")

    if not raw_items:
        raise HTTPException(status_code=400, detail="Import payload contains an empty workflow list.")

    # ==========================================================================
    # BLOCK COMMENT: ROLE-SCOPED TENANT BINDING FOR WORKFLOW IMPORT
    # Reference: EPIC-AUTH-001 / STORY-TENANT-KEY-OWNERSHIP-001
    # Description:
    #   - `system_admin` may pass explicit target `customer_id` (via query or
    #     payload) to import workflows on behalf of a validated tenant.
    #   - Non-`system_admin` callers are strictly bound to `current_user.customer_id`
    #     and rejected with 403 on cross-tenant attempts.
    # ==========================================================================
    from app.core.database import AsyncSessionLocal
    from app.models.db_models import WorkflowDB, CustomerNodeDB, CustomerDB
    from app.nodes.registry import NodesRegistry

    is_sysadmin = (
        (current_user.role == "system_admin" or current_user.role_type == "system_admin")
        and not current_user.api_key_id
    )
    raw_explicit_cid = customer_id if customer_id is not None else payload.get("customer_id")
    explicit_cid = (
        str(raw_explicit_cid).strip()
        if raw_explicit_cid is not None and str(raw_explicit_cid).strip() not in ("", "all", "null", "undefined", "NaN")
        else None
    )

    if is_sysadmin:
        if explicit_cid:
            async with AsyncSessionLocal() as session:
                cust_chk = await session.execute(select(CustomerDB).where(CustomerDB.id == explicit_cid))
                if not cust_chk.scalar_one_or_none():
                    raise HTTPException(status_code=404, detail=f"Target tenant '{explicit_cid}' not found")
            target_customer_id = explicit_cid
        else:
            target_customer_id = current_user.customer_id
    else:
        if explicit_cid and str(explicit_cid) != str(current_user.customer_id):
            raise HTTPException(status_code=403, detail="Cannot import workflows into another tenant")
        target_customer_id = current_user.customer_id

    target_user_id = current_user.id

    # 1. Fetch existing workflow names for this tenant to handle duplicate collision
    async with AsyncSessionLocal() as session:
        stmt = select(WorkflowDB.name).where(WorkflowDB.customer_id == target_customer_id)
        existing_res = await session.execute(stmt)
        existing_names = {str(row[0]).strip().lower() for row in existing_res.fetchall() if row[0]}

        # 2. Fetch permitted customer nodes if tenant user
        allowed_customer_nodes = None
        if current_user.role != "system_admin" and target_customer_id is not None:
            c_stmt = select(CustomerNodeDB.node_name).where(
                CustomerNodeDB.customer_id == target_customer_id,
                CustomerNodeDB.is_enabled == True
            )
            c_res = await session.execute(c_stmt)
            allowed_customer_nodes = {str(row[0]) for row in c_res.fetchall() if row[0]}

    registered_nodes = set(NodesRegistry._nodes.keys())
    imported_results = []

    for item in raw_items:
        if not isinstance(item, dict):
            continue

        base_name = str(item.get("name") or "Imported Workflow").strip()

        # Name collision: NEVER overwrite. Always generate unique "(Copy)" name
        candidate_name = base_name
        if candidate_name.lower() in existing_names:
            candidate_name = f"{base_name} (Copy)"
            counter = 2
            while candidate_name.lower() in existing_names:
                candidate_name = f"{base_name} (Copy {counter})"
                counter += 1

        existing_names.add(candidate_name.lower())

        # Generate fresh workflow ID
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", candidate_name.lower()).strip("_")
        if not slug:
            slug = "workflow"
        new_workflow_id = f"{slug}_{uuid.uuid4().hex[:8]}"

        raw_nodes = item.get("nodes") or item.get("nodes_structure") or []
        edges = item.get("edges") or []
        properties = item.get("properties") or {}

        # Sanitize nodes structure
        sanitized_nodes = []
        for idx, n in enumerate(raw_nodes):
            n_dict = dict(n) if isinstance(n, dict) else (n.model_dump() if hasattr(n, "model_dump") else {})
            if not n_dict.get("id"):
                n_dict["id"] = f"node_{idx}_{uuid.uuid4().hex[:4]}"
            if not n_dict.get("type"):
                n_dict["type"] = "agent"
            sanitized_nodes.append(n_dict)

        # Handle webhook base_path collision in properties
        for nid, nprops in properties.items():
            if isinstance(nprops, dict) and "base_path" in nprops:
                bp = str(nprops.get("base_path") or "").strip("/")
                if bp:
                    nprops["base_path"] = f"{bp}_{uuid.uuid4().hex[:4]}"

        # Audit node capability / registry / permissions
        is_runnable = True
        warnings = []
        for n in sanitized_nodes:
            node_data = n.get("data") or {}
            agent_name = node_data.get("name") or n.get("name")
            if not agent_name:
                continue

            if agent_name not in registered_nodes:
                is_runnable = False
                warnings.append(f"Node '{agent_name}' is not registered in system.")
            elif allowed_customer_nodes is not None and agent_name not in allowed_customer_nodes:
                is_runnable = False
                warnings.append(f"Node '{agent_name}' is disabled or not permitted for your tenant.")

        workflow_obj = WorkflowDefinition(
            id=new_workflow_id,
            name=candidate_name,
            description=item.get("description") or "",
            category=item.get("category") or "default",
            entry_point=item.get("entry_point") or "input_guard",
            is_enabled=bool(item.get("is_enabled", True)),
            is_runnable=is_runnable,
            nodes_structure=sanitized_nodes,
            edges=edges,
            properties=properties,
            user_id=target_user_id,
            customer_id=target_customer_id,
            version="1",
        )

        try:
            await save_workflow(workflow_obj, customer_id=target_customer_id)
            imported_results.append({
                "id": new_workflow_id,
                "name": candidate_name,
                "is_runnable": is_runnable,
                "warnings": warnings,
                "status": "imported",
            })
        except Exception as e:
            logger.error("import_single_workflow_failed", name=candidate_name, error=str(e))
            imported_results.append({
                "id": new_workflow_id,
                "name": candidate_name,
                "is_runnable": False,
                "warnings": [f"Save failed: {str(e)}"],
                "status": "failed",
            })

    await studio_cache.invalidate_tenant(target_customer_id)
    return {
        "status": "success",
        "imported_count": len([r for r in imported_results if r["status"] == "imported"]),
        "failed_count": len([r for r in imported_results if r["status"] == "failed"]),
        "workflows": imported_results,
    }


# ==============================================================================
# BLOCK COMMENT: WORKFLOW / AGENT DUPLICATE (CLONE) ENDPOINT (STORY-AGENT-001)
# Clones an existing workflow or agent within strict tenant scope with a fresh
# ID, non-colliding "(Copy)" name, and suffixed webhook base_path.
# ==============================================================================
@router.post("/{workflow_id}/duplicate", response_model=dict, status_code=status.HTTP_201_CREATED)
async def duplicate_workflow(
    workflow_id: str,
    current_user: User = Depends(dynamic_api_guard),
):
    from app.core.database import AsyncSessionLocal
    from app.models.db_models import WorkflowDB, WorkflowNodePropertyDB

    is_sysadmin = (
        (current_user.role == "system_admin" or current_user.role_type == "system_admin")
        and not current_user.api_key_id
    )
    source = await get_workflow(workflow_id)
    if not is_sysadmin and (
        source.customer_id is None
        or str(source.customer_id) != str(current_user.customer_id)
    ):
        raise HTTPException(status_code=403, detail="Access denied to this workflow")

    target_customer_id = source.customer_id if is_sysadmin else current_user.customer_id

    async with AsyncSessionLocal() as session:
        # Explicit column projection for collision check
        name_res = await session.execute(
            select(WorkflowDB.name).where(WorkflowDB.customer_id == target_customer_id)
        )
        existing_names = {str(row[0]).strip().lower() for row in name_res.fetchall() if row[0]}

        # Load per-node saved properties to copy cleanly
        prop_res = await session.execute(
            select(
                WorkflowNodePropertyDB.agent_node_id,
                WorkflowNodePropertyDB.properties,
            ).where(WorkflowNodePropertyDB.workflow_id == workflow_id)
        )
        saved_props_map = {
            row[0]: dict(row[1]) if isinstance(row[1], dict) else {}
            for row in prop_res.fetchall()
            if row[0]
        }

    base_name = (source.name or "Untitled Workflow").strip()
    candidate_name = f"{base_name} (Copy)"
    counter = 2
    while candidate_name.lower() in existing_names:
        candidate_name = f"{base_name} (Copy {counter})"
        counter += 1

    slug = re.sub(r"[^a-zA-Z0-9]+", "_", candidate_name.lower()).strip("_") or "workflow"
    new_workflow_id = f"{slug}_{uuid.uuid4().hex[:8]}"

    # Suffix trigger webhook base_path on both properties bag and node data to prevent webhook collision
    cloned_properties: Dict[str, Dict[str, Any]] = {}
    for nid, nprops in {**(source.properties or {}), **saved_props_map}.items():
        copied = dict(nprops) if isinstance(nprops, dict) else {}
        if "base_path" in copied:
            bp = str(copied.get("base_path") or "").strip("/")
            if bp:
                copied["base_path"] = f"{bp}_{uuid.uuid4().hex[:4]}"
        cloned_properties[nid] = copied

    cloned_nodes = []
    for n in (source.nodes_structure or []):
        nd = n.model_dump(mode="json") if hasattr(n, "model_dump") else dict(n)
        nid = nd.get("id")
        if nid in cloned_properties and "base_path" in cloned_properties[nid]:
            if isinstance(nd.get("data"), dict) and isinstance(nd["data"].get("properties"), dict):
                nd["data"]["properties"]["base_path"] = cloned_properties[nid]["base_path"]
        cloned_nodes.append(nd)

    cloned_def = WorkflowDefinition(
        id=new_workflow_id,
        name=candidate_name,
        description=source.description or "",
        category=source.category or "default",
        entry_point=source.entry_point or "input_guard",
        is_enabled=source.is_enabled,
        is_runnable=source.is_runnable,
        asset_type=getattr(source, "asset_type", "workflow") or "workflow",
        tags=list(getattr(source, "tags", None) or []),
        nodes_structure=cloned_nodes,
        edges=list(source.edges or []),
        properties=cloned_properties,
        user_id=current_user.id,
        customer_id=target_customer_id,
        version="1",
    )

    saved = await save_workflow(cloned_def, customer_id=target_customer_id)
    await studio_cache.invalidate_tenant(target_customer_id)
    logger.info(
        "duplicate_workflow_success",
        source_workflow_id=workflow_id,
        new_workflow_id=new_workflow_id,
        tenant_id=target_customer_id,
    )
    return {
        "id": saved.get("id", new_workflow_id),
        "name": candidate_name,
        "asset_type": cloned_def.asset_type,
        "version": saved.get("version", 1),
        "customer_id": target_customer_id,
        "source_workflow_id": workflow_id,
    }


@router.get("/{workflow_id}/export", response_model=dict)
async def export_single_workflow(
    workflow_id: str,
    current_user: User = Depends(dynamic_api_guard),
):
    workflow = await get_workflow(workflow_id)
    if current_user.role != "system_admin" and workflow.customer_id is not None and workflow.customer_id != current_user.customer_id:
        raise HTTPException(status_code=403, detail="Access denied to this workflow")

    exported = _format_workflow_for_export(workflow)
    return {
        "version": "1.0",
        "export_type": "workflow_backup",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "count": 1,
        "workflows": [exported],
    }


# ==============================================================================
# BLOCK COMMENT: WORKFLOW INVOCATION SPECIFICATION ENDPOINT
# Reference: EPIC-WORKFLOW-ENDPOINT-001 / STORY-WF-INVOKE-SPEC
# Description:
#   Returns the test URL path, webhook alias path, required headers, resolved
#   entry input_contract, and sample payload for the workflow builder UI.
# ==============================================================================
@router.get("/{workflow_id}/invocation-spec", response_model=dict)
async def get_workflow_invocation_spec(
    workflow_id: str,
    current_user: User = Depends(dynamic_api_guard),
):
    workflow = await get_workflow(workflow_id)
    if current_user.role != "system_admin" and workflow.customer_id is not None and workflow.customer_id != current_user.customer_id:
        raise HTTPException(status_code=403, detail="Access denied to this workflow")
    return _build_workflow_invocation_spec(workflow, fallback_customer_id=current_user.customer_id)


@router.get("/{workflow_id}", response_model=WorkflowDefinition)
async def get_workflow_by_id(
    workflow_id: str,
    version: Optional[str] = None,
    current_user: User = Depends(dynamic_api_guard)
):
    logger.info("get_workflow_request", workflow_id=workflow_id, version=version, tenant_id=current_user.customer_id)
    try:
        workflow = await get_workflow(workflow_id, version)
        if current_user.role != "system_admin" and workflow.customer_id is not None and workflow.customer_id != current_user.customer_id:
            raise HTTPException(status_code=403, detail="Access denied to this workflow")

        # EPIC-LLM-001: Scrub secret_to_non_admin system properties (e.g. system_prompt)
        # from hydrated workflow nodes for non-system-admin users.
        if current_user.role != "system_admin":
            # WorkflowDefinition defines `nodes_structure` (and only carries `nodes` as an optional extra field)
            for node_list in (getattr(workflow, "nodes", None) or [], workflow.nodes_structure or []):
                for n in node_list:
                    data = n.get("data") if isinstance(n, dict) else getattr(n, "data", None)
                    if not isinstance(data, dict):
                        continue
                    schema = data.get("property_schema") or data.get("propertySchema") or []
                    hidden_keys = {
                        p.get("key")
                        for p in schema
                        if isinstance(p, dict) and p.get("secret_to_non_admin") is True and p.get("key")
                    }
                    if not hidden_keys:
                        continue
                    for bag_key in ("system_properties", "properties", "user_properties"):
                        bag = data.get(bag_key)
                        if isinstance(bag, dict):
                            for hk in hidden_keys:
                                bag.pop(hk, None)
                    for sch_key in ("property_schema", "propertySchema"):
                        sch = data.get(sch_key)
                        if isinstance(sch, list):
                            data[sch_key] = [
                                p for p in sch
                                if not (isinstance(p, dict) and p.get("key") in hidden_keys)
                            ]

        logger.info("get_workflow_response_success", workflow_id=workflow_id)
        return workflow
    except Exception as e:
        logger.error("get_workflow_error", workflow_id=workflow_id, version=version, error=str(e))
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{workflow_id}/nodes/{agent_node_id}/properties", response_model=dict)
async def get_node_properties(
    workflow_id: str,
    agent_node_id: str,
    current_user: User = Depends(dynamic_api_guard)
):
    logger.info("get_workflow_node_properties_request", workflow_id=workflow_id, agent_node_id=agent_node_id)
    try:
        from app.core.database import AsyncSessionLocal
        from app.workflows.store import _get_workflow_node, _get_workflow_node_details, _load_workflow_node_properties
        from app.nodes.properties import property_entries_to_dict

        async with AsyncSessionLocal() as session:
            workflow_node = await _get_workflow_node(session, workflow_id, agent_node_id)
            if not workflow_node:
                raise HTTPException(
                    status_code=404,
                    detail=f"Workflow node '{agent_node_id}' not found in workflow '{workflow_id}'",
                )
            
            # Verify authorization
            workflow = await get_workflow(workflow_id)
            if current_user.role != "system_admin" and workflow.customer_id is not None and workflow.customer_id != current_user.customer_id:
                raise HTTPException(status_code=403, detail="Access denied to this workflow")
            
            workflow_overrides = await _load_workflow_node_properties(session, workflow_id, agent_node_id)
            agent_name = str(workflow_node.agent_name) if workflow_node.agent_name else ""

            # Resolve v2 configured tool / resource metadata from workflow definition so
            # reopening a configured tool node loads its base node schema, resource config,
            # and exposed_input_schema instead of returning empty values.
            node_meta: Dict[str, Any] = {}
            for wf_n in (workflow.nodes_structure or []):
                n_dict = wf_n.model_dump() if hasattr(wf_n, "model_dump") else (wf_n if isinstance(wf_n, dict) else {})
                if str(n_dict.get("id") or "") == str(agent_node_id):
                    node_meta = n_dict.get("data") or {}
                    break
            base_node_name = str(node_meta.get("base_node_name") or agent_name)
            tool_id = node_meta.get("tool_id")
            node_config_id = node_meta.get("node_config_id") or node_meta.get("resource_id")

            db_node = await _get_workflow_node_details(session, base_node_name)
            if db_node is None and base_node_name != agent_name:
                db_node = await _get_workflow_node_details(session, agent_name)

            global_system_defaults = {}
            global_user_defaults = {}
            input_contract = {}
            output_contract = {}
            if db_node:
                global_system_defaults = property_entries_to_dict(db_node.system_properties)
                global_user_defaults = property_entries_to_dict(db_node.user_properties)
                input_contract = db_node.input_contract or {}
                output_contract = db_node.output_contract or {}

            # Merge customer overrides first (if not already done during hydration)
            from app.models.db_models import CustomerNodeDB, TenantNodeConfigDB, TenantToolDB, ToolVersionDB
            result = await session.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == workflow.customer_id,
                    CustomerNodeDB.node_name == (db_node.name if db_node else agent_name)
                )
            )
            cust_node = result.scalars().first()
            # EPIC-NLP-001 / STORY-NLP-SPACY-003: customer_nodes only gates is_enabled for nlp_query_analyzer;
            # node-level NLP config lives strictly in workflow_node_properties.
            raw_cust_props = cust_node.properties if (cust_node and cust_node.properties) else {}
            if agent_name == "nlp_query_analyzer":
                tenant_overrides = (
                    {"allow_node_testing": raw_cust_props["allow_node_testing"]}
                    if "allow_node_testing" in raw_cust_props
                    else {}
                )
            else:
                tenant_overrides = dict(raw_cust_props)

            # Hydrate tenant-scoped v2 configured tool / resource overrides & exposed schema.
            tool_locked_props: Dict[str, Any] = {}
            if workflow.customer_id is not None and tool_id:
                t_row = (
                    await session.execute(
                        select(TenantToolDB).where(
                            TenantToolDB.id == tool_id,
                            TenantToolDB.customer_id == workflow.customer_id,
                        )
                    )
                ).scalars().first()
                if t_row:
                    p_cfg = (
                        await session.execute(
                            select(TenantNodeConfigDB).where(
                                TenantNodeConfigDB.id == t_row.parent_resource_id,
                                TenantNodeConfigDB.customer_id == workflow.customer_id,
                            )
                        )
                    ).scalars().first()
                    if p_cfg and isinstance(p_cfg.system_properties, dict):
                        tenant_overrides.update(p_cfg.system_properties)
                    target_ver = int(node_meta.get("pinned_version_number") or t_row.active_version_number)
                    ver_row = (
                        await session.execute(
                            select(ToolVersionDB).where(
                                ToolVersionDB.tool_id == t_row.id,
                                ToolVersionDB.version_number == target_ver,
                            )
                        )
                    ).scalars().first()
                    if ver_row:
                        if isinstance(ver_row.locked_functional_config, dict):
                            tool_locked_props = dict(ver_row.locked_functional_config)
                            tenant_overrides.update(tool_locked_props)
                        if isinstance(ver_row.exposed_input_schema, dict) and ver_row.exposed_input_schema.get("properties"):
                            input_contract = ver_row.exposed_input_schema
            elif workflow.customer_id is not None and node_config_id:
                cfg_row = (
                    await session.execute(
                        select(TenantNodeConfigDB).where(
                            TenantNodeConfigDB.id == node_config_id,
                            TenantNodeConfigDB.customer_id == workflow.customer_id,
                        )
                    )
                ).scalars().first()
                if cfg_row and isinstance(cfg_row.system_properties, dict):
                    tenant_overrides.update(cfg_row.system_properties)
            if current_user.role != "system_admin" and workflow.customer_id is not None:
                if cust_node is not None and not cust_node.is_enabled:
                    raise HTTPException(status_code=403, detail=f"Node '{agent_name}' is disabled by your tenant administrator.")

            # ==================================================================
            # BLOCK COMMENT: DISABLED TENANT CONTRACT OVERRIDE (MANIFEST SOT)
            # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
            # Description:
            #     Node contracts are strictly governed by manifest.json / NodeDB;
            #     CustomerNodeDB contract overrides are disabled for all users.
            # ==================================================================
            # if cust_node:
            #     if cust_node.input_contract and isinstance(cust_node.input_contract, dict) and cust_node.input_contract.get("rules"):
            #         input_contract = cust_node.input_contract
            #     if cust_node.output_contract and isinstance(cust_node.output_contract, dict) and (cust_node.output_contract.get("rules") or cust_node.output_contract.get("properties")):
            #         output_contract = cust_node.output_contract

            # Merge workflow node overrides (instance-level contracts allowed strictly for TRIGGER nodes)
            from app.models.db_models import WorkflowNodePropertyDB
            from app.workflows.store import is_trigger_node
            prop_result = await session.execute(
                select(WorkflowNodePropertyDB).where(
                    WorkflowNodePropertyDB.workflow_id == workflow_id,
                    WorkflowNodePropertyDB.agent_node_id == agent_node_id,
                )
            )
            prop_row = prop_result.scalars().first()
            trigger_node = is_trigger_node(catalog_node=db_node, agent_name=agent_name)
            if prop_row and trigger_node:
                if prop_row.input_contract is not None:
                    input_contract = prop_row.input_contract

            # EPIC-PROPS-CONTRACT-001 / STORY-PROPS-001:
            # System properties provide baseline defaults; if a key is also in user_properties,
            # user_properties takes precedence (System default -> Node user_properties -> Tenant override -> Instance override)
            # and is categorized under user_properties so it is never hidden in Runtime System.
            global_user_defaults.pop("allow_node_testing", None)
            global_user_defaults.pop("show_in_palette", None)
            user_defined_keys = set(global_user_defaults.keys())
            resolved_system = {
                k: (tenant_overrides[k] if k in tenant_overrides and tenant_overrides[k] not in (None, "") else v)
                for k, v in global_system_defaults.items()
                if k not in user_defined_keys and k != "show_in_palette"
            }
            # Surface Tier-2 locked functional config (e.g. SQL query_type, query, limit)
            # in workflow node properties so clicking the node on the canvas shows its values.
            for lk, lv in tool_locked_props.items():
                if lk not in resolved_system and lk not in ("allow_node_testing", "show_in_palette"):
                    resolved_system[lk] = lv
            
            resolved_user = {}
            for k, v in global_user_defaults.items():
                if k in ("allow_node_testing", "show_in_palette"):
                    continue
                base_val = v if v not in (None, "") else global_system_defaults.get(k, v)
                if k in workflow_overrides and workflow_overrides[k] != "••••••••":
                    resolved_user[k] = workflow_overrides[k]
                elif k in tenant_overrides:
                    resolved_user[k] = tenant_overrides[k]
                else:
                    resolved_user[k] = base_val

            # Resolve allow_node_testing into system properties
            if "allow_node_testing" in workflow_overrides:
                resolved_system["allow_node_testing"] = bool(workflow_overrides["allow_node_testing"])
            elif "allow_node_testing" in tenant_overrides:
                resolved_system["allow_node_testing"] = bool(tenant_overrides["allow_node_testing"])

            # Preserve only explicit workflow-level custom keys (mapping_template, expected_output);
            # drop stale/undeclared keys from workflow_overrides/tenant_overrides when manifest exists.
            allowed_custom_keys = {"mapping_template", "expected_output"}
            if db_node is not None:
                for k in allowed_custom_keys:
                    if k in workflow_overrides and k not in resolved_user and k not in resolved_system and workflow_overrides[k] != "••••••••":
                        resolved_user[k] = workflow_overrides[k]
                    elif k in tenant_overrides and k not in resolved_user and k not in resolved_system:
                        resolved_user[k] = tenant_overrides[k]
            else:
                for k, v in workflow_overrides.items():
                    if k not in ("allow_node_testing", "show_in_palette") and k not in resolved_user and k not in resolved_system and v != "••••••••":
                        resolved_user[k] = v
                for k, v in tenant_overrides.items():
                    if k not in ("allow_node_testing", "show_in_palette") and k not in resolved_user and k not in resolved_system:
                        resolved_user[k] = v


            # ==================================================================
            # BLOCK COMMENT: UNIVERSAL ADDITIVE OUTPUT CONTRACT & NER OPTIONS
            # Reference: PRD-EXEC-001 / FE-9 & EPIC-NLP-001
            # Description:
            #     1. Builds THIS node's isolated `output_contract` strictly from
            #        its static/dynamic output contract + saved `stateable`/`required`
            #        flags (no upstream field merging).
            #     2. Populates `nlp_provider` choices from `nlp_providers` registry.
            # ==================================================================
            from app.nodes.built_in.nlp.nlp_analyzer.providers.registry import parse_nlp_providers
            from app.nodes.contracts import (
                build_node_output_contract,
                contract_from_expected_output,
            )

            saved_out_contract = prop_row.output_contract if prop_row else None
            base_output_contract: Optional[dict] = output_contract
            expected_output = resolved_user.get("expected_output")
            dynamic_output = contract_from_expected_output(expected_output)
            if dynamic_output is not None:
                base_output_contract = None

            output_contract = build_node_output_contract(
                base_output_contract=base_output_contract,
                dynamic_output_contract=dynamic_output,
                saved_output_contract=saved_out_contract,
                preserve_saved_custom_rules=trigger_node,
            )

            # Unified properties list
            resolved_properties = {**resolved_system, **resolved_user}

            # EPIC-LLM-001: Completely hide secret_to_non_admin system properties (e.g. system_prompt)
            # from non-system-admin roles before building schema or returning properties.
            from app.nodes.properties import get_secret_non_admin_keys
            hidden_admin_keys: set[str] = set()
            if current_user.role != "system_admin" and db_node:
                hidden_admin_keys = get_secret_non_admin_keys(db_node.system_properties)
                for hk in hidden_admin_keys:
                    resolved_system.pop(hk, None)
                    resolved_properties.pop(hk, None)
                    resolved_user.pop(hk, None)

            if current_user.role not in ["system_admin", "admin"]:
                resolved_properties = _mask_sensitive_properties(resolved_properties)
                resolved_user = _mask_sensitive_properties(resolved_user)
                resolved_system = _mask_sensitive_properties(resolved_system)

            # ==================================================================
            # BLOCK COMMENT: PROPERTY SCHEMA IN NODE PROPERTIES RESPONSE
            # Reference: EPIC-NODE-PROPS-UI-001 / EPIC-PROPS-CONTRACT-001 / EPIC-NLP-001
            # Description:
            #     Returns typed schema (type/label/options/multiple/description)
            #     with resolved values so Workflow Builder renders `choice`
            #     (dropdown / checkbox list) and `textarea` fields correctly.
            #     Keys present in user_properties take precedence over system_properties.
            # ==================================================================
            from app.nodes.properties import normalize_choice_entry

            def _schema_entries(raw: Any, category: str, skip_keys: Optional[set] = None) -> list:
                if not raw:
                    return []
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except Exception:
                        return []
                if not isinstance(raw, list):
                    return []
                flat_raw = []
                for r_item in raw:
                    if isinstance(r_item, list):
                        flat_raw.extend(r_item)
                    else:
                        flat_raw.append(r_item)
                out = []
                for item in flat_raw:
                    if isinstance(item, str):
                        try:
                            item = json.loads(item)
                        except Exception:
                            continue
                    if not isinstance(item, dict) or not item.get("key"):
                        continue
                    entry = normalize_choice_entry(dict(item))
                    if entry["key"] in ("allow_node_testing", "__base_node__"):
                        continue
                    if skip_keys and entry["key"] in skip_keys:
                        continue
                    if agent_name == "nlp_query_analyzer" and entry["key"] == "nlp_provider":
                        provider_keys = [p["key"] for p in parse_nlp_providers(resolved_system)]
                        entry["options"] = provider_keys
                        if not resolved_properties.get("nlp_provider") and provider_keys:
                            default_p = resolved_system.get("default_provider") or provider_keys[0]
                            resolved_properties["nlp_provider"] = default_p
                            resolved_user["nlp_provider"] = default_p
                    if entry["key"] in resolved_properties:
                        entry["value"] = resolved_properties[entry["key"]]
                    entry["category"] = category
                    out.append(entry)
                return out

            property_schema = []
            if db_node:
                user_schema = _schema_entries(db_node.user_properties, "user", skip_keys=hidden_admin_keys)
                seen_user_keys = {e["key"] for e in user_schema} | hidden_admin_keys
                property_schema.extend(user_schema)
                sys_schema = _schema_entries(db_node.system_properties, "system", skip_keys=seen_user_keys)
                property_schema.extend(sys_schema)
                seen_sys_keys = {e["key"] for e in sys_schema} | seen_user_keys
                for lk, lv in tool_locked_props.items():
                    if lk in seen_sys_keys or lk in ("allow_node_testing", "show_in_palette"):
                        continue
                    property_schema.append({
                        "key": lk,
                        "label": lk.replace("_", " ").title(),
                        "type": "textarea" if isinstance(lv, str) and len(lv) > 60 else "string",
                        "value": lv,
                        "category": "system",
                        "read_only": True,
                    })

            logger.info("get_workflow_properties_response_success", workflow_id=workflow_id)
            return {
                "user_properties": resolved_user,
                "system_properties": resolved_system,
                "system_level_properties": resolved_system,
                "properties": resolved_properties,
                "property_schema": property_schema,
                "propertySchema": property_schema,
                "input_contract": input_contract,
                "output_contract": output_contract
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("get_workflow_error", workflow_id=workflow_id, agent_node_id=agent_node_id, error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/{workflow_id}/nodes/{agent_node_id}/properties", response_model=dict)
async def update_node_properties(
    workflow_id: str,
    agent_node_id: str,
    properties: dict,
    current_user: User = Depends(dynamic_api_guard)
):
    logger.info("update_workflow_node_properties_request", workflow_id=workflow_id, agent_node_id=agent_node_id)
    
    # Verify authorization
    workflow = await get_workflow(workflow_id)
    if current_user.role != "system_admin" and workflow.customer_id is not None and workflow.customer_id != current_user.customer_id:
        raise HTTPException(status_code=403, detail="Access denied to this workflow")
        
    # Pop out label, input_contract, output_contract and allow_node_testing to store separately under their own database fields
    label = properties.pop("label", None)
    input_contract = properties.pop("input_contract", None)
    output_contract = properties.pop("output_contract", None)
    allow_node_testing = properties.pop("allow_node_testing", None)

    # Prevent standard users and customer admins from modifying system properties or updating disabled nodes
    if current_user.role != "system_admin":
        from app.core.database import AsyncSessionLocal
        from app.workflows.store import _get_workflow_node, _load_workflow_node_properties, _get_workflow_node_details
        from app.nodes.properties import property_entries_to_dict
        from app.models.db_models import CustomerNodeDB
        async with AsyncSessionLocal() as session:
            workflow_node = await _get_workflow_node(session, workflow_id, agent_node_id)
            if workflow_node:
                agent_name = workflow_node.agent_name
                if workflow.customer_id is not None:
                    cn_res = await session.execute(
                        select(CustomerNodeDB).where(
                            CustomerNodeDB.customer_id == workflow.customer_id,
                            CustomerNodeDB.node_name == agent_name
                        )
                    )
                    cust_n = cn_res.scalars().first()
                    if not cust_n or not cust_n.is_enabled:
                        raise HTTPException(status_code=403, detail=f"Node '{agent_name}' is disabled or not assigned to your tenant.")

                db_node = await _get_workflow_node_details(session, agent_name)
                existing_props = await _load_workflow_node_properties(session, workflow_id, agent_node_id)
                # Strip masked password placeholders ("••••••••") so they never overwrite stored secrets
                for mk in list(properties.keys()):
                    if properties[mk] == "••••••••":
                        if mk in existing_props:
                            properties[mk] = existing_props[mk]
                        else:
                            properties.pop(mk, None)

                if db_node and db_node.system_properties:
                    system_keys = set(property_entries_to_dict(db_node.system_properties).keys())
                    user_keys = set(property_entries_to_dict(db_node.user_properties).keys())
                    only_system_keys = system_keys - user_keys
                    if only_system_keys:
                        for k in only_system_keys:
                            if k in existing_props:
                                properties[k] = existing_props[k]
                            else:
                                properties.pop(k, None)

    # Enforce TRIGGER-only contract writes at the API boundary so standard NODE
    # contracts remain strictly locked to manifest.json (STORY-TRIGGER-CONTRACT-001).
    if input_contract is not None or output_contract is not None:
        from app.core.database import AsyncSessionLocal
        from app.workflows.store import _get_workflow_node, _get_workflow_node_details, is_trigger_node
        async with AsyncSessionLocal() as session:
            wf_node_chk = await _get_workflow_node(session, workflow_id, agent_node_id)
            if wf_node_chk:
                db_node_chk = await _get_workflow_node_details(session, wf_node_chk.agent_name)
                if not is_trigger_node(catalog_node=db_node_chk, agent_name=wf_node_chk.agent_name):
                    input_contract = None
                    output_contract = None

    return await update_workflow_node_properties(
        workflow_id, agent_node_id, properties,
        label=label, input_contract=input_contract, output_contract=output_contract,
        allow_node_testing=allow_node_testing
    )

@router.patch("/{workflow_id}/toggle", response_model=dict)
async def toggle_workflow_status(workflow_id: str, current_user: User = Depends(dynamic_api_guard)):
    logger.info("toggle_workflow_status_request", workflow_id=workflow_id)
    workflow = await get_workflow(workflow_id)
    if current_user.role != "system_admin" and workflow.customer_id is not None and workflow.customer_id != current_user.customer_id:
        raise HTTPException(status_code=403, detail="Access denied to this workflow")
    try:
        res = await toggle_workflow_in_store(workflow_id)
        await studio_cache.invalidate_tenant(workflow.customer_id)
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("", response_model=dict, status_code=status.HTTP_201_CREATED)
async def create_workflow(request: WorkflowSaveRequest, current_user: User = Depends(dynamic_api_guard)):
    # ==========================================================================
    # BLOCK COMMENT: ROLE-SCOPED TENANT BINDING ON WORKFLOW CREATE / SAVE
    # Reference: EPIC-AUTH-001 / STORY-TENANT-KEY-OWNERSHIP-001
    # Description:
    #   - Records `current_user.id` as creator (`user_id`) for audit provenance.
    #   - `system_admin` may pass explicit `request.customer_id` (validated against
    #     CustomerDB) to create/reassign a workflow on behalf of a tenant; when
    #     editing an existing workflow without passing `customer_id`, preserves
    #     the workflow's existing `customer_id` instead of overwriting it with
    #     `system_admin`'s Default Customer.
    #   - Non-`system_admin` callers are strictly bound to `current_user.customer_id`
    #     (rejects cross-tenant `customer_id` with 403 Forbidden).
    # ==========================================================================
    from app.core.database import AsyncSessionLocal
    from app.models.db_models import CustomerDB

    is_sysadmin = (
        (current_user.role == "system_admin" or current_user.role_type == "system_admin")
        and not current_user.api_key_id
    )
    explicit_cid = (
        str(request.customer_id).strip()
        if request.customer_id is not None and str(request.customer_id).strip() not in ("", "all", "null", "undefined", "NaN")
        else None
    )

    if is_sysadmin:
        if explicit_cid:
            async with AsyncSessionLocal() as session:
                cust_chk = await session.execute(select(CustomerDB).where(CustomerDB.id == explicit_cid))
                if not cust_chk.scalar_one_or_none():
                    raise HTTPException(status_code=404, detail=f"Target tenant '{explicit_cid}' not found")
            target_customer_id = explicit_cid
        else:
            existing_uid, existing_cid = await get_workflow_user_customer_id(request.id)
            target_customer_id = existing_cid if existing_cid is not None else current_user.customer_id
    else:
        if explicit_cid and str(explicit_cid) != str(current_user.customer_id):
            raise HTTPException(status_code=403, detail="Cannot create or save workflow for another tenant")
        target_customer_id = current_user.customer_id

    request.user_id = current_user.id
    request.customer_id = target_customer_id
    
    logger.info("create_workflow_request", workflow_id=request.id, name=request.name, user_id=request.user_id, tenant_id=target_customer_id)
    
    request_data = request.model_dump()

    # Create definition
    workflow = WorkflowDefinition(
        **request_data,
        version="1"
    )

    try:
        saved_workflow = await save_workflow(workflow, customer_id=target_customer_id)
        await studio_cache.invalidate_tenant(target_customer_id)
        hydrated_wf = workflow
        try:
            hydrated_wf = await get_workflow(request.id)
        except Exception:
            pass
        invocation_spec = _build_workflow_invocation_spec(hydrated_wf, fallback_customer_id=target_customer_id)
        logger.info("create_workflow_success", workflow_id=request.id)
        return {
            "id": saved_workflow.get("id"),
            "version": saved_workflow.get("version"),
            "customer_id": hydrated_wf.customer_id if hydrated_wf.customer_id is not None else target_customer_id,
            "invocation_spec": invocation_spec,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("create_workflow_error", workflow_id=request.id, error=str(e))
        raise HTTPException(status_code=500, detail=f"Failed to create workflow: {str(e)}")


@router.delete("/{workflow_id}")
async def remove_workflow(workflow_id: str, request: Request, current_user: User = Depends(dynamic_api_guard)):
    await require_resource_access("workflow", workflow_id, current_user=current_user)
    version = 1
    logger.info("remove_workflow_request", workflow_id=workflow_id, version=version, tenantr_id=current_user.customer_id)
    try:
        success = await delete_workflow(workflow_id, 1)
    except Exception as e:
        logger.error("remove_workflow_error", workflow_id=workflow_id, version=version, error=str(e))
        raise HTTPException(status_code=500, detail=f"Failed to remove workflow: {str(e)}")
    if not success:
        logger.warning("remove_workflow_not_found", workflow_id=workflow_id, version=version)
        raise HTTPException(status_code=404, detail="Workflow not found")
    await studio_cache.invalidate_tenant(current_user.customer_id)
    logger.info("remove_workflow_response", workflow_id=workflow_id, version=version, status="success")
    return Response(status_code=status.HTTP_204_NO_CONTENT)

class RefreshTokenRequest(BaseModel):
    """
    Request body for updating access and refresh tokens for a workflow node.
    """
    workflow_id: str = Field(..., description="The ID of the workflow.")
    node_id: str = Field(..., description="The ID of the specific node within the workflow.")
    access_token: str = Field(..., description="The new access token to store.")
    refresh_token: Optional[str] = Field(None, description="The new refresh token to store (optional).")
    client_secret: str = Field(..., description="The new access token to store.")

@router.put("/refresh-token", summary="Update access and refresh tokens for a workflow node")
async def refresh_node_tokens(
    request: RefreshTokenRequest,
    current_user: User = Depends(dynamic_api_guard)
):
    """
    Updates the `access_token` and `refresh_token` properties for a specific node
    within a workflow. This is typically used for OAuth flows where tokens
    need to be refreshed periodically.
    """

    logger.info("refresh_token_request_received", workflow_id=request.workflow_id, node_id=request.node_id)
    try:
        await update_node_tokens_in_db(
            workflow_id=request.workflow_id,
            node_id=request.node_id,
            client_secret=request.client_secret,
            access_token=request.access_token,
            refresh_token=request.refresh_token
        )
        logger.info("tokens_updated_successfully", workflow_id=request.workflow_id, node_id=request.node_id)
        return {"message": "Tokens updated successfully."}
    except HTTPException as e:
        logger.error("failed_to_update_tokens_http_exception", workflow_id=request.workflow_id, node_id=request.node_id, error=str(e.detail))
        raise e
    except Exception as e:
        logger.error("failed_to_update_tokens_internal_error", workflow_id=request.workflow_id, node_id=request.node_id, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update tokens: {str(e)}"
        )

@router.post("/cache/clear")
async def clear_workflow_cache(
    workflow_id: Optional[str] = None,
    current_user: User = Depends(dynamic_api_guard)
):
    """Clear cached compiled workflows. Only admins or system admins can trigger this."""
    if (
        current_user.role not in ["system_admin", "admin", "tenant_admin"]
        and current_user.role_type not in ["system_admin", "admin", "tenant_admin"]
    ):
        raise HTTPException(status_code=403, detail="Forbidden: Only admins can clear the workflow cache")
        
    from app.workflows.executor import WorkflowExecutor
    from app.core.cache import workflow_cache
    
    # If the user is a tenant admin (role == 'admin'), they should only be able to clear cache of their own workflow
    if current_user.role == "admin" and workflow_id:
        try:
            workflow = await get_workflow(workflow_id)
            if workflow.customer_id != current_user.customer_id:
                raise HTTPException(status_code=403, detail="Forbidden: You cannot clear cache for another tenant's workflow")
        except Exception:
            raise HTTPException(status_code=404, detail="Workflow not found")
            
    # Trigger central cache invalidation
    if workflow_id:
        await workflow_cache.invalidate_agent(workflow_id)
    else:
        await workflow_cache.clear_all()
        
    # Also trigger executor method
    WorkflowExecutor.clear_graph_cache(workflow_id)
    
    msg = f"Workflow graph cache cleared successfully for workflow '{workflow_id}'." if workflow_id else "Entire workflow graph cache cleared successfully."
    return {"message": msg}

@router.get("/cache/info")
async def get_workflow_cache_info(
    current_user: User = Depends(dynamic_api_guard)
):
    """Retrieve stats/info about the compiled workflow cache. Only admins or system admins can call this."""
    if (
        current_user.role not in ["system_admin", "admin", "tenant_admin"]
        and current_user.role_type not in ["system_admin", "admin", "tenant_admin"]
    ):
        raise HTTPException(status_code=403, detail="Forbidden: Only admins can inspect the workflow cache")
    
    from app.core.cache import workflow_cache
    
    # Retrieve keys from local cache
    cached_keys = list(workflow_cache._local_compiled_cache.keys())
    
    # Filter by tenant if role is admin
    if current_user.role == "admin":
        visible_keys = []
        for k in cached_keys:
            parts = k.split(":")
            if len(parts) >= 2:
                w_id = parts[1]
                try:
                    w_def = await get_workflow(w_id)
                    if w_def.customer_id == current_user.customer_id:
                        visible_keys.append(k)
                except Exception:
                    pass
        cached_keys = visible_keys
        
    return {
        "cached_count": len(cached_keys),
        "cached_keys": cached_keys,
        "redis_ttl": workflow_cache.ttl
    }

