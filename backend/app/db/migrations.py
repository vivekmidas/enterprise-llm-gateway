"""
===============================================================================
BLOCK COMMENT: UNIFIED IDEMPOTENT DATABASE MIGRATION & SEED MODULE
Reference: EPIC-DB-MIGRATION-001 / CHANGE-1
Module: backend/app/db/migrations.py
Description:
    Single Source of Truth (SOT) for all database schema migrations and seed data:
    1. Schema Migrations: Non-destructive table column & index refresh helpers
       and SQLAlchemy metadata table creation.
    2. Canonical RBAC Seed Data: Modules registry, atomic action permissions,
       wildcard permissions, system role presets, and UI/API route permissions.
    3. Default Tenant & Users Seed Data: 'Default Customer' (gateway.com) and
       default system_admin, tenant_admin, and tenant_user accounts.
    4. Standard LLM Provider Presets Seed Data: Ollama, vLLM, OpenAI, Cohere,
       Grok, Azure OpenAI, Anthropic Claude, and Google Gemini.
    5. System Domain Schemas & EKP Domains Seed Data: general baseline.

    Idempotency & Conflict Handling:
    - By default (`force=False`), all seed routines are strictly idempotent and
      non-destructive: missing records and missing columns are inserted, and
      null baseline fields are backfilled, while existing user/admin edits
      (such as changed passwords, customized role permissions, edited provider
      presets, or modified domain schemas) are preserved.
    - When `force=True` is passed explicitly, canonical seed definitions
      overwrite existing records.
    - Runs automatically before any server start or restart via CLI
      (`python -m app.db.migrations`) and FastAPI startup lifecycle (`init_db`).
===============================================================================
"""

import argparse
import asyncio
import logging
from typing import Optional

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.knowledge.legal_sot import LEGAL_JUDGMENT_SCHEMA
from app.models.db_models import (
    CustomerDB,
    DomainSchemaDB,
    EKPDomainDB,
    ModuleDB,
    OAuthProviderPresetDB,
    PermissionDB,
    ProviderPresetDB,
    RoleDB,
    RolePermissionDB,
    RoutePermissionDB,
    UserDB,
    generate_uuid,
)

logger = logging.getLogger(__name__)


# ==============================================================================
# SECTION 1: CONSOLIDATED SEED DATA DEFINITIONS (SINGLE SOURCE OF TRUTH)
# Reference: EPIC-DB-MIGRATION-001 / CHANGE-1
# ==============================================================================

DEFAULT_CUSTOMER = {
    "name": "Default Customer",
    "domain": "gateway.com",
    "status": "active",
    "is_protected": True,
}

DEFAULT_USERS = [
    {
        "email": "admin@gateway.com",
        "name": "Admin",
        "role": "system_admin",
        "default_password": "test",
    },
    {
        "email": "tenant_admin@gateway.com",
        "name": "Tenant Admin",
        "role": "tenant_admin",
        "default_password": "test",
    },
    {
        "email": "user@gateway.com",
        "name": "Standard User",
        "role": "tenant_user",
        "default_password": "test",
    },
]

MODULES_REGISTRY = [
    # =========================================================================
    # BLOCK COMMENT: 1-TO-1 CANONICAL MODULE, UI ROUTE & API ENDPOINT SOT
    # Reference: EPIC-RBAC-1TO1-001 / STORY-CANONICAL-ROUTE-PERMS-001
    # Description:
    #   Every module defines its UI route_patterns (/admin/<section>) and
    #   complete Backend API paths + HTTP methods per capability action.
    # =========================================================================
    # -------------------------------------------------------------------------
    # 1. ADMIN SYSTEM INFRASTRUCTURE (System Admin Only)
    # -------------------------------------------------------------------------
    {
        "id": "admin_backup",
        "module": "admin",
        "submodule": "backup",
        "label": "SQL Backup Exporter",
        "description": "System-wide database SQL backup export and restore",
        "route_patterns": ["/admin/backup", "/admin/backup/**"],
        "icon": "Database",
        "display_order": 90,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View SQL Backups", "description": "View system SQL data backup files", "api_path": "/api/admin/backup, /api/admin/backup/**, /admin/backup/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Manage SQL Backups", "description": "Export and manage SQL data backups", "api_path": "/api/admin/backup, /api/admin/backup/**, /admin/backup/**", "http_methods": ["GET", "POST", "PUT", "DELETE"]},
        ],
    },
    {
        "id": "admin_domains",
        "module": "admin",
        "submodule": "domains",
        "label": "Domains",
        "description": "Multi-tenant custom domain routing and SSL configurations",
        "route_patterns": ["/admin/domains", "/admin/domains/**"],
        "icon": "Globe",
        "display_order": 91,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Domains", "description": "View registered system domains", "api_path": "/domains, /domains/**, /api/domains/**, /api/admin/domains/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Manage Domains", "description": "Create and configure system domains", "api_path": "/domains, /domains/**, /api/domains/**, /api/admin/domains/**", "http_methods": ["GET", "POST", "PUT", "DELETE"]},
        ],
    },
    {
        "id": "admin_customers",
        "module": "admin",
        "submodule": "customers",
        "label": "Tenants",
        "description": "Enterprise customer tenant lifecycle management",
        "route_patterns": ["/admin/customers", "/admin/customers/**"],
        "icon": "Building",
        "display_order": 92,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Customers", "description": "View system-wide customer tenants", "api_path": "/admin/customers, /admin/customers/**, /api/admin/customers, /api/admin/customers/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Manage Customers", "description": "Create, edit, suspend, and delete customer tenants", "api_path": "/admin/customers, /admin/customers/**, /api/admin/customers, /api/admin/customers/**", "http_methods": ["GET", "POST", "PUT", "DELETE"]},
        ],
    },
    {
        "id": "admin_permissions",
        "module": "admin",
        "submodule": "permissions",
        "label": "Routes",
        "description": "System-wide RBAC capability catalog and route bindings",
        "route_patterns": ["/admin/permissions", "/admin/permissions/**"],
        "icon": "Lock",
        "display_order": 93,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Routes", "description": "View system permissions and route bindings", "api_path": "/roles/modules, /roles/permissions, /roles/route-permissions, /api/roles/modules, /api/roles/permissions, /api/roles/route-permissions", "http_methods": ["GET"]},
            {"action": "manage", "label": "Manage Routes", "description": "Manage system permissions and route bindings", "api_path": "/roles/modules/**, /roles/permissions/**, /roles/route-permissions/**, /api/roles/modules/**, /api/roles/permissions/**, /api/roles/route-permissions/**", "http_methods": ["GET", "POST", "PUT", "DELETE"]},
        ],
    },
    # -------------------------------------------------------------------------
    # 2. ADMIN CORE & TENANT MANAGEMENT (Tenant Admin & System Admin)
    # -------------------------------------------------------------------------
    {
        "id": "admin_dashboard",
        "module": "admin",
        "submodule": "dashboard",
        "label": "Admin Dashboard",
        "description": "Admin Console overview and system health",
        "route_patterns": ["/admin"],
        "icon": "LayoutDashboard",
        "display_order": 1,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Admin Dashboard", "description": "Access admin dashboard and system overview", "api_path": "/admin, /api/admin", "http_methods": ["GET"]},
        ],
    },
    {
        "id": "admin_users",
        "module": "admin",
        "submodule": "users",
        "label": "Users",
        "description": "User accounts, invitations, and role assignments",
        "route_patterns": ["/admin/users", "/admin/users/**"],
        "icon": "Users",
        "display_order": 2,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Users", "description": "View tenant users list", "api_path": "/admin/users, /admin/users/**, /api/admin/users, /api/admin/users/**", "http_methods": ["GET"]},
            {"action": "create", "label": "Create / Invite Users", "description": "Invite new users to tenant", "api_path": "/admin/users, /admin/users/**, /api/admin/users, /api/admin/users/**", "http_methods": ["POST"]},
            {"action": "edit", "label": "Edit Users", "description": "Edit user roles and profiles", "api_path": "/admin/users/*, /admin/users/**, /api/admin/users/*, /api/admin/users/**", "http_methods": ["PUT", "PATCH"]},
            {"action": "delete", "label": "Deactivate Users", "description": "Deactivate or remove users", "api_path": "/admin/users/*, /api/admin/users/*", "http_methods": ["DELETE"]},
            {"action": "manage", "label": "Full User Management", "description": "Full administrative control over tenant users", "api_path": "/admin/users, /admin/users/**, /api/admin/users, /api/admin/users/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    {
        "id": "admin_roles",
        "module": "admin",
        "submodule": "roles",
        "label": "Roles & Permissions",
        "description": "Custom role creation and granular capability matrices",
        "route_patterns": ["/admin/roles", "/admin/roles/**"],
        "icon": "Shield",
        "display_order": 3,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Roles", "description": "View custom roles and capability matrices", "api_path": "/roles, /roles/**, /api/roles, /api/roles/**, /api/admin/roles, /api/admin/roles/**", "http_methods": ["GET"]},
            {"action": "create", "label": "Create Role", "description": "Create custom tenant roles", "api_path": "/roles, /api/roles, /api/admin/roles", "http_methods": ["POST"]},
            {"action": "edit", "label": "Edit Role", "description": "Modify role permissions matrix", "api_path": "/roles/*, /api/roles/*, /api/admin/roles/*", "http_methods": ["PUT", "PATCH"]},
            {"action": "delete", "label": "Delete Role", "description": "Delete custom roles", "api_path": "/roles/*, /api/roles/*, /api/admin/roles/*", "http_methods": ["DELETE"]},
            {"action": "manage", "label": "Full Role Management", "description": "Full administrative control over roles", "api_path": "/roles, /roles/**, /api/roles, /api/roles/**, /api/admin/roles, /api/admin/roles/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    {
        "id": "admin_knowledge",
        "module": "admin",
        "submodule": "knowledge",
        "label": "Knowledge Bases",
        "description": "Enterprise knowledge base catalog and document ingestion",
        "route_patterns": ["/admin/knowledge", "/admin/knowledge/**"],
        "icon": "BookOpen",
        "display_order": 4,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Knowledge Bases", "description": "Access knowledge bases catalog", "api_path": "/api/knowledge/bases, /api/knowledge/bases/**, /api/v3/knowledge/**", "http_methods": ["GET"]},
            {"action": "create", "label": "Create Knowledge Base", "description": "Create new knowledge bases", "api_path": "/api/knowledge/bases", "http_methods": ["POST"]},
            {"action": "edit", "label": "Edit Knowledge Base", "description": "Update knowledge base settings", "api_path": "/api/knowledge/bases/*", "http_methods": ["PUT", "PATCH"]},
            {"action": "delete", "label": "Delete Knowledge Base", "description": "Delete knowledge bases", "api_path": "/api/knowledge/bases/*, /api/knowledge/documents/*", "http_methods": ["DELETE"]},
            {"action": "ingest", "label": "Ingest Documents", "description": "Upload and vectorize documents", "api_path": "/api/knowledge/bases/*/upload, /api/knowledge/documents/**, /api/v3/knowledge/ingest/**", "http_methods": ["POST"]},
            {"action": "manage", "label": "Full Knowledge Management", "description": "Full administrative control over knowledge bases", "api_path": "/api/knowledge/**, /api/v3/knowledge/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    {
        "id": "admin_profiles",
        "module": "admin",
        "submodule": "profiles",
        "label": "LLM Profiles",
        "description": "LLM provider configurations and prompt profiles",
        "route_patterns": ["/admin/profiles", "/admin/profiles/**"],
        "icon": "Brain",
        "display_order": 5,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View LLM Profiles", "description": "View LLM provider configurations", "api_path": "/api/profiles, /api/profiles/**, /api/llm-profiles, /api/llm-profiles/**", "http_methods": ["GET"]},
            {"action": "create", "label": "Create LLM Profile", "description": "Create new LLM profiles", "api_path": "/api/profiles, /api/llm-profiles", "http_methods": ["POST"]},
            {"action": "edit", "label": "Edit LLM Profile", "description": "Update model parameters and keys", "api_path": "/api/profiles/*, /api/llm-profiles/*", "http_methods": ["PUT", "PATCH"]},
            {"action": "delete", "label": "Delete LLM Profile", "description": "Delete LLM profiles", "api_path": "/api/profiles/*, /api/llm-profiles/*", "http_methods": ["DELETE"]},
            {"action": "manage", "label": "Full LLM Profiles Management", "description": "Full administrative control over LLM profiles", "api_path": "/api/profiles/**, /api/llm-profiles/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    {
        "id": "admin_workflows",
        "module": "admin",
        "submodule": "workflows",
        "label": "Workflows",
        "description": "Manage tenant workflows, imports, exports, and execution lifecycle",
        "route_patterns": ["/admin/workflows", "/admin/workflows/**"],
        "icon": "Workflow",
        "display_order": 6,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Workflows", "description": "View workflow definitions", "api_path": "/workflows, /workflows/*, /workflows/*/invocation-spec, /workflows/*/nodes/*/properties, /workflows/traces/*, /admin/triggers, /api/admin/triggers, /api/workflows, /api/workflows/**, /api/admin/workflows, /api/admin/workflows/**", "http_methods": ["GET"]},
            {"action": "create", "label": "Create / Import Workflow", "description": "Create or import workflows", "api_path": "/workflows, /workflows/import, /workflows/*/duplicate, /api/workflows, /api/workflows/import, /api/workflows/*/duplicate, /api/admin/workflows", "http_methods": ["POST"]},
            {"action": "edit", "label": "Edit / Toggle Workflow", "description": "Modify workflow nodes, properties, or status", "api_path": "/workflows/*/nodes/*/properties, /workflows/*/toggle, /workflows/refresh-token, /api/workflows/**, /api/admin/workflows/**", "http_methods": ["PUT", "PATCH"]},
            {"action": "delete", "label": "Delete Workflow", "description": "Delete workflow definitions", "api_path": "/workflows/*, /api/workflows/*, /api/admin/workflows/*", "http_methods": ["DELETE"]},
            {"action": "execute", "label": "Execute Workflow", "description": "Trigger workflow execution runs", "api_path": "/workflows/*/execute, /workflows/run/**, /run/workflows/**, /webhooks/run/**, /api/workflows/*/execute", "http_methods": ["POST"]},
            {"action": "manage", "label": "Full Workflow Management", "description": "Full control over workflows", "api_path": "/workflows, /workflows/**, /run/workflows/**, /admin/triggers/**, /api/admin/triggers/**, /api/workflows, /api/workflows/**, /api/admin/workflows, /api/admin/workflows/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    {
        "id": "workflow_builder",
        "module": "workflows",
        "submodule": "builder",
        "label": "Workflow Builder",
        "description": "Visual workflow graph canvas and node orchestration builder",
        "route_patterns": ["/workflow-builder", "/workflow-builder/**"],
        "icon": "Workflow",
        "display_order": 22,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "Open Workflow Builder", "description": "Access visual workflow builder canvas", "api_path": "/workflows, /workflows/*, /workflows/*/invocation-spec, /workflows/*/nodes/*/properties, /workflows/traces/*, /api/workflows, /api/workflows/**", "http_methods": ["GET"]},
            {"action": "create", "label": "Create Workflow Canvas", "description": "Create new workflows from builder", "api_path": "/workflows, /workflows/*/duplicate, /api/workflows, /api/workflows/*/duplicate", "http_methods": ["POST"]},
            {"action": "edit", "label": "Edit Workflow Canvas", "description": "Modify workflow canvas nodes and links", "api_path": "/workflows/*/nodes/*/properties, /workflows/*/toggle, /api/workflows/**", "http_methods": ["PUT", "PATCH"]},
            {"action": "delete", "label": "Delete Workflow Canvas", "description": "Delete workflows from builder", "api_path": "/workflows/*, /api/workflows/*", "http_methods": ["DELETE"]},
            {"action": "execute", "label": "Test / Execute Canvas", "description": "Run and test workflows in builder", "api_path": "/workflows/*/execute, /workflows/run/**, /run/workflows/**, /webhooks/run/**, /api/workflows/*/execute", "http_methods": ["POST"]},
            {"action": "manage", "label": "Full Builder Control", "description": "Full control over workflow builder", "api_path": "/workflows, /workflows/**, /api/workflows, /api/workflows/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    # =========================================================================
    # BLOCK COMMENT: UNIFIED STUDIO CONTROL PANEL MODULE (STORY-AGENT-001)
    # Grants post-login Studio hub navigation, overview/catalog reads,
    # pin mutations, and user-scoped trace inspection/stop/replay.
    # =========================================================================
    {
        "id": "studio_hub",
        "module": "studio",
        "submodule": "hub",
        "label": "Studio Control Panel",
        "description": "Unified post-login hub for Agents, Workflows, Tools, and Profiling",
        "route_patterns": ["/studio", "/studio/**"],
        "icon": "LayoutDashboard",
        "display_order": 21,
        "actions": [
            {
                "action": "view",
                "is_route_guard": True,
                "label": "Access Studio Control Panel",
                "description": "View Studio overview, agents, workflows, tools, and execution profiling",
                "api_path": "/api/studio, /api/studio/**, /api/observability/traces, /api/observability/traces/*",
                "http_methods": ["GET"],
            },
            {
                "action": "execute",
                "label": "Interact & Pin in Studio",
                "description": "Pin quick-launch assets and control active traces from Studio",
                "api_path": "/api/studio/pins, /api/studio/pins/*, /api/observability/traces/*/stop, /api/observability/traces/*/restart",
                "http_methods": ["POST", "DELETE"],
            },
            {
                "action": "manage",
                "label": "Full Studio Control",
                "description": "Full control over Studio Control Panel APIs",
                "api_path": "/api/studio, /api/studio/**",
                "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"],
            },
            {
                "action": "tools",
                "label": "Create & Manage Configured Tools",
                "description": "Create, edit, clone, test, and delete single-purpose Configured Tools and Tier-2 Tools in Studio",
                "api_path": "/api/studio/tools/configured, /api/studio/tools/configured/*, /api/studio/tools/configured/*/clone, /api/studio/resources, /api/studio/resources/*, /api/studio/v2/tools, /api/studio/v2/tools/*, /api/studio/v2/tools/*/resolve, /api/studio/agents, /api/studio/agents/*, /api/studio/agents/*/test, /api/studio/approvals, /api/studio/approvals/*",
                "http_methods": ["GET", "POST", "PUT", "DELETE"],
            },
            {
                "action": "mcp_call",
                "label": "Invoke MCP Registry Tools",
                "description": "Discover and execute tenant-authorized MCP-exposed tools over JSON-RPC 2.0",
                "api_path": "/api/mcp, /api/mcp/**",
                "http_methods": ["GET", "POST"],
            },
        ],
    },
    {
        "id": "admin_nodes",
        "module": "admin",
        "submodule": "nodes",
        "label": "Agent Nodes",
        "description": "Agent tool nodes and execution components",
        "route_patterns": ["/admin/nodes", "/admin/nodes/**"],
        "icon": "Boxes",
        "display_order": 7,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Nodes Catalog", "description": "Browse available agent nodes", "api_path": "/nodes, /nodes/**, /categories, /categories/**, /api/nodes, /api/nodes/**, /api/admin/nodes, /api/admin/nodes/**", "http_methods": ["GET"]},
            {"action": "execute", "label": "Execute Standalone Node", "description": "Run isolated node executions", "api_path": "/nodes/*/execute, /nodes/*/test, /api/nodes/*/execute", "http_methods": ["POST"]},
            # =================================================================
            # BLOCK COMMENT: DISABLED NODE CLONE PERMISSION (MANIFEST SOT)
            # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
            # Description:
            #     `admin:nodes:clone` permission removed; node schema/contract
            #     creation and cloning from UI are disabled. `manage` is scoped
            #     to configuring existing node property values & visibility toggles.
            # =================================================================
            # {"action": "clone", "label": "Clone / Create Configured Node", "description": "Clone base nodes into tenant-scoped pre-configured node instances", "api_path": "/nodes/customer/clone, /api/nodes/customer/clone, /api/admin/nodes/customer/clone", "http_methods": ["POST"]},
            {"action": "manage", "label": "Configure Node Values", "description": "Enable nodes and set property values", "api_path": "/nodes/customer/config/**, /admin/customers/*/nodes/**, /api/nodes/customer/config/**, /api/admin/nodes/**", "http_methods": ["GET", "PUT", "PATCH"]},
        ],
    },
    {
        "id": "admin_playground",
        "module": "admin",
        "submodule": "playground",
        "label": "Retrieval Playground",
        "description": "Interactive testing console for vector search and prompt evaluation",
        "route_patterns": ["/admin/playground", "/admin/playground/**"],
        "icon": "Sparkles",
        "display_order": 8,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Playground", "description": "Access retrieval testing console", "api_path": "/api/v1/playground, /api/v1/playground/**, /api/playground/**", "http_methods": ["GET"]},
            {"action": "query", "label": "Query Playground", "description": "Run search queries in playground", "api_path": "/api/v1/playground, /api/v1/playground/**, /api/playground/**", "http_methods": ["POST"]},
        ],
    },
    {
        "id": "admin_presets",
        "module": "admin",
        "submodule": "provider_presets",
        "label": "Provider Presets",
        "description": "Reusable model presets and configurations",
        "route_patterns": ["/admin/provider-presets", "/admin/provider-presets/**"],
        "icon": "Layers",
        "display_order": 9,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Provider Presets", "description": "Access provider presets portal", "api_path": "/admin/provider-presets, /admin/provider-presets/**, /api/admin/provider-presets/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Manage Provider Presets", "description": "Create and update provider presets", "api_path": "/admin/provider-presets, /admin/provider-presets/**, /api/admin/provider-presets/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    {
        "id": "admin_logs",
        "module": "admin",
        "submodule": "logs",
        "label": "Audit & System Logs",
        "description": "Audit logs, request tracing, and execution telemetry",
        "route_patterns": ["/admin/logs", "/admin/logs/**"],
        "icon": "FileText",
        "display_order": 10,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Audit Logs", "description": "Access audit logs console", "api_path": "/observability/**, /api/observability/**, /admin/audit-logs, /admin/audit-logs/**, /api/admin/audit-logs, /api/admin/logs/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Manage Audit Logs", "description": "Configure log retention and export", "api_path": "/observability/**, /api/observability/**, /admin/audit-logs, /admin/audit-logs/**, /api/admin/audit-logs, /api/admin/logs/**", "http_methods": ["GET", "POST", "PUT", "DELETE"]},
        ],
    },
    {
        "id": "admin_oauth",
        "module": "admin",
        "submodule": "oauth",
        "label": "OAuth Integrations",
        "description": "OAuth 2.0 connected apps and provider credentials",
        "route_patterns": ["/admin/oauth", "/admin/oauth/**", "/oauth/google"],
        "icon": "Key",
        "display_order": 11,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View OAuth Integrations", "description": "View connected OAuth integrations", "api_path": "/admin/oauth, /admin/oauth/**, /api/admin/oauth/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Configure OAuth Integrations", "description": "Configure OAuth providers and credentials", "api_path": "/admin/oauth, /admin/oauth/**, /api/admin/oauth/**", "http_methods": ["GET", "POST", "PUT", "DELETE"]},
        ],
    },
    {
        "id": "admin_metrics",
        "module": "admin",
        "submodule": "metrics",
        "label": "Metrics / KPI",
        "description": "System usage telemetry and cost analytics charts",
        "route_patterns": ["/admin/metrics", "/admin/metrics/**", "/metrics", "/metrics/**"],
        "icon": "Activity",
        "display_order": 12,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Metrics", "description": "Access metrics analytics charts", "api_path": "/observability/metrics/**, /api/observability/**, /api/admin/metrics/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Configure Metrics", "description": "Configure telemetry metrics collection", "api_path": "/observability/metrics/**, /api/observability/**, /api/admin/metrics/**", "http_methods": ["GET", "POST", "PUT", "DELETE"]},
        ],
    },
    # =========================================================================
    # BLOCK COMMENT: SEPARATE API KEYS MODULE (EPIC-AUTH-001)
    # Reference: EPIC-AUTH-001 / STORY-1.5
    # Description:
    #   Dedicated RBAC module for /admin/api-keys so "API Keys" renders as its
    #   own Admin tab/route separate from "Company Settings" (admin_settings).
    # =========================================================================
    {
        "id": "admin_api_keys",
        "module": "admin",
        "submodule": "api_keys",
        "label": "API Keys",
        "description": "Manage tenant-scoped M2M API keys for 3rd-party gateway calls",
        "route_patterns": ["/admin/api-keys", "/admin/api-keys/**"],
        "icon": "Key",
        "display_order": 6,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View API Keys", "description": "View tenant API keys and masked prefixes", "api_path": "/admin/api-keys, /admin/api-keys/**, /api/v1/admin/api-keys, /api/v1/admin/api-keys/**", "http_methods": ["GET"]},
            {"action": "manage", "label": "Manage API Keys", "description": "Create, update, toggle, and revoke tenant API keys", "api_path": "/admin/api-keys, /admin/api-keys/**, /api/v1/admin/api-keys, /api/v1/admin/api-keys/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
    {
        "id": "admin_settings",
        "module": "admin",
        "submodule": "company_settings",
        "label": "Company Settings",
        "description": "Tenant profile, LLM & RAG defaults, and custom configurations",
        "route_patterns": ["/admin/company-settings", "/admin/company-settings/**"],
        "icon": "Settings",
        "display_order": 13,
        "actions": [
            {"action": "view", "is_route_guard": True, "label": "View Company Settings", "description": "View tenant configuration settings", "api_path": "/api/admin/company/**", "http_methods": ["GET"]},
            {"action": "edit", "label": "Edit Company Settings", "description": "Update tenant settings and configurations", "api_path": "/api/admin/company/**", "http_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        ],
    },
]

WILDCARD_PERMISSIONS = [
    {"id": "*:*:*", "module": "admin", "submodule": "all", "action": "*", "label": "Global System Super Admin", "description": "Unrestricted system super admin access", "is_route_guard": True},
    {"id": "admin:*:*", "module": "admin", "submodule": "all", "action": "*", "label": "Admin Domain Full Access", "description": "Full access to all admin submodules", "is_route_guard": True},
    {"id": "workflows:*:*", "module": "workflows", "submodule": "all", "action": "*", "label": "Workflows Domain Full Access", "description": "Full access to workflow submodules", "is_route_guard": True},
]

ROLE_PRESETS = [
    {
        "role_type": "system_admin",
        "role_name": "System Super Admin",
        "description": "Full system-wide administrative access across all tenants and infrastructure",
        "is_system_preset": True,
        "permissions": ["*:*:*"],
    },
    {
        "role_type": "tenant_admin",
        "role_name": "Tenant Administrator",
        "description": "Full administrative control within assigned customer tenant (Users, Roles, Knowledge, Profiles, Workflows, Logs, Settings)",
        "is_system_preset": True,
        "permissions": [
            "admin:dashboard:view",
            "admin:users:view",
            "admin:users:create",
            "admin:users:edit",
            "admin:users:delete",
            "admin:users:manage",
            "admin:roles:view",
            "admin:roles:create",
            "admin:roles:edit",
            "admin:roles:delete",
            "admin:roles:manage",
            "admin:knowledge:view",
            "admin:knowledge:create",
            "admin:knowledge:edit",
            "admin:knowledge:delete",
            "admin:knowledge:ingest",
            "admin:knowledge:manage",
            "admin:profiles:view",
            "admin:profiles:create",
            "admin:profiles:edit",
            "admin:profiles:delete",
            "admin:profiles:manage",
            "admin:workflows:view",
            "admin:workflows:create",
            "admin:workflows:edit",
            "admin:workflows:delete",
            "admin:workflows:execute",
            "admin:workflows:manage",
            "workflows:builder:view",
            "workflows:builder:create",
            "workflows:builder:edit",
            "workflows:builder:delete",
            "workflows:builder:execute",
            "workflows:builder:manage",
            "studio:hub:view",
            "studio:hub:execute",
            "studio:hub:manage",
            "studio:hub:tools",
            "studio:hub:mcp_call",
            "admin:nodes:view",
            "admin:nodes:execute",
            # Disabled: `admin:nodes:clone` removed (EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)
            # "admin:nodes:clone",
            "admin:nodes:manage",
            "admin:playground:view",
            "admin:playground:query",
            "admin:provider_presets:view",
            "admin:provider_presets:manage",
            "admin:logs:view",
            "admin:logs:manage",
            "admin:oauth:view",
            "admin:oauth:manage",
            "admin:metrics:view",
            "admin:metrics:manage",
            "admin:company_settings:view",
            "admin:company_settings:edit",
            "admin:api_keys:view",
            "admin:api_keys:manage",
        ],
    },
    {
        "role_type": "tenant_user",
        "role_name": "Standard User",
        "description": "Baseline access for standard tenant users (Knowledge reading, Node viewing)",
        "is_system_preset": True,
        "permissions": [
            "admin:knowledge:view",
            "admin:nodes:view",
        ],
    },
    {
        "role_type": "workflow_designer",
        "role_name": "Workflow Designer",
        "description": "Design and view workflow canvases, configure nodes, test canvas runs, and access node catalog.",
        "is_system_preset": True,
        "permissions": [
            "workflows:builder:view",
            "workflows:builder:create",
            "workflows:builder:edit",
            "workflows:builder:delete",
            "workflows:builder:execute",
            "workflows:builder:manage",
            "studio:hub:view",
            "studio:hub:execute",
            "studio:hub:tools",
            "studio:hub:mcp_call",
            "admin:nodes:view",
            "admin:nodes:execute",
            # Disabled: Workflow Designer cannot mutate admin node configs (EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)
            # "admin:nodes:manage",
            "admin:knowledge:view",
            "admin:profiles:view",
        ],
    },
    # =========================================================================
    # BLOCK COMMENT: LEAST-PRIVILEGE M2M WORKFLOW RUNNER ROLE PRESET
    # Reference: EPIC-AUTH-001 / STORY-TENANT-KEY-OWNERSHIP-001
    # Description:
    #   Default role preset assigned to tenant API keys when no custom role_id
    #   is specified. Grants workflow execution and trace polling within the
    #   key's customer_id boundary without administrative or builder edit rights.
    # =========================================================================
    {
        "role_type": "workflow_runner",
        "role_name": "Workflow API Runner",
        "description": "Least-privilege service role for tenant API keys to execute tenant workflows and read execution traces.",
        "is_system_preset": True,
        "permissions": [
            "workflows:builder:execute",
            "admin:workflows:execute",
            "workflows:builder:view",
            "studio:hub:mcp_call",
        ],
    },
]

STANDARD_PRESETS = [
    {
        "provider_key": "ollama",
        "name": "ollama",
        "display_name": "Ollama (Local)",
        "description": "Local open-source LLM & embedding engine via Ollama",
        "base_url": "http://localhost:11434",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/api/chat",
                "models": ["llama3.2", "qwen2.5-coder", "mistral", "llama3.1", "qwen3:0.6b"],
                "default_model": "llama3.2",
                "api_key": None,
                "payload_structure": {"payload_format": "ollama", "messages_key": "messages"},
            },
            {
                "name": "embedding",
                "endpoint": "/api/embeddings",
                "models": [
                    {"model": "nomic-embed-text", "dimension": 768},
                    {"model": "bge-m3", "dimension": 1024},
                    {"model": "mxbai-embed-large", "dimension": 1024},
                    {"model": "all-minilm", "dimension": 384},
                ],
                "default_model": "nomic-embed-text",
                "api_key": None,
                "payload_structure": {"payload_format": "ollama", "input_key": "prompt"},
            },
            {
                "name": "reranking",
                "endpoint": "/api/chat",
                "models": ["qwen3:0.6b", "bge-reranker-large", "bge-reranker-base"],
                "default_model": "qwen3:0.6b",
                "api_key": None,
                "payload_structure": {"payload_format": "ollama_chat_score"},
            },
        ],
        "chat_models": ["llama3.2", "qwen2.5-coder", "mistral", "llama3.1", "qwen3:0.6b"],
        "default_chat_model": "llama3.2",
        "search_endpoint": "/api/chat",
        "embedding_models": [
            {"model": "nomic-embed-text", "dimension": 768},
            {"model": "bge-m3", "dimension": 1024},
            {"model": "mxbai-embed-large", "dimension": 1024},
            {"model": "all-minilm", "dimension": 384},
        ],
        "default_embedding_model": "nomic-embed-text",
        "default_embedding_dimension": 768,
        "embedding_endpoint": "/api/embeddings",
        "rerank_models": ["qwen3:0.6b", "bge-reranker-large", "bge-reranker-base"],
        "default_rerank_model": "qwen3:0.6b",
        "rerank_endpoint": "/api/chat",
        "default_temperature": 0.7,
        "default_max_tokens": 1024,
        "connect_timeout_seconds": 5.0,
        "read_timeout_seconds": 120.0,
        "api_key_header": None,
        "capability_configs": {
            "chat": {"payload_format": "ollama", "messages_key": "messages"},
            "embeddings": {"payload_format": "ollama", "input_key": "prompt"},
            "rerank": {"payload_format": "ollama_chat_score"},
        },
        "is_active": True,
    },
    {
        "provider_key": "vllm",
        "name": "vllm",
        "display_name": "vLLM Server",
        "description": "High-throughput vLLM inference engine with OpenAI-compatible API",
        "base_url": "http://localhost:8000/v1",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/chat/completions",
                "models": ["meta-llama/Llama-3.1-8B-Instruct", "Qwen/Qwen2.5-7B-Instruct", "mistralai/Mistral-7B-Instruct-v0.3"],
                "default_model": "meta-llama/Llama-3.1-8B-Instruct",
                "api_key": None,
                "payload_structure": {"payload_format": "openai", "messages_key": "messages"},
            },
            {
                "name": "embedding",
                "endpoint": "/embeddings",
                "models": [
                    {"model": "BAAI/bge-m3", "dimension": 1024},
                    {"model": "BAAI/bge-large-en-v1.5", "dimension": 1024},
                    {"model": "intfloat/e5-large-v2", "dimension": 1024},
                ],
                "default_model": "BAAI/bge-m3",
                "api_key": None,
                "payload_structure": {"payload_format": "openai", "input_key": "input"},
            },
            {
                "name": "reranking",
                "endpoint": "/rerank",
                "models": ["BAAI/bge-reranker-large", "BAAI/bge-reranker-v2-m3"],
                "default_model": "BAAI/bge-reranker-large",
                "api_key": None,
                "payload_structure": {"payload_format": "cohere_vllm_rerank"},
            },
        ],
        "chat_models": ["meta-llama/Llama-3.1-8B-Instruct", "Qwen/Qwen2.5-7B-Instruct", "mistralai/Mistral-7B-Instruct-v0.3"],
        "default_chat_model": "meta-llama/Llama-3.1-8B-Instruct",
        "search_endpoint": "/chat/completions",
        "embedding_models": [
            {"model": "BAAI/bge-m3", "dimension": 1024},
            {"model": "BAAI/bge-large-en-v1.5", "dimension": 1024},
            {"model": "intfloat/e5-large-v2", "dimension": 1024},
        ],
        "default_embedding_model": "BAAI/bge-m3",
        "default_embedding_dimension": 1024,
        "embedding_endpoint": "/embeddings",
        "rerank_models": ["BAAI/bge-reranker-large", "BAAI/bge-reranker-v2-m3"],
        "default_rerank_model": "BAAI/bge-reranker-large",
        "rerank_endpoint": "/rerank",
        "default_temperature": 0.7,
        "default_max_tokens": 2048,
        "connect_timeout_seconds": 5.0,
        "read_timeout_seconds": 120.0,
        "api_key_header": "Authorization",
        "capability_configs": {
            "chat": {"payload_format": "openai", "messages_key": "messages"},
            "embeddings": {"payload_format": "openai", "input_key": "input"},
            "rerank": {"payload_format": "cohere_vllm_rerank"},
        },
        "is_active": True,
    },
    {
        "provider_key": "openai",
        "name": "openai",
        "display_name": "OpenAI",
        "description": "Official OpenAI API (GPT-4o, text-embedding-3)",
        "base_url": "https://api.openai.com/v1",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/chat/completions",
                "models": ["gpt-4o", "gpt-4o-mini", "o3-mini", "gpt-4-turbo"],
                "default_model": "gpt-4o",
                "api_key": None,
                "payload_structure": {"payload_format": "openai", "messages_key": "messages"},
            },
            {
                "name": "embedding",
                "endpoint": "/embeddings",
                "models": [
                    {"model": "text-embedding-3-small", "dimension": 1536},
                    {"model": "text-embedding-3-large", "dimension": 3072},
                    {"model": "text-embedding-ada-002", "dimension": 1536},
                ],
                "default_model": "text-embedding-3-small",
                "api_key": None,
                "payload_structure": {"payload_format": "openai", "input_key": "input"},
            },
            {
                "name": "reranking",
                "endpoint": "/chat/completions",
                "models": ["gpt-4o-mini", "gpt-4o"],
                "default_model": "gpt-4o-mini",
                "api_key": None,
                "payload_structure": {"payload_format": "openai_chat_score"},
            },
        ],
        "chat_models": ["gpt-4o", "gpt-4o-mini", "o3-mini", "gpt-4-turbo"],
        "default_chat_model": "gpt-4o",
        "search_endpoint": "/chat/completions",
        "embedding_models": [
            {"model": "text-embedding-3-small", "dimension": 1536},
            {"model": "text-embedding-3-large", "dimension": 3072},
            {"model": "text-embedding-ada-002", "dimension": 1536},
        ],
        "default_embedding_model": "text-embedding-3-small",
        "default_embedding_dimension": 1536,
        "embedding_endpoint": "/embeddings",
        "rerank_models": ["gpt-4o-mini", "gpt-4o"],
        "default_rerank_model": "gpt-4o-mini",
        "rerank_endpoint": "/chat/completions",
        "default_temperature": 0.7,
        "default_max_tokens": 2048,
        "api_key_header": "Authorization",
        "capability_configs": {
            "chat": {"payload_format": "openai", "messages_key": "messages"},
            "embeddings": {"payload_format": "openai", "input_key": "input"},
            "rerank": {"payload_format": "openai_chat_score"},
        },
        "is_active": True,
    },
    {
        "provider_key": "cohere",
        "name": "cohere",
        "display_name": "Cohere (Rerank & Embed)",
        "description": "High-performance specialized reranking and embedding models from Cohere",
        "base_url": "https://api.cohere.com/v2",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/chat",
                "models": ["command-r-plus", "command-r", "command-light"],
                "default_model": "command-r",
                "api_key": None,
                "payload_structure": {"payload_format": "cohere"},
            },
            {
                "name": "embedding",
                "endpoint": "/embed",
                "models": [
                    {"model": "embed-english-v3.0", "dimension": 1024},
                    {"model": "embed-multilingual-v3.0", "dimension": 1024},
                    {"model": "embed-english-light-v3.0", "dimension": 384},
                ],
                "default_model": "embed-english-v3.0",
                "api_key": None,
                "payload_structure": {"payload_format": "cohere"},
            },
            {
                "name": "reranking",
                "endpoint": "/rerank",
                "models": ["rerank-v3.5", "rerank-english-v3.0", "rerank-multilingual-v3.0"],
                "default_model": "rerank-v3.5",
                "api_key": None,
                "payload_structure": {"payload_format": "cohere_rerank"},
            },
        ],
        "chat_models": ["command-r-plus", "command-r", "command-light"],
        "default_chat_model": "command-r",
        "search_endpoint": "/chat",
        "embedding_models": [
            {"model": "embed-english-v3.0", "dimension": 1024},
            {"model": "embed-multilingual-v3.0", "dimension": 1024},
            {"model": "embed-english-light-v3.0", "dimension": 384},
        ],
        "default_embedding_model": "embed-english-v3.0",
        "default_embedding_dimension": 1024,
        "embedding_endpoint": "/embed",
        "rerank_models": ["rerank-v3.5", "rerank-english-v3.0", "rerank-multilingual-v3.0"],
        "default_rerank_model": "rerank-v3.5",
        "rerank_endpoint": "/rerank",
        "default_temperature": 0.3,
        "default_max_tokens": 1024,
        "api_key_header": "Authorization",
        "capability_configs": {
            "rerank": {"payload_format": "cohere_rerank"},
            "embeddings": {"payload_format": "cohere"},
        },
        "is_active": True,
    },
    {
        "provider_key": "grok",
        "name": "grok",
        "display_name": "Grok / xAI",
        "description": "xAI Grok models with high reasoning performance",
        "base_url": "https://api.x.ai/v1",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/chat/completions",
                "models": ["grok-2-latest", "grok-2-vision-1212", "grok-beta"],
                "default_model": "grok-2-latest",
                "api_key": None,
                "payload_structure": {"payload_format": "openai", "messages_key": "messages"},
            },
            {
                "name": "embedding",
                "endpoint": "/embeddings",
                "models": [
                    {"model": "v1/embeddings", "dimension": 1536},
                ],
                "default_model": "v1/embeddings",
                "api_key": None,
                "payload_structure": {"payload_format": "openai", "input_key": "input"},
            },
            {
                "name": "reranking",
                "endpoint": "/chat/completions",
                "models": ["grok-2-latest"],
                "default_model": "grok-2-latest",
                "api_key": None,
                "payload_structure": {"payload_format": "openai_chat_score"},
            },
        ],
        "chat_models": ["grok-2-latest", "grok-2-vision-1212", "grok-beta"],
        "default_chat_model": "grok-2-latest",
        "search_endpoint": "/chat/completions",
        "embedding_models": [
            {"model": "v1/embeddings", "dimension": 1536},
        ],
        "default_embedding_model": "v1/embeddings",
        "default_embedding_dimension": 1536,
        "embedding_endpoint": "/embeddings",
        "rerank_models": ["grok-2-latest"],
        "default_rerank_model": "grok-2-latest",
        "rerank_endpoint": "/chat/completions",
        "default_temperature": 0.7,
        "default_max_tokens": 2048,
        "api_key_header": "Authorization",
        "capability_configs": {
            "chat": {"payload_format": "openai", "messages_key": "messages"},
            "embeddings": {"payload_format": "openai", "input_key": "input"},
        },
        "is_active": True,
    },
    {
        "provider_key": "azure",
        "name": "azure",
        "display_name": "Azure OpenAI",
        "description": "Microsoft Azure OpenAI Service deployments",
        "base_url": "https://{resource}.openai.azure.com",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/openai/deployments/{model}/chat/completions?api-version=2024-02-01",
                "models": ["gpt-4o", "gpt-4o-mini", "gpt-35-turbo"],
                "default_model": "gpt-4o",
                "api_key": None,
                "payload_structure": {"payload_format": "azure_openai"},
            },
            {
                "name": "embedding",
                "endpoint": "/openai/deployments/{model}/embeddings?api-version=2024-02-01",
                "models": [
                    {"model": "text-embedding-3-small", "dimension": 1536},
                    {"model": "text-embedding-3-large", "dimension": 3072},
                ],
                "default_model": "text-embedding-3-small",
                "api_key": None,
                "payload_structure": {"payload_format": "azure_openai"},
            },
            {
                "name": "reranking",
                "endpoint": "/openai/deployments/{model}/chat/completions?api-version=2024-02-01",
                "models": ["gpt-4o-mini"],
                "default_model": "gpt-4o-mini",
                "api_key": None,
                "payload_structure": {"payload_format": "azure_openai"},
            },
        ],
        "chat_models": ["gpt-4o", "gpt-4o-mini", "gpt-35-turbo"],
        "default_chat_model": "gpt-4o",
        "search_endpoint": "/openai/deployments/{model}/chat/completions?api-version=2024-02-01",
        "embedding_models": [
            {"model": "text-embedding-3-small", "dimension": 1536},
            {"model": "text-embedding-3-large", "dimension": 3072},
        ],
        "default_embedding_model": "text-embedding-3-small",
        "default_embedding_dimension": 1536,
        "embedding_endpoint": "/openai/deployments/{model}/embeddings?api-version=2024-02-01",
        "rerank_models": ["gpt-4o-mini"],
        "default_rerank_model": "gpt-4o-mini",
        "rerank_endpoint": "/openai/deployments/{model}/chat/completions?api-version=2024-02-01",
        "default_temperature": 0.7,
        "default_max_tokens": 2048,
        "api_key_header": "api-key",
        "capability_configs": {
            "chat": {"payload_format": "azure_openai"},
            "embeddings": {"payload_format": "azure_openai"},
            "rerank": {"payload_format": "azure_openai"},
        },
        "is_active": True,
    },
    {
        "provider_key": "anthropic",
        "name": "anthropic",
        "display_name": "Anthropic Claude",
        "description": "Anthropic Claude AI API",
        "base_url": "https://api.anthropic.com/v1",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/messages",
                "models": ["claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022", "claude-3-opus-20240229"],
                "default_model": "claude-3-5-sonnet-20241022",
                "api_key": None,
                "payload_structure": {"payload_format": "anthropic_messages"},
            },
            {
                "name": "reranking",
                "endpoint": "/messages",
                "models": ["claude-3-5-haiku-20241022"],
                "default_model": "claude-3-5-haiku-20241022",
                "api_key": None,
                "payload_structure": {"payload_format": "anthropic_messages"},
            },
        ],
        "chat_models": ["claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022", "claude-3-opus-20240229"],
        "default_chat_model": "claude-3-5-sonnet-20241022",
        "search_endpoint": "/messages",
        "embedding_models": [],
        "default_embedding_model": None,
        "default_embedding_dimension": None,
        "embedding_endpoint": None,
        "rerank_models": ["claude-3-5-haiku-20241022"],
        "default_rerank_model": "claude-3-5-haiku-20241022",
        "rerank_endpoint": "/messages",
        "default_temperature": 0.7,
        "default_max_tokens": 2048,
        "api_key_header": "x-api-key",
        "capability_configs": {
            "chat": {"payload_format": "anthropic_messages"},
        },
        "is_active": True,
    },
    {
        "provider_key": "gemini",
        "name": "gemini",
        "display_name": "Google Gemini",
        "description": "Google Gemini API (gemini-2.5-flash, gemini-2.5-pro, gemini-1.5-flash, gemini-1.5-pro)",
        "base_url": "https://generativelanguage.googleapis.com",
        "model_types": [
            {
                "name": "search",
                "endpoint": "/v1beta/models/{model}:generateContent",
                "models": ["gemini-3-pro", "gemini-3.5-flash", "gemini-3.5-pro"],
                "default_model": "gemini-3.5-flash",
                "api_key": None,
                "payload_structure": {"payload_format": "gemini"},
            },
            {
                "name": "embedding",
                "endpoint": "/v1beta/models/{model}:embedContent",
                "models": [
                    {"model": "text-embedding-004", "dimension": 768},
                ],
                "default_model": "text-embedding-004",
                "api_key": None,
                "payload_structure": {"payload_format": "gemini"},
            },
            {
                "name": "reranking",
                "endpoint": "/v1beta/models/{model}:generateContent",
                "models": ["gemini-2.5-flash", "gemini-1.5-flash"],
                "default_model": "gemini-2.5-flash",
                "api_key": None,
                "payload_structure": {"payload_format": "gemini"},
            },
        ],
        "chat_models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-1.5-flash", "gemini-1.5-pro"],
        "default_chat_model": "gemini-2.5-flash",
        "search_endpoint": "/v1beta/models/{model}:generateContent",
        "embedding_models": [
            {"model": "text-embedding-004", "dimension": 768},
        ],
        "default_embedding_model": "text-embedding-004",
        "default_embedding_dimension": 768,
        "embedding_endpoint": "/v1beta/models/{model}:embedContent",
        "rerank_models": ["gemini-2.5-flash", "gemini-1.5-flash"],
        "default_rerank_model": "gemini-2.5-flash",
        "rerank_endpoint": "/v1beta/models/{model}:generateContent",
        "default_temperature": 0.7,
        "default_max_tokens": 2048,
        "api_key_header": "x-goog-api-key",
        "capability_configs": {
            "chat": {"payload_format": "gemini"},
            "embeddings": {"payload_format": "gemini"},
        },
        "is_active": True,
    },
]

DEFAULT_DOMAINS = [
    {
        "domain_key": "general",
        "name": "General Knowledge",
        "description": "Standard general document domain schema",
        "scope": "SYSTEM",
        "schema_data": {
            "default_path": "/admin/knowledge",
            "icon": "Globe",
            "theme_color": "#2563eb",
            "status": "active",
            "fields": [
                {"key": "title", "label": "Title", "type": "string", "weight": 1.5, "importance": "high", "required": False, "description": "Document title"},
                {"key": "author", "label": "Author", "type": "string", "weight": 1.0, "importance": "medium", "required": False, "description": "Document author"},
                {"key": "summary", "label": "Summary", "type": "string", "weight": 2.0, "importance": "high", "required": False, "description": "Brief content summary"},
            ],
        },
    },
]


# ==============================================================================
# SECTION 2: IDEMPOTENT SCHEMA MIGRATION HELPERS
# Reference: EPIC-DB-MIGRATION-001 / CHANGE-1
# ==============================================================================

def _refresh_workflow_node_properties_table(sync_conn):
    from app.core.database import Base
    inspector = inspect(sync_conn)
    if not inspector.has_table("workflow_node_properties"):
        return

    columns = {column["name"] for column in inspector.get_columns("workflow_node_properties")}
    expected_columns = {"workflow_id", "agent_node_id", "agent_name", "properties"}
    legacy_columns = {"workflow_node_id", "key", "value"}
    if expected_columns.issubset(columns) and columns.isdisjoint(legacy_columns):
        if "label" not in columns:
            sync_conn.exec_driver_sql("ALTER TABLE workflow_node_properties ADD COLUMN label VARCHAR(255)")
        if "input_contract" not in columns:
            sync_conn.exec_driver_sql("ALTER TABLE workflow_node_properties ADD COLUMN input_contract JSON")
        if "output_contract" not in columns:
            sync_conn.exec_driver_sql("ALTER TABLE workflow_node_properties ADD COLUMN output_contract JSON")
        if "allow_node_testing" not in columns:
            sync_conn.exec_driver_sql("ALTER TABLE workflow_node_properties ADD COLUMN allow_node_testing BOOLEAN")
        return

    Base.metadata.tables["workflow_node_properties"].drop(sync_conn, checkfirst=True)


def _refresh_customer_nodes_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("customer_nodes"):
        return

    columns = {column["name"] for column in inspector.get_columns("customer_nodes")}
    if "input_contract" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customer_nodes ADD COLUMN input_contract JSON")
    if "output_contract" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customer_nodes ADD COLUMN output_contract JSON")
    if "label" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customer_nodes ADD COLUMN label VARCHAR(255)")


def _refresh_customers_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("customers"):
        return

    columns = {column["name"] for column in inspector.get_columns("customers")}
    if "custom_plugins_enabled" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN custom_plugins_enabled BOOLEAN DEFAULT 0")
    if "plugin_storage_path" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN plugin_storage_path VARCHAR(500)")
    if "email" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN email VARCHAR(255)")
    if "address" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN address VARCHAR(500)")
    if "contact_person" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN contact_person VARCHAR(255)")
    if "document_types" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN document_types JSON")
    if "settings" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN settings JSON")
    if "allowed_domains" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN allowed_domains JSON")
    if "is_protected" not in columns:
        # STORY-TENANT-PROTECT-001: Default all existing tenants to unprotected (0), then protect built-in system/default tenants (1)
        sync_conn.exec_driver_sql("ALTER TABLE customers ADD COLUMN is_protected BOOLEAN NOT NULL DEFAULT 0")
        sync_conn.exec_driver_sql(
            "UPDATE customers SET is_protected = 1 "
            "WHERE LOWER(name) IN ('system', 'system account', 'system_account', 'default customer') "
            "OR LOWER(domain) IN ('system', 'system_account')"
        )

    indexes = inspector.get_indexes("customers")
    for idx in indexes:
        if idx.get("name") in ("domain", "ix_customers_domain") and idx.get("unique"):
            try:
                sync_conn.exec_driver_sql(f"ALTER TABLE customers DROP INDEX {idx['name']}")
            except Exception as e:
                logger.warning(f"Could not drop unique index {idx['name']} on customers: {e}")


def _refresh_permissions_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("permissions"):
        return

    column_map = {column["name"]: column for column in inspector.get_columns("permissions")}
    columns = set(column_map)
    if "submodule" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE permissions ADD COLUMN submodule VARCHAR(50)")
    if "module_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE permissions ADD COLUMN module_id VARCHAR(50)")
    if "action" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE permissions ADD COLUMN action VARCHAR(50)")
    if "is_route_guard" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE permissions ADD COLUMN is_route_guard BOOLEAN DEFAULT 0")
    if "api_path" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE permissions ADD COLUMN api_path TEXT")
    elif sync_conn.dialect.name == "mysql" and "VARCHAR" in str(column_map["api_path"].get("type", "")).upper():
        # Studio tool permissions list >255 chars of comma-separated paths.
        sync_conn.exec_driver_sql("ALTER TABLE permissions MODIFY COLUMN api_path TEXT NULL")
    if "http_methods" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE permissions ADD COLUMN http_methods JSON")


def _refresh_route_permissions_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("route_permissions"):
        return

    columns = {column["name"] for column in inspector.get_columns("route_permissions")}
    if "customer_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE route_permissions ADD COLUMN customer_id VARCHAR(36)")
    if "module" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE route_permissions ADD COLUMN module VARCHAR(50)")
    if "submodule" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE route_permissions ADD COLUMN submodule VARCHAR(50)")
    if "label" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE route_permissions ADD COLUMN label VARCHAR(150)")
    if "http_method" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE route_permissions ADD COLUMN http_method VARCHAR(20) DEFAULT '*'")

    indexes = inspector.get_indexes("route_permissions")
    for idx in indexes:
        if idx.get("name") == "ix_route_permissions_pattern" and idx.get("unique"):
            try:
                sync_conn.exec_driver_sql("DROP INDEX ix_route_permissions_pattern ON route_permissions")
                sync_conn.exec_driver_sql("CREATE INDEX ix_route_permissions_pattern ON route_permissions (pattern)")
            except Exception:
                pass


def _refresh_role_permissions_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("role_permissions"):
        return

    columns = {column["name"] for column in inspector.get_columns("role_permissions")}
    if "allowed_methods" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE role_permissions ADD COLUMN allowed_methods JSON")


def _refresh_nodes_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("nodes"):
        return

    columns = {column["name"] for column in inspector.get_columns("nodes")}
    if "customer_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN customer_id VARCHAR(36)")
    # STORY-AGENT-002: Single-Purpose Configured Tools metadata & MCP exposure columns
    if "is_configured_tool" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN is_configured_tool BOOLEAN NOT NULL DEFAULT 0")
    if "parent_node_name" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN parent_node_name VARCHAR(255)")
    if "tool_slug" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN tool_slug VARCHAR(255)")
    if "locked_inputs" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN locked_inputs JSON")
    if "is_mcp_exposed" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN is_mcp_exposed BOOLEAN NOT NULL DEFAULT 0")
    if "created_by" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN created_by VARCHAR(36)")
    if "created_at" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN created_at VARCHAR(100)")
    if "updated_at" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN updated_at VARCHAR(100)")
    # STORY-NODE-VISIBILITY-001: Global end-user visibility & deletion protection
    if "available_for_end_user" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN available_for_end_user BOOLEAN NOT NULL DEFAULT 1")
        sync_conn.exec_driver_sql("UPDATE nodes SET available_for_end_user = 0 WHERE name = 'base_node'")
    if "is_protected" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN is_protected BOOLEAN NOT NULL DEFAULT 0")
        sync_conn.exec_driver_sql("UPDATE nodes SET is_protected = 1 WHERE name = 'base_node'")
    # EPIC-RESOURCE-001: Manifest-synced safety caps & tenant config flag
    if "platform_safety_caps" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN platform_safety_caps JSON")
    if "requires_tenant_config" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE nodes ADD COLUMN requires_tenant_config BOOLEAN NOT NULL DEFAULT 1")


def _refresh_categories_table(sync_conn):
    """EPIC-RESOURCE-001: Add optional customer_id to categories for tenant functional categories."""
    inspector = inspect(sync_conn)
    if not inspector.has_table("categories"):
        return
    columns = {column["name"] for column in inspector.get_columns("categories")}
    if "customer_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE categories ADD COLUMN customer_id VARCHAR(36)")


def _refresh_workflows_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("workflows"):
        return

    columns = {column["name"] for column in inspector.get_columns("workflows")}
    if "is_runnable" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE workflows ADD COLUMN is_runnable BOOLEAN DEFAULT 1")
    # STORY-AGENT-001: Add Studio classification, tags, and created_at columns idempotently
    if "asset_type" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE workflows ADD COLUMN asset_type VARCHAR(32) NOT NULL DEFAULT 'workflow'")
    if "tags" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE workflows ADD COLUMN tags JSON")
    if "created_at" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE workflows ADD COLUMN created_at VARCHAR(100)")


def _refresh_pending_actions_table(sync_conn):
    """STORY-HITL-WF-001: Additive workflow approval, hold, escalation & resume snapshot columns."""
    inspector = inspect(sync_conn)
    if not inspector.has_table("pending_actions"):
        return

    columns = {column["name"] for column in inspector.get_columns("pending_actions")}
    if "node_label" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN node_label VARCHAR(255)")
    if "assigned_approver_user_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN assigned_approver_user_id VARCHAR(36)")
    if "escalation_role" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN escalation_role VARCHAR(64)")
    if "pause_reason" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN pause_reason VARCHAR(255)")
    if "matched_rule_summary" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN matched_rule_summary TEXT")
    if "on_expire_action" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN on_expire_action VARCHAR(32) NOT NULL DEFAULT 'EXPIRED'")
    if "hold_timeout_seconds" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN hold_timeout_seconds INTEGER")
    if "hold_expires_at" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN hold_expires_at VARCHAR(100)")
    if "context_snapshot" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN context_snapshot JSON")
    if "workflow_history" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN workflow_history JSON")
    if "resume_snapshot" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN resume_snapshot JSON")
    if "audit_trail" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE pending_actions ADD COLUMN audit_trail JSON")


def _refresh_mcp_tables(sync_conn):
    """STORY-MCP-003: Additive health error, timestamps & optional auto-sync columns."""
    inspector = inspect(sync_conn)
    if inspector.has_table("mcp_servers"):
        cols = {c["name"] for c in inspector.get_columns("mcp_servers")}
        if "last_error" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN last_error TEXT")
        if "last_tested_at" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN last_tested_at VARCHAR(100)")
        if "auto_sync_enabled" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN auto_sync_enabled BOOLEAN NOT NULL DEFAULT 0")
        if "auto_sync_interval_hours" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN auto_sync_interval_hours INTEGER NOT NULL DEFAULT 24")
        if "next_sync_at" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN next_sync_at VARCHAR(100)")
        if "oauth_app_id" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN oauth_app_id VARCHAR(36)")
        if "server_kind" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN server_kind VARCHAR(16) NOT NULL DEFAULT 'external'")
        if "require_auth_for_list" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_servers ADD COLUMN require_auth_for_list BOOLEAN NOT NULL DEFAULT 0")
    if inspector.has_table("mcp_oauth_apps"):
        app_cols = {c["name"] for c in inspector.get_columns("mcp_oauth_apps")}
        if "issuer" not in app_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_oauth_apps ADD COLUMN issuer VARCHAR(1024)")
        if "audience" not in app_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_oauth_apps ADD COLUMN audience VARCHAR(512)")
        if "jwks_url" not in app_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_oauth_apps ADD COLUMN jwks_url VARCHAR(1024)")
        if "introspection_url" not in app_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_oauth_apps ADD COLUMN introspection_url VARCHAR(1024)")
        if sync_conn.dialect.name != "sqlite":
            pp_col = next((c for c in inspector.get_columns("mcp_oauth_apps") if c["name"] == "provider_preset"), None)
            if pp_col and getattr(pp_col.get("type"), "length", 64) and pp_col["type"].length < 64:
                sync_conn.exec_driver_sql(
                    "ALTER TABLE mcp_oauth_apps MODIFY COLUMN provider_preset VARCHAR(64) NOT NULL DEFAULT 'custom'"
                )
    if inspector.has_table("mcp_server_tenant_overrides"):
        ov_cols = {c["name"] for c in inspector.get_columns("mcp_server_tenant_overrides")}
        if "last_error" not in ov_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_server_tenant_overrides ADD COLUMN last_error TEXT")
        if "last_tested_at" not in ov_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_server_tenant_overrides ADD COLUMN last_tested_at VARCHAR(100)")
        if "oauth_app_id" not in ov_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_server_tenant_overrides ADD COLUMN oauth_app_id VARCHAR(36)")
    if inspector.has_table("mcp_server_tools"):
        tool_cols = {c["name"] for c in inspector.get_columns("mcp_server_tools")}
        if "category" not in tool_cols:
            sync_conn.exec_driver_sql("ALTER TABLE mcp_server_tools ADD COLUMN category VARCHAR(128)")
    if inspector.has_table("agent_tool_bindings"):
        binding_cols = {c["name"] for c in inspector.get_columns("agent_tool_bindings")}
        if "observation_max_chars" not in binding_cols:
            sync_conn.exec_driver_sql("ALTER TABLE agent_tool_bindings ADD COLUMN observation_max_chars INTEGER")


def _refresh_knowledge_documents_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("knowledge_documents"):
        return

    columns = {column["name"] for column in inspector.get_columns("knowledge_documents")}
    if "collection_name" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN collection_name VARCHAR(255)")
    if "embedding_model" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN embedding_model VARCHAR(255)")
    if "vector_dimension" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN vector_dimension INTEGER")
    if "distance_metric" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN distance_metric VARCHAR(50) DEFAULT 'COSINE'")
    if "extracted_json" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN extracted_json JSON NULL")
    if "collection_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN collection_id VARCHAR(36)")
    if "is_system" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN is_system BOOLEAN DEFAULT FALSE")
    if "scope" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN scope VARCHAR(50) DEFAULT 'TENANT'")
    if "external_document_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN external_document_id VARCHAR(255)")
    if "version" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents ADD COLUMN version INTEGER DEFAULT 1")
    try:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_documents MODIFY COLUMN customer_id INT NULL")
    except Exception:
        pass


def _refresh_provider_presets_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("provider_presets"):
        return

    columns = {column["name"] for column in inspector.get_columns("provider_presets")}
    if "display_name" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE provider_presets ADD COLUMN display_name VARCHAR(255)")
    if "model_types" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE provider_presets ADD COLUMN model_types JSON")
    if "connect_timeout_seconds" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE provider_presets ADD COLUMN connect_timeout_seconds FLOAT DEFAULT 5.0")
    if "read_timeout_seconds" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE provider_presets ADD COLUMN read_timeout_seconds FLOAT DEFAULT 60.0")


def _refresh_ekp_documents_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("ekp_documents"):
        return

    columns = {column["name"] for column in inspector.get_columns("ekp_documents")}
    if "llm_profile_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE ekp_documents ADD COLUMN llm_profile_id VARCHAR(36)")


def _refresh_knowledge_bases_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("knowledge_bases"):
        return

    columns = {column["name"] for column in inspector.get_columns("knowledge_bases")}
    if "domain_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_bases ADD COLUMN domain_id VARCHAR(36)")
    if "scope" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_bases ADD COLUMN scope VARCHAR(50) DEFAULT 'TENANT'")
    if "is_system" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_bases ADD COLUMN is_system BOOLEAN DEFAULT FALSE")
    try:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_bases MODIFY COLUMN customer_id INT NULL")
    except Exception:
        pass


def _refresh_knowledge_collections_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("knowledge_collections"):
        return

    columns = {column["name"] for column in inspector.get_columns("knowledge_collections")}
    if "is_system" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_collections ADD COLUMN is_system BOOLEAN DEFAULT FALSE")
    try:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_collections MODIFY COLUMN customer_id INT NULL")
    except Exception:
        pass


def _refresh_knowledge_chunks_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("knowledge_chunks"):
        return

    columns = {column["name"] for column in inspector.get_columns("knowledge_chunks")}
    if "is_system" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_chunks ADD COLUMN is_system BOOLEAN DEFAULT FALSE")
    try:
        sync_conn.exec_driver_sql("ALTER TABLE knowledge_chunks MODIFY COLUMN customer_id INT NULL")
    except Exception:
        pass


def _refresh_users_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("users"):
        return

    columns = {column["name"] for column in inspector.get_columns("users")}
    if "role_id" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE users ADD COLUMN role_id VARCHAR(36)")


def _refresh_taxonomy_terms_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("taxonomy_terms"):
        return

    try:
        sync_conn.exec_driver_sql("ALTER TABLE taxonomy_terms MODIFY COLUMN nysiis_code VARCHAR(100)")
        sync_conn.exec_driver_sql("ALTER TABLE taxonomy_terms MODIFY COLUMN metaphone_code VARCHAR(100)")
        sync_conn.exec_driver_sql("ALTER TABLE taxonomy_terms MODIFY COLUMN soundex_code VARCHAR(50)")
    except Exception:
        pass


def _refresh_document_tag_mappings_table(sync_conn):
    inspector = inspect(sync_conn)
    if not inspector.has_table("document_tag_mappings"):
        return

    try:
        sync_conn.exec_driver_sql("ALTER TABLE document_tag_mappings MODIFY COLUMN tag_id VARCHAR(36) NULL")
    except Exception:
        pass


def _refresh_legal_tables(sync_conn):
    from app.core.database import Base
    inspector = inspect(sync_conn)
    legal_table_names = [
        "legal_analyses",
        "legal_analysis_fields",
        "legal_statute_references",
        "legal_precedent_links",
        "legal_timeline_events",
        "legal_cases",
        "legal_drafts",
        "legal_audit_logs",
    ]
    for table_name in legal_table_names:
        if not inspector.has_table(table_name):
            continue
        existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
        if table_name in Base.metadata.tables:
            table_obj = Base.metadata.tables[table_name]
            for col in table_obj.columns:
                if col.name not in existing_cols:
                    try:
                        col_type = col.type.compile(sync_conn.dialect)
                        sync_conn.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN {col.name} {col_type}")
                    except Exception:
                        pass
    if inspector.has_table("legal_precedent_links"):
        try:
            sync_conn.exec_driver_sql("ALTER TABLE legal_precedent_links MODIFY COLUMN citation VARCHAR(255) NULL")
        except Exception:
            pass


def _refresh_api_keys_table(sync_conn):
    from app.core.database import Base
    inspector = inspect(sync_conn)
    if not inspector.has_table("api_keys"):
        return

    columns = {column["name"] for column in inspector.get_columns("api_keys")}
    if "key" in columns and "key_hash" not in columns:
        logger.info("recreating_legacy_api_keys_table_for_epic_auth_001")
        if "api_keys" in Base.metadata.tables:
            Base.metadata.tables["api_keys"].drop(sync_conn, checkfirst=True)
            Base.metadata.tables["api_keys"].create(sync_conn, checkfirst=True)
        return

    if "allowed_ips" not in columns:
        try:
            sync_conn.exec_driver_sql("ALTER TABLE api_keys ADD COLUMN allowed_ips JSON")
        except Exception:
            pass
    if "allowed_workflow_ids" not in columns:
        try:
            sync_conn.exec_driver_sql("ALTER TABLE api_keys ADD COLUMN allowed_workflow_ids JSON")
        except Exception:
            pass
    if "role_id" not in columns:
        try:
            sync_conn.exec_driver_sql("ALTER TABLE api_keys ADD COLUMN role_id VARCHAR(36)")
        except Exception:
            pass
    if "rate_limit_rpm" not in columns:
        try:
            sync_conn.exec_driver_sql("ALTER TABLE api_keys ADD COLUMN rate_limit_rpm INT DEFAULT 60")
        except Exception:
            pass
    # STORY-TENANT-KEY-OWNERSHIP-001: allow user_id (audit creator) to be NULL on MySQL
    if "user_id" in columns and sync_conn.dialect.name == "mysql":
        try:
            sync_conn.exec_driver_sql("ALTER TABLE api_keys MODIFY COLUMN user_id VARCHAR(36) NULL")
        except Exception:
            pass


def _refresh_tenant_tools_table(sync_conn):
    """
    Backfills legacy `tenant_resources` rows into `tenant_node_configs` and
    re-points `tenant_tools.parent_resource_id` FK to `tenant_node_configs.id`.
    """
    if sync_conn.dialect.name != "mysql":
        return

    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())
    if "tenant_tools" not in tables or "tenant_node_configs" not in tables:
        return

    fks = inspector.get_foreign_keys("tenant_tools")
    stale_fks = [
        fk
        for fk in fks
        if "parent_resource_id" in (fk.get("constrained_columns") or [])
        and fk.get("referred_table") != "tenant_node_configs"
    ]
    if not stale_fks:
        return

    # Copy any legacy rows from tenant_resources before switching the FK so
    # existing tenant_tools rows continue to resolve to a valid parent config.
    if "tenant_resources" in tables:
        src_cols = [c["name"] for c in inspector.get_columns("tenant_resources")]
        dst_cols = {c["name"] for c in inspector.get_columns("tenant_node_configs")}
        common_cols = [c for c in src_cols if c in dst_cols]
        if common_cols:
            col_list = ", ".join(f"`{c}`" for c in common_cols)
            sync_conn.exec_driver_sql(
                f"INSERT IGNORE INTO tenant_node_configs ({col_list}) "
                f"SELECT {col_list} FROM tenant_resources"
            )
            logger.info("Backfilled legacy tenant_resources rows into tenant_node_configs")

    for fk in stale_fks:
        fk_name = fk.get("name")
        if fk_name:
            sync_conn.exec_driver_sql(
                f"ALTER TABLE tenant_tools DROP FOREIGN KEY `{fk_name}`"
            )
            logger.info("Dropped stale FK %s on tenant_tools.parent_resource_id", fk_name)

    sync_conn.exec_driver_sql(
        "ALTER TABLE tenant_tools "
        "ADD CONSTRAINT fk_tenant_tools_parent_node_config "
        "FOREIGN KEY (parent_resource_id) REFERENCES tenant_node_configs (id) ON DELETE CASCADE"
    )
    logger.info("Added FK fk_tenant_tools_parent_node_config on tenant_tools.parent_resource_id")


async def run_schema_migrations(target_engine: Optional[AsyncEngine] = None) -> None:
    """
    ===========================================================================
    BLOCK COMMENT: SCHEMA MIGRATION EXECUTION WITH DB READINESS POLLING
    Reference: EPIC-DB-MIGRATION-001 / CHANGE-1 & STORY-DB-RETRY-001
    Description:
        Waits for the database server to become reachable via `wait_for_db`,
        then executes all non-destructive table column/index migrations and
        creates missing tables.
    ===========================================================================
    """
    from app.core.database import Base, engine as default_engine, wait_for_db
    from app.models import db_models  # noqa: F401
    from app.models import legal_models  # noqa: F401

    active_engine = target_engine or default_engine
    if active_engine.url.database != ":memory:":
        await active_engine.dispose()

    # Wait until the database server accepts connections before running schema inspection
    await wait_for_db(target_engine=active_engine)

    async with active_engine.begin() as conn:
        await conn.run_sync(_refresh_workflow_node_properties_table)
        await conn.run_sync(_refresh_customer_nodes_table)
        await conn.run_sync(_refresh_customers_table)
        await conn.run_sync(_refresh_permissions_table)
        await conn.run_sync(_refresh_role_permissions_table)
        await conn.run_sync(_refresh_route_permissions_table)
        await conn.run_sync(_refresh_users_table)
        await conn.run_sync(_refresh_categories_table)
        await conn.run_sync(_refresh_nodes_table)
        await conn.run_sync(_refresh_workflows_table)
        await conn.run_sync(_refresh_pending_actions_table)
        await conn.run_sync(_refresh_mcp_tables)
        await conn.run_sync(_refresh_knowledge_documents_table)
        await conn.run_sync(_refresh_knowledge_bases_table)
        await conn.run_sync(_refresh_knowledge_collections_table)
        await conn.run_sync(_refresh_knowledge_chunks_table)
        await conn.run_sync(_refresh_provider_presets_table)
        await conn.run_sync(_refresh_ekp_documents_table)
        await conn.run_sync(_refresh_taxonomy_terms_table)
        await conn.run_sync(_refresh_document_tag_mappings_table)
        await conn.run_sync(_refresh_legal_tables)
        await conn.run_sync(_refresh_api_keys_table)
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_refresh_tenant_tools_table)


# ==============================================================================
# SECTION 3: IDEMPOTENT SEED FUNCTIONS (PRESERVING USER/ADMIN EDITS BY DEFAULT)
# Reference: EPIC-DB-MIGRATION-001 / CHANGE-1
# ==============================================================================

STALE_UI_ROUTE_PATTERNS = {
    "/legal",
    "/legal/**",
    "/legal-research",
    "/legal-research/**",
    "/autopilot",
    "/autopilot/**",
    "/demo-flows",
    "/demo-flows/**",
    "/knowledge",
    "/knowledge/**",
    "/logs",
    "/logs/**",
    "/system",
    "/system/**",
    "/oauth",
    "/oauth/**",
    "/admin/triggers",
    "/admin/triggers/**",
}

REMOVED_DOMAIN_MODULE_IDS = {"legal_platform", "legal_autopilot"}
REMOVED_DOMAIN_ROLE_TYPES = {"para_legal", "legal_analyst"}


async def seed_rbac(db: AsyncSession, force: bool = False) -> None:
    """
    Idempotently seeds canonical modules, atomic permissions, wildcard permissions,
    system preset roles, role-permission mappings, and UI/API route permissions.
    When `force=False` (default), preserves existing customized records and only
    inserts missing records or backfills null baseline attributes.
    """
    # 0. Purge stale UI route patterns & removed domain RBAC entries
    for stale_pat in STALE_UI_ROUTE_PATTERNS:
        stale_rp_res = await db.execute(
            select(RoutePermissionDB).where(
                RoutePermissionDB.pattern == stale_pat,
                RoutePermissionDB.http_method == "*",
                RoutePermissionDB.customer_id.is_(None),
            )
        )
        for stale_rp in stale_rp_res.scalars().all():
            await db.delete(stale_rp)

    for rem_mod_id in REMOVED_DOMAIN_MODULE_IDS:
        rem_mod_res = await db.execute(
            select(ModuleDB).where(ModuleDB.id == rem_mod_id, ModuleDB.customer_id.is_(None))
        )
        for rem_mod in rem_mod_res.scalars().all():
            await db.delete(rem_mod)

    rem_perm_ids = (
        await db.execute(
            select(PermissionDB.id).where(
                (PermissionDB.module == "legal")
                | PermissionDB.submodule.in_(["user_management", "role_management", "customer_management", "tenant_settings", "catalog"])
                | PermissionDB.id.in_(["kb:*:*", "workflow:*:*", "node:*:*", "admin:nodes:clone"])
            )
        )
    ).scalars().all()
    if rem_perm_ids:
        rem_role_perms = (
            await db.execute(select(RolePermissionDB).where(RolePermissionDB.permission_id.in_(rem_perm_ids)))
        ).scalars().all()
        for rem_rp_link in rem_role_perms:
            await db.delete(rem_rp_link)
        await db.flush()

        rem_perms = (
            await db.execute(select(PermissionDB).where(PermissionDB.id.in_(rem_perm_ids)))
        ).scalars().all()
        for rem_perm in rem_perms:
            await db.delete(rem_perm)

    rem_legacy_rp_res = await db.execute(
        select(RoutePermissionDB).where(
            RoutePermissionDB.customer_id.is_(None),
            RoutePermissionDB.submodule.in_(["user_management", "role_management", "customer_management", "tenant_settings", "catalog"]),
        )
    )
    for rem_rp in rem_legacy_rp_res.scalars().all():
        await db.delete(rem_rp)

    for rem_rt in REMOVED_DOMAIN_ROLE_TYPES:
        rem_role_res = await db.execute(
            select(RoleDB).where(RoleDB.role_type == rem_rt, RoleDB.customer_id.is_(None))
        )
        for rem_role in rem_role_res.scalars().all():
            u_chk = await db.execute(select(UserDB.id).where(UserDB.role_id == rem_role.id))
            if not u_chk.scalars().first():
                await db.delete(rem_role)

    # 1. Seed Canonical Modules (ModuleDB) and Atomic Permissions (PermissionDB)
    for mod_data in MODULES_REGISTRY:
        stmt = select(ModuleDB).where(ModuleDB.id == mod_data["id"], ModuleDB.customer_id.is_(None))
        res = await db.execute(stmt)
        existing_mod = res.scalar_one_or_none()

        if not existing_mod:
            existing_mod = ModuleDB(
                id=mod_data["id"],
                customer_id=None,
                module=mod_data["module"],
                submodule=mod_data.get("submodule"),
                label=mod_data["label"],
                description=mod_data.get("description"),
                route_patterns=mod_data["route_patterns"],
                icon=mod_data.get("icon"),
                display_order=mod_data.get("display_order", 0),
            )
            db.add(existing_mod)
        elif force:
            existing_mod.module = mod_data["module"]
            existing_mod.submodule = mod_data.get("submodule")
            existing_mod.label = mod_data["label"]
            existing_mod.description = mod_data.get("description")
            existing_mod.route_patterns = mod_data["route_patterns"]
            existing_mod.icon = mod_data.get("icon")
            existing_mod.display_order = mod_data.get("display_order", 0)
        else:
            if not existing_mod.route_patterns and mod_data.get("route_patterns"):
                existing_mod.route_patterns = mod_data["route_patterns"]
            if isinstance(existing_mod.route_patterns, list):
                cleaned_mod_patterns = [
                    p for p in existing_mod.route_patterns
                    if p not in STALE_UI_ROUTE_PATTERNS
                ]
                for pat in mod_data.get("route_patterns", []):
                    if pat not in cleaned_mod_patterns:
                        cleaned_mod_patterns.append(pat)
                if cleaned_mod_patterns != existing_mod.route_patterns:
                    existing_mod.route_patterns = cleaned_mod_patterns
            if not existing_mod.icon and mod_data.get("icon"):
                existing_mod.icon = mod_data.get("icon")
            # =================================================================
            # BLOCK COMMENT: SPLIT LEGACY /admin/api-keys FROM admin_settings
            # Reference: EPIC-AUTH-001 / STORY-1.5
            # Ensures existing DB rows seeded prior to admin_api_keys split no
            # longer expose /admin/api-keys under the "Company Settings" label.
            # =================================================================
            if mod_data["id"] in ("admin_customers", "admin_users", "admin_roles", "admin_workflows", "admin_nodes", "admin_settings"):
                existing_mod.module = mod_data["module"]
                existing_mod.submodule = mod_data.get("submodule")
                existing_mod.label = mod_data["label"]
                existing_mod.route_patterns = mod_data["route_patterns"]
                existing_mod.description = mod_data.get("description")
        await db.commit()

        # Seed atomic action permissions for this module
        for act in mod_data.get("actions", []):
            perm_id = f"{mod_data['module']}:{mod_data.get('submodule', 'all')}:{act['action']}"
            p_stmt = select(PermissionDB).where(PermissionDB.id == perm_id)
            p_res = await db.execute(p_stmt)
            existing_p = p_res.scalar_one_or_none()

            if not existing_p:
                db.add(PermissionDB(
                    id=perm_id,
                    module_id=mod_data["id"],
                    module=mod_data["module"],
                    submodule=mod_data.get("submodule"),
                    action=act["action"],
                    is_route_guard=act.get("is_route_guard", False),
                    target_layer="both",
                    api_path=act.get("api_path"),
                    http_methods=act.get("http_methods") or ["GET"],
                    label=act["label"],
                    description=act.get("description"),
                ))
            elif force:
                existing_p.module_id = mod_data["id"]
                existing_p.module = mod_data["module"]
                existing_p.submodule = mod_data.get("submodule")
                existing_p.action = act["action"]
                existing_p.is_route_guard = act.get("is_route_guard", False)
                existing_p.api_path = act.get("api_path") or existing_p.api_path
                existing_p.http_methods = act.get("http_methods") or existing_p.http_methods
                existing_p.label = act["label"]
                existing_p.description = act.get("description")
            else:
                if not existing_p.module_id:
                    existing_p.module_id = mod_data["id"]
                    existing_p.is_route_guard = act.get("is_route_guard", False)
                if not existing_p.submodule and mod_data.get("submodule"):
                    existing_p.submodule = mod_data.get("submodule")
                if not existing_p.action:
                    existing_p.action = act["action"]
                if existing_p.label == existing_p.id:
                    existing_p.label = act["label"]
                    existing_p.description = act.get("description")
                if (existing_p.api_path is None or existing_p.api_path == "") and act.get("api_path"):
                    existing_p.api_path = act.get("api_path")
                if not existing_p.http_methods and act.get("http_methods"):
                    existing_p.http_methods = act.get("http_methods")
        await db.commit()

    # Register wildcard permissions if missing
    for w in WILDCARD_PERMISSIONS:
        w_stmt = select(PermissionDB).where(PermissionDB.id == w["id"])
        w_res = await db.execute(w_stmt)
        if not w_res.scalar_one_or_none():
            db.add(PermissionDB(
                id=w["id"],
                module=w["module"],
                submodule=w["submodule"],
                action=w["action"],
                is_route_guard=w["is_route_guard"],
                target_layer="both",
                label=w["label"],
                description=w["description"],
            ))
    await db.commit()

    # 2. Seed System Preset Roles & Link Permissions
    for role_data in ROLE_PRESETS:
        perms_list = list(role_data.get("permissions", []))
        stmt = select(RoleDB).where(RoleDB.role_type == role_data["role_type"], RoleDB.customer_id.is_(None))
        res = await db.execute(stmt)
        role = res.scalar_one_or_none()

        is_new_role = False
        if not role:
            is_new_role = True
            role = RoleDB(
                id=generate_uuid(),
                customer_id=None,
                role_name=role_data["role_name"],
                role_type=role_data["role_type"],
                description=role_data["description"],
                is_system_preset=True,
            )
            db.add(role)
            await db.commit()
            await db.refresh(role)
        elif force:
            role.role_name = role_data["role_name"]
            role.description = role_data["description"]
            role.is_system_preset = True
            await db.commit()

        # Fetch existing role_permissions for this role
        stmt_rp = select(RolePermissionDB).where(RolePermissionDB.role_id == role.id)
        existing_rp_rows = (await db.execute(stmt_rp)).scalars().all()

        if force:
            for rp in existing_rp_rows:
                await db.delete(rp)
            await db.commit()
            existing_perm_ids = set()
        else:
            existing_perm_ids = {rp.permission_id for rp in existing_rp_rows}

        # Only seed missing canonical permissions when role is new, has no permissions yet, or force=True,
        # OR add any newly introduced canonical permissions that are not yet linked.
        if is_new_role or force or not existing_perm_ids:
            target_perms = perms_list
        else:
            target_perms = [p for p in perms_list if p not in existing_perm_ids]

        for p_id in target_perms:
            chk_perm = await db.execute(select(PermissionDB).where(PermissionDB.id == p_id))
            if not chk_perm.scalar_one_or_none():
                mod_key = p_id.split(":")[0] if ":" in p_id else "general"
                sub_key = p_id.split(":")[1] if ":" in p_id and len(p_id.split(":")) > 1 else "general"
                act_key = p_id.split(":")[2] if ":" in p_id and len(p_id.split(":")) > 2 else "view"
                db.add(PermissionDB(
                    id=p_id,
                    module=mod_key,
                    submodule=sub_key,
                    action=act_key,
                    label=p_id,
                    description=p_id,
                    target_layer="both",
                ))
                await db.commit()

            db.add(RolePermissionDB(
                id=generate_uuid(),
                role_id=role.id,
                permission_id=p_id,
            ))
        await db.commit()

    # 3. Synchronize RoutePermissionDB for UI & API endpoints
    for mod_data in MODULES_REGISTRY:
        view_action = next(
            (a for a in mod_data.get("actions", []) if a.get("is_route_guard")),
            mod_data.get("actions", [{}])[0],
        )
        action_name = view_action.get("action", "view")
        perm_id = f"{mod_data['module']}:{mod_data.get('submodule', 'all')}:{action_name}"

        # 3a. Register UI route patterns
        for pattern in mod_data.get("route_patterns", []):
            stmt = select(RoutePermissionDB).where(
                RoutePermissionDB.pattern == pattern,
                RoutePermissionDB.http_method == "*",
                RoutePermissionDB.customer_id.is_(None),
            )
            res = await db.execute(stmt)
            existing_rp = res.scalar_one_or_none()
            if not existing_rp:
                db.add(RoutePermissionDB(
                    id=generate_uuid(),
                    customer_id=None,
                    pattern=pattern,
                    http_method="*",
                    permission_id=perm_id,
                    module=mod_data["module"],
                    submodule=mod_data.get("submodule"),
                    label=mod_data["label"],
                    description=mod_data.get("description"),
                ))
            elif force:
                existing_rp.permission_id = perm_id
                existing_rp.module = mod_data["module"]
                existing_rp.submodule = mod_data.get("submodule")
                existing_rp.label = mod_data["label"]
                existing_rp.description = mod_data.get("description")
            elif mod_data["id"] == "admin_api_keys" and existing_rp.submodule == "tenant_settings":
                existing_rp.permission_id = perm_id
                existing_rp.module = mod_data["module"]
                existing_rp.submodule = mod_data.get("submodule")
                existing_rp.label = mod_data["label"]
                existing_rp.description = mod_data.get("description")

        # 3b. Register Action API Endpoints with HTTP methods (supports comma-separated multi-path patterns)
        for act in mod_data.get("actions", []):
            api_path_raw = act.get("api_path")
            http_methods = act.get("http_methods") or []
            if api_path_raw:
                act_perm_id = f"{mod_data['module']}:{mod_data.get('submodule', 'all')}:{act['action']}"
                api_patterns = [p.strip() for p in api_path_raw.split(",") if p.strip()]
                for single_api_path in api_patterns:
                    for meth in http_methods:
                        norm_meth = meth.upper()
                        stmt = select(RoutePermissionDB).where(
                            RoutePermissionDB.pattern == single_api_path,
                            RoutePermissionDB.http_method == norm_meth,
                            RoutePermissionDB.permission_id == act_perm_id,
                            RoutePermissionDB.customer_id.is_(None),
                        )
                        res = await db.execute(stmt)
                        existing_api_rp = res.scalar_one_or_none()
                        if not existing_api_rp:
                            db.add(RoutePermissionDB(
                                id=generate_uuid(),
                                customer_id=None,
                                pattern=single_api_path,
                                http_method=norm_meth,
                                permission_id=act_perm_id,
                                module=mod_data["module"],
                                submodule=mod_data.get("submodule"),
                                label=f"{mod_data['label']} - {act['label']}",
                                description=act.get("description"),
                            ))
                        elif force:
                            existing_api_rp.permission_id = act_perm_id
                        elif mod_data["id"] == "admin_api_keys" and existing_api_rp.submodule == "tenant_settings":
                            existing_api_rp.permission_id = act_perm_id
                            existing_api_rp.module = mod_data["module"]
                            existing_api_rp.submodule = mod_data.get("submodule")
                            existing_api_rp.label = f"{mod_data['label']} - {act['label']}"
                            existing_api_rp.description = act.get("description")
    await db.commit()
    try:
        from app.api.auth.dependencies import reload_route_permissions_cache
        await reload_route_permissions_cache(db)
    except Exception:
        pass
    logger.info("rbac_seeded (force=%s)", force)


async def seed_provider_presets(db: AsyncSession, force: bool = False) -> int:
    """
    Idempotently seeds standard LLM provider presets into ProviderPresetDB.
    When `force=False` (default), inserts missing presets and only backfills null
    `model_types` or `display_name` on existing rows without overwriting admin edits.
    """
    count = 0
    for preset_data in STANDARD_PRESETS:
        result = await db.execute(
            select(ProviderPresetDB).where(ProviderPresetDB.provider_key == preset_data["provider_key"])
        )
        existing = result.scalar_one_or_none()

        if not existing:
            new_preset = ProviderPresetDB(**preset_data)
            db.add(new_preset)
            count += 1
        else:
            updated = False
            if force:
                for k, v in preset_data.items():
                    setattr(existing, k, v)
                updated = True
            else:
                if not existing.model_types and preset_data.get("model_types"):
                    existing.model_types = preset_data["model_types"]
                    updated = True
                if not existing.display_name and preset_data.get("display_name"):
                    existing.display_name = preset_data["display_name"]
                    updated = True
                if getattr(existing, "connect_timeout_seconds", None) is None:
                    existing.connect_timeout_seconds = preset_data.get("connect_timeout_seconds", 5.0)
                    updated = True
                if getattr(existing, "read_timeout_seconds", None) is None:
                    existing.read_timeout_seconds = preset_data.get("read_timeout_seconds", 60.0)
                    updated = True
            if updated:
                count += 1

    if count > 0:
        await db.commit()
        logger.info("provider_presets_seeded (count=%s, force=%s)", count, force)

    return count


DEFAULT_OAUTH_PROVIDER_PRESETS = [
    {
        "key": "google",
        "label": "Google / Workspace",
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "revocation_url": "https://oauth2.googleapis.com/revoke",
        "default_scopes": "openid email https://www.googleapis.com/auth/gmail.readonly",
        "use_pkce": True,
        "hint": None,
        "allowed_hosts": ["accounts.google.com", "oauth2.googleapis.com"],
        "is_enabled": True,
        "sort_order": 10,
    },
    {
        "key": "aws",
        "label": "AWS Cognito",
        "auth_url": "https://<domain>.auth.<region>.amazoncognito.com/oauth2/authorize",
        "token_url": "https://<domain>.auth.<region>.amazoncognito.com/oauth2/token",
        "revocation_url": "https://<domain>.auth.<region>.amazoncognito.com/oauth2/revoke",
        "default_scopes": "openid email",
        "use_pkce": True,
        "hint": "Replace <domain> and <region> with your AWS Cognito user pool domain and region.",
        "allowed_hosts": [],
        "is_enabled": True,
        "sort_order": 20,
    },
    {
        "key": "okta",
        "label": "Okta",
        "auth_url": "https://<your-org>.okta.com/oauth2/default/v1/authorize",
        "token_url": "https://<your-org>.okta.com/oauth2/default/v1/token",
        "revocation_url": "https://<your-org>.okta.com/oauth2/default/v1/revoke",
        "default_scopes": "openid email offline_access",
        "use_pkce": True,
        "hint": "Replace <your-org> with your Okta subdomain.",
        "allowed_hosts": [],
        "is_enabled": True,
        "sort_order": 30,
    },
    {
        "key": "microsoft",
        "label": "Microsoft / Entra ID",
        "auth_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "revocation_url": "",
        "default_scopes": "offline_access openid email",
        "use_pkce": True,
        "hint": "Use your Microsoft Entra / Azure AD Tenant ID (or 'common' for multi-tenant), not the Gateway tenant ID.",
        "allowed_hosts": ["login.microsoftonline.com"],
        "is_enabled": True,
        "sort_order": 40,
    },
    {
        "key": "github",
        "label": "GitHub",
        "auth_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "revocation_url": "",
        "default_scopes": "read:user repo",
        "use_pkce": False,
        "hint": None,
        "allowed_hosts": ["github.com"],
        "is_enabled": True,
        "sort_order": 50,
    },
    {
        "key": "apple",
        "label": "Apple",
        "auth_url": "https://appleid.apple.com/auth/authorize",
        "token_url": "https://appleid.apple.com/auth/token",
        "revocation_url": "https://appleid.apple.com/auth/revoke",
        "default_scopes": "name email",
        "use_pkce": True,
        "hint": None,
        "allowed_hosts": ["appleid.apple.com"],
        "is_enabled": True,
        "sort_order": 60,
    },
    {
        "key": "custom",
        "label": "Custom OAuth 2.0",
        "auth_url": "",
        "token_url": "",
        "revocation_url": "",
        "default_scopes": "",
        "use_pkce": True,
        "hint": None,
        "allowed_hosts": [],
        "is_enabled": True,
        "sort_order": 999,
    },
]


async def seed_oauth_provider_presets(db: AsyncSession, force: bool = False) -> int:
    """
    Idempotently seeds central MCP OAuth provider preset templates into `oauth_provider_presets`.
    When `force=False` (default), inserts missing keys without overwriting admin edits.
    """
    count = 0
    for preset_data in DEFAULT_OAUTH_PROVIDER_PRESETS:
        existing = (
            await db.execute(
                select(OAuthProviderPresetDB).where(OAuthProviderPresetDB.key == preset_data["key"])
            )
        ).scalar_one_or_none()
        if not existing:
            db.add(OAuthProviderPresetDB(**preset_data))
            count += 1
        elif force:
            for k, v in preset_data.items():
                setattr(existing, k, v)
            count += 1

    if count > 0:
        await db.commit()
        logger.info("oauth_provider_presets_seeded (count=%s, force=%s)", count, force)

    return count


async def seed_all_domains(
    session: AsyncSession,
    admin_user_id: Optional[str] = None,
    force: bool = False,
) -> None:
    """
    Idempotently seeds default domain schemas across EKPDomainDB and DomainSchemaDB.
    When `force=False` (default), inserts missing domain records and preserves
    existing user/admin edits to schema definitions, descriptions, and prompts.
    """
    from app.api.knowledge.domain_schemas_router import DEFAULT_SYSTEM_PROMPT, DEFAULT_USER_PROMPT

    for dom in DEFAULT_DOMAINS:
        domain_key = dom["domain_key"]
        name = dom["name"]
        description = dom["description"]
        scope = dom["scope"]
        schema_data = dom["schema_data"]
        prompts = schema_data.get("prompts", {})

        resolved_sys_prompt = prompts.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
        resolved_user_prompt = prompts.get("user_prompt_template") or DEFAULT_USER_PROMPT

        # 1. Synchronize EKPDomainDB (ekp_domains table)
        ekp_stmt = select(EKPDomainDB).where(EKPDomainDB.id == domain_key)
        ekp_res = await session.execute(ekp_stmt)
        existing_ekp = ekp_res.scalar_one_or_none()

        if not existing_ekp:
            ekp_obj = EKPDomainDB(
                id=domain_key,
                name=name,
                version="1.0",
                schema_definition=schema_data,
                is_active=True,
            )
            session.add(ekp_obj)
        elif force:
            existing_ekp.name = name
            existing_ekp.schema_definition = schema_data
            existing_ekp.is_active = True
            session.add(existing_ekp)
        else:
            if not existing_ekp.schema_definition:
                existing_ekp.schema_definition = schema_data
                session.add(existing_ekp)
            elif isinstance(existing_ekp.schema_definition, dict) and existing_ekp.schema_definition.get("default_path") == "/legal":
                updated_def = dict(existing_ekp.schema_definition)
                updated_def["default_path"] = "/autopilot"
                existing_ekp.schema_definition = updated_def
                session.add(existing_ekp)

        # 2. Synchronize DomainSchemaDB (domain_schemas table)
        schema_stmt = select(DomainSchemaDB).where(DomainSchemaDB.domain_key == domain_key)
        schema_res = await session.execute(schema_stmt)
        existing_schema = schema_res.scalar_one_or_none()

        if not existing_schema:
            schema_obj = DomainSchemaDB(
                name=name,
                domain_key=domain_key,
                description=description,
                scope=scope,
                schema_json=schema_data,
                system_prompt=resolved_sys_prompt,
                user_prompt=resolved_user_prompt,
                created_by=admin_user_id,
            )
            session.add(schema_obj)
        elif force:
            existing_schema.name = name
            existing_schema.description = description
            existing_schema.schema_json = schema_data
            existing_schema.system_prompt = resolved_sys_prompt
            existing_schema.user_prompt = resolved_user_prompt
            session.add(existing_schema)
        else:
            updated = False
            if not existing_schema.schema_json:
                existing_schema.schema_json = schema_data
                updated = True
            elif isinstance(existing_schema.schema_json, dict) and existing_schema.schema_json.get("default_path") == "/legal":
                updated_json = dict(existing_schema.schema_json)
                updated_json["default_path"] = "/autopilot"
                existing_schema.schema_json = updated_json
                updated = True
            if not existing_schema.system_prompt:
                existing_schema.system_prompt = resolved_sys_prompt
                updated = True
            if not existing_schema.user_prompt:
                existing_schema.user_prompt = resolved_user_prompt
                updated = True
            if updated:
                session.add(existing_schema)

    await session.commit()
    logger.info("domains_seeded (force=%s)", force)


async def seed_default_customer_and_admin(
    session: Optional[AsyncSession] = None,
    force: bool = False,
) -> Optional[str]:
    """
    Idempotently seeds the default customer ('Default Customer' / gateway.com) and
    default user accounts (admin@gateway.com, tenant_admin@gateway.com, user@gateway.com).
    When `force=False` (default), preserves existing user passwords, names, roles, and statuses,
    only backfilling missing `role_id` or `customer_id`.
    Returns the `admin_user_id` string.
    """
    from app.core.database import AsyncSessionLocal
    from app.core.security.hash import get_password_hash

    close_session = False
    if session is None:
        session = AsyncSessionLocal()
        close_session = True

    try:
        # 1. Find or create default customer
        stmt = select(CustomerDB).where(
            (CustomerDB.domain == DEFAULT_CUSTOMER["domain"])
            | (CustomerDB.name == DEFAULT_CUSTOMER["name"])
        )
        res = await session.execute(stmt)
        customer = res.scalar_one_or_none()

        if not customer:
            customer = CustomerDB(
                name=DEFAULT_CUSTOMER["name"],
                domain=DEFAULT_CUSTOMER["domain"],
                status=DEFAULT_CUSTOMER["status"],
                is_protected=DEFAULT_CUSTOMER.get("is_protected", True),
            )
            session.add(customer)
            await session.flush()
        elif force:
            customer.name = DEFAULT_CUSTOMER["name"]
            customer.status = DEFAULT_CUSTOMER["status"]
            customer.is_protected = DEFAULT_CUSTOMER.get("is_protected", True)
            session.add(customer)
        else:
            if customer.name == "Gateway":
                customer.name = DEFAULT_CUSTOMER["name"]
                session.add(customer)

        # Ensure RBAC roles exist so default users can link to role_id
        await seed_rbac(session, force=force)

        # 2. Seed default users
        admin_user_id: Optional[str] = None
        for u_info in DEFAULT_USERS:
            email = u_info["email"]
            user_stmt = select(UserDB).where(UserDB.email_id == email)
            user_res = await session.execute(user_stmt)
            user_obj = user_res.scalar_one_or_none()

            role_stmt = select(RoleDB).where(
                RoleDB.role_type == u_info["role"],
                RoleDB.customer_id.is_(None),
            )
            role_res = await session.execute(role_stmt)
            matched_role = role_res.scalar_one_or_none()

            if not user_obj:
                user_obj = UserDB(
                    username=email,
                    email_id=email,
                    password=get_password_hash(u_info["default_password"]),
                    name=u_info["name"],
                    role=u_info["role"],
                    role_id=matched_role.id if matched_role else None,
                    customer_id=customer.id,
                    status="active",
                )
                session.add(user_obj)
            elif force:
                user_obj.password = get_password_hash(u_info["default_password"])
                user_obj.name = u_info["name"]
                user_obj.role = u_info["role"]
                user_obj.status = "active"
                user_obj.customer_id = customer.id
                if matched_role:
                    user_obj.role_id = matched_role.id
                session.add(user_obj)
            else:
                # Preserve existing user password, name, role, and status; backfill missing links only
                updated = False
                if not user_obj.password:
                    user_obj.password = get_password_hash(u_info["default_password"])
                    updated = True
                if not user_obj.role:
                    user_obj.role = u_info["role"]
                    updated = True
                if user_obj.role_id is None and matched_role:
                    user_obj.role_id = matched_role.id
                    updated = True
                if user_obj.customer_id is None and customer:
                    user_obj.customer_id = customer.id
                    updated = True
                if updated:
                    session.add(user_obj)

            await session.flush()
            if email == "admin@gateway.com":
                admin_user_id = str(user_obj.id)

        await session.commit()
        return admin_user_id
    finally:
        if close_session:
            await session.close()


# ==============================================================================
# SECTION 4: MASTER MIGRATION & SEED ORCHESTRATOR + CLI ENTRYPOINT
# Reference: EPIC-DB-MIGRATION-001 / CHANGE-1
# ==============================================================================

CANONICAL_CATEGORIES_SEED = [
    {"id": "approvals", "group": "approvals", "label": "Approvals & Governance", "icon": "stamp", "color": "#4f46e5", "description": "Human-in-the-loop approval gates and governance checks"},
    {"id": "book", "group": "book", "label": "Knowledge & RAG", "icon": "book-open", "color": "#8b5cf6", "description": "Knowledge retrieval, vector ingestion, and RAG nodes"},
    {"id": "brain", "group": "brain", "label": "NLP & Transform", "icon": "brain", "color": "#6366f1", "description": "NLP analysis, text transformation, chunking, and variables"},
    {"id": "cloud", "group": "cloud", "label": "External APIs & Storage", "icon": "cloud", "color": "#0ea5e9", "description": "External REST APIs, webhooks, and cloud storage connectors"},
    {"id": "communication", "group": "communication", "label": "Messaging & Connectors", "icon": "message-circle", "color": "#10b981", "description": "Inbound mail/message readers and bidirectional chat connectors"},
    {"id": "data", "group": "data", "label": "Data & Databases", "icon": "database", "color": "#06b6d4", "description": "SQL databases, vector stores, and structured data queries"},
    {"id": "fence", "group": "fence", "label": "Safety Guardrails", "icon": "shield", "color": "#ef4444", "description": "PII, profanity, output, and custom policy guardrails"},
    {"id": "key", "group": "key", "label": "Triggers & Listeners", "icon": "zap", "color": "#f59e0b", "description": "Email triggers, schedules, webhooks, and event listeners"},
    {"id": "notifications", "group": "notifications", "label": "Notifications", "icon": "bell", "color": "#f97316", "description": "Outbound notification channels (email, webhook, SMS, log)"},
    {"id": "text", "group": "text", "label": "Text Chat", "icon": "message-square", "color": "#10b981", "description": "Text messaging and conversational processing"},
    {"id": "tools", "group": "tools", "label": "Integrations & Tools", "icon": "plug", "color": "#14b8a6", "description": "MCP connectors and custom enterprise integrations"},
    {"id": "voice", "group": "voice", "label": "LLM & Chat Models", "icon": "bot", "color": "#a855f7", "description": "Approved LLM reasoning and generation models"},
]


async def seed_categories_and_backfill_nodes(db: AsyncSession, force: bool = False) -> None:
    """
    STORY-AGENT-002: Ensures every canonical CategoryDB entry exists with non-null
    label/icon/color/group, and backfills any NodeDB row whose `category` does not
    resolve to a valid `CategoryDB.id`.
    """
    from app.models.db_models import CategoryDB, NodeDB

    existing_cats_res = await db.execute(select(CategoryDB))
    existing_by_id = {str(c.id): c for c in existing_cats_res.scalars().all()}
    existing_groups = {str(c.group).lower() for c in existing_by_id.values() if c.group}

    for item in CANONICAL_CATEGORIES_SEED:
        cid = item["id"]
        cat = existing_by_id.get(cid)
        if not cat:
            grp_val = item["group"] if item["group"].lower() not in existing_groups else None
            cat = CategoryDB(
                id=cid,
                group=grp_val,
                label=item["label"],
                icon=item["icon"],
                color=item["color"],
                description=item["description"],
            )
            db.add(cat)
            existing_by_id[cid] = cat
            if grp_val:
                existing_groups.add(grp_val.lower())
        else:
            if force or not cat.label:
                cat.label = item["label"]
            if force or not cat.icon:
                cat.icon = item["icon"]
            if force or not cat.color:
                cat.color = item["color"]
            if (force or not cat.group) and item["group"].lower() not in existing_groups:
                cat.group = item["group"]
                existing_groups.add(item["group"].lower())
            if force or not cat.description:
                cat.description = item["description"]

    await db.flush()
    valid_cat_ids = set(existing_by_id.keys())

    # Backfill any NodeDB row whose category is missing or orphaned from CategoryDB
    legacy_map = {
        "2": "fence",
        "guardrails": "fence",
        "safety guardrails": "fence",
        "3": "cloud",
        "test": "cloud",
        "external": "cloud",
        "external systems": "cloud",
        "4": "brain",
        "transform": "brain",
        "nlp": "brain",
        "logic": "brain",
        "5": "data",
        "database": "data",
        "databases": "data",
        "6": "key",
        "trigger": "key",
        "triggers": "key",
        "notification_channels": "notifications",
        "notification": "notifications",
        "approval": "approvals",
        "governance": "approvals",
        "integration": "tools",
        "integrations": "tools",
    }
    node_rows = (await db.execute(select(NodeDB))).scalars().all()
    for node_obj in node_rows:
        raw_cat = str(node_obj.category or "").strip()
        if raw_cat in valid_cat_ids:
            continue
        lower_cat = raw_cat.lower()
        if lower_cat in valid_cat_ids:
            node_obj.category = lower_cat
        elif lower_cat in legacy_map and legacy_map[lower_cat] in valid_cat_ids:
            node_obj.category = legacy_map[lower_cat]
        else:
            hint = f"{node_obj.name or ''} {node_obj.group or ''} {node_obj.node_type or ''}".lower()
            if "approval" in hint:
                node_obj.category = "approvals"
            elif "notification" in hint:
                node_obj.category = "notifications"
            elif "mail_reader" in hint or "slack_reader" in hint:
                node_obj.category = "communication"
            elif "nlp" in hint or "chunk" in hint or "sentiment" in hint or "transform" in hint:
                node_obj.category = "brain"
            elif "guard" in hint:
                node_obj.category = "fence"
            elif "rag" in hint or "knowledge" in hint:
                node_obj.category = "book"
            elif "db" in hint or "sql" in hint or "vector" in hint:
                node_obj.category = "data"
            elif "trigger" in hint or "webhook" in hint:
                node_obj.category = "cloud" if "api" in hint or "webhook" in hint else "key"
            elif "llm" in hint or "openai" in hint or "gemini" in hint or "ollama" in hint:
                node_obj.category = "voice"
            else:
                node_obj.category = "tools"
    await db.commit()


async def run_migrations(
    session: Optional[AsyncSession] = None,
    target_engine: Optional[AsyncEngine] = None,
    force: bool = False,
) -> None:
    """
    Master idempotent entrypoint that executes:
    1. Schema migrations (`run_schema_migrations`)
    2. Canonical RBAC seeding (`seed_rbac`)
    3. Default Customer & Default Users seeding (`seed_default_customer_and_admin`)
    4. Canonical CategoryDB & NodeDB category attachment (`seed_categories_and_backfill_nodes`)
    5. Standard LLM Provider Presets seeding (`seed_provider_presets`)
    6. System Domain Schemas & EKP Domains seeding (`seed_all_domains`)
    """
    from app.core.database import AsyncSessionLocal

    logger.info("running_unified_database_migrations_and_seeds (force=%s)", force)
    await run_schema_migrations(target_engine=target_engine)

    close_session = False
    if session is None:
        session = AsyncSessionLocal()
        close_session = True

    try:
        admin_user_id = await seed_default_customer_and_admin(session=session, force=force)
        await seed_categories_and_backfill_nodes(db=session, force=force)
        await seed_provider_presets(db=session, force=force)
        await seed_oauth_provider_presets(db=session, force=force)
        await seed_all_domains(session=session, admin_user_id=admin_user_id, force=force)
        logger.info("unified_database_migrations_and_seeds_completed (force=%s)", force)
    finally:
        if close_session:
            await session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run idempotent database schema migrations and seed data before server startup."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force overwrite existing canonical seed records.",
    )
    args = parser.parse_args()
    asyncio.run(run_migrations(force=args.force))
