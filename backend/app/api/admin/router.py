# backend/app/api/admin/router.py
from fastapi import APIRouter, HTTPException, status, Depends, Response
from pydantic import BaseModel, ConfigDict, Field
from typing import List, Dict, Any, Optional
import structlog
from sqlalchemy import select, delete, update, or_
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime

import os
from app.core.config import get_settings
from app.nodes.registry import NodesRegistry
from app.nodes.base import TriggerNode
from app.nodes.built_in.webhook.base.base_webhook_agent import BaseWebhookAgent
from app.nodes.built_in.webhook.base.scheduler_agent.scheduler_node import SchedulerAgent
from app.core.database import get_db
from app.models.db_models import (
    CustomerDB, UserDB, AuditLogDB, NodeDB, CustomerNodeDB, WorkflowDB,
    WorkflowNodeDB, WorkflowNodePropertyDB, JobDB, DomainSchemaDB,
    KnowledgeBaseDB, KnowledgeCollectionDB, KnowledgeDocumentDB, KnowledgeChunkDB,
    LLMProfileDB, RetrievalConfigDB, EKPDocumentDB, EKPJobDB, EKPParagraphDB,
    EKPEntityDB, EKPRelationshipDB, EKPApprovalHistoryDB, EKPDocumentReviewDB,
    EKPAuditLogDB, SavedQueryDB, RoleDB, RolePermissionDB
)
from app.knowledge.vector_store import vector_store
from app.core.security.hash import get_password_hash
from app.api.auth.dependencies import require_system_admin, get_current_user, require_admin_or_system_admin, dynamic_api_guard
from app.core.types.users import User

router = APIRouter(prefix="/admin", tags=["Admin"], dependencies=[Depends(dynamic_api_guard)])
logger = structlog.get_logger(__name__)

@router.get("/triggers", response_model=List[Dict[str, Any]])
async def list_triggers():
    """
    Lists all registered trigger nodes and their active instances.
    """
    triggers_info = []
    for node_name, node_instance in NodesRegistry._nodes.items():
        if isinstance(node_instance, TriggerNode):
            info = {
                "name": node_instance.name,
                "description": node_instance.description,
                "version": node_instance.version,
                "category": node_instance.category,
                "node_type": node_instance.node_type,
                "properties": node_instance.properties,
                "active_instances": []
            }

            if isinstance(node_instance, BaseWebhookAgent):
                # For BaseWebhookAgent, list active endpoints
                for agent_node_id, workflow_config in node_instance._workflows.items():
                    nodes = workflow_config.get("nodes_structure", [])
                    node_data = next((n for n in nodes if n.get("id") == agent_node_id), {})
                    props = node_data.get("data", {}).get("properties") or node_instance.properties or {}
                    base_path = props.get("base_path", "").strip("/")
                    if not base_path:
                        base_path = agent_node_id
                    
                    info["active_instances"].append({
                        "agent_node_id": agent_node_id,
                        "type": "webhook",
                        "host": "gateway",
                        "port": 8000,
                        "path": f"/webhooks/run/{base_path}",
                        "status": "running" if workflow_config.get("is_enabled", True) else "stopped",
                        "workflow_id": workflow_config.get("id")
                    })
            elif isinstance(node_instance, SchedulerAgent):
                # For SchedulerAgent, list active tasks
                for agent_node_id, task in node_instance._tasks.items():
                    is_running = not task.done()
                    info["active_instances"].append({
                        "agent_node_id": agent_node_id,
                        "type": "scheduler",
                        "status": "running" if is_running else "stopped",
                        "workflow_id": node_instance._workflows.get(agent_node_id, {}).get("id")
                    })
            
            triggers_info.append(info)
    return triggers_info

@router.post("/triggers/{node_name}/activate")
async def activate_trigger_instance(node_name: str, agent_node_id: str, workflow_config: Dict[str, Any]):
    """
    Activates a specific instance of a trigger node.
    """
    node_instance = NodesRegistry.get_node(node_name)
    if not node_instance or not isinstance(node_instance, TriggerNode):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Trigger node '{node_name}' not found or is not a trigger.")
    
    try:
        await node_instance.activate(agent_node_id, workflow_config)
        return {"status": "success", "message": f"Trigger instance '{agent_node_id}' activated for node '{node_name}'."}
    except Exception as e:
        logger.error("failed_to_activate_trigger", node_name=node_name, agent_node_id=agent_node_id, error=str(e))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to activate trigger instance: {e}")

@router.post("/triggers/{node_name}/deactivate")
async def deactivate_trigger_instance(node_name: str, agent_node_id: str):
    """
    Deactivates a specific instance of a trigger node.
    """
    node_instance = NodesRegistry.get_node(node_name)
    if not node_instance or not isinstance(node_instance, TriggerNode):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Trigger node '{node_name}' not found or is not a trigger.")
    
    try:
        if hasattr(node_instance, 'deactivate'):
            await node_instance.deactivate(agent_node_id)
            return {"status": "success", "message": f"Trigger instance '{agent_node_id}' deactivated for node '{node_name}'."}
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Trigger node '{node_name}' does not support individual deactivation.")
    except Exception as e:
        logger.error("failed_to_deactivate_trigger", node_name=node_name, agent_node_id=agent_node_id, error=str(e))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to deactivate trigger instance: {e}")

@router.post("/triggers/{node_name}/stop_all")
async def stop_all_trigger_instances(node_name: str):
    """
    Stops all active instances for a given trigger node type.
    """
    node_instance = NodesRegistry.get_node(node_name)
    if not node_instance or not isinstance(node_instance, TriggerNode):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Trigger node '{node_name}' not found or is not a trigger.")
    
    try:
        if isinstance(node_instance, WebhookAgent):
            await node_instance.stop_all_servers()
        elif isinstance(node_instance, SchedulerAgent):
            for agent_node_id in list(node_instance._tasks.keys()):
                await node_instance.deactivate(agent_node_id)
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Trigger node '{node_name}' does not support stopping all instances.")
        
        return {"status": "success", "message": f"All instances for trigger node '{node_name}' stopped."}
    except Exception as e:
        logger.error("failed_to_stop_all_triggers", node_name=node_name, error=str(e))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to stop all instances for trigger node '{node_name}': {e}")


class CustomerSystemSettingsResponse(BaseModel):
    """System-level configuration flags governing customer tenant administration."""

    environment: str
    allow_bulk_tenant_delete: bool


class BulkDeleteCustomersRequest(BaseModel):
    """Strict request payload for development-only bulk tenant deletion."""

    model_config = ConfigDict(extra="forbid")
    customer_ids: List[str] = Field(..., min_length=1, max_length=200)


class BulkDeleteSkippedItem(BaseModel):
    """Details for a tenant exempted or skipped during bulk deletion."""

    id: str
    name: Optional[str] = None
    reason: str


class BulkDeleteCustomersResponse(BaseModel):
    """Summary of deleted and exempted tenants from a bulk delete operation."""

    deleted_ids: List[str]
    skipped: List[BulkDeleteSkippedItem]


def _parse_bool_flag(value: Any, field_name: str = "is_protected") -> bool:
    """Coerce bool, 0/1 ints, or 'true'/'false'/'1'/'0' strings to a strict boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1"):
            return True
        if normalized in ("false", "0"):
            return False
    raise HTTPException(
        status_code=422,
        detail=f"Invalid value for '{field_name}'. Expected true/false or 1/0.",
    )


def _is_system_customer(name: Optional[str], domain: Optional[str]) -> bool:
    """Return True if a tenant matches the built-in system account identifiers."""
    norm_name = (name or "").strip().lower()
    norm_domain = (domain or "").strip().lower()
    return norm_name in ("system", "system account", "system_account") or norm_domain in (
        "system",
        "system_account",
    )


async def _validate_customer_deletable(
    db: AsyncSession,
    customer_id: str,
) -> CustomerDB:
    """
    Validate that a customer tenant exists and is eligible for deletion.
    Raises HTTPException (400/403/404) if deletion is disallowed.
    """
    if not customer_id or customer_id.strip() == "":
        raise HTTPException(status_code=400, detail="System customer/account cannot be deleted")

    result = await db.execute(
        select(
            CustomerDB.id,
            CustomerDB.name,
            CustomerDB.domain,
            CustomerDB.is_protected,
        ).where(CustomerDB.id == customer_id)
    )
    row = result.mappings().one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Customer not found")

    if _is_system_customer(row["name"], row["domain"]):
        raise HTTPException(status_code=400, detail="System customer/account cannot be deleted")

    # STORY-TENANT-PROTECT-001: Block deletion when tenant protection lock is active
    if bool(row["is_protected"]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Protected tenant cannot be deleted. Unlock protection first.",
        )

    # Check if there are any system admin users under this customer
    sys_admin_check = await db.execute(
        select(UserDB.id).where(UserDB.customer_id == customer_id, UserDB.role == "system_admin").limit(1)
    )
    if sys_admin_check.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Customers with system admin users cannot be deleted")

    return row


async def _delete_customer_cascade(db: AsyncSession, customer_id: str) -> None:
    """
    Remove Qdrant vectors, uploaded files, child tables, roles, users, and the customer row
    for a tenant that has already passed `_validate_customer_deletable`.
    """
    # ==============================================================================
    # 1. QDRANT VECTOR DB CLEANUP
    # ==============================================================================
    try:
        logger.info(f"Deleting customer {customer_id} from Qdrant")
        col_res = await db.execute(
            select(KnowledgeCollectionDB.name).where(KnowledgeCollectionDB.customer_id == customer_id)
        )
        for coll_name in col_res.scalars().all():
            if coll_name:
                try:
                    await vector_store.delete_collection(coll_name)
                except Exception as e:
                    logger.error("qdrant_collection_delete_failed", extra={"collection": coll_name, "error": str(e)})

        try:
            await vector_store.delete_customer_points(customer_id)
        except Exception as e:
            logger.error("qdrant_customer_points_delete_failed", extra={"customer_id": customer_id, "error": str(e)})
    except Exception as e:
        logger.error("qdrant_cleanup_error", extra={"customer_id": customer_id, "error": str(e)})

    # ==============================================================================
    # 2. FILE SYSTEM CLEANUP FOR STORED DOCUMENTS
    # ==============================================================================
    try:
        logger.info(f"Deleting customer {customer_id} files from KB")
        kb_docs_res = await db.execute(
            select(KnowledgeDocumentDB.file_path).where(KnowledgeDocumentDB.customer_id == customer_id)
        )
        for file_path in kb_docs_res.scalars().all():
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception as fe:
                    logger.error("failed_to_delete_kb_file", extra={"file_path": file_path, "error": str(fe)})

        ekp_docs_res = await db.execute(
            select(EKPDocumentDB.file_path).where(EKPDocumentDB.tenant_id == customer_id)
        )
        for file_path in ekp_docs_res.scalars().all():
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception as fe:
                    logger.error("failed_to_delete_ekp_file", extra={"file_path": file_path, "error": str(fe)})
    except Exception as e:
        logger.error("file_cleanup_error", extra={"customer_id": customer_id, "error": str(e)})

    # ==============================================================================
    # 3. EKP DATA CLEANUP (CHILD TABLES FIRST TO PRESERVE FK INTEGRITY)
    # ==============================================================================
    ekp_id_res = await db.execute(select(EKPDocumentDB.id).where(EKPDocumentDB.tenant_id == customer_id))
    ekp_doc_ids = ekp_id_res.scalars().all()
    if ekp_doc_ids:
        logger.info(f"Deleting customer {customer_id} data from EKP child tables")
        await db.execute(delete(EKPRelationshipDB).where(EKPRelationshipDB.document_id.in_(ekp_doc_ids)))
        await db.execute(delete(EKPEntityDB).where(EKPEntityDB.document_id.in_(ekp_doc_ids)))
        await db.execute(delete(EKPParagraphDB).where(EKPParagraphDB.document_id.in_(ekp_doc_ids)))
        await db.execute(delete(EKPJobDB).where(EKPJobDB.document_id.in_(ekp_doc_ids)))
        await db.execute(delete(EKPApprovalHistoryDB).where(EKPApprovalHistoryDB.document_id.in_(ekp_doc_ids)))
        await db.execute(delete(EKPDocumentReviewDB).where(EKPDocumentReviewDB.document_id.in_(ekp_doc_ids)))
        await db.execute(delete(EKPAuditLogDB).where(EKPAuditLogDB.document_id.in_(ekp_doc_ids)))
    else:
        logger.info(f"No EKP documents found for customer {customer_id} in EKP child tables. Skipping EKP child table cleanup.")

    await db.execute(delete(EKPDocumentDB).where(EKPDocumentDB.tenant_id == customer_id))

    # ==============================================================================
    # 4. KNOWLEDGE BASE & RAG DATA CLEANUP
    # ==============================================================================
    logger.info(f"Deleting customer KB data for customer id {customer_id}")
    await db.execute(delete(KnowledgeChunkDB).where(KnowledgeChunkDB.customer_id == customer_id))
    await db.execute(delete(KnowledgeDocumentDB).where(KnowledgeDocumentDB.customer_id == customer_id))
    await db.execute(delete(KnowledgeCollectionDB).where(KnowledgeCollectionDB.customer_id == customer_id))
    await db.execute(delete(KnowledgeBaseDB).where(KnowledgeBaseDB.customer_id == customer_id))

    # ==============================================================================
    # 5. WORKFLOWS & NODES CLEANUP
    # ==============================================================================
    wf_res = await db.execute(select(WorkflowDB.id).where(WorkflowDB.customer_id == customer_id))
    wf_ids = wf_res.scalars().all()
    if wf_ids:
        logger.info(f"Deleting customer workflows nodes and properties for customer id {customer_id}")
        await db.execute(delete(WorkflowNodeDB).where(WorkflowNodeDB.workflow_id.in_(wf_ids)))
        await db.execute(delete(WorkflowNodePropertyDB).where(WorkflowNodePropertyDB.workflow_id.in_(wf_ids)))
    logger.info(f"Deleting customer workflows for customer id {customer_id}")
    await db.execute(delete(WorkflowDB).where(WorkflowDB.customer_id == customer_id))
    logger.info(f"Deleting customer nodes and customer nodes properties for customer id {customer_id}")
    await db.execute(delete(CustomerNodeDB).where(CustomerNodeDB.customer_id == customer_id))
    await db.execute(delete(NodeDB).where(NodeDB.customer_id == customer_id))

    # ==============================================================================
    # 6. LLM PROFILES & RETRIEVAL CONFIGS CLEANUP
    # ==============================================================================
    logger.info(f"Deleting customer LLM profiles and retrieval configs for customer id {customer_id}")
    await db.execute(delete(LLMProfileDB).where(LLMProfileDB.customer_id == customer_id))
    await db.execute(delete(RetrievalConfigDB).where(RetrievalConfigDB.customer_id == customer_id))
    await db.execute(delete(DomainSchemaDB).where(DomainSchemaDB.customer_id == customer_id))

    # ==============================================================================
    # 7. JOBS, SAVED QUERIES & API KEYS CLEANUP
    # ==============================================================================
    from app.models.db_models import APIKeyDB
    logger.info(f"Deleting customer jobs, saved queries, and API keys for customer id {customer_id}")
    await db.execute(delete(JobDB).where(JobDB.customer_id == customer_id))
    await db.execute(delete(SavedQueryDB).where(SavedQueryDB.customer_id == customer_id))
    await db.execute(delete(APIKeyDB).where(APIKeyDB.customer_id == customer_id))

    # ==============================================================================
    # 8. ROLES & PERMISSIONS CLEANUP
    # ==============================================================================
    logger.info(f"Deleting customer users for customer id {customer_id}")
    await db.execute(delete(UserDB).where(UserDB.customer_id == customer_id))
    logger.info(f"Deleting customer roles and role permissions for customer id {customer_id}")
    role_res = await db.execute(select(RoleDB.id).where(RoleDB.customer_id == customer_id))
    role_ids = role_res.scalars().all()
    if role_ids:
        await db.execute(delete(RolePermissionDB).where(RolePermissionDB.role_id.in_(role_ids)))
        await db.execute(delete(RoleDB).where(RoleDB.id.in_(role_ids)))

    # ==============================================================================
    # 9. AUDIT LOG COMPLIANCE (UNLINK CUSTOMER_ID TO PREVENT FK BLOCKS ON CUSTOMER DELETION)
    # ==============================================================================
    logger.info(f"Unlinking customer audit logs for customer id {customer_id}")
    await db.execute(update(AuditLogDB).where(AuditLogDB.customer_id == customer_id).values(customer_id=None))

    # ==============================================================================
    # 10. CUSTOMER RECORD DELETION
    # ==============================================================================
    logger.info(f"Deleting customer record for customer id {customer_id}")
    await db.execute(delete(CustomerDB).where(CustomerDB.id == customer_id))


@router.get("/customers/system-settings", response_model=CustomerSystemSettingsResponse)
async def get_customer_system_settings(
    _: None = Depends(require_system_admin),
):
    """
    Returns config-backed customer administration flags (System Admin only).
    Bulk deletion is active only when ENVIRONMENT is development/dev and ALLOW_BULK_TENANT_DELETE=True.
    """
    settings = get_settings()
    return CustomerSystemSettingsResponse(
        environment=settings.ENVIRONMENT,
        allow_bulk_tenant_delete=settings.is_bulk_tenant_delete_enabled,
    )


@router.post("/customers/bulk-delete", response_model=BulkDeleteCustomersResponse)
async def bulk_delete_customers(
    payload: BulkDeleteCustomersRequest,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Deletes multiple non-protected tenants in one request (System Admin only, dev environments only).
    Protected tenants, built-in system accounts, and tenants with system_admin users are always exempted.
    """
    settings = get_settings()
    if not settings.is_bulk_tenant_delete_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bulk tenant deletion is disabled in the current environment/configuration.",
        )

    # Deduplicate while preserving order
    unique_ids = list(dict.fromkeys(cid.strip() for cid in payload.customer_ids if cid and cid.strip()))
    if not unique_ids:
        raise HTTPException(status_code=400, detail="At least one valid customer_id is required.")

    # Project only needed columns in a single batch query
    rows = (
        await db.execute(
            select(
                CustomerDB.id,
                CustomerDB.name,
                CustomerDB.domain,
                CustomerDB.is_protected,
            ).where(CustomerDB.id.in_(unique_ids))
        )
    ).mappings().all()
    rows_by_id = {row["id"]: row for row in rows}

    # Pre-fetch any customer IDs containing system_admin users in one query
    sys_admin_cust_ids = set(
        (
            await db.execute(
                select(UserDB.customer_id)
                .where(UserDB.customer_id.in_(unique_ids), UserDB.role == "system_admin")
                .distinct()
            )
        ).scalars().all()
    )

    deleted_ids: List[str] = []
    skipped: List[BulkDeleteSkippedItem] = []

    for cid in unique_ids:
        row = rows_by_id.get(cid)
        if not row:
            skipped.append(BulkDeleteSkippedItem(id=cid, reason="Customer not found"))
            continue
        if _is_system_customer(row["name"], row["domain"]):
            skipped.append(
                BulkDeleteSkippedItem(
                    id=cid,
                    name=row["name"],
                    reason="System customer/account cannot be deleted",
                )
            )
            continue
        if bool(row["is_protected"]):
            skipped.append(
                BulkDeleteSkippedItem(
                    id=cid,
                    name=row["name"],
                    reason="Protected tenant cannot be deleted",
                )
            )
            continue
        if cid in sys_admin_cust_ids:
            skipped.append(
                BulkDeleteSkippedItem(
                    id=cid,
                    name=row["name"],
                    reason="Customers with system admin users cannot be deleted",
                )
            )
            continue

        await _delete_customer_cascade(db, cid)
        deleted_ids.append(cid)

    if deleted_ids:
        await db.commit()

    return BulkDeleteCustomersResponse(deleted_ids=deleted_ids, skipped=skipped)


@router.get("/customers", response_model=List[Dict[str, Any]])
async def list_customers(
     _: None = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """Lists all customer tenants in the system (System Admin only) using explicit column projection."""
    result = await db.execute(
        select(
            CustomerDB.id,
            CustomerDB.name,
            CustomerDB.domain,
            CustomerDB.allowed_domains,
            CustomerDB.status,
            CustomerDB.icon,
            CustomerDB.color_schema,
            CustomerDB.custom_plugins_enabled,
            CustomerDB.plugin_storage_path,
            CustomerDB.email,
            CustomerDB.address,
            CustomerDB.contact_person,
            CustomerDB.settings,
            CustomerDB.dateadded,
            CustomerDB.is_protected,
        )
    )
    customers = result.mappings().all()
    return [
        {
            "id": c["id"],
            "name": c["name"],
            "domain": c["domain"],
            "allowed_domains": c["allowed_domains"] if c["allowed_domains"] is not None else [],
            "status": c["status"],
            "icon": c["icon"],
            "color_schema": c["color_schema"],
            "custom_plugins_enabled": c["custom_plugins_enabled"],
            "plugin_storage_path": c["plugin_storage_path"],
            "email": c["email"],
            "address": c["address"],
            "contact_person": c["contact_person"],
            "settings": c["settings"] or {},
            "dateadded": c["dateadded"],
            "is_protected": bool(c["is_protected"]),
        } for c in customers
    ]


@router.get("/customers/{customer_id}", response_model=Dict[str, Any])
async def get_customer(
    customer_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Gets details for a specific customer tenant."""
    is_sys_admin = (
        (current_user.role or "").lower() == "system_admin"
        or (current_user.role_type or "").lower() == "system_admin"
        or "*:*:*" in (current_user.permissions or [])
        or "admin:*:*" in (current_user.permissions or [])
    )
    if not is_sys_admin and str(current_user.customer_id) != str(customer_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access forbidden: cannot access another tenant's details",
        )

    result = await db.execute(
        select(
            CustomerDB.id,
            CustomerDB.name,
            CustomerDB.domain,
            CustomerDB.allowed_domains,
            CustomerDB.status,
            CustomerDB.icon,
            CustomerDB.color_schema,
            CustomerDB.custom_plugins_enabled,
            CustomerDB.plugin_storage_path,
            CustomerDB.email,
            CustomerDB.address,
            CustomerDB.contact_person,
            CustomerDB.settings,
            CustomerDB.dateadded,
            CustomerDB.is_protected,
        ).where(CustomerDB.id == customer_id)
    )
    customer = result.mappings().one_or_none()
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    return {
        "id": customer["id"],
        "name": customer["name"],
        "domain": customer["domain"],
        "allowed_domains": customer["allowed_domains"] or [],
        "status": customer["status"],
        "icon": customer["icon"],
        "color_schema": customer["color_schema"],
        "custom_plugins_enabled": customer["custom_plugins_enabled"],
        "plugin_storage_path": customer["plugin_storage_path"],
        "email": customer["email"],
        "address": customer["address"],
        "contact_person": customer["contact_person"],
        "settings": customer["settings"] or {},
        "dateadded": customer["dateadded"],
        "is_protected": bool(customer["is_protected"]),
    }


@router.post("/customers", response_model=dict, status_code=201)
async def create_customer(
    customer_data: dict,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """Creates a new customer tenant (System Admin only)."""
    name = customer_data.get("name")
    raw_domain = customer_data.get("domain")
    domain = raw_domain.strip().lower() if raw_domain and isinstance(raw_domain, str) and raw_domain.strip() else None
    allowed_domains = customer_data.get("allowed_domains", [])
    # STORY-TENANT-PROTECT-001: Defaults to False (unprotected); accepts bool or 0/1
    is_protected = (
        _parse_bool_flag(customer_data["is_protected"], "is_protected")
        if "is_protected" in customer_data and customer_data["is_protected"] is not None
        else False
    )

    if not name:
        raise HTTPException(status_code=400, detail="Name is required")

    dup = await db.execute(select(CustomerDB.id).where(CustomerDB.name == name).limit(1))
    if dup.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Customer with this name already exists")

    new_cust = CustomerDB(
        name=name,
        domain=domain,
        allowed_domains=allowed_domains,
        icon=customer_data.get("icon"),
        color_schema=customer_data.get("color_schema"),
        custom_plugins_enabled=customer_data.get("custom_plugins_enabled", False),
        plugin_storage_path=customer_data.get("plugin_storage_path"),
        email=customer_data.get("email"),
        address=customer_data.get("address"),
        contact_person=customer_data.get("contact_person"),
        settings=customer_data.get("settings") or {},
        status="active",
        is_protected=is_protected,
    )
    db.add(new_cust)
    await db.commit()
    await db.refresh(new_cust)

    # Explicitly assign all existing global nodes to the new customer
    from app.models.db_models import NodeDB, CustomerNodeDB
    nodes_result = await db.execute(select(NodeDB.name))
    for node_name in nodes_result.scalars().all():
        cust_node = CustomerNodeDB(
            customer_id=new_cust.id,
            node_name=node_name,
            properties={},
            is_enabled=True
        )
        db.add(cust_node)
    await db.commit()

    return {
        "id": new_cust.id,
        "name": new_cust.name,
        "domain": new_cust.domain,
        "allowed_domains": new_cust.allowed_domains or [],
        "icon": new_cust.icon,
        "color_schema": new_cust.color_schema,
        "custom_plugins_enabled": new_cust.custom_plugins_enabled,
        "plugin_storage_path": new_cust.plugin_storage_path,
        "email": new_cust.email,
        "address": new_cust.address,
        "contact_person": new_cust.contact_person,
        "settings": new_cust.settings or {},
        "is_protected": bool(new_cust.is_protected),
    }


@router.put("/customers/{customer_id}", response_model=dict)
async def update_customer(
    customer_id: str,
    customer_data: dict,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """Updates customer details including is_protected lock state (System Admin only)."""
    result = await db.execute(select(CustomerDB).where(CustomerDB.id == customer_id))
    customer = result.scalar_one_or_none()
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    if "name" in customer_data:
        customer.name = customer_data["name"]
    if "domain" in customer_data:
        raw_domain = customer_data["domain"]
        customer.domain = raw_domain.strip().lower() if raw_domain and isinstance(raw_domain, str) and raw_domain.strip() else None
    if "allowed_domains" in customer_data:
        customer.allowed_domains = customer_data["allowed_domains"]
    if "icon" in customer_data:
        customer.icon = customer_data["icon"]
    if "color_schema" in customer_data:
        customer.color_schema = customer_data["color_schema"]
    if "status" in customer_data:
        customer.status = customer_data["status"]
    if "custom_plugins_enabled" in customer_data:
        customer.custom_plugins_enabled = customer_data["custom_plugins_enabled"]
    if "plugin_storage_path" in customer_data:
        customer.plugin_storage_path = customer_data["plugin_storage_path"]
    if "email" in customer_data:
        customer.email = customer_data["email"]
    if "address" in customer_data:
        customer.address = customer_data["address"]
    if "contact_person" in customer_data:
        customer.contact_person = customer_data["contact_person"]
    if "is_protected" in customer_data and customer_data["is_protected"] is not None:
        customer.is_protected = _parse_bool_flag(customer_data["is_protected"], "is_protected")
    if "settings" in customer_data:
        from sqlalchemy.orm.attributes import flag_modified
        merged_settings = dict(customer.settings or {})
        if isinstance(customer_data["settings"], dict):
            merged_settings.update(customer_data["settings"])
        customer.settings = merged_settings
        flag_modified(customer, "settings")

    customer.dateupdated = datetime.utcnow().isoformat()
    await db.commit()
    await db.refresh(customer)

    return {
        "id": customer.id,
        "name": customer.name,
        "domain": customer.domain,
        "allowed_domains": customer.allowed_domains or [],
        "icon": customer.icon,
        "color_schema": customer.color_schema,
        "status": customer.status,
        "custom_plugins_enabled": customer.custom_plugins_enabled,
        "plugin_storage_path": customer.plugin_storage_path,
        "email": customer.email,
        "address": customer.address,
        "contact_person": customer.contact_person,
        "settings": customer.settings or {},
        "is_protected": bool(customer.is_protected),
    }


@router.delete("/customers/{customer_id}", status_code=204)
async def delete_customer(
    customer_id: str,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """Deletes an unprotected customer tenant (System Admin only)."""
    await _validate_customer_deletable(db, customer_id)
    await _delete_customer_cascade(db, customer_id)
    await db.commit()
    return Response(status_code=204)


@router.post("/customers/{customer_id}/users", response_model=dict, status_code=201)
async def create_customer_user(
    customer_id: str,
    user_data: dict,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """Onboards/creates a user under a customer tenant (System Admin only)."""
    # BLOCK COMMENT: COMMON ROLE RESOLUTION HELPER
    from app.api.auth.dependencies import resolve_role_and_id

    email = user_data.get("email")
    password = user_data.get("password")
    name = user_data.get("name")
    role_str = user_data.get("role", "admin")
    role_id = user_data.get("role_id")
    
    if not email or not password or not name:
        raise HTTPException(status_code=400, detail="Email, password, and name are required")
        
    result = await db.execute(select(CustomerDB).where(CustomerDB.id == customer_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Customer not found")
        
    dup = await db.execute(select(UserDB).where(UserDB.email_id == email))
    if dup.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="User with this email already exists")

    # Resolve role and role_id using common helper
    role_obj, assigned_role, assigned_role_id = await resolve_role_and_id(
        db,
        role_id=role_id,
        role_str=role_str,
        customer_id=customer_id,
        default_role="admin"
    )

    hashed_password = get_password_hash(password)
    new_user = UserDB(
        username=email,
        email_id=email,
        password=hashed_password,
        name=name,
        role=assigned_role,
        role_id=assigned_role_id,
        customer_id=customer_id,
        status="active"
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)
    
    return {
        "id": new_user.id,
        "email": new_user.email_id,
        "name": new_user.name,
        "role": new_user.role,
        "role_id": new_user.role_id,
        "customer_id": new_user.customer_id
    }


@router.get("/customers/{customer_id}/nodes", response_model=dict)
async def get_customer_nodes(
    customer_id: str,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """Retrieves all node configs and enablement status for a customer (System Admin only)."""
    # Verify customer exists
    cust_res = await db.execute(select(CustomerDB).where(CustomerDB.id == customer_id))
    if not cust_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Customer not found")

    from app.models.db_models import CustomerNodeDB, NodeDB
    from app.nodes.properties import property_entries_to_dict
    stmt = select(CustomerNodeDB).where(CustomerNodeDB.customer_id == customer_id)
    result = await db.execute(stmt)
    configs = result.scalars().all()
    
    resolved_configs = []
    for c in configs:
        node_res = await db.execute(select(NodeDB).where(NodeDB.name == c.node_name))
        node = node_res.scalar_one_or_none()
        
        global_defaults = {}
        if node:
            global_defaults = {
                **property_entries_to_dict(node.system_properties),
                **property_entries_to_dict(node.user_properties)
            }
            
        merged_properties = {**global_defaults, **(c.properties or {})}
        resolved_configs.append({
            "node_name": c.node_name,
            "properties": merged_properties,
            "is_enabled": c.is_enabled,
            "updated_at": c.updated_at
        })
        
    return {"configs": resolved_configs}


@router.put("/customers/{customer_id}/nodes", response_model=dict)
async def configure_customer_nodes_bulk(
    customer_id: str,
    payload: dict,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """Batch updates/saves node assignments for a customer (System Admin only)."""
    # Verify customer exists
    cust_res = await db.execute(select(CustomerDB).where(CustomerDB.id == customer_id))
    if not cust_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Customer not found")

    from app.models.db_models import CustomerNodeDB
    nodes_data = payload.get("nodes", [])
    
    for item in nodes_data:
        node_name = item.get("node_name")
        is_enabled = item.get("is_enabled", True)
        properties = item.get("properties", {})
        
        # Check if row exists
        stmt = select(CustomerNodeDB).where(
            CustomerNodeDB.customer_id == customer_id,
            CustomerNodeDB.node_name == node_name
        )
        res = await db.execute(stmt)
        customer_node = res.scalar_one_or_none()
        
        if not customer_node:
            customer_node = CustomerNodeDB(
                customer_id=customer_id,
                node_name=node_name
            )
            db.add(customer_node)
            
        customer_node.is_enabled = is_enabled
        if "properties" in item:
            customer_node.properties = properties
            
        customer_node.updated_at = datetime.utcnow().isoformat()
        
    await db.commit()
    return {"status": "success"}


@router.get("/audit-logs", response_model=List[Dict[str, Any]])
async def list_audit_logs(
    current_user: User = Depends(get_current_user),
    _: None = Depends(require_admin_or_system_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    Reads the data from the audit_logs table in reverse date order.
    - system_admin: shows all logs.
    - admin: shows only logs matching their customer_id.
    """
    stmt = select(AuditLogDB).order_by(AuditLogDB.created_at.desc())
    if current_user.role != "system_admin" and current_user.role_type != "system_admin":
        stmt = stmt.where(AuditLogDB.customer_id == current_user.customer_id)
        
    result = await db.execute(stmt)
    logs = result.scalars().all()
    
    return [
        {
            "id": log.id,
            "action": log.action,
            "resource_type": log.resource_type,
            "resource_id": log.resource_id,
            "status": log.status,
            "actor_user_id": log.actor_user_id,
            "actor_role": log.actor_role,
            "customer_id": log.customer_id,
            "details": log.details,
            "created_at": log.created_at
        }
        for log in logs
    ]


# ==============================================================================
# PLATFORM RUNTIME SETTINGS — MCP CAPS (System Admin only, L1 + Redis cached)
# ==============================================================================
class McpPlatformSettingsPayload(BaseModel):
    mcp_observation_max_chars: int = Field(ge=500, le=100_000)
    mcp_description_max_chars: int = Field(ge=200, le=10_000)


@router.get("/platform-settings/mcp")
async def get_mcp_platform_settings(
    _: None = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    from app.core.platform_settings import (
        DEFAULT_MCP_DESCRIPTION_MAX_CHARS,
        DEFAULT_MCP_OBSERVATION_MAX_CHARS,
        MAX_MCP_DESCRIPTION_MAX_CHARS,
        MAX_MCP_OBSERVATION_MAX_CHARS,
        MIN_MCP_DESCRIPTION_MAX_CHARS,
        MIN_MCP_OBSERVATION_MAX_CHARS,
        get_mcp_description_max_chars,
        get_mcp_observation_max_chars,
    )

    obs_max = await get_mcp_observation_max_chars(db)
    desc_max = await get_mcp_description_max_chars(db)
    return {
        "mcp_observation_max_chars": obs_max,
        "mcp_description_max_chars": desc_max,
        "defaults": {
            "mcp_observation_max_chars": DEFAULT_MCP_OBSERVATION_MAX_CHARS,
            "mcp_description_max_chars": DEFAULT_MCP_DESCRIPTION_MAX_CHARS,
        },
        "bounds": {
            "mcp_observation_max_chars": {
                "min": MIN_MCP_OBSERVATION_MAX_CHARS,
                "max": MAX_MCP_OBSERVATION_MAX_CHARS,
            },
            "mcp_description_max_chars": {
                "min": MIN_MCP_DESCRIPTION_MAX_CHARS,
                "max": MAX_MCP_DESCRIPTION_MAX_CHARS,
            },
        },
    }


@router.put("/platform-settings/mcp")
async def update_mcp_platform_settings(
    payload: McpPlatformSettingsPayload,
    current_user: User = Depends(require_system_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    from app.core.platform_settings import (
        KEY_MCP_DESCRIPTION_MAX_CHARS,
        KEY_MCP_OBSERVATION_MAX_CHARS,
        set_platform_setting,
    )

    actor_id = str(current_user.id) if getattr(current_user, "id", None) is not None else None
    obs_val = await set_platform_setting(
        db,
        KEY_MCP_OBSERVATION_MAX_CHARS,
        payload.mcp_observation_max_chars,
        description="Max characters kept from an external MCP tool response before passing to the LLM.",
        updated_by=actor_id,
    )
    desc_val = await set_platform_setting(
        db,
        KEY_MCP_DESCRIPTION_MAX_CHARS,
        payload.mcp_description_max_chars,
        description="Max characters kept from an external MCP tool description.",
        updated_by=actor_id,
    )
    return {
        "status": "updated",
        "mcp_observation_max_chars": obs_val,
        "mcp_description_max_chars": desc_val,
    }

