import json
import time
import uuid
import structlog
from typing import Any, Dict
from fastapi import APIRouter, Request, HTTPException, status, Path, Depends
from app.core.database import AsyncSessionLocal
from app.models.db_models import WorkflowDB, WorkflowNodePropertyDB
from app.workflows.executor import execute_dynamic_agent
from sqlalchemy import select
from app.core.types.users import User
from app.api.auth.dependencies import dynamic_api_guard

router = APIRouter(prefix="/webhooks/run", tags=["Webhook Runs"])
logger = structlog.get_logger(__name__)

def _resolve_allowed_methods(properties: Dict[str, Any]) -> list[str]:
    """Normalizes configured `allowed_methods` to uppercase HTTP verbs, defaulting to ['POST']."""
    raw = properties.get("allowed_methods") if isinstance(properties, dict) else None
    if isinstance(raw, list):
        methods = [str(m).strip().upper() for m in raw if str(m).strip()]
        return methods or ["POST"]
    if isinstance(raw, str) and raw.strip():
        methods = [m.strip().upper() for m in raw.split(",") if m.strip()]
        return methods or ["POST"]
    return ["POST"]


# ==============================================================================
# BLOCK COMMENT: UNIFIED WEBHOOK WORKFLOW TRIGGER (JWT & X-API-KEY SAFE)
# Reference: EPIC-AUTH-001 / STORY-1.3 & STORY-TRIGGER-CONTRACT-001
# ==============================================================================
@router.api_route("/{webhook_path:path}", methods=["GET", "POST", "PUT", "PATCH"])
async def execute_webhook_workflow(
    webhook_path: str = Path(..., description="The configured base path of the webhook"),
    request: Request = None,
    current_user: User = Depends(dynamic_api_guard)
):
    """
    Unified endpoint to trigger webhook-enabled workflows via JWT or X-API-Key.
    Validates execute permission, tenant ownership, and allowed_workflow_ids.
    """
    user_id = current_user.id
    tenant = current_user.customer_id
    domain = current_user.domain
    role = current_user.role
    user_status = current_user.status == "active" if current_user.status else True
    normalized_path = webhook_path.strip("/") # remove leading /, if any
    logger.info("webhook_run_received", path=normalized_path, tenant=tenant, user_id=user_id, domain=domain, role=role, user_status=user_status)

    async with AsyncSessionLocal() as session:
        # ======================================================================
        # BLOCK COMMENT: STRICT 1:1 TENANT WEBHOOK RESOLUTION
        # Reference: EPIC-AUTH-001 / STORY-TENANT-KEY-OWNERSHIP-001
        # Description:
        #   Non-system_admin callers (including all M2M API keys) must have a
        #   valid `customer_id` and can only trigger enabled workflows strictly
        #   owned by that `customer_id` (WorkflowDB.customer_id == tenant).
        # ======================================================================
        is_sysadmin = (
            (current_user.role == "system_admin" or current_user.role_type == "system_admin")
            and not current_user.api_key_id
        )
        stmt = (
            select(WorkflowDB.id, WorkflowDB.name, WorkflowNodePropertyDB.agent_name, WorkflowNodePropertyDB.agent_node_id, WorkflowNodePropertyDB.properties)
            .join(WorkflowNodePropertyDB, WorkflowNodePropertyDB.workflow_id == WorkflowDB.id)
            .where(WorkflowDB.is_enabled == True)
        )
        if not is_sysadmin:
            if not tenant:
                raise HTTPException(status_code=403, detail="Access denied: caller has no tenant association")
            stmt = stmt.where(WorkflowDB.customer_id == str(tenant))
        res = await session.execute(stmt)
        matched = None
        for workflow_id, workflow_name, agent_name, agent_node_id, properties in res.all():
            if not properties or not isinstance(properties, dict):
                continue
            other_path = properties.get("base_path", "").strip("/")
            if other_path and other_path == normalized_path:
                matched = (workflow_id, workflow_name, agent_name, agent_node_id, properties)
                break

        if not matched:
            logger.warning("webhook_route_not_found", path=normalized_path, tenant_id=tenant)
            raise HTTPException(status_code=404, detail="Webhook endpoint not found or inactive")

        workflow_id, workflow_name, agent_name, agent_node_id, properties = matched

    if current_user.allowed_workflow_ids is not None:
        if workflow_id not in current_user.allowed_workflow_ids and workflow_name not in current_user.allowed_workflow_ids:
            raise HTTPException(status_code=403, detail=f"API Key is not authorized to execute workflow '{workflow_id}'")

    # Enforce per-webhook allowed HTTP methods (STORY-TRIGGER-CONTRACT-001)
    allowed_methods = _resolve_allowed_methods(properties)
    if request.method.upper() not in allowed_methods:
        raise HTTPException(
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            detail=f"Method {request.method.upper()} not allowed for this webhook. Allowed: {', '.join(allowed_methods)}",
        )

    # Load the full workflow definition from the store
    from app.workflows.store import load_workflow_from_store
    try:
        workflow_def_obj = await load_workflow_from_store(workflow_id)
        workflow_def = workflow_def_obj.model_dump()
    except Exception as e:
        logger.error("failed_to_load_workflow", workflow_id=workflow_id, error=str(e))
        raise HTTPException(status_code=500, detail="Failed to load workflow configuration")

    # 1. Parse payload (GET maps sanitized query params; body methods parse JSON or raw text)
    from app.utils.request_utils import _mask_query_params, extract_request_info
    try:
        if request.method.upper() == "GET":
            raw_payload = json.dumps(_mask_query_params(request))
        else:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                payload_json = await request.json()
                raw_payload = json.dumps(payload_json)
            else:
                payload_bytes = await request.body()
                decoded = payload_bytes.decode("utf-8", errors="ignore")
                raw_payload = decoded if decoded.strip() else "{}"
    except Exception as e:
        logger.error("webhook_payload_parse_failed", error=str(e))
        raise HTTPException(status_code=400, detail="Invalid request payload")

    # 2. Lookup node in registry to run signature/validation check if needed
    from app.nodes.registry import NodesRegistry
    node_instance = NodesRegistry.get_node(agent_name)
    if node_instance:
        node_instance.properties = properties
        try:
            is_valid = await node_instance.validate_request(request, raw_payload)
        except Exception as e:
            logger.error("webhook_signature_validation_failed", error=str(e))
            is_valid = False

        if not is_valid:
            logger.warning("webhook_unauthorized", path=normalized_path, agent_node_id=agent_node_id)
            raise HTTPException(status_code=401, detail="Invalid webhook signature or token validation failed")

    # 3. Execute workflow
    logger.info("starting_webhook_workflow_execution", path=normalized_path, workflow_id=workflow_def.get("id"))
    try:
        # DESIGN CHANGE: trace_id is a plain uuid4 (old "{agent_name}-{epoch_sec}" collided within the same second)
        trace_id = str(uuid.uuid4())
        
        # Ensure registry has the workflow config mapping
        if node_instance:
            node_instance._workflows[agent_node_id] = workflow_def

        user_data = {
            "user_id": current_user.id,
            "customer_id": current_user.customer_id,
            "role": current_user.role,
            "status": current_user.status,
            "api_key_id": current_user.api_key_id,
        }
        # ======================================================================
        # DESIGN CHANGE (webhook request capture): sanitized inbound request
        # snapshot (both socket + forwarded IPs, HTTP, client, payload hash, auth
        # scheme w/o secrets, routing) stored at WORKFLOW level in
        # context["request"]; readable by all nodes and persisted with the trace.
        # ======================================================================
        auth_mode = str(properties.get("auth_mode") or "gateway_only").strip().lower()
        request_extra: Dict[str, Any] = {
            "webhook_path": normalized_path,
            "workflow_id": workflow_id,
            "agent_node_id": agent_node_id,
            "trigger_agent_name": agent_name,
            "user_id": user_data.get("user_id"),
            "tenant_id": user_data.get("customer_id"),
            "role": user_data.get("role"),
            "api_key_id": current_user.api_key_id,
            # Both Layer 1 (dynamic_api_guard) and Layer 2 (validate_request) passed if we reach here.
            "auth_verified": True,
        }
        if auth_mode == "custom_header":
            request_extra["auth_scheme"] = "custom_header"

        request_info = extract_request_info(
            request,
            body=await request.body(),  # cached by Starlette after json()/body()
            source="webhook",
            trace_id=trace_id,
            extra=request_extra,
        )
        context = {"user_data": user_data, "request": request_info}

        # THIS IS THE ENTRY POINT FOR THE WORKFLOW EXECUTION PROCESS
        logger.info("starting_workflow execution", workflow_id=workflow_id,tenant_id=tenant,user_id=user_id,raw_payload=raw_payload, trace_id=trace_id, context=context)
        workflow_result = await execute_dynamic_agent(
            workflow_def,
            raw_payload,
            trace_id,
            context=context
        )
        logger.info("workflow_execution_completed", workflow_id=workflow_id,tenant_id=tenant,user_id=user_id,trace_id=trace_id, result=workflow_result)
        return {
            "status": "completed",
            "agent_node_id": agent_node_id,
            "result": workflow_result,
        }
    except Exception as e:
        logger.error("webhook_workflow_execution_failed", tenant_id=user_data.get("customer_id"), workflow_def=workflow_def.get("name"),user_id=user_data.get("user_id"), error=str(e))
        raise HTTPException(status_code=500, detail=str(e))
