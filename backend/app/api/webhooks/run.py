import json
import structlog
from typing import Any, Dict
from fastapi import APIRouter, Request, HTTPException, status, Path, Depends
from app.core.database import AsyncSessionLocal
from app.models.db_models import WorkflowDB, WorkflowNodePropertyDB
from app.workflows.executor import execute_dynamic_agent, run_workflow_execution
from app.api.workflows.schemas import WorkflowExecutionResponse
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
@router.api_route("/{webhook_path:path}", methods=["GET", "POST", "PUT", "PATCH"], response_model=WorkflowExecutionResponse)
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
    from app.utils.request_utils import _mask_query_params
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

        # Ensure registry has the workflow config mapping
        node_instance._workflows[agent_node_id] = workflow_def

    # 3. Delegate execution and universal response formatting to the single core runner
    #    (PRD-EXEC-001 / FE-9). Returns only final_response; full trace stays in Redis.
    logger.info("starting_webhook_workflow_execution", path=normalized_path, workflow_id=workflow_def.get("id"))
    return await run_workflow_execution(
        workflow_dict=workflow_def,
        workflow_id=workflow_id,
        workflow_name=workflow_name,
        workflow_customer_id=workflow_def_obj.customer_id,
        workflow_is_enabled=workflow_def_obj.is_enabled,
        input_data=raw_payload,
        current_user=current_user,
        http_request=request,
        execution_mode="sync",
        source="webhook",
        request_extra={
            "webhook_path": normalized_path,
            "agent_node_id": agent_node_id,
            "trigger_agent_name": agent_name,
            # Gateway dynamic_api_guard + Bearer header check passed if we reach here.
            "auth_verified": True,
        },
        executor_fn=execute_dynamic_agent,
    )
