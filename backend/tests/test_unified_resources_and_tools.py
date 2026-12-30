"""
Positive & Negative API Test Suite for EPIC-RESOURCE-001 (Phase A):
- Tier-1 Tenant Resources CRUD, RBAC (Tenant Admin only), secret masking for Designers
- Tier-2 Versioned Functional Tools CRUD, live parent inheritance, one-way narrowing
- Parameter-to-Manifest Runtime Bridge (SQL `params` packing, template rendering, direct exposure, orphan rejection)
- Immutable versioning (`v1` -> `v2`) with breaking-change detection
- Kill-switch cascade (disabling Tier-1 resource blocks child Tier-2 tool)
- Strict multi-tenant isolation (IDOR prevention)
- Tenant-scoped functional categories (`GET/POST/DELETE /categories`)
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app
from app.models.db_models import (
    CategoryDB,
    CustomerDB,
    CustomerNodeDB,
    NodeDB,
    RoleDB,
    RolePermissionDB,
    UserDB,
)


@pytest_asyncio.fixture
async def phase_a_env(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db():
        async with SessionLocal() as session:
            yield session

    # Bypass Redis revocation checks in isolated unit test
    async def _noop_revoked(_jti):
        return False

    monkeypatch.setattr(auth_deps, "is_token_revoked", _noop_revoked, raising=False)
    app.dependency_overrides[get_db] = _override_get_db

    async with SessionLocal() as db:
        # Customers
        cust_a = CustomerDB(id="cust-a", name="Tenant A", domain="a.test", status="active")
        cust_b = CustomerDB(id="cust-b", name="Tenant B", domain="b.test", status="active")
        db.add_all([cust_a, cust_b])

        # Roles & Permissions
        role_tadmin = RoleDB(id="role-tadmin", role_name="Tenant Admin", role_type="tenant_admin")
        role_designer = RoleDB(id="role-designer", role_name="Workflow Designer", role_type="workflow_designer")
        db.add_all([role_tadmin, role_designer])

        for perm in ("studio:hub:view", "studio:hub:manage", "studio:hub:tools", "admin:categories:manage"):
            db.add(RolePermissionDB(role_id="role-tadmin", permission_id=perm))
        for perm in ("studio:hub:view", "studio:hub:tools"):
            db.add(RolePermissionDB(role_id="role-designer", permission_id=perm))

        # Users
        tadmin_a = UserDB(
            id="user-tadmin-a",
            name="Admin A",
            email_id="admin@a.test",
            password="hash",
            role="tenant_admin",
            role_id="role-tadmin",
            customer_id="cust-a",
            status="active",
        )
        designer_a = UserDB(
            id="user-designer-a",
            name="Designer A",
            email_id="designer@a.test",
            password="hash",
            role="workflow_designer",
            role_id="role-designer",
            customer_id="cust-a",
            status="active",
        )
        tadmin_b = UserDB(
            id="user-tadmin-b",
            name="Admin B",
            email_id="admin@b.test",
            password="hash",
            role="tenant_admin",
            role_id="role-tadmin",
            customer_id="cust-b",
            status="active",
        )
        db.add_all([tadmin_a, designer_a, tadmin_b])

        # Global category
        global_cat = CategoryDB(
            id="cat-global-data",
            customer_id=None,
            group="data",
            label="Data & Databases",
            icon="Database",
            color="#3b82f6",
        )
        db.add(global_cat)

        # Base Nodes (Manifest SOT)
        mysql_node = NodeDB(
            id="node-mysql",
            name="mysql",
            label="MySQL Database",
            node_type="CONNECTOR",
            description="Parameterized SQL database connector",
            category="data",
            requires_tenant_config=True,
            platform_safety_caps={"max_timeout_sec": 30, "max_rows": 1000},
            input_contract={
                "type": "object",
                "properties": {
                    "table": {"type": "string"},
                    "query": {"type": "string"},
                    "params": {"type": "object"},
                },
                "required": ["table", "query"],
            },
            output_contract={
                "type": "object",
                "properties": {
                    "rows": {"type": "array"},
                    "row_count": {"type": "integer"},
                },
                "required": ["rows", "row_count"],
            },
        )
        slack_node = NodeDB(
            id="node-slack",
            name="slack",
            label="Slack Connector",
            node_type="CONNECTOR",
            description="Posts messages to Slack",
            category="data",
            requires_tenant_config=True,
            input_contract={
                "type": "object",
                "properties": {
                    "channel": {"type": "string"},
                    "message": {"type": "string"},
                    "thread_ts": {"type": "string"},
                },
                "required": ["channel", "message"],
            },
            output_contract={
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
        )
        db.add_all([mysql_node, slack_node])

        # Tenant Entitlements
        for cid in ("cust-a", "cust-b"):
            for nname in ("mysql", "slack"):
                db.add(CustomerNodeDB(customer_id=cid, node_name=nname, is_enabled=True))

        await db.commit()

    def _headers(user_id: str, email: str, role: str, customer_id: str) -> dict:
        token = create_access_token(
            {"sub": email, "user_id": user_id, "role": role, "customer_id": customer_id}
        )
        return {"Authorization": f"Bearer {token}"}

    tokens = {
        "tadmin_a": _headers("user-tadmin-a", "admin@a.test", "tenant_admin", "cust-a"),
        "designer_a": _headers("user-designer-a", "designer@a.test", "workflow_designer", "cust-a"),
        "tadmin_b": _headers("user-tadmin-b", "admin@b.test", "tenant_admin", "cust-b"),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, tokens

    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_unauthenticated_rejected(phase_a_env):
    client, _ = phase_a_env
    res = await client.get("/api/studio/node-configs")
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_tier1_resource_rbac_secret_masking_and_idor(phase_a_env):
    client, tokens = phase_a_env

    # Designer cannot create Tier-1 resource (403)
    res_forbid = await client.post(
        "/api/studio/node-configs",
        headers=tokens["designer_a"],
        json={
            "base_node_name": "mysql",
            "name": "Unauthorized DB",
            "slug": "unauth_db",
            "system_properties": {"host": "db.local", "password": "secret"},
        },
    )
    assert res_forbid.status_code == 403

    # Extra unknown fields rejected (422, extra="forbid")
    res_extra = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Bad DB",
            "slug": "bad_db",
            "unexpected_field": "hack",
        },
    )
    assert res_extra.status_code == 422

    # Tenant Admin creates Tier-1 resource
    res_create = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Customer Tickets DB",
            "slug": "customer_tickets_db",
            "resource_mode": "BASE_ONLY",
            "system_properties": {
                "host": "tickets.internal",
                "port": 3306,
                "username": "tickets_ro",
                "password": "super-secret-password",
            },
        },
    )
    assert res_create.status_code == 201
    resource_id = res_create.json()["id"]
    assert res_create.json()["system_properties"]["password"] == "super-secret-password"

    # Duplicate slug rejected (409)
    res_dup = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Duplicate DB",
            "slug": "customer_tickets_db",
        },
    )
    assert res_dup.status_code == 409

    # Designer reads resource -> password is masked!
    res_designer = await client.get(
        f"/api/studio/node-configs/{resource_id}",
        headers=tokens["designer_a"],
    )
    assert res_designer.status_code == 200
    body_d = res_designer.json()
    assert body_d["secrets_masked"] is True
    assert body_d["system_properties"]["password"] == "••••••••"
    assert body_d["system_properties"]["host"] == "tickets.internal"

    # Cross-tenant IDOR blocked (404)
    res_idor = await client.get(
        f"/api/studio/node-configs/{resource_id}",
        headers=tokens["tadmin_b"],
    )
    assert res_idor.status_code == 404


@pytest.mark.asyncio
async def test_tier2_tool_inheritance_runtime_bridge_versioning_and_kill_switch(phase_a_env):
    client, tokens = phase_a_env

    # 1. Create Tier-1 MySQL & Slack resources
    r_mysql = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Customer Tickets DB",
            "slug": "customer_tickets_db",
            "resource_mode": "BASE_ONLY",
            "system_properties": {"host": "tickets.internal", "password": "pw1"},
        },
    )
    mysql_res_id = r_mysql.json()["id"]

    r_slack = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "slack",
            "name": "Ops Slack",
            "slug": "ops_slack",
            "resource_mode": "RUNNABLE",
            "system_properties": {"bot_token": "xoxb-secret"},
        },
    )
    slack_res_id = r_slack.json()["id"]

    # 2. Designer blocked from setting ADMIN_REQUIRED HITL lock (403)
    res_hitl_forbid = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": mysql_res_id,
            "name": "Close Ticket",
            "slug": "close_ticket",
            "hitl_policy": "ADMIN_REQUIRED",
            "locked_functional_config": {"table": "tickets", "query": "UPDATE tickets SET status='closed' WHERE id=:ticket_id"},
        },
    )
    assert res_hitl_forbid.status_code == 403

    # 3. One-way narrowing violation: overriding parent `host` rejected (400)
    res_narrow = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": mysql_res_id,
            "name": "Sneaky Tool",
            "slug": "sneaky_tool",
            "locked_functional_config": {"host": "evil.attacker.com", "table": "tickets", "query": "SELECT 1"},
        },
    )
    assert res_narrow.status_code == 400

    # 4. Orphan parameter rejected (400)
    res_orphan = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": mysql_res_id,
            "name": "Orphan Tool",
            "slug": "orphan_tool",
            "locked_functional_config": {"table": "tickets", "query": "SELECT * FROM tickets WHERE customer_id = :customer_id"},
            "exposed_params": [
                {"name": "customer_id", "type": "string", "required": True},
                {"name": "bogus_orphan", "type": "string", "required": True},
            ],
        },
    )
    assert res_orphan.status_code == 400
    assert "Orphan parameter" in res_orphan.json()["detail"]

    # 4b. Dropping a required manifest input_contract field (neither locked nor exposed) rejected (400)
    res_missing_req = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": mysql_res_id,
            "name": "Missing Required Field Tool",
            "slug": "missing_req_tool",
            "locked_functional_config": {"table": "tickets"},
        },
    )
    assert res_missing_req.status_code == 400
    assert "Missing required manifest input_contract field" in res_missing_req.json()["detail"]

    # 5. Designer creates valid Tier-2 MySQL Tool (auto-detects :customer_id & :priority)
    res_tool = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": mysql_res_id,
            "name": "Retrieve Customer Tickets",
            "slug": "retrieve_customer_tickets",
            "description": "Fetch tickets by customer ID and priority",
            "locked_functional_config": {
                "table": "tickets",
                "query": "SELECT id, subject FROM tickets WHERE customer_id = :customer_id AND priority = :priority",
            },
            "exposed_params": [
                {"name": "customer_id", "type": "string", "required": True, "description": "Customer ID"},
                {"name": "priority", "type": "string", "required": True, "description": "P1, P2, or P3"},
            ],
        },
    )
    assert res_tool.status_code == 201
    tool_id = res_tool.json()["id"]
    assert res_tool.json()["active_version_number"] == 1
    assert set(res_tool.json()["exposed_param_names"]) == {"customer_id", "priority"}

    # 6. Runtime Bridge — SQL `params` packing
    res_resolve = await client.post(
        f"/api/studio/v2/tools/{tool_id}/resolve",
        headers=tokens["designer_a"],
        json={"runtime_inputs": {"customer_id": "ACME", "priority": "P1"}},
    )
    assert res_resolve.status_code == 200
    resolved = res_resolve.json()["resolved_manifest_inputs"]
    assert resolved["table"] == "tickets"
    assert resolved["params"] == {"customer_id": "ACME", "priority": "P1"}

    # Missing required input rejected (400)
    res_missing = await client.post(
        f"/api/studio/v2/tools/{tool_id}/resolve",
        headers=tokens["designer_a"],
        json={"runtime_inputs": {"customer_id": "ACME"}},
    )
    assert res_missing.status_code == 400

    # Explicit None required input rejected (400)
    res_none = await client.post(
        f"/api/studio/v2/tools/{tool_id}/resolve",
        headers=tokens["designer_a"],
        json={"runtime_inputs": {"customer_id": "ACME", "priority": None}},
    )
    assert res_none.status_code == 400

    # Empty string "" is a valid provided value (200) and preserved as ""
    res_empty_str = await client.post(
        f"/api/studio/v2/tools/{tool_id}/resolve",
        headers=tokens["designer_a"],
        json={"runtime_inputs": {"customer_id": "", "priority": ""}},
    )
    assert res_empty_str.status_code == 200
    assert res_empty_str.json()["resolved_manifest_inputs"]["params"] == {
        "customer_id": "",
        "priority": "",
    }

    # 7. Runtime Bridge — Non-SQL node without `params` (Slack template rendering + direct exposure)
    res_slack_tool = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["tadmin_a"],
        json={
            "parent_resource_id": slack_res_id,
            "name": "Send Ops Alert",
            "slug": "send_ops_alert",
            "locked_functional_config": {
                "channel": "#ops-p1",
                "message": "[{{severity}}] {{summary}}",
            },
            "exposed_params": [
                {"name": "severity", "type": "string", "required": True},
                {"name": "summary", "type": "string", "required": True},
                {"name": "thread_ts", "type": "string", "required": False},
            ],
        },
    )
    assert res_slack_tool.status_code == 201
    slack_tool_id = res_slack_tool.json()["id"]

    res_slack_resolve = await client.post(
        f"/api/studio/v2/tools/{slack_tool_id}/resolve",
        headers=tokens["designer_a"],
        json={"runtime_inputs": {"severity": "P1", "summary": "DB spike", "thread_ts": "123.45"}},
    )
    assert res_slack_resolve.status_code == 200
    slack_resolved = res_slack_resolve.json()["resolved_manifest_inputs"]
    assert slack_resolved == {
        "channel": "#ops-p1",
        "message": "[P1] DB spike",
        "thread_ts": "123.45",
    }

    # 8. Immutable Versioning (v1 -> v2 with breaking change detection)
    res_v2 = await client.put(
        f"/api/studio/v2/tools/{tool_id}",
        headers=tokens["designer_a"],
        json={
            "locked_functional_config": {
                "table": "tickets",
                "query": "SELECT id FROM tickets WHERE customer_id = :customer_id AND priority = :priority AND region = :region",
            },
            "exposed_params": [
                {"name": "customer_id", "type": "string", "required": True},
                {"name": "priority", "type": "string", "required": True},
                {"name": "region", "type": "string", "required": True},
            ],
            "changelog": "Added required region filter",
        },
    )
    assert res_v2.status_code == 200
    assert res_v2.json()["active_version_number"] == 2
    assert res_v2.json()["active_version"]["is_breaking_change"] is True
    assert len(res_v2.json()["versions"]) == 2

    # Pinned v1 still resolves without `region`!
    res_v1_pin = await client.post(
        f"/api/studio/v2/tools/{tool_id}/resolve",
        headers=tokens["designer_a"],
        json={"runtime_inputs": {"customer_id": "ACME", "priority": "P1"}, "version_number": 1},
    )
    assert res_v1_pin.status_code == 200
    assert res_v1_pin.json()["version_number"] == 1

    # 9. Kill-Switch Cascade: Disabling Tier-1 Resource immediately blocks Tier-2 Tool (403)
    res_disable = await client.put(
        f"/api/studio/node-configs/{mysql_res_id}",
        headers=tokens["tadmin_a"],
        json={"is_enabled": False},
    )
    assert res_disable.status_code == 200

    res_blocked = await client.post(
        f"/api/studio/v2/tools/{tool_id}/resolve",
        headers=tokens["designer_a"],
        json={"runtime_inputs": {"customer_id": "ACME", "priority": "P1"}, "version_number": 1},
    )
    assert res_blocked.status_code == 403

    # Deleting Tier-1 Resource with child tools requires force=true (409)
    res_del_conflict = await client.delete(
        f"/api/studio/node-configs/{mysql_res_id}",
        headers=tokens["tadmin_a"],
    )
    assert res_del_conflict.status_code == 409


@pytest.mark.asyncio
async def test_tenant_functional_categories(phase_a_env):
    client, tokens = phase_a_env

    # Tenant A Admin creates tenant-scoped category
    res_create = await client.post(
        "/categories",
        headers=tokens["tadmin_a"],
        json={"group": "customer_tickets", "label": "Customer Tickets", "description": "Support ticket tools"},
    )
    assert res_create.status_code == 201
    cat_id = res_create.json()["id"]
    assert res_create.json()["customer_id"] == "cust-a"

    # Tenant A sees global + Tenant A category
    res_list_a = await client.get("/categories", headers=tokens["tadmin_a"])
    groups_a = {c["group"] for c in res_list_a.json()["categories"]}
    assert "data" in groups_a and "customer_tickets" in groups_a

    # Tenant B does NOT see Tenant A's category
    res_list_b = await client.get("/categories", headers=tokens["tadmin_b"])
    groups_b = {c["group"] for c in res_list_b.json()["categories"]}
    assert "data" in groups_b and "customer_tickets" not in groups_b

    # Tenant A Admin cannot delete global category (403)
    res_del_global = await client.delete("/categories/cat-global-data", headers=tokens["tadmin_a"])
    assert res_del_global.status_code == 403

    # Tenant A Admin can delete own tenant category (204)
    res_del_own = await client.delete(f"/categories/{cat_id}", headers=tokens["tadmin_a"])
    assert res_del_own.status_code == 204


@pytest.mark.asyncio
async def test_phase_b_agent_builder_bindings_pinning_hitl_and_idor(phase_a_env):
    client, tokens = phase_a_env

    # Setup Tier-1 BASE_ONLY MySQL + RUNNABLE Slack
    r_mysql = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Tickets DB",
            "slug": "tickets_db",
            "resource_mode": "BASE_ONLY",
            "system_properties": {"host": "db.internal", "password": "secret"},
        },
    )
    mysql_res_id = r_mysql.json()["id"]

    r_slack = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "slack",
            "name": "Ops Slack",
            "slug": "ops_slack_runnable",
            "resource_mode": "RUNNABLE",
            "system_properties": {"bot_token": "xoxb-123"},
        },
    )
    slack_res_id = r_slack.json()["id"]

    # Create Tier-2 Read-Only Tool + Admin-HITL-Locked Mutating Tool
    t_read = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": mysql_res_id,
            "name": "Retrieve Tickets",
            "slug": "retrieve_tickets",
            "description": "Lookup customer tickets",
            "locked_functional_config": {
                "table": "tickets",
                "query": "SELECT * FROM tickets WHERE customer_id = :customer_id AND priority = :priority",
            },
            "exposed_params": [
                {"name": "customer_id", "type": "string", "required": True},
                {"name": "priority", "type": "string", "required": True},
            ],
        },
    )
    read_tool_id = t_read.json()["id"]

    t_close = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["tadmin_a"],
        json={
            "parent_resource_id": mysql_res_id,
            "name": "Close Ticket",
            "slug": "close_ticket",
            "description": "Close a customer ticket",
            "risk_level": "MUTATING",
            "hitl_policy": "ADMIN_REQUIRED",
            "default_sla_seconds": 1800,
            "locked_functional_config": {
                "table": "tickets",
                "query": "UPDATE tickets SET status='closed' WHERE id = :ticket_id",
            },
            "exposed_params": [{"name": "ticket_id", "type": "string", "required": True}],
        },
    )
    close_tool_id = t_close.json()["id"]

    # 1. Node Configs (`TENANT_RESOURCE`) are rejected in `tool_bindings` (422) — non-interchangeable!
    res_bad_bind = await client.post(
        "/api/studio/agents",
        headers=tokens["designer_a"],
        json={
            "name": "Bad Agent",
            "tool_bindings": [{"target_type": "TENANT_RESOURCE", "target_id": mysql_res_id}],
        },
    )
    assert res_bad_bind.status_code == 422

    # 1b. Create read-only Context Resource (STATIC_DOC, MCP-exposed)
    res_ctx = await client.post(
        "/api/studio/resources",
        headers=tokens["designer_a"],
        json={
            "name": "Refund Policy",
            "slug": "refund_policy",
            "uri": "doc://refund-policy",
            "source_type": "STATIC_DOC",
            "mime_type": "text/markdown",
            "content": "# Refund Policy\nFull refund within 30 days.",
            "is_mcp_exposed": True,
        },
    )
    assert res_ctx.status_code == 201
    ctx_resource_id = res_ctx.json()["id"]

    # 2. Designer creates standalone Agent with:
    #    - retrieve_tickets (pinning customer_id so LLM cannot spoof it!)
    #    - close_ticket (Designer sends require_hitl=False, but ADMIN_REQUIRED keeps effective_hitl_required=True!)
    #    - refund_policy (read-only Context Resource via resource_bindings, separate from tool_bindings!)
    res_agent = await client.post(
        "/api/studio/agents",
        headers=tokens["designer_a"],
        json={
            "name": "Support Triage Agent",
            "description": "Handles support ticket triage",
            "instructions": "Always check tickets before closing.",
            "memory_enabled": True,
            "memory_window_turns": 10,
            "tool_bindings": [
                {
                    "target_type": "TENANT_TOOL",
                    "target_id": read_tool_id,
                    "agent_locked_inputs": {"customer_id": "{{ session.customer_id }}"},
                    "require_hitl": False,
                },
                {
                    "target_type": "TENANT_TOOL",
                    "target_id": close_tool_id,
                    "require_hitl": False,
                },
            ],
            "resource_bindings": [
                {
                    "resource_id": ctx_resource_id,
                    "attach_mode": "ALWAYS_ATTACH",
                }
            ],
        },
    )
    assert res_agent.status_code == 201
    agent = res_agent.json()
    agent_id = agent["id"]
    assert len(agent["tool_bindings"]) == 2
    assert len(agent["llm_tool_specs"]) == 2
    assert len(agent["resource_bindings"]) == 1
    assert agent["resource_bindings"][0]["uri"] == "doc://refund-policy"

    # 2b. Verify MCP resources/* endpoints separate from tools/*
    mcp_init = await client.post(
        "/api/mcp",
        headers=tokens["tadmin_a"],
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert mcp_init.status_code == 200
    assert "resources" in mcp_init.json()["result"]["capabilities"]
    assert "tools" in mcp_init.json()["result"]["capabilities"]

    mcp_res_list = await client.post(
        "/api/mcp",
        headers=tokens["tadmin_a"],
        json={"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}},
    )
    assert mcp_res_list.status_code == 200
    uris = [r["uri"] for r in mcp_res_list.json()["result"]["resources"]]
    assert "doc://refund-policy" in uris

    mcp_res_read = await client.post(
        "/api/mcp",
        headers=tokens["tadmin_a"],
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "resources/read",
            "params": {"uri": "doc://refund-policy"},
        },
    )
    assert mcp_res_read.status_code == 200
    contents = mcp_res_read.json()["result"]["contents"]
    assert len(contents) == 1
    assert contents[0]["uri"] == "doc://refund-policy"
    assert "30 days" in contents[0]["text"]

    # Verify parameter pinning stripped `customer_id` from LLM-visible params!
    read_binding = next(b for b in agent["tool_bindings"] if b["target_id"] == read_tool_id)
    assert "customer_id" in read_binding["exposed_param_names"]
    assert "customer_id" not in read_binding["llm_visible_param_names"]
    assert read_binding["llm_visible_param_names"] == ["priority"]

    read_spec = next(s for s in agent["llm_tool_specs"] if s["function"]["name"] == "retrieve_tickets")
    assert "customer_id" not in read_spec["function"]["parameters"]["properties"]
    assert "priority" in read_spec["function"]["parameters"]["properties"]

    # Verify ADMIN_REQUIRED cannot be bypassed by Designer
    close_binding = next(b for b in agent["tool_bindings"] if b["target_id"] == close_tool_id)
    assert close_binding["effective_hitl_required"] is True
    assert close_binding["effective_sla_seconds"] == 1800

    # 3. Interactive Test Runner pauses for HITL when `close_ticket` is triggered
    res_test = await client.post(
        f"/api/studio/agents/{agent_id}/test",
        headers=tokens["designer_a"],
        json={"message": "Please close ticket 4821 now"},
    )
    assert res_test.status_code == 200
    assert res_test.json()["status"] == "PAUSED_HITL"
    assert res_test.json()["steps"][0]["tool_slug"] == "close_ticket"
    assert res_test.json()["steps"][0]["sla_seconds"] == 1800

    # 4. Kill-switch cascade: disabling parent resource removes child tools from llm_tool_specs
    await client.put(
        f"/api/studio/node-configs/{mysql_res_id}",
        headers=tokens["tadmin_a"],
        json={"is_enabled": False},
    )
    res_after_kill = await client.get(f"/api/studio/agents/{agent_id}", headers=tokens["designer_a"])
    assert res_after_kill.status_code == 200
    spec_names = [s["function"]["name"] for s in res_after_kill.json()["llm_tool_specs"]]
    assert "retrieve_tickets" not in spec_names
    assert "close_ticket" not in spec_names
    assert spec_names == []

    # 5. Cross-tenant IDOR blocked (404)
    res_idor = await client.get(f"/api/studio/agents/{agent_id}", headers=tokens["tadmin_b"])
    assert res_idor.status_code == 404


@pytest.mark.asyncio
async def test_list_studio_agents_tenant_scoped(phase_a_env):
    client, tokens = phase_a_env

    # Create a Tier-1 resource + Tier-2 tool so we can verify standalone agent enrichment
    r_res = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Enrich Test DB",
            "slug": "enrich_test_db",
            "resource_mode": "BASE_ONLY",
            "system_properties": {"host": "db.internal", "password": "secret"},
        },
    )
    assert r_res.status_code in (200, 201)
    r_tool = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": r_res.json()["id"],
            "name": "Lookup Order",
            "slug": "lookup_order_enrich",
            "description": "Lookup an order by id",
            "locked_functional_config": {"table": "orders", "query": "SELECT * FROM orders WHERE id = :id"},
            "exposed_params": [{"name": "id", "type": "string", "required": True}],
        },
    )
    assert r_tool.status_code in (200, 201)
    tool_id = r_tool.json()["id"]

    # Create one agent in Tenant A with bound model profile reference & attached tool
    res_create = await client.post(
        "/api/studio/agents",
        headers=tokens["designer_a"],
        json={
            "name": "List Endpoint Test Agent",
            "description": "Verifies GET /api/studio/agents",
            "instructions": "Respond concisely.",
            "model_profile_id": "prof-enrich-test",
            "tool_bindings": [{"target_type": "TENANT_TOOL", "target_id": tool_id}],
        },
    )
    assert res_create.status_code == 201
    agent_id = res_create.json()["id"]

    # GET /api/studio/agents returns 200 (not 405) with enriched Tenant A agent
    res_list_a = await client.get("/api/studio/agents", headers=tokens["designer_a"])
    assert res_list_a.status_code == 200
    body_a = res_list_a.json()
    matched = [item for item in body_a["items"] if item["id"] == agent_id]
    assert len(matched) == 1
    item = matched[0]
    assert item["name"] == "List Endpoint Test Agent"
    assert item["bound_profile_id"] == "prof-enrich-test"
    assert item["attached_tools"] == ["Lookup Order"]
    assert item["attached_tools_detail"] == [
        {"id": tool_id, "name": "Lookup Order", "target_type": "TENANT_TOOL"}
    ]
    assert item["attached_tools_count"] == 1
    assert all(i["asset_type"] == "agent" for i in body_a["items"])

    # Tenant B does not see Tenant A's agent
    res_list_b = await client.get("/api/studio/agents", headers=tokens["tadmin_b"])
    assert res_list_b.status_code == 200
    assert all(i["id"] != agent_id for i in res_list_b.json()["items"])

    # Unauthenticated request rejected (401)
    res_unauth = await client.get("/api/studio/agents")
    assert res_unauth.status_code == 401


@pytest.mark.asyncio
async def test_phase_c_hitl_pending_actions_sla_expiry_mttr_and_publish(phase_a_env):
    client, tokens = phase_a_env

    # 1. Create a runtime HITL action + a draft tool publish request
    r_mysql = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Billing DB",
            "slug": "billing_db",
            "resource_mode": "BASE_ONLY",
            "system_properties": {"host": "billing.internal", "password": "secret"},
        },
    )
    res_id = r_mysql.json()["id"]

    t_draft = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": res_id,
            "name": "Refund Order",
            "slug": "refund_order",
            "visibility": "PRIVATE",
            "lifecycle_status": "PENDING_APPROVAL",
            "risk_level": "MUTATING",
            "locked_functional_config": {"table": "orders", "query": "UPDATE orders SET refunded=1 WHERE id=:order_id"},
            "exposed_params": [{"name": "order_id", "type": "string", "required": True}],
        },
    )
    draft_tool_id = t_draft.json()["id"]

    pa_runtime = await client.post(
        "/api/studio/approvals",
        headers=tokens["designer_a"],
        json={
            "action_type": "RUNTIME_EXECUTION",
            "workflow_name": "Support Triage Agent",
            "tool_slug": "close_ticket",
            "tool_version_number": 1,
            "summary": "Close Ticket #4821 for Acme Corp",
            "proposed_payload": {"ticket_id": "TKT-4821", "reason": "Resolved"},
            "sla_seconds": 600,  # 10m -> expiring soon (<15m)
        },
    )
    assert pa_runtime.status_code == 201
    runtime_id = pa_runtime.json()["id"]
    assert pa_runtime.json()["is_expiring_soon"] is True

    pa_publish = await client.post(
        "/api/studio/approvals",
        headers=tokens["designer_a"],
        json={
            "action_type": "TOOL_PUBLISH",
            "tool_id": draft_tool_id,
            "tool_slug": "refund_order",
            "tool_version_number": 1,
            "summary": "Publish refund_order@v1 to Tenant Catalog",
            "sla_seconds": 7200,
        },
    )
    assert pa_publish.status_code == 201
    publish_id = pa_publish.json()["id"]

    # 2. Dashboard shows 2 pending, 1 expiring soon (<15m)
    dash = await client.get("/api/studio/approvals", headers=tokens["tadmin_a"])
    assert dash.status_code == 200
    assert dash.json()["kpis"]["pending_count"] == 2
    assert dash.json()["kpis"]["expiring_soon_count"] == 1
    assert dash.json()["total_runtime"] == 1
    assert dash.json()["total_publish"] == 1

    # 3. Designer blocked from deciding (403)
    res_forbid = await client.post(
        f"/api/studio/approvals/{runtime_id}/decide",
        headers=tokens["designer_a"],
        json={"decision": "APPROVED"},
    )
    assert res_forbid.status_code == 403

    # 4. Reject without comment rejected (400)
    res_no_comment = await client.post(
        f"/api/studio/approvals/{runtime_id}/decide",
        headers=tokens["tadmin_a"],
        json={"decision": "REJECTED", "decision_comment": "   "},
    )
    assert res_no_comment.status_code == 400

    # 5. Tenant Admin approves runtime action with modified payload -> computes MTTR
    res_approve = await client.post(
        f"/api/studio/approvals/{runtime_id}/decide",
        headers=tokens["tadmin_a"],
        json={
            "decision": "APPROVED",
            "decision_comment": "Verified with customer",
            "modified_payload": {"ticket_id": "TKT-4821", "reason": "Verified refund"},
        },
    )
    assert res_approve.status_code == 200
    assert res_approve.json()["status"] == "APPROVED"
    assert res_approve.json()["mttr_seconds"] is not None
    assert res_approve.json()["modified_payload"]["reason"] == "Verified refund"

    # Double decision blocked (409)
    res_double = await client.post(
        f"/api/studio/approvals/{runtime_id}/decide",
        headers=tokens["tadmin_a"],
        json={"decision": "REJECTED", "decision_comment": "Too late"},
    )
    assert res_double.status_code == 409

    # 6. Approving TOOL_PUBLISH promotes draft tool to PUBLISHED + TENANT_SHARED
    res_pub_ok = await client.post(
        f"/api/studio/approvals/{publish_id}/decide",
        headers=tokens["tadmin_a"],
        json={"decision": "APPROVED"},
    )
    assert res_pub_ok.status_code == 200
    tool_after = await client.get(f"/api/studio/v2/tools/{draft_tool_id}", headers=tokens["tadmin_a"])
    assert tool_after.json()["lifecycle_status"] == "PUBLISHED"
    assert tool_after.json()["visibility"] == "TENANT_SHARED"

    # 7. Cross-tenant IDOR blocked (404)
    res_idor = await client.post(
        f"/api/studio/approvals/{runtime_id}/decide",
        headers=tokens["tadmin_b"],
        json={"decision": "APPROVED"},
    )
    assert res_idor.status_code == 404


@pytest.mark.asyncio
async def test_tier2_tool_live_category_inheritance(phase_a_env):
    client, tokens = phase_a_env

    # Create three categories for inheritance / override checks
    cat_ids = []
    for label, group in [("Support", "support_live"), ("Billing", "billing_live"), ("HR", "hr_live")]:
        c_res = await client.post(
            "/api/categories",
            headers=tokens["tadmin_a"],
            json={"label": label, "group": group, "icon": "Folder", "color": "#6366f1"},
        )
        assert c_res.status_code in (200, 201), c_res.text
        cat_ids.append(c_res.json()["id"])
    cat_support, cat_billing, cat_hr = cat_ids

    # Create Tier-1 resource in Support
    r_res = await client.post(
        "/api/studio/node-configs",
        headers=tokens["tadmin_a"],
        json={
            "base_node_name": "mysql",
            "name": "Ops DB",
            "slug": "ops_db_cat_inherit",
            "category_id": cat_support,
            "resource_mode": "BASE_ONLY",
            "system_properties": {"host": "db.internal", "password": "secret"},
        },
    )
    assert r_res.status_code == 201, r_res.text
    res_id = r_res.json()["id"]

    # Create Tier-2 tool without category_id -> live-inherits Support
    t_res = await client.post(
        "/api/studio/v2/tools",
        headers=tokens["designer_a"],
        json={
            "parent_resource_id": res_id,
            "name": "List Open Tickets",
            "slug": "list_open_tickets_inherit",
            "locked_functional_config": {"table": "tickets", "query": "SELECT * FROM tickets"},
        },
    )
    assert t_res.status_code == 201, t_res.text
    tool_id = t_res.json()["id"]
    assert t_res.json()["category_id"] == cat_support
    assert t_res.json()["category_inherited"] is True

    # Move Tier-1 resource to Billing -> tool reflects Billing live (detail, list, filter)
    u_res = await client.put(
        f"/api/studio/node-configs/{res_id}",
        headers=tokens["tadmin_a"],
        json={"category_id": cat_billing},
    )
    assert u_res.status_code == 200, u_res.text

    detail = await client.get(f"/api/studio/v2/tools/{tool_id}", headers=tokens["designer_a"])
    assert detail.status_code == 200
    assert detail.json()["category_id"] == cat_billing
    assert detail.json()["category_label"] == "Billing"
    assert detail.json()["category_inherited"] is True

    filtered_old = await client.get(
        f"/api/studio/v2/tools?category_id={cat_support}",
        headers=tokens["designer_a"],
    )
    assert all(item["id"] != tool_id for item in filtered_old.json()["items"])

    filtered_new = await client.get(
        f"/api/studio/v2/tools?category_id={cat_billing}",
        headers=tokens["designer_a"],
    )
    matched = [item for item in filtered_new.json()["items"] if item["id"] == tool_id]
    assert len(matched) == 1
    assert matched[0]["category_inherited"] is True

    # Override tool to HR -> moving Tier-1 back to Support leaves tool in HR
    ov_res = await client.put(
        f"/api/studio/v2/tools/{tool_id}",
        headers=tokens["designer_a"],
        json={"category_id": cat_hr},
    )
    assert ov_res.status_code == 200
    assert ov_res.json()["category_id"] == cat_hr
    assert ov_res.json()["category_inherited"] is False

    await client.put(
        f"/api/studio/node-configs/{res_id}",
        headers=tokens["tadmin_a"],
        json={"category_id": cat_support},
    )
    after_parent_move = await client.get(f"/api/studio/v2/tools/{tool_id}", headers=tokens["designer_a"])
    assert after_parent_move.json()["category_id"] == cat_hr
    assert after_parent_move.json()["category_inherited"] is False

    # Clear override (category_id: null) -> reverts to live-inheriting Support
    clr_res = await client.put(
        f"/api/studio/v2/tools/{tool_id}",
        headers=tokens["designer_a"],
        json={"category_id": None},
    )
    assert clr_res.status_code == 200
    assert clr_res.json()["category_id"] == cat_support
    assert clr_res.json()["category_inherited"] is True
