import uuid
import os
import time
from sqlalchemy import Column, String, JSON, Integer, Boolean, Float, ForeignKey, Text, DateTime, Enum, UniqueConstraint, Index
from app.core.database import Base
from datetime import datetime
from sqlalchemy.sql import func
from app.jobs.enums import JobStatus
from app.jobs.enums import JobType
from app.jobs.enums import EntityType

"""
===============================================================================
BLOCK COMMENT: DATABASE MODELS (MYSQL & UUIDv4 / UUIDv7 COMPATIBLE)
Module: backend/app/models/db_models.py
Description:
    Primary keys use String(36) UUID format.
    Explicit string lengths added to indexed columns for MySQL key limits.
===============================================================================
"""

def generate_uuid() -> str:
    return str(uuid.uuid4())

def generate_uuid7() -> str:
    """
    Generate RFC 9562 compliant UUIDv7 preserving chronological timestamp ordering.
    Used for time-ordered primary keys (API keys, workflows, traces).
    """
    ms = int(time.time() * 1000)
    rand_bytes = os.urandom(10)
    time_bytes = ms.to_bytes(6, byteorder="big")
    ver_rand_a = (0x7000 | (int.from_bytes(rand_bytes[:2], "big") & 0x0FFF)).to_bytes(2, "big")
    var_rand_b = (0x80 | (rand_bytes[2] & 0x3F)).to_bytes(1, "big") + rand_bytes[3:10]
    return str(uuid.UUID(bytes=time_bytes + ver_rand_a + var_rand_b))

# BLOCK COMMENT: STREAMLINED 3-TIER RBAC MODELS (xx:yy:zzz FORMAT)
# Modified: CustomerDB (allowed_domains), PermissionDB (submodule), RoutePermissionDB (module, submodule, label)

class CustomerDB(Base):
    __tablename__ = "customers"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), unique=True, index=True)
    domain = Column(String(255), unique=False, index=True, nullable=True)  # Reference domain tag
    status = Column(String(50), default="active")  # active, suspended
    icon = Column(String(500), nullable=True)
    color_schema = Column(String(100), nullable=True)
    custom_plugins_enabled = Column(Boolean, default=False)
    plugin_storage_path = Column(String(500), nullable=True)
    email = Column(String(255), nullable=True)
    address = Column(String(500), nullable=True)
    contact_person = Column(String(255), nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    dateadded = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    dateupdated = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())
    document_types = Column(JSON, nullable=True, default=list)
    settings = Column(JSON, nullable=True, default=dict)
    allowed_domains = Column(JSON, nullable=True, default=list)  # Allowed top-level modules e.g. ["legal"]
    # STORY-TENANT-PROTECT-001: Guard tenants against accidental single or bulk deletion (defaults to unprotected)
    is_protected = Column(Boolean, default=False, nullable=False)


class UserDB(Base):
    __tablename__ = "users"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    username = Column(String(255), unique=True, index=True)
    email_id = Column(String(255), unique=True, index=True)
    password = Column(String(255), nullable=False)  # Store bcrypt hashed password
    name = Column(String(255), nullable=True)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=True)
    role_id = Column(String(36), ForeignKey("roles.id"), nullable=True)
    status = Column(String(50), default="active")  # active, deactivated, suspended
    role = Column(String(50), default="user")     # legacy: admin, user, system_admin
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class RoleDB(Base):
    __tablename__ = "roles"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=True, index=True)
    role_name = Column(String(100), nullable=False)
    role_type = Column(String(50), nullable=False)  # system_admin, tenant_admin, para_legal, legal_analyst, tenant_user, custom
    description = Column(Text, nullable=True)
    is_system_preset = Column(Boolean, default=False)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


# BLOCK COMMENT: CANONICAL MODULE SOT & 3-TIER RBAC MODELS
class ModuleDB(Base):
    __tablename__ = "modules"
    id = Column(String(50), primary_key=True, index=True)  # e.g., admin_knowledge, user_mgmt, etc.
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=True, index=True)
    module = Column(String(50), nullable=False, index=True) # admin, knowledge, workflows, legal, etc.
    submodule = Column(String(50), nullable=True, index=True) # knowledge, users, profiles, etc.
    label = Column(String(150), nullable=False)
    description = Column(Text, nullable=True)
    route_patterns = Column(JSON, nullable=False) # e.g. ["/admin/knowledge", "/knowledge"]
    icon = Column(String(50), nullable=True) # Lucide icon name
    display_order = Column(Integer, default=0)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


# ==============================================================================
# BLOCK COMMENT: ACTION CAPABILITY & API ENDPOINT RBAC MODELS
# Adds api_path and http_methods to PermissionDB and http_method to RoutePermissionDB
# for dynamic UI-configurable API verb/path authorization.
# ==============================================================================
class PermissionDB(Base):
    __tablename__ = "permissions"
    id = Column(String(100), primary_key=True, index=True)  # e.g., admin:knowledge:view, admin:knowledge:create
    module_id = Column(String(50), ForeignKey("modules.id", ondelete="CASCADE"), nullable=True, index=True)
    module = Column(String(50), nullable=False, index=True) # legal, knowledge, workflows, nodes, admin
    submodule = Column(String(50), nullable=True, index=True) # case_management, research, user_management, etc.
    action = Column(String(50), nullable=True, index=True) # view, create, edit, delete, ingest, query, execute
    is_route_guard = Column(Boolean, default=False) # True if this action grants navigation & entry to the route
    target_layer = Column(String(20), default="both")       # ui, api, both
    api_path = Column(Text, nullable=True)                  # e.g., /api/knowledge/bases, /api/legal/bookmarks
    http_methods = Column(JSON, nullable=True)             # e.g., ["GET", "POST", "DELETE"]
    label = Column(String(150), nullable=False)
    description = Column(Text, nullable=True)


class RolePermissionDB(Base):
    __tablename__ = "role_permissions"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    role_id = Column(String(36), ForeignKey("roles.id", ondelete="CASCADE"), nullable=False, index=True)
    permission_id = Column(String(100), ForeignKey("permissions.id", ondelete="CASCADE"), nullable=False, index=True)
    allowed_methods = Column(JSON, nullable=True) # e.g., ["GET", "POST"] method-level granular authorization


class RoutePermissionDB(Base):
    __tablename__ = "route_permissions"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=True, index=True)
    pattern = Column(String(150), nullable=False, index=True) # UI route or API path pattern
    http_method = Column(String(20), default="*")             # "GET", "POST", "PUT", "DELETE", or "*"
    permission_id = Column(String(100), ForeignKey("permissions.id", ondelete="CASCADE"), nullable=False)
    module = Column(String(50), nullable=True, index=True)
    submodule = Column(String(50), nullable=True, index=True)
    label = Column(String(150), nullable=True)
    description = Column(Text, nullable=True)
# END BLOCK: ACTION CAPABILITY & API ENDPOINT RBAC MODELS



class CategoryDB(Base):
    __tablename__ = "categories"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    # EPIC-RESOURCE-001: NULL = global default category; tenant UUID = tenant-scoped functional category
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=True, index=True)
    group = Column(String(255), index=True)
    icon = Column(String(255), nullable=True)
    color = Column(String(100), nullable=True)
    label = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)

# ==============================================================================
# BLOCK COMMENT: BASE NODE PROPERTIES & DB INITIALIZATION STANDARDIZATION
# Reference: EPIC-NODE-BASE-001 / STORY-NODE-INIT-001
# Description:
#     Standardizes NodeDB default node_type to "NODE" (uppercase, case-insensitive)
#     and aligns all 12 core base node properties for DB initialization and version upgrades.
# ==============================================================================
class NodeDB(Base):
    __tablename__ = "nodes"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), unique=True, index=True)
    label = Column(String(255))
    node_type = Column(String(50), default="NODE")  # TRIGGER, TOOL, CONNECTOR, or NODE
    description = Column(Text)
    version = Column(String(50))
    category = Column(String(255))
    group = Column(String(255))
    icon = Column(String(255))
    color = Column(String(100))
    badge = Column(String(100), nullable=True)
    sub_label = Column(String(255), nullable=True)
    user_properties = Column(JSON)
    system_properties = Column(JSON)
    input_contract=Column(JSON)
    output_contract=Column(JSON)
    # EPIC-RESOURCE-001: Manifest-synced platform safety caps & tenant config requirement
    platform_safety_caps = Column(JSON, nullable=True)
    requires_tenant_config = Column(Boolean, default=True, nullable=False)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=True, index=True)
    # STORY-AGENT-002: Single-Purpose Configured Tools metadata & Anthropic MCP exposure
    is_configured_tool = Column(Boolean, default=False, nullable=False, index=True)
    # STORY-NODE-VISIBILITY-001: Global designer/end-user visibility & deletion protection
    available_for_end_user = Column(Boolean, default=True, nullable=False, index=True)
    is_protected = Column(Boolean, default=False, nullable=False)
    parent_node_name = Column(String(255), nullable=True, index=True)
    tool_slug = Column(String(255), nullable=True, index=True)
    locked_inputs = Column(JSON, nullable=True)
    is_mcp_exposed = Column(Boolean, default=False, nullable=False, index=True)
    created_by = Column(String(36), nullable=True, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class CustomerNodeDB(Base):
    __tablename__ = "customer_nodes"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=False, index=True)
    node_name = Column(String(255), nullable=False, index=True)
    properties = Column(JSON, nullable=True)
    is_enabled = Column(Boolean, default=True)
    input_contract = Column(JSON, nullable=True)
    output_contract = Column(JSON, nullable=True)
    label = Column(String(255), nullable=True)
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


# ==============================================================================
# BLOCK COMMENT: UNIFIED TIER-1 TENANT NODE CONFIGS & TIER-2 VERSIONED TOOLS
# Reference: EPIC-RESOURCE-001 (Phase A + v1.1.0 addendum)
# Description:
#     Separates tenant-owned infrastructure config (TenantNodeConfigDB, Tier 1)
#     from live-inheriting, immutably versioned functional tools (TenantToolDB
#     + ToolVersionDB, Tier 2) so secrets are never forked across tools.
#     Anthropic/MCP read-only Context Resources live separately in ContextResourceDB.
# ==============================================================================
class TenantNodeConfigDB(Base):
    __tablename__ = "tenant_node_configs"
    __table_args__ = (
        UniqueConstraint("customer_id", "slug", name="uq_tenant_node_config_customer_slug"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    base_node_name = Column(String(255), nullable=False, index=True)
    category_id = Column(String(36), ForeignKey("categories.id", ondelete="SET NULL"), nullable=True, index=True)
    slug = Column(String(128), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    # BASE_ONLY (extendable parent only; hidden from Agent/DAG pickers) | RUNNABLE (usable directly)
    resource_mode = Column(String(32), default="BASE_ONLY", nullable=False, index=True)
    # Tenant-owned locked system_properties (credentials, URLs, endpoints, allowed tables)
    system_properties = Column(JSON, nullable=False, default=dict)
    default_properties = Column(JSON, nullable=True, default=dict)
    is_enabled = Column(Boolean, default=True, nullable=False, index=True)
    created_by = Column(String(36), nullable=True, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class TenantToolDB(Base):
    __tablename__ = "tenant_tools"
    __table_args__ = (
        UniqueConstraint("customer_id", "slug", name="uq_tenant_tool_customer_slug"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    parent_resource_id = Column(String(36), ForeignKey("tenant_node_configs.id", ondelete="CASCADE"), nullable=False, index=True)
    category_id = Column(String(36), ForeignKey("categories.id", ondelete="SET NULL"), nullable=True, index=True)
    slug = Column(String(128), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    author_id = Column(String(36), nullable=True, index=True)
    # PRIVATE (personal draft) | TENANT_SHARED (published to Tenant Catalog)
    visibility = Column(String(32), default="TENANT_SHARED", nullable=False)
    # DRAFT | PENDING_APPROVAL | PUBLISHED | DEPRECATED
    lifecycle_status = Column(String(32), default="PUBLISHED", nullable=False, index=True)
    active_version_number = Column(Integer, default=1, nullable=False)
    # READ_ONLY | MUTATING
    risk_level = Column(String(32), default="READ_ONLY", nullable=False)
    # OPTIONAL (Designer decides HITL) | ADMIN_REQUIRED (Locked ON by Tenant Admin)
    hitl_policy = Column(String(32), default="OPTIONAL", nullable=False)
    default_sla_seconds = Column(Integer, nullable=True)
    is_mcp_exposed = Column(Boolean, default=False, nullable=False, index=True)
    is_enabled = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class ToolVersionDB(Base):
    __tablename__ = "tool_versions"
    __table_args__ = (
        UniqueConstraint("tool_id", "version_number", name="uq_tool_version_number"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    tool_id = Column(String(36), ForeignKey("tenant_tools.id", ondelete="CASCADE"), nullable=False, index=True)
    version_number = Column(Integer, nullable=False)
    # Tier-2 locked functional config (parameterized query, fixed table/path/channel)
    locked_functional_config = Column(JSON, nullable=False, default=dict)
    # Auto-extracted template placeholders + directly exposed manifest input fields
    exposed_input_schema = Column(JSON, nullable=False, default=dict)
    # Snapshot of Base Node's sacrosanct manifest output_contract
    output_schema = Column(JSON, nullable=True)
    is_breaking_change = Column(Boolean, default=False, nullable=False)
    changelog = Column(Text, nullable=True)
    published_by = Column(String(36), nullable=True)
    published_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())


class AgentToolBindingDB(Base):
    """
    EPIC-RESOURCE-001 (Phase B): Explicit binding between an Agent (`workflows.id`
    where asset_type='agent' or an Agent node in a DAG) and its entitled Tools,
    Runnable Resources, MCP Tools, or Workflows-as-Tools.
    """
    __tablename__ = "agent_tool_bindings"
    __table_args__ = (
        UniqueConstraint(
            "workflow_id",
            "agent_node_id",
            "target_type",
            "target_id",
            name="uq_agent_tool_binding_target",
        ),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    workflow_id = Column(String(255), ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_node_id = Column(String(128), default="primary_agent", nullable=False, index=True)
    # TENANT_TOOL | WORKFLOW_AS_TOOL | MCP_TOOL (Context Resources use agent_resource_bindings)
    target_type = Column(String(32), default="TENANT_TOOL", nullable=False)
    target_id = Column(String(255), nullable=False, index=True)
    pinned_version_number = Column(Integer, nullable=True)
    # EXACT_VERSION | LATEST_COMPATIBLE
    pin_strategy = Column(String(32), default="EXACT_VERSION", nullable=False)
    # Optional Designer-pinned inputs hidden from LLM (e.g. {"customer_id": "{{ session.customer_id }}"})
    agent_locked_inputs = Column(JSON, nullable=True, default=dict)
    # Optional per-binding MCP output truncation override (NULL = inherit tenant/platform)
    observation_max_chars = Column(Integer, nullable=True)
    # Designer HITL opt-in (effective HITL = tool.hitl_policy == 'ADMIN_REQUIRED' OR require_hitl)
    require_hitl = Column(Boolean, default=False, nullable=False)
    sla_seconds_override = Column(Integer, nullable=True)
    usage_instructions_override = Column(Text, nullable=True)
    is_enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


# ==============================================================================
# BLOCK COMMENT: ANTHROPIC/MCP READ-ONLY CONTEXT RESOURCES & AGENT BINDINGS
# Reference: EPIC-RESOURCE-001 v1.1.0
# Description:
#     Read-only, URI-addressed context (docs, KBs) attached by Host/Agent or
#     exposed via MCP resources/list & resources/read. Strictly separate from
#     TenantNodeConfigDB (credentials) and TenantToolDB (executable actions).
# ==============================================================================
class ContextResourceDB(Base):
    __tablename__ = "context_resources"
    __table_args__ = (
        UniqueConstraint("customer_id", "slug", name="uq_context_resource_customer_slug"),
        UniqueConstraint("customer_id", "uri", name="uq_context_resource_customer_uri"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    category_id = Column(String(36), ForeignKey("categories.id", ondelete="SET NULL"), nullable=True, index=True)
    slug = Column(String(128), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    # Canonical URI (e.g. doc://refund-policy, kb://support-runbooks)
    uri = Column(String(512), nullable=False, index=True)
    # Phase 1: STATIC_DOC | KNOWLEDGE_BASE (Phase 2: SCHEMA | RECORD_TEMPLATE)
    source_type = Column(String(32), default="STATIC_DOC", nullable=False, index=True)
    # text/markdown | text/plain | application/json
    mime_type = Column(String(128), default="text/markdown", nullable=False)
    # Inline content for STATIC_DOC
    content = Column(Text, nullable=True)
    # Pointer metadata for KNOWLEDGE_BASE (e.g. {"knowledge_base_id": "..."})
    source_ref = Column(JSON, nullable=True, default=dict)
    visibility = Column(String(32), default="TENANT_SHARED", nullable=False)
    is_mcp_exposed = Column(Boolean, default=False, nullable=False, index=True)
    is_enabled = Column(Boolean, default=True, nullable=False, index=True)
    author_id = Column(String(36), nullable=True, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class AgentResourceBindingDB(Base):
    """
    Explicit binding between an Agent (`workflows.id`) and read-only
    ContextResourceDB records attached by the Host (never callable as LLM tools).
    """
    __tablename__ = "agent_resource_bindings"
    __table_args__ = (
        UniqueConstraint(
            "workflow_id",
            "agent_node_id",
            "resource_id",
            name="uq_agent_resource_binding_target",
        ),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    workflow_id = Column(String(255), ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_node_id = Column(String(128), default="primary_agent", nullable=False, index=True)
    resource_id = Column(String(36), ForeignKey("context_resources.id", ondelete="CASCADE"), nullable=False, index=True)
    # ALWAYS_ATTACH (injected into prompt/context on every turn) | ON_DEMAND
    attach_mode = Column(String(32), default="ALWAYS_ATTACH", nullable=False)
    is_enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class PendingActionDB(Base):
    """
    EPIC-RESOURCE-001 (Phase C): Unified HITL & Tool Publish Approval Queue.
    Tracks SLA deadlines, fail-safe EXPIRED vs deliberate REJECTED statuses,
    and MTTR analytics for the /studio/approvals Admin dashboard.
    """
    __tablename__ = "pending_actions"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    # RUNTIME_EXECUTION | TOOL_PUBLISH | WORKFLOW_APPROVAL
    action_type = Column(String(32), default="RUNTIME_EXECUTION", nullable=False, index=True)
    # PENDING | HOLD | ESCALATED | APPROVED | REJECTED | EXPIRED | AUTO_APPROVED
    status = Column(String(32), default="PENDING", nullable=False, index=True)
    workflow_id = Column(String(255), nullable=True, index=True)
    workflow_name = Column(String(255), nullable=True)
    run_id = Column(String(128), nullable=True, index=True)
    agent_node_id = Column(String(128), nullable=True)
    node_label = Column(String(255), nullable=True)
    tool_id = Column(String(36), nullable=True, index=True)
    tool_slug = Column(String(128), nullable=True)
    tool_version_number = Column(Integer, nullable=True)
    requested_by = Column(String(36), nullable=True, index=True)
    assigned_approver_role = Column(String(64), default="tenant_admin", nullable=False)
    # STORY-HITL-WF-001: Specific user assignment, escalation, hold, and pause/resume snapshots
    assigned_approver_user_id = Column(String(36), nullable=True, index=True)
    escalation_role = Column(String(64), nullable=True)
    pause_reason = Column(String(255), nullable=True)
    matched_rule_summary = Column(Text, nullable=True)
    on_expire_action = Column(String(32), default="EXPIRED", nullable=False)
    hold_timeout_seconds = Column(Integer, nullable=True)
    hold_expires_at = Column(String(100), nullable=True, index=True)
    context_snapshot = Column(JSON, nullable=True)
    workflow_history = Column(JSON, nullable=True)
    resume_snapshot = Column(JSON, nullable=True)
    audit_trail = Column(JSON, nullable=True)
    summary = Column(Text, nullable=False)
    proposed_payload = Column(JSON, nullable=False, default=dict)
    sla_seconds = Column(Integer, default=1800, nullable=False)
    sla_deadline_at = Column(String(100), nullable=False, index=True)
    decided_by = Column(String(36), nullable=True)
    decided_at = Column(String(100), nullable=True)
    decision_comment = Column(Text, nullable=True)
    modified_payload = Column(JSON, nullable=True)
    mttr_seconds = Column(Integer, nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), index=True)


class WorkflowNodeDB(Base):
    __tablename__ = "workflow_nodes"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    workflow_id = Column(String(255), nullable=False)  # Foreign key to WorkflowDB.id
    agent_node_id = Column(String(255))  # Trigger Node ID from the workflow definition
    description = Column(Text)
    agent_name = Column(String(255))
    updated_at = Column(String(100))
    
class WorkflowDB(Base):
    __tablename__ = "workflows"

    id = Column(String(255), primary_key=True, index=True)
    name = Column(String(255), index=True)
    description = Column(Text, nullable=True)
    version = Column(Integer)

    edges = Column(Text, nullable=True)
    category = Column(String(255), nullable=True)
    nodes_structure = Column(Text, nullable=True)
    definition = Column(JSON, nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    created_by = Column(String(36), nullable=True, index=True)
    updated_at = Column(String(100))
    is_enabled = Column(Boolean, default=True)
    is_runnable = Column(Boolean, default=True)
    # STORY-AGENT-001: Explicit Studio classification ('workflow' | 'agent') + searchable tags
    asset_type = Column(String(32), default="workflow", nullable=False, index=True)
    tags = Column(JSON, nullable=True, default=list)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=True, index=True)
    user_id = Column(String(36), nullable=True, index=True) # User ID of the creator


class UserPinnedAssetDB(Base):
    """Per-user pinned Agents/Workflows displayed in the Studio Overview Quick Launch row."""
    __tablename__ = "user_pinned_assets"
    __table_args__ = (
        UniqueConstraint("user_id", "workflow_id", name="uq_user_pinned_asset"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=True, index=True)
    workflow_id = Column(String(255), ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False, index=True)
    pinned_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    

class WorkflowNodePropertyDB(Base):
    __tablename__ = "workflow_node_properties"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    workflow_id = Column(String(255), nullable=False, index=True)
    agent_node_id = Column(String(255), nullable=False, index=True)
    agent_name = Column(String(255), nullable=True, index=True)
    properties = Column(JSON)
    label = Column(String(255), nullable=True)
    input_contract = Column(JSON, nullable=True)
    output_contract = Column(JSON, nullable=True)
    allow_node_testing = Column(Boolean, nullable=True)

    
class CredentialDB(Base):
    __tablename__ = "credentials"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), unique=True, index=True)
    type = Column(String(100), nullable=False)
    provider_name = Column(String(100), nullable=True, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=True, index=True)
    config = Column(JSON, nullable=False)
    auth_data = Column(JSON, nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())

class OAuthProviderDB(Base):
    __tablename__ = "oauth_providers"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), unique=True, index=True) # Machine key, e.g., 'google', 'microsoft', 'yahoo'
    label = Column(String(255)) # UI display name, e.g., 'Google Mail'
    description = Column(Text, nullable=True)
    auth_url = Column(String(500), nullable=True)
    token_url = Column(String(500), nullable=True)
    default_scopes = Column(String(500), nullable=True)
    callback_url = Column(String(500), nullable=True)
    client_id = Column(String(500), nullable=True)
    client_secret = Column(Text, nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True)
    icon = Column(String(500), nullable=True)

class AuditLogDB(Base):
    __tablename__ = "audit_logs"
    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    action = Column(String(255), nullable=False, index=True)
    resource_type = Column(String(255), nullable=False, index=True)
    resource_id = Column(String(255), nullable=True, index=True)
    status = Column(String(255), nullable=False, index=True)
    actor_user_id = Column(String(36), ForeignKey("users.id"), nullable=True, index=True)
    actor_role = Column(String(255), nullable=True, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=True, index=True)
    details = Column(JSON, nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), index=True)


class JobDB(Base):
    __tablename__ = "jobs"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=True, index=True)
    job_type = Column(Enum(JobType), nullable=False, index=True)
    entity_type = Column(Enum(EntityType), nullable=True, index=True)
    entity_id = Column(String(36), nullable=True, index=True)
    status = Column(Enum(JobStatus), nullable=False, default=JobStatus.QUEUED, index=True)
    progress = Column(Integer, nullable=False, default=0)
    message = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    job_metadata = Column("metadata", JSON, nullable=False, default=dict)
    created_by = Column(String(36), ForeignKey("users.id"), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    def __init__(self, **kwargs):
        metadata = kwargs.pop("metadata", None)
        super().__init__(**kwargs)
        self.job_metadata = metadata or {}
                        
class DomainSchemaDB(Base):
    __tablename__ = "domain_schemas"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)
    domain_key = Column(String(100), nullable=False, index=True)
    scope = Column(String(50), default="TENANT", index=True)  # SYSTEM or TENANT
    customer_id = Column(
        String(36), ForeignKey("customers.id"), nullable=True, index=True
    )
    schema_json = Column(JSON, nullable=True)
    system_prompt = Column(Text, nullable=True)
    user_prompt = Column(Text, nullable=True)
    created_by = Column(
        String(36), ForeignKey("users.id"), nullable=True, index=True
    )

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )


class KnowledgeBaseDB(Base):
    __tablename__ = "knowledge_bases"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)
    status = Column(String(50), default="active", index=True)
    customer_id = Column(
        String(36), ForeignKey("customers.id"), nullable=True, index=True
    )
    domain_id = Column(
        String(36), ForeignKey("domain_schemas.id"), nullable=True, index=True
    )
    scope = Column(String(50), default="TENANT", index=True)
    is_system = Column(Boolean, default=False, index=True)
    created_by = Column(
        String(36), ForeignKey("users.id"), nullable=False, index=True
    )
    settings = Column(JSON, nullable=True)

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )

class KnowledgeCollectionDB(Base):
    __tablename__ = "knowledge_collections"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), unique=True, nullable=False, index=True)
    knowledge_base_id = Column(
        String(36),
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    customer_id = Column(
        String(36),
        ForeignKey("customers.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    is_system = Column(Boolean, default=False, index=True)
    embedding_model = Column(String(255), nullable=True)
    vector_dimension = Column(Integer, nullable=True)
    distance_metric = Column(String(50), default="COSINE")
    status = Column(String(50), default="active", index=True)

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )


class KnowledgeDocumentDB(Base):
    __tablename__ = "knowledge_documents"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)

    knowledge_base_id = Column(
        String(36),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    customer_id = Column(
        String(36), ForeignKey("customers.id"), nullable=True, index=True
    )
    scope = Column(String(50), default="TENANT", index=True)
    is_system = Column(Boolean, default=False, index=True)
    created_by = Column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    collection_id = Column(
        String(36),
        ForeignKey("knowledge_collections.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    name = Column(String(255), nullable=False)
    external_document_id = Column(String(255), nullable=True, index=True)
    version = Column(Integer, default=1, nullable=False)
    source_type = Column(String(100), default="upload")
    source_uri = Column(String(500), nullable=True)
    mime_type = Column(String(100), nullable=True)
    metadata_json = Column(JSON, nullable=True)
    extracted_json = Column(JSON, nullable=True)

    status = Column(
        String(50),
        default="pending",
        index=True,
    )

    error_message = Column(Text, nullable=True)

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )
    file_path = Column(String(500), nullable=True)
    file_size = Column(Integer, nullable=True)
    checksum = Column(String(255), nullable=True, index=True)
    chunk_count = Column(Integer, default=0)
    collection_name = Column(String(255), nullable=True, index=True)
    embedding_model = Column(String(255), nullable=True)
    vector_dimension = Column(Integer, nullable=True)
    distance_metric = Column(String(50), default="COSINE")


class KnowledgeChunkDB(Base):
    __tablename__ = "knowledge_chunks"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)

    document_id = Column(
        String(36),
        ForeignKey("knowledge_documents.id"),
        nullable=False,
        index=True,
    )
    knowledge_base_id = Column(
        String(36),
        ForeignKey("knowledge_bases.id"),
        nullable=False,
        index=True,
    )
    customer_id = Column(
        String(36),
        ForeignKey("customers.id"),
        nullable=True,
        index=True,
    )
    is_system = Column(Boolean, default=False, index=True)

    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    metadata_json = Column(JSON, nullable=True)

    created_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
    )


# ==============================================================================
# BLOCK COMMENT: NORMALIZED DOCUMENT TAGS & PRE-COMPUTED PHONETIC INDEX TABLE
# Module: app/models/db_models.py
# Purpose:
#   Stores granular, normalized, and pre-computed phonetic tags extracted at ingestion
#   (Coram, Section, Statute, Court, Timeline Dates, Disposition, Concepts)
# ==============================================================================
# BLOCK COMMENT: DYNAMIC AUTO-POPULATING CANONICAL TAXONOMY TERMS TABLE
# Module: app/models/db_models.py
# Purpose:
#   Central Master Taxonomy table storing canonical terms (Courts, Statutes, Sections,
#   Judges, Dispositions, Concepts) and pre-computed phonetics (Soundex, Metaphone, NYSIIS)
#   with alias mapping and usage counting.
# ==============================================================================

class TaxonomyTermDB(Base):
    __tablename__ = "taxonomy_terms"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(
        String(36), nullable=True, index=True
    )  # Null = Global term, String = Tenant-specific custom term

    category = Column(String(50), nullable=False, index=True)        # 'court', 'judge', 'statute', 'section', 'disposition', 'concept', 'timeline'
    canonical_name = Column(String(255), nullable=False)             # 'High Court of Jharkhand, Ranchi', 'Justice H.C. Mishra'
    canonical_normalized = Column(String(255), nullable=False, index=True) # Lowercase stripped

    aliases_json = Column(JSON, nullable=True)                       # ["dhc", "delhi hc", "high court delhi"]
    code = Column(String(50), nullable=True)                         # Optional official code: '7_26', 'IPC_307'

    soundex_code = Column(String(50), nullable=True, index=True)
    metaphone_code = Column(String(100), nullable=True, index=True)
    nysiis_code = Column(String(100), nullable=True)

    usage_count = Column(Integer, default=1, index=True)             # Frequency of appearance
    is_auto_discovered = Column(Boolean, default=True)               # Discovered by AI vs predefined
    is_verified = Column(Boolean, default=False)                     # Admin verified

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )


# ==============================================================================
# BLOCK COMMENT: CENTRALIZED DOCUMENT TAG MAPPING (JUNCTION TABLE)
# Module: app/models/db_models.py
# Purpose:
#   3NF normalized mapping between KnowledgeDocumentDB and central TaxonomyTermDB.
#   Lightweight foreign key mapping enabling instant sub-millisecond joins and zero duplication.
# ==============================================================================

class DocumentTagMappingDB(Base):
    __tablename__ = "document_tag_mappings"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(
        String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id = Column(
        String(36), ForeignKey("knowledge_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    knowledge_base_id = Column(
        String(36), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tag_id = Column(
        String(36), ForeignKey("taxonomy_terms.id", ondelete="SET NULL"), nullable=True, index=True
    )
    tag_type = Column(String(50), nullable=False, index=True)       # 'judge', 'court', 'statute', 'section', 'year', 'disposition', 'trial_date', 'judgment_date', 'incident_date', 'concept'
    tag_value = Column(String(255), nullable=True)                  # Display copy of canonical name

    is_inferred = Column(Boolean, default=True)                      # True = AI extracted, False = User manual tag
    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )


# Backward-compatible alias
DocumentTagDB = DocumentTagMappingDB


class LLMProfileDB(Base):
    __tablename__ = "llm_profiles"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), nullable=False)
    description = Column(String(1000), nullable=True)
    is_default = Column(Boolean, default=False, index=True)
    customer_id = Column(
        String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by = Column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    settings = Column(JSON, nullable=False)

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )


class RetrievalConfigDB(Base):
    __tablename__ = "retrieval_configs"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    name = Column(String(255), nullable=False)
    description = Column(String(1000), nullable=True)
    customer_id = Column(
        String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by = Column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    settings = Column(JSON, nullable=False)

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )


class ProviderPresetDB(Base):
    __tablename__ = "provider_presets"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    provider_key = Column(String(100), unique=True, nullable=False, index=True)
    name = Column(String(255), nullable=False)
    display_name = Column(String(255), nullable=True)
    description = Column(String(1000), nullable=True)
    base_url = Column(String(500), nullable=False)

    # Structured capability / model settings hierarchy
    model_types = Column(JSON, nullable=True, default=list)

    chat_models = Column(JSON, nullable=True, default=list)
    default_chat_model = Column(String(255), nullable=True)
    search_endpoint = Column(String(500), nullable=True, default="/chat/completions")

    embedding_models = Column(JSON, nullable=True, default=list)
    default_embedding_model = Column(String(255), nullable=True)
    default_embedding_dimension = Column(Integer, nullable=True, default=768)
    embedding_endpoint = Column(String(500), nullable=True, default="/embeddings")

    rerank_models = Column(JSON, nullable=True, default=list)
    default_rerank_model = Column(String(255), nullable=True)
    rerank_endpoint = Column(String(500), nullable=True, default="/rerank")

    default_temperature = Column(Float, default=0.7)
    default_max_tokens = Column(Integer, default=1024)
    connect_timeout_seconds = Column(Float, nullable=True, default=5.0)
    read_timeout_seconds = Column(Float, nullable=True, default=60.0)
    api_key_header = Column(String(100), nullable=True)
    capability_configs = Column(JSON, nullable=True, default=dict)
    extra_config = Column(JSON, nullable=True, default=dict)

    is_active = Column(Boolean, default=True, index=True)

    created_at = Column(
        String(100), default=lambda: datetime.utcnow().isoformat()
    )
    updated_at = Column(
        String(100),
        default=lambda: datetime.utcnow().isoformat(),
        onupdate=lambda: datetime.utcnow().isoformat(),
    )


"""
===============================================================================
BLOCK COMMENT: EKP V3 ENTERPRISE KNOWLEDGE PLATFORM MODELS
Module: backend/app/models/db_models.py
Author: EKP Architecture Team
Description:
    SQLAlchemy database models for EKP V3 multi-tenant domain intelligence,
    2-phase ingestion, CDM storage, paragraph provenance, MACD entities,
    and normalized multi-stage approval workflows.
===============================================================================
"""

class EKPDomainDB(Base):
    __tablename__ = "ekp_domains"

    id = Column(String(64), primary_key=True, index=True)
    name = Column(String(128), nullable=False)
    version = Column(String(32), nullable=False, default="1.0")
    schema_definition = Column(JSON, nullable=False)
    is_active = Column(Boolean, default=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EKPDocumentDB(Base):
    __tablename__ = "ekp_documents"

    id = Column(String(64), primary_key=True, index=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(64), nullable=False, index=True)
    filename = Column(String(255), nullable=False)
    file_path = Column(String(512), nullable=False)
    mime_type = Column(String(64), nullable=False)
    domain_id = Column(String(64), ForeignKey("ekp_domains.id"), nullable=True, index=True)
    llm_profile_id = Column(String(36), ForeignKey("llm_profiles.id", ondelete="SET NULL"), nullable=True, index=True)
    cdm_payload = Column(JSON, nullable=False)

    # Automated System Processing Stage
    processing_stage = Column(String(32), default="UPLOADED", nullable=False, index=True)
    processing_error = Column(Text, nullable=True)

    # Human Multi-Stage Approval Workflow (Normalized: joins with ekp_approval_stages via current_stage_order)
    current_stage_order = Column(Integer, default=1, nullable=False)
    approval_status = Column(String(32), default="PENDING", nullable=False, index=True)

    min_confidence = Column(Float, default=1.0)
    current_review_version = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class EKPJobDB(Base):
    __tablename__ = "ekp_jobs"

    id = Column(String(64), primary_key=True, index=True)
    document_id = Column(String(64), ForeignKey("ekp_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    job_type = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False, default="QUEUED", index=True)
    retry_count = Column(Integer, default=0)
    worker_id = Column(String(128), nullable=True)
    error_log = Column(Text, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EKPParagraphDB(Base):
    __tablename__ = "ekp_paragraphs"

    id = Column(String(128), primary_key=True, index=True) # span_id
    document_id = Column(String(64), ForeignKey("ekp_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    page_number = Column(Integer, nullable=False)
    paragraph_number = Column(Integer, nullable=False)
    text_content = Column(Text, nullable=False)
    bounding_box = Column(JSON, nullable=True)


class EKPEntityDB(Base):
    __tablename__ = "ekp_entities"

    id = Column(String(64), primary_key=True, index=True)
    document_id = Column(String(64), ForeignKey("ekp_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    domain_id = Column(String(64), ForeignKey("ekp_domains.id"), nullable=True, index=True)
    entity_type = Column(String(64), nullable=False, index=True)
    entity_key = Column(String(128), nullable=False, index=True)
    value = Column(JSON, nullable=True)
    confidence = Column(Float, nullable=False, default=1.0)
    basis = Column(String(32), nullable=False, default="FACT") # FACT, INFERENCE, UNKNOWN
    provenance_page = Column(Integer, nullable=True)
    provenance_paragraph = Column(Integer, nullable=True)
    provenance_span_id = Column(String(128), ForeignKey("ekp_paragraphs.id", ondelete="SET NULL"), nullable=True, index=True)
    review_required = Column(Boolean, default=False, index=True)
    version = Column(Integer, default=1, nullable=False)
    review_version = Column(Integer, default=1, nullable=False)
    is_deleted = Column(Boolean, default=False, index=True)
    last_modified_by = Column(String(128), default="SYSTEM_EXTRACTOR")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class EKPRelationshipDB(Base):
    __tablename__ = "ekp_relationships"

    id = Column(String(64), primary_key=True, index=True)
    document_id = Column(String(64), ForeignKey("ekp_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    source_entity_id = Column(String(64), ForeignKey("ekp_entities.id", ondelete="CASCADE"), nullable=False, index=True)
    target_entity_id = Column(String(64), ForeignKey("ekp_entities.id", ondelete="CASCADE"), nullable=False, index=True)
    relationship_type = Column(String(64), nullable=False, index=True)
    confidence = Column(Float, nullable=False, default=1.0)
    provenance_span_id = Column(String(128), ForeignKey("ekp_paragraphs.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EKPApprovalStageDB(Base):
    __tablename__ = "ekp_approval_stages"

    id = Column(String(64), primary_key=True, index=True)
    domain_id = Column(String(64), ForeignKey("ekp_domains.id"), nullable=False, index=True)
    stage_order = Column(Integer, nullable=False)
    stage_name = Column(String(128), nullable=False)
    required_role = Column(String(64), nullable=False)
    is_mandatory = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EKPApprovalHistoryDB(Base):
    __tablename__ = "ekp_approval_history"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    document_id = Column(String(64), ForeignKey("ekp_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    review_version = Column(Integer, nullable=False)
    stage_order = Column(Integer, nullable=False)
    stage_name = Column(String(128), nullable=False)
    reviewer_id = Column(String(128), nullable=False)
    reviewer_role = Column(String(64), nullable=False)
    decision = Column(String(32), nullable=False) # APPROVE, REJECT, REQUEST_CHANGES
    comments = Column(Text, nullable=True)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EKPDocumentReviewDB(Base):
    __tablename__ = "ekp_document_reviews"

    id = Column(String(64), primary_key=True, index=True)
    document_id = Column(String(64), ForeignKey("ekp_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    review_version = Column(Integer, nullable=False)
    reviewer_id = Column(String(128), nullable=False)
    reviewer_type = Column(String(32), nullable=False, default="HUMAN")
    approval_status = Column(String(32), nullable=False)
    changes_summary = Column(JSON, nullable=False)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EKPAuditLogDB(Base):
    __tablename__ = "ekp_audit_logs"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    document_id = Column(String(64), ForeignKey("ekp_documents.id", ondelete="CASCADE"), nullable=False, index=True)
    entity_id = Column(String(64), nullable=True)
    action = Column(String(64), nullable=False)
    performed_by = Column(String(128), nullable=False)
    old_value = Column(JSON, nullable=True)
    new_value = Column(JSON, nullable=True)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class SavedQueryDB(Base):
    __tablename__ = "saved_queries"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    user_id = Column(String(36), nullable=False, index=True)
    customer_id = Column(String(36), nullable=True, index=True)
    domain = Column(String(50), default="legal", index=True)
    title = Column(String(255), nullable=False)
    query_text = Column(Text, nullable=True)
    filters_json = Column(JSON, nullable=True, default=dict)
    is_public = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class KnowledgeAuditLogDB(Base):
    __tablename__ = "knowledge_audit_logs"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    user_id = Column(String(36), nullable=False, index=True)
    customer_id = Column(String(36), nullable=True, index=True)
    domain = Column(String(50), nullable=True, index=True)
    role = Column(String(50), nullable=True)
    action = Column(String(64), nullable=False, index=True)  # SEARCH, INGEST, SYNTHESIZE, EXPORT_BRIEF, SAVE_QUERY
    query_text = Column(Text, nullable=True)
    results_count = Column(Integer, default=0)
    details_json = Column(JSON, nullable=True, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


# Backward-compatible alias
LegalAuditLogDB = KnowledgeAuditLogDB


# ===============================================================================
# BLOCK COMMENT: TENANT-SCOPED API KEY MANAGEMENT MODEL
# Reference: EPIC-AUTH-001 / STORY-1.1 & STORY-TENANT-KEY-OWNERSHIP-001
# Module: backend/app/models/db_models.py
# Description:
#     Multi-tenant API keys with cryptographic SHA-256 hash storage.
#     Raw keys are never persisted.
#     DESIGN CHANGE (STORY-TENANT-KEY-OWNERSHIP-001):
#       - `customer_id` is the true owner of the API key (1 tenant -> N keys).
#       - `user_id` records the audit creator only (nullable, ON DELETE SET NULL)
#         so deleting an offboarded admin or system_admin never deletes live
#         tenant M2M keys, and runtime identity never inherits creator privileges.
# ===============================================================================
class APIKeyDB(Base):
    __tablename__ = "api_keys"

    id = Column(String(36), primary_key=True, default=generate_uuid7, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    role_id = Column(String(36), ForeignKey("roles.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String(255), nullable=False)
    key_prefix = Column(String(16), nullable=False)
    key_hash = Column(String(64), nullable=False, unique=True, index=True)
    scopes = Column(JSON, nullable=True, default=list) # Deprecated: Authorization now uses RoleDB (role_id)
    allowed_workflow_ids = Column(JSON, nullable=True, default=None)
    rate_limit_rpm = Column(Integer, default=60, nullable=False)
    # TODO (Future Enhancement): IP CIDR allowlisting e.g. ["203.0.113.50/32", "10.0.0.0/8"]
    allowed_ips = Column(JSON, nullable=True, default=None)
    is_active = Column(Boolean, default=True, nullable=False)
    expires_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


# ===============================================================================
# BLOCK COMMENT: INGESTION SOURCE LEDGER MODEL (EPIC-RAG-003 / STORY-3.7)
# Module: backend/app/models/db_models.py
# Description:
#     Tracks provenance and synchronization state for passive document sources
#     (S3 buckets, cloud storage, shared paths). Prevents redundant re-reading.
# ===============================================================================
class IngestionSourceLedgerDB(Base):
    __tablename__ = "ingestion_source_ledgers"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    knowledge_base_id = Column(String(36), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=True, index=True)
    source_uri = Column(String(500), nullable=False, index=True)
    source_type = Column(String(50), default="s3", nullable=False)
    file_hash = Column(String(64), nullable=True, index=True)
    etag = Column(String(100), nullable=True)
    document_id = Column(String(36), ForeignKey("knowledge_documents.id", ondelete="SET NULL"), nullable=True, index=True)
    document_version = Column(Integer, default=1, nullable=False)
    sync_status = Column(String(50), default="synced", nullable=False)  # synced, failed, pending
    last_modified = Column(DateTime, nullable=True)
    last_synced_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


# ===============================================================================
# EXTERNAL MCP SERVER REGISTRY (EPIC-MCP-001 / STORY-MCP-002 / Issue #11)
# ===============================================================================
class McpServerDB(Base):
    """External HTTP MCP server (generic system-shared or tenant-scoped)."""
    __tablename__ = "mcp_servers"
    __table_args__ = (
        UniqueConstraint("customer_id", "scope", "slug", name="uq_mcp_server_customer_scope_slug"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    # generic | tenant
    scope = Column(String(16), nullable=False, default="tenant", index=True)
    # external (outbound remote server) | hosted (Gateway-exposed at /api/mcp/{tenant_slug}/{slug})
    server_kind = Column(String(16), nullable=False, default="external", index=True)
    # Hosted only: if false (default), tools/list is readable without auth; tools/call still enforces auth/scopes
    require_auth_for_list = Column(Boolean, default=False, nullable=False)
    # NULL for generic servers; FK to customers.id for tenant-scoped servers
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=True, index=True)
    slug = Column(String(128), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    endpoint_url = Column(String(1024), nullable=False)
    # Lowercase exact hostnames permitted for outbound calls (defaults to endpoint host)
    allowed_hosts = Column(JSON, nullable=False, default=list)
    # none | bearer | api_key_header | oauth2
    auth_type = Column(String(32), nullable=False, default="none")
    auth_header_name = Column(String(128), nullable=True)
    auth_secret_encrypted = Column(Text, nullable=True)
    # STORY-MCP-007: Optional named tenant OAuth app used when auth_type == "oauth2"
    oauth_app_id = Column(String(36), ForeignKey("mcp_oauth_apps.id", ondelete="SET NULL"), nullable=True, index=True)
    # Global toggle for generic servers; local toggle for tenant servers (OFF by default)
    is_enabled = Column(Boolean, default=False, nullable=False, index=True)
    health_status = Column(String(32), default="untested", nullable=False)
    last_error = Column(Text, nullable=True)
    last_tested_at = Column(String(100), nullable=True)
    last_synced_at = Column(String(100), nullable=True)
    # STORY-MCP-003: Optional per-server auto-sync schedule (OFF by default, 24h interval)
    auto_sync_enabled = Column(Boolean, default=False, nullable=False, index=True)
    auto_sync_interval_hours = Column(Integer, default=24, nullable=False)
    next_sync_at = Column(String(100), nullable=True, index=True)
    created_by = Column(String(36), nullable=True, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class McpServerTenantOverrideDB(Base):
    """Per-tenant opt-in (default OFF) and all-or-nothing auth override for generic MCP servers."""
    __tablename__ = "mcp_server_tenant_overrides"
    __table_args__ = (
        UniqueConstraint("server_id", "customer_id", name="uq_mcp_override_server_customer"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    server_id = Column(String(36), ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    # Generic servers start disabled (False) per tenant until Tenant Admin opts in
    is_enabled = Column(Boolean, default=False, nullable=False, index=True)
    # inherit | override
    auth_mode = Column(String(16), default="inherit", nullable=False)
    auth_type = Column(String(32), nullable=True)
    auth_header_name = Column(String(128), nullable=True)
    auth_secret_encrypted = Column(Text, nullable=True)
    # STORY-MCP-007: Per-tenant named OAuth app override for generic servers
    oauth_app_id = Column(String(36), ForeignKey("mcp_oauth_apps.id", ondelete="SET NULL"), nullable=True, index=True)
    health_status = Column(String(32), default="untested", nullable=False)
    last_error = Column(Text, nullable=True)
    last_tested_at = Column(String(100), nullable=True)
    last_synced_at = Column(String(100), nullable=True)
    updated_by = Column(String(36), nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class McpServerAuditLogDB(Base):
    """Immutable masked audit trail for MCP server lifecycle, secret, toggle, and override events."""
    __tablename__ = "mcp_server_audit_logs"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    # Kept as plain string (no FK) so audit history survives hard delete
    server_id = Column(String(36), nullable=True, index=True)
    server_slug = Column(String(128), nullable=False, index=True)
    server_scope = Column(String(16), nullable=False)
    customer_id = Column(String(36), nullable=True, index=True)
    actor_user_id = Column(String(36), nullable=True, index=True)
    actor_role = Column(String(64), nullable=False)
    action = Column(String(64), nullable=False, index=True)
    reason = Column(Text, nullable=True)
    diff_json = Column(JSON, nullable=True, default=dict)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), index=True)


# ===============================================================================
# EXTERNAL MCP DISCOVERED TOOLS & RESOURCES (EPIC-MCP-001 / STORY-MCP-003 / Issue #12)
# ===============================================================================
class McpServerToolDB(Base):
    """Discovered remote tool from an external HTTP MCP server (default OFF, fail-closed)."""
    __tablename__ = "mcp_server_tools"
    __table_args__ = (
        UniqueConstraint("server_id", "name", name="uq_mcp_server_tool_server_name"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    server_id = Column(String(36), ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False, index=True)
    category = Column(String(128), nullable=True, index=True)
    description = Column(Text, nullable=True)
    input_schema = Column(JSON, nullable=True, default=dict)
    schema_hash = Column(String(64), nullable=False)
    # Global defaults (for generic servers) or direct toggles (for tenant servers) — OFF by default
    enabled_for_agent = Column(Boolean, default=False, nullable=False, index=True)
    exposed_via_gateway = Column(Boolean, default=False, nullable=False, index=True)
    is_stale = Column(Boolean, default=False, nullable=False, index=True)
    schema_changed_at = Column(String(100), nullable=True)
    removed_at = Column(String(100), nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class McpServerToolTenantOverrideDB(Base):
    """Per-tenant tool enablement overrides for generic MCP servers (dual-gate with global allow)."""
    __tablename__ = "mcp_server_tool_tenant_overrides"
    __table_args__ = (
        UniqueConstraint("tool_id", "customer_id", name="uq_mcp_tool_override_tool_customer"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    tool_id = Column(String(36), ForeignKey("mcp_server_tools.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    enabled_for_agent = Column(Boolean, default=False, nullable=False, index=True)
    exposed_via_gateway = Column(Boolean, default=False, nullable=False, index=True)
    updated_by = Column(String(36), nullable=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class McpServerResourceDB(Base):
    """Discovered read-only remote resource from an external HTTP MCP server."""
    __tablename__ = "mcp_server_resources"
    __table_args__ = (
        # Hash URI so MySQL utf8mb4 unique index stays well under 3072-byte key limit
        UniqueConstraint("server_id", "uri_hash", name="uq_mcp_server_resource_server_uri"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    server_id = Column(String(36), ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False, index=True)
    uri = Column(String(1024), nullable=False)
    uri_hash = Column(String(64), nullable=False)
    name = Column(String(255), nullable=False)
    mime_type = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    is_stale = Column(Boolean, default=False, nullable=False, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


# ===============================================================================
# EXTERNAL MCP OAUTH 2.0 APPS & CONNECTIONS (EPIC-MCP-001 / STORY-MCP-007 / #16)
# ===============================================================================
class OAuthProviderPresetDB(Base):
    """Central template presets for MCP OAuth 2.0 apps (copied into mcp_oauth_apps on create)."""
    __tablename__ = "oauth_provider_presets"

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    key = Column(String(64), unique=True, nullable=False, index=True)
    label = Column(String(255), nullable=False)
    auth_url = Column(String(1024), nullable=False, default="")
    token_url = Column(String(1024), nullable=False, default="")
    revocation_url = Column(String(1024), nullable=False, default="")
    default_scopes = Column(Text, nullable=False, default="")
    use_pkce = Column(Boolean, nullable=False, default=True)
    hint = Column(Text, nullable=True)
    # Optional explicit host allowlist for OAuth mix-up guard; empty falls back to same base domain.
    allowed_hosts = Column(JSON, nullable=False, default=list)
    is_enabled = Column(Boolean, nullable=False, default=True, index=True)
    sort_order = Column(Integer, nullable=False, default=100)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class McpOAuthAppDB(Base):
    """Tenant-scoped named OAuth 2.0 app configuration (supports multiple apps per tenant)."""
    __tablename__ = "mcp_oauth_apps"
    __table_args__ = (
        UniqueConstraint("customer_id", "name", name="uq_mcp_oauth_app_customer_name"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    # Free-form preset slug (e.g. google, microsoft, github, aws, okta, apple, custom) — snapshot metadata only.
    provider_preset = Column(String(64), nullable=False, default="custom")
    auth_url = Column(String(1024), nullable=False)
    token_url = Column(String(1024), nullable=False)
    revocation_url = Column(String(1024), nullable=True)
    scopes = Column(Text, nullable=True)
    use_pkce = Column(Boolean, default=True, nullable=False)
    client_id_encrypted = Column(Text, nullable=False)
    # SHA-256 hex digest of plaintext client_id to detect client_id swaps without exposing it
    client_id_fingerprint = Column(String(64), nullable=False, index=True)
    client_secret_encrypted = Column(Text, nullable=True)
    # Optional inbound Bearer validation fields for Gateway-hosted MCP servers
    issuer = Column(String(1024), nullable=True)
    audience = Column(String(512), nullable=True)
    jwks_url = Column(String(1024), nullable=True)
    introspection_url = Column(String(1024), nullable=True)
    created_by = Column(String(36), nullable=True, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class McpServerToolBindingDB(Base):
    """Many-to-many attachment of internal Gateway tools/workflows/resources to a hosted MCP server."""
    __tablename__ = "mcp_server_tool_bindings"
    __table_args__ = (
        UniqueConstraint("server_id", "target_type", "target_id", name="uq_mcp_binding_server_target"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    server_id = Column(String(36), ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False, index=True)
    # TIER2_TOOL | WORKFLOW | RESOURCE
    target_type = Column(String(32), nullable=False, default="TIER2_TOOL")
    target_id = Column(String(36), nullable=False, index=True)
    tool_name_override = Column(String(128), nullable=True)
    required_scopes = Column(JSON, nullable=True, default=list)
    is_enabled = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(String(100), default=lambda: datetime.utcnow().isoformat())
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


class McpOAuthConnectionDB(Base):
    """Encrypted OAuth bearer/refresh tokens per (MCP server, tenant, user)."""
    __tablename__ = "mcp_oauth_connections"
    __table_args__ = (
        UniqueConstraint("server_id", "customer_id", "user_id", name="uq_mcp_oauth_conn_server_customer_user"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid, index=True)
    server_id = Column(String(36), ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id = Column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    # Per-user OAuth owner (gateway user id). Nullable only for legacy rows pre-migration.
    user_id = Column(String(36), nullable=True, index=True)
    # External provider account email (e.g., Gmail address from id_token) shown in UI.
    connected_email = Column(String(255), nullable=True)
    oauth_app_id = Column(String(36), ForeignKey("mcp_oauth_apps.id", ondelete="SET NULL"), nullable=True, index=True)
    client_id_fingerprint = Column(String(64), nullable=False)
    # connected | needs_reauth | disconnected
    status = Column(String(32), nullable=False, default="disconnected", index=True)
    access_token_encrypted = Column(Text, nullable=True)
    refresh_token_encrypted = Column(Text, nullable=True)
    token_type = Column(String(32), nullable=True, default="Bearer")
    scope = Column(Text, nullable=True)
    expires_at = Column(String(100), nullable=True)
    last_refreshed_at = Column(String(100), nullable=True)
    last_error = Column(Text, nullable=True)
    connected_by = Column(String(36), nullable=True)
    connected_at = Column(String(100), nullable=True)
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())


# ===============================================================================
# EXECUTION & TOOL TELEMETRY TABLES (EPIC-DASHBOARD-001 / DASH-P1-01 / #43)
# ===============================================================================
# Structured, indexed summary rows kept separate from large raw prompt/output
# JSON payloads. Partition-ready on `started_at` (time-range partitioning in
# production MySQL before considering read replicas or sharding).
class ExecutionTelemetryDB(Base):
    """Structured workflow/agent/LLM execution summary row for Metrics / KPI queries."""
    __tablename__ = "execution_telemetry"
    __table_args__ = (
        Index("ix_exec_tel_cust_started", "customer_id", "started_at"),
        Index("ix_exec_tel_cust_status_started", "customer_id", "status", "started_at"),
        Index("ix_exec_tel_started", "started_at"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid7)
    trace_id = Column(String(64), nullable=False, index=True)
    span_id = Column(String(64), nullable=False, unique=True)
    span_type = Column(String(32), nullable=False, default="workflow")  # workflow | agent | llm_call
    customer_id = Column(String(36), nullable=True, index=True)
    user_id = Column(String(36), nullable=True, index=True)
    workflow_id = Column(String(128), nullable=True, index=True)
    agent_id = Column(String(128), nullable=True, index=True)
    entity_name = Column(String(255), nullable=True)
    environment = Column(String(32), nullable=False, default="production")  # production | sandbox
    status = Column(String(32), nullable=False, default="completed")  # running | completed | failed | stopped | paused_hitl | cancelled | skipped
    error_code = Column(String(64), nullable=True)  # timeout | rate_limit_429 | auth_error | validation_error | tool_error | provider_error | unknown
    error_message = Column(String(512), nullable=True)
    latency_ms = Column(Float, nullable=False, default=0.0)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    estimated_cost_usd = Column(Float, nullable=False, default=0.0)
    model_name = Column(String(128), nullable=True)
    provider_name = Column(String(128), nullable=True)
    guardrail_triggered = Column(Boolean, nullable=False, default=False)
    guardrail_type = Column(String(64), nullable=True)
    hitl_pending = Column(Boolean, nullable=False, default=False)
    source = Column(String(64), nullable=True)
    started_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class ToolInvocationTelemetryDB(Base):
    """Structured tool/MCP/resource/node invocation row for Metrics / KPI stacked bars & latency."""
    __tablename__ = "tool_invocation_telemetry"
    __table_args__ = (
        Index("ix_tool_tel_cust_started", "customer_id", "started_at"),
        Index("ix_tool_tel_cust_tool_started", "customer_id", "tool_name", "started_at"),
        Index("ix_tool_tel_cust_agent_started", "customer_id", "agent_id", "started_at"),
        Index("ix_tool_tel_started", "started_at"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid7)
    trace_id = Column(String(64), nullable=False, index=True)
    span_id = Column(String(64), nullable=False, unique=True)
    parent_span_id = Column(String(64), nullable=True)
    customer_id = Column(String(36), nullable=True, index=True)
    workflow_id = Column(String(128), nullable=True, index=True)
    agent_id = Column(String(128), nullable=True, index=True)
    tool_name = Column(String(255), nullable=False)
    tool_type = Column(String(32), nullable=False, default="tool")  # tool | mcp | resource | node | workflow_node
    environment = Column(String(32), nullable=False, default="production")
    status = Column(String(32), nullable=False, default="completed")
    error_code = Column(String(64), nullable=True)
    latency_ms = Column(Float, nullable=False, default=0.0)
    started_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class PlatformSettingDB(Base):
    """System-wide runtime settings configurable from the Admin Panel (cached in L1 + Redis)."""
    __tablename__ = "platform_settings"

    key = Column(String(128), primary_key=True)
    value = Column(JSON, nullable=False)
    description = Column(String(500), nullable=True)
    updated_by = Column(String(36), nullable=True)
    updated_at = Column(String(100), default=lambda: datetime.utcnow().isoformat(), onupdate=lambda: datetime.utcnow().isoformat())

