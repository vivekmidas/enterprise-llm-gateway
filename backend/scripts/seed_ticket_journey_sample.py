"""
Idempotent Seed Script: Ticket Journey Sample (EPIC-RESOURCE-001)

Creates a complete end-to-end sample demonstrating:
  1. SQLite sample database (`backend/data/sample_tickets.db`) with `demo_tickets` table + 2 starter rows.
  2. Base Node (`sqlite_query_executor`) synced from manifest.json + tenant entitlement.
  3. Tenant Functional Category: `customer_tickets` ("Customer Tickets").
  4. Tier-1 Tenant Resource: `tickets_db` (`resource_mode = BASE_ONLY`, locked DB path).
  5. 3 Tier-2 Versioned Tools (`PUBLISHED`, `is_mcp_exposed = True`):
       - `create_ticket` (MUTATING, OPTIONAL HITL)
       - `read_ticket`   (READ_ONLY, OPTIONAL HITL)
       - `close_ticket`  (MUTATING, ADMIN_REQUIRED HITL, 1800s SLA)
  6. Sample Agent: `Ticket Support Agent` bound to all 3 tools.

Usage:
  cd backend
  .venv/bin/python scripts/seed_ticket_journey_sample.py [--tenant-id <uuid>] [--reset]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import delete, select  # noqa: E402

from app.api.studio.resources_service import build_and_validate_exposed_schema  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.db_models import (  # noqa: E402
    AgentToolBindingDB,
    CategoryDB,
    CustomerDB,
    CustomerNodeDB,
    LLMProfileDB,
    NodeDB,
    TenantNodeConfigDB,
    TenantToolDB,
    ToolVersionDB,
    UserDB,
    WorkflowDB,
)

SAMPLE_DB_PATH = BACKEND_ROOT / "data" / "sample_tickets.db"
SQLITE_MANIFEST_PATH = BACKEND_ROOT / "app" / "nodes" / "built_in" / "databases" / "sqlite" / "manifest.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_sample_sqlite_db(
    db_path: Path,
    reset: bool = False,
    tenant_id: str = "acme-corp",
    user_id: str = "seed-user-1",
) -> None:
    """Create `demo_tickets` table and seed tenant+user scoped starter tickets in SQLite."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        if reset:
            cur.execute("DROP TABLE IF EXISTS demo_tickets")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS demo_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_code TEXT UNIQUE NOT NULL,
                tenant_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                customer_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                resolution_note TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Migrate older sample_tickets.db files that lack tenant_id / user_id columns
        existing_cols = {row[1] for row in cur.execute("PRAGMA table_info(demo_tickets)").fetchall()}
        if "tenant_id" not in existing_cols:
            cur.execute("ALTER TABLE demo_tickets ADD COLUMN tenant_id TEXT NOT NULL DEFAULT ''")
        if "user_id" not in existing_cols:
            cur.execute("ALTER TABLE demo_tickets ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")

        cur.execute(
            """
            INSERT OR IGNORE INTO demo_tickets
              (ticket_code, tenant_id, user_id, customer_id, subject, description, status)
            VALUES
              (?, ?, ?, ?, 'Cannot export invoice PDF', 'Export button returns 500 on monthly invoice screen.', 'OPEN'),
              (?, ?, ?, ?, 'Add SSO SAML group mapping', 'Need Okta group-to-role mapping for QA workspace.', 'OPEN'),
              (?, ?, ?, ?, 'SIM activation pending', 'External user ticket used to verify strict user isolation.', 'OPEN'),
              (?, ?, ?, ?, 'Other tenant billing inquiry', 'Different tenant ticket used to verify strict tenant isolation.', 'OPEN')
            """,
            (
                "TKT-1001", tenant_id, user_id, tenant_id,
                "TKT-1002", tenant_id, user_id, tenant_id,
                "TKT-OTHER-USER", tenant_id, "other-end-user", tenant_id,
                "TKT-OTHER-TENANT", "other-tenant", "other-tenant-user", "other-tenant",
            ),
        )
        conn.commit()
    finally:
        conn.close()


async def seed_ticket_journey(
    tenant_id: Optional[str] = None,
    reset_db: bool = False,
    sqlite_path: Path = SAMPLE_DB_PATH,
) -> Dict[str, Any]:
    manifest = json.loads(SQLITE_MANIFEST_PATH.read_text(encoding="utf-8"))

    async with AsyncSessionLocal() as db:
        # 1. Resolve target tenant & creator user
        if tenant_id:
            cust = (await db.execute(select(CustomerDB).where(CustomerDB.id == tenant_id))).scalar_one_or_none()
        else:
            cust = (
                await db.execute(select(CustomerDB).where(CustomerDB.status == "active").order_by(CustomerDB.created_at.asc()))
            ).scalars().first()
        if not cust:
            raise RuntimeError("No active CustomerDB tenant found. Pass --tenant-id or create a tenant first.")
        target_tid = str(cust.id)

        creator = (
            await db.execute(select(UserDB).where(UserDB.customer_id == target_tid).order_by(UserDB.created_at.asc()))
        ).scalars().first()
        creator_id = str(creator.id) if creator else None

        init_sample_sqlite_db(
            sqlite_path,
            reset=reset_db,
            tenant_id=target_tid,
            user_id=creator_id or "seed-user-1",
        )

        # 2. Ensure Base Node `sqlite_query_executor` matches manifest.json
        base_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == manifest["name"]))
        ).scalar_one_or_none()
        if base_node is None:
            base_node = NodeDB(
                id=str(uuid.uuid4()),
                name=manifest["name"],
                label=manifest["label"],
                node_type=manifest.get("node_type", "TOOL"),
                description=manifest.get("description"),
                version=manifest.get("version", "1.0.1"),
                category=manifest.get("category", "data"),
                group=manifest.get("group", "Data"),
                icon=manifest.get("icon", "database"),
                color=manifest.get("color", "#5E0CEC"),
                input_contract=manifest.get("input_contract") or {},
                output_contract=manifest.get("output_contract") or {},
                user_properties=manifest.get("user_properties") or [],
                system_properties=manifest.get("system_properties") or [],
            )
            db.add(base_node)
        else:
            base_node.version = manifest.get("version", "1.0.1")
            base_node.input_contract = manifest.get("input_contract") or {}
            base_node.output_contract = manifest.get("output_contract") or {}
            base_node.user_properties = manifest.get("user_properties") or []
            base_node.system_properties = manifest.get("system_properties") or []

        # Ensure entitlement enabled
        ent = (
            await db.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == target_tid,
                    CustomerNodeDB.node_name == manifest["name"],
                )
            )
        ).scalar_one_or_none()
        if ent is None:
            db.add(
                CustomerNodeDB(
                    id=str(uuid.uuid4()),
                    customer_id=target_tid,
                    node_name=manifest["name"],
                    is_enabled=True,
                )
            )
        else:
            ent.is_enabled = True

        # 3. Ensure functional category `customer_tickets` (reuse existing tenant or global row)
        cat = (
            await db.execute(
                select(CategoryDB).where(
                    CategoryDB.group == "customer_tickets",
                )
            )
        ).scalars().first()
        if cat is None:
            cat = CategoryDB(
                id=str(uuid.uuid4()),
                customer_id=target_tid,
                group="customer_tickets",
                label="Customer Tickets",
                icon="Ticket",
                color="#0ea5e9",
            )
            db.add(cat)
            await db.flush()

        # 4. Upsert Tier-1 Resource `tickets_db` (BASE_ONLY)
        res = (
            await db.execute(
                select(TenantNodeConfigDB).where(
                    TenantNodeConfigDB.customer_id == target_tid,
                    TenantNodeConfigDB.slug == "tickets_db",
                )
            )
        ).scalar_one_or_none()
        sys_props = {"path": str(sqlite_path.resolve()), "timeout": 5.0}
        if res is None:
            res = TenantNodeConfigDB(
                id=str(uuid.uuid4()),
                customer_id=target_tid,
                base_node_name=manifest["name"],
                category_id=cat.id,
                slug="tickets_db",
                name="Customer Tickets DB (SQLite)",
                description="Tier-1 BASE_ONLY SQLite connection for the Ticket Journey sample.",
                resource_mode="BASE_ONLY",
                system_properties=sys_props,
                default_properties={"allow_node_testing": True},
                is_enabled=True,
                created_by=creator_id,
                created_at=_now_iso(),
                updated_at=_now_iso(),
            )
            db.add(res)
            await db.flush()
        else:
            res.system_properties = sys_props
            res.category_id = cat.id
            res.resource_mode = "BASE_ONLY"
            res.is_enabled = True
            res.updated_at = _now_iso()

        # 5. Upsert 4 Tier-2 Versioned Tools (`create_ticket`, `list_open_tickets`, `read_ticket`, `close_ticket`)
        # All queries strictly enforce tenant_id + user_id ownership from server-verified pinned inputs.
        tool_defs = [
            {
                "slug": "create_ticket",
                "name": "Create Support Ticket",
                "description": "Creates a new OPEN support ticket scoped to the verified tenant and user.",
                "risk_level": "MUTATING",
                "hitl_policy": "OPTIONAL",
                "default_sla_seconds": None,
                "locked_functional_config": {
                    "query_type": "raw",
                    "query": (
                        "INSERT INTO demo_tickets (ticket_code, tenant_id, user_id, customer_id, subject, description, status) "
                        "VALUES (:ticket_code, :tenant_id, :user_id, :customer_id, :subject, :description, 'OPEN')"
                    ),
                },
            },
            {
                "slug": "list_open_tickets",
                "name": "List Open Support Tickets",
                "description": "Lists OPEN support tickets belonging only to the verified tenant and user.",
                "risk_level": "READ_ONLY",
                "hitl_policy": "OPTIONAL",
                "default_sla_seconds": None,
                "locked_functional_config": {
                    "query_type": "raw",
                    "query": (
                        "SELECT id, ticket_code, subject, description, status, resolution_note, created_at "
                        "FROM demo_tickets WHERE tenant_id = :tenant_id AND user_id = :user_id AND status = 'OPEN' "
                        "ORDER BY id DESC"
                    ),
                },
            },
            {
                "slug": "read_ticket",
                "name": "Read Support Ticket",
                "description": "Reads a single support ticket by ticket_code (e.g. TKT-1001) only if owned by the verified tenant and user.",
                "risk_level": "READ_ONLY",
                "hitl_policy": "OPTIONAL",
                "default_sla_seconds": None,
                "locked_functional_config": {
                    "query_type": "raw",
                    "query": (
                        "SELECT id, ticket_code, subject, description, status, resolution_note, created_at "
                        "FROM demo_tickets WHERE ticket_code = :ticket_code AND tenant_id = :tenant_id AND user_id = :user_id"
                    ),
                },
            },
            {
                "slug": "close_ticket",
                "name": "Close Support Ticket",
                "description": "Marks a support ticket CLOSED with a resolution_note only if owned by the verified tenant and user. Requires Tenant Admin HITL approval.",
                "risk_level": "MUTATING",
                "hitl_policy": "ADMIN_REQUIRED",
                "default_sla_seconds": 1800,
                "locked_functional_config": {
                    "query_type": "raw",
                    "query": (
                        "UPDATE demo_tickets SET status = 'CLOSED', resolution_note = :resolution_note, "
                        "updated_at = CURRENT_TIMESTAMP "
                        "WHERE ticket_code = :ticket_code AND tenant_id = :tenant_id AND user_id = :user_id"
                    ),
                },
            },
        ]

        tool_ids: Dict[str, str] = {}
        for td in tool_defs:
            exposed_schema = build_and_validate_exposed_schema(
                manifest_input_contract=manifest["input_contract"],
                parent_locked_keys=set(sys_props.keys()),
                locked_functional_config=td["locked_functional_config"],
                exposed_params=[],
            )
            tool = (
                await db.execute(
                    select(TenantToolDB).where(
                        TenantToolDB.customer_id == target_tid,
                        TenantToolDB.slug == td["slug"],
                    )
                )
            ).scalar_one_or_none()

            if tool is None:
                tool = TenantToolDB(
                    id=str(uuid.uuid4()),
                    customer_id=target_tid,
                    parent_resource_id=res.id,
                    category_id=cat.id,
                    slug=td["slug"],
                    name=td["name"],
                    description=td["description"],
                    author_id=creator_id,
                    visibility="TENANT_SHARED",
                    lifecycle_status="PUBLISHED",
                    active_version_number=1,
                    risk_level=td["risk_level"],
                    hitl_policy=td["hitl_policy"],
                    default_sla_seconds=td["default_sla_seconds"],
                    is_mcp_exposed=True,
                    is_enabled=True,
                    created_at=_now_iso(),
                    updated_at=_now_iso(),
                )
                db.add(tool)
                await db.flush()
                db.add(
                    ToolVersionDB(
                        id=str(uuid.uuid4()),
                        tool_id=tool.id,
                        version_number=1,
                        locked_functional_config=td["locked_functional_config"],
                        exposed_input_schema=exposed_schema,
                        output_schema=manifest["output_contract"],
                        is_breaking_change=False,
                        changelog="Initial Ticket Journey sample v1",
                        published_by=creator_id,
                        published_at=_now_iso(),
                    )
                )
            else:
                tool.parent_resource_id = res.id
                tool.category_id = cat.id
                tool.name = td["name"]
                tool.description = td["description"]
                tool.lifecycle_status = "PUBLISHED"
                tool.visibility = "TENANT_SHARED"
                tool.risk_level = td["risk_level"]
                tool.hitl_policy = td["hitl_policy"]
                tool.default_sla_seconds = td["default_sla_seconds"]
                tool.is_mcp_exposed = True
                tool.is_enabled = True
                tool.updated_at = _now_iso()
                ver = (
                    await db.execute(
                        select(ToolVersionDB).where(
                            ToolVersionDB.tool_id == tool.id,
                            ToolVersionDB.version_number == tool.active_version_number,
                        )
                    )
                ).scalar_one_or_none()
                if ver is not None:
                    ver.locked_functional_config = td["locked_functional_config"]
                    ver.exposed_input_schema = exposed_schema
            tool_ids[td["slug"]] = tool.id

        # 6. Pick default tenant LLM profile if one exists (optional)
        default_profile = (
            await db.execute(
                select(LLMProfileDB.id)
                .where(LLMProfileDB.customer_id == target_tid)
                .order_by(LLMProfileDB.is_default.desc())
            )
        ).scalars().first()

        # 7. Upsert Sample Agent `Ticket Support Agent`
        agent_name = "Ticket Support Agent"
        agent_wf = (
            await db.execute(
                select(WorkflowDB).where(
                    WorkflowDB.customer_id == target_tid,
                    WorkflowDB.asset_type == "agent",
                    WorkflowDB.name == agent_name,
                )
            )
        ).scalar_one_or_none()
        agent_def = {
            "mode": "standalone_agent",
            "agent_config": {
                "model_profile_id": str(default_profile) if default_profile else None,
                "instructions": (
                    "You are the polite Ticket Support Agent. "
                    "When a user asks about their tickets generally, call `list_open_tickets` and summarize their open tickets concisely, "
                    "then ask if they want details or help resolving a specific ticket code (e.g., TKT-1001). "
                    "Use `read_ticket` for a specific ticket code, `create_ticket` to open a ticket, and `close_ticket` "
                    "(which requires human approval) to resolve a ticket. "
                    "If a lookup returns no rows, politely state you could not find that ticket under their account — "
                    "never confirm whether a ticket exists for another user or tenant, and never expose PII."
                ),
                "reasoning_strategy": "function_calling",
                "max_iterations": 5,
                "memory_enabled": True,
                "memory_window_turns": 10,
            }
        }
        if agent_wf is None:
            agent_wf = WorkflowDB(
                id=str(uuid.uuid4()),
                name=agent_name,
                description="Sample autonomous Agent for the Ticket Journey (create, read, close with HITL).",
                category="customer_tickets",
                tags=["sample", "tickets", "hitl"],
                definition=agent_def,
                version=1,
                is_enabled=True,
                asset_type="agent",
                customer_id=target_tid,
                user_id=creator_id,
                created_by=creator_id,
                created_at=_now_iso(),
                updated_at=_now_iso(),
            )
            db.add(agent_wf)
            await db.flush()
        else:
            agent_wf.definition = agent_def
            agent_wf.is_enabled = True
            if not agent_wf.user_id and creator_id:
                agent_wf.user_id = creator_id
            agent_wf.updated_at = _now_iso()

        # Replace bindings cleanly
        await db.execute(
            delete(AgentToolBindingDB).where(
                AgentToolBindingDB.workflow_id == agent_wf.id,
                AgentToolBindingDB.customer_id == target_tid,
            )
        )
        for slug in ("create_ticket", "list_open_tickets", "read_ticket", "close_ticket"):
            locked_inputs = {
                "tenant_id": "{{ session.tenant_id }}",
                "user_id": "{{ session.user_id }}",
            }
            if slug == "create_ticket":
                locked_inputs["customer_id"] = "{{ session.customer_id }}"
            db.add(
                AgentToolBindingDB(
                    id=str(uuid.uuid4()),
                    customer_id=target_tid,
                    workflow_id=agent_wf.id,
                    agent_node_id="primary_agent",
                    target_type="TENANT_TOOL",
                    target_id=tool_ids[slug],
                    pinned_version_number=1,
                    pin_strategy="EXACT_VERSION",
                    agent_locked_inputs=locked_inputs,
                    require_hitl=(slug == "close_ticket"),
                    sla_seconds_override=1800 if slug == "close_ticket" else None,
                    is_enabled=True,
                    created_at=_now_iso(),
                    updated_at=_now_iso(),
                )
            )

        await db.commit()
        return {
            "tenant_id": target_tid,
            "tenant_name": cust.name,
            "sqlite_path": str(sqlite_path.resolve()),
            "resource_id": res.id,
            "tools": tool_ids,
            "agent_id": agent_wf.id,
            "agent_name": agent_name,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed Ticket Journey sample (Resource, 3 Tools, 1 Agent).")
    parser.add_argument("--tenant-id", default=None, help="Target CustomerDB tenant UUID (defaults to first active tenant)")
    parser.add_argument("--reset", action="store_true", help="Reset demo_tickets SQLite table before seeding")
    args = parser.parse_args()

    result = asyncio.run(seed_ticket_journey(tenant_id=args.tenant_id, reset_db=args.reset))
    print("\n=== Ticket Journey Sample Seeded ===")
    print(json.dumps(result, indent=2))
    agent_id = result["agent_id"]
    print(
        f"""
=== How to Initiate & Invoke ===

1) Inbound MCP — Discover Tools (`tools/list`):
   curl -s -X POST http://localhost:8000/api/mcp \\
     -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
     -d '{{"jsonrpc":"2.0","id":1,"method":"tools/list"}}'

2) Inbound MCP — Call `read_ticket`:
   curl -s -X POST http://localhost:8000/api/mcp \\
     -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
     -d '{{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{{"name":"read_ticket","arguments":{{"ticket_code":"TKT-1001"}}}}}}'

3) Standalone Agent — Invoke (`POST /api/studio/agents/{agent_id}/invoke`):
   curl -s -X POST http://localhost:8000/api/studio/agents/{agent_id}/invoke \\
     -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
     -d '{{"message":"Read ticket TKT-1001"}}'

4) Standalone Agent — Trigger HITL (`close_ticket` pauses for Tenant Admin approval):
   curl -s -X POST http://localhost:8000/api/studio/agents/{agent_id}/invoke \\
     -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
     -d '{{"message":"Close ticket TKT-1001 resolution_note=\\"Invoice export fixed\\""}}'
   -> Then approve in UI at /studio/approvals (or POST /api/studio/approvals/<pending_action_id>/decide).
"""
    )


if __name__ == "__main__":
    main()
