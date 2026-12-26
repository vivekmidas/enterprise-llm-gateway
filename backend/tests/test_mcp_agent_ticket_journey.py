"""
End-to-End API Test Suite for:
- Inbound MCP (`POST /api/mcp`) wired to Tier-2 `tenant_tools` (`tools/list`, `tools/call`, HITL pause)
- Real Tier-2 SQLite Tool Execution (`execute_v2_tool` + `POST /api/studio/v2/tools/{id}/execute`)
- Standalone Agent Invocation (`POST /api/studio/agents/{id}/invoke`) in both:
    (a) Deterministic fallback mode
    (b) Real LLM function-calling loop (mocked LLM provider response)
- HITL Approval Resume (`POST /api/studio/approvals/{id}/decide` executes approved `RUNTIME_EXECUTION` tool)
- Ticket Journey (`create_ticket`, `read_ticket`, `close_ticket`) against a real temp SQLite DB
- Security & Negative cases: 401, 403 (RBAC + cross-tenant IDOR), 422 (`extra="forbid"`), Kill-switch cascade.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.api.studio import agents_service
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

SQLITE_MANIFEST_PATH = (
    Path(__file__).resolve().parents[1]
    / "app"
    / "nodes"
    / "built_in"
    / "databases"
    / "sqlite"
    / "manifest.json"
)


def _init_temp_tickets_db(db_file: Path) -> None:
    conn = sqlite3.connect(str(db_file))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE demo_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_code TEXT UNIQUE NOT NULL,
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
        cur.execute(
            """
            INSERT INTO demo_tickets (ticket_code, customer_id, subject, description, status)
            VALUES ('TKT-1001', 'acme-corp', 'Cannot export invoice PDF', 'Returns 500 on export.', 'OPEN')
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest_asyncio.fixture
async def ticket_env(monkeypatch, tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db():
        async with SessionLocal() as session:
            yield session

    async def _noop_revoked(_jti):
        return False

    from app.core import database as core_database
    from app.workflows import store as wf_store

    monkeypatch.setattr(auth_deps, "is_token_revoked", _noop_revoked, raising=False)
    monkeypatch.setattr(core_database, "AsyncSessionLocal", SessionLocal)
    monkeypatch.setattr(wf_store, "AsyncSessionLocal", SessionLocal)
    app.dependency_overrides[get_db] = _override_get_db

    tickets_db_path = tmp_path / "sample_tickets.db"
    _init_temp_tickets_db(tickets_db_path)
    manifest = json.loads(SQLITE_MANIFEST_PATH.read_text(encoding="utf-8"))

    async with SessionLocal() as db:
        db.add_all(
            [
                CustomerDB(id="cust-a", name="Tenant A", domain="a.test", status="active"),
                CustomerDB(id="cust-b", name="Tenant B", domain="b.test", status="active"),
                RoleDB(id="role-tadmin", role_name="Tenant Admin", role_type="tenant_admin"),
                RoleDB(id="role-viewer", role_name="Read Only Viewer", role_type="tenant_user"),
            ]
        )
        for perm in (
            "studio:hub:view",
            "studio:hub:manage",
            "studio:hub:tools",
            "studio:hub:execute",
            "studio:hub:mcp_call",
        ):
            db.add(RolePermissionDB(role_id="role-tadmin", permission_id=perm))
        db.add(RolePermissionDB(role_id="role-viewer", permission_id="studio:hub:view"))

        db.add_all(
            [
                UserDB(
                    id="user-admin-a",
                    name="Admin A",
                    email_id="admin@a.test",
                    password="hash",
                    role="tenant_admin",
                    role_id="role-tadmin",
                    customer_id="cust-a",
                    status="active",
                ),
                UserDB(
                    id="user-viewer-a",
                    name="Viewer A",
                    email_id="viewer@a.test",
                    password="hash",
                    role="tenant_user",
                    role_id="role-viewer",
                    customer_id="cust-a",
                    status="active",
                ),
                UserDB(
                    id="user-admin-b",
                    name="Admin B",
                    email_id="admin@b.test",
                    password="hash",
                    role="tenant_admin",
                    role_id="role-tadmin",
                    customer_id="cust-b",
                    status="active",
                ),
                CategoryDB(
                    id="cat-tickets-a",
                    customer_id="cust-a",
                    group="customer_tickets",
                    label="Customer Tickets",
                    icon="Ticket",
                    color="#0ea5e9",
                ),
                NodeDB(
                    id=str(uuid.uuid4()),
                    name=manifest["name"],
                    label=manifest["label"],
                    node_type="TOOL",
                    description=manifest["description"],
                    version=manifest["version"],
                    category="data",
                    group="Data",
                    input_contract=manifest["input_contract"],
                    output_contract=manifest["output_contract"],
                    user_properties=manifest["user_properties"],
                    system_properties=manifest["system_properties"],
                ),
                CustomerNodeDB(
                    id="ent-sqlite-a",
                    customer_id="cust-a",
                    node_name=manifest["name"],
                    is_enabled=True,
                ),
            ]
        )
        await db.commit()

    def _tok(user_id: str, email: str, role: str, cust_id: str) -> Dict[str, str]:
        t = create_access_token({"sub": email, "user_id": user_id, "role": role, "customer_id": cust_id})
        return {"Authorization": f"Bearer {t}"}

    yield {
        "admin_a": _tok("user-admin-a", "admin@a.test", "tenant_admin", "cust-a"),
        "viewer_a": _tok("user-viewer-a", "viewer@a.test", "tenant_user", "cust-a"),
        "admin_b": _tok("user-admin-b", "admin@b.test", "tenant_admin", "cust-b"),
        "tickets_db_path": str(tickets_db_path),
    }

    app.dependency_overrides.pop(get_db, None)
    await engine.dispose()


async def _bootstrap_ticket_journey_via_api(client: AsyncClient, headers: Dict[str, str], db_path: str) -> Dict[str, Any]:
    # 1. Tier-1 Resource (`tickets_db`, BASE_ONLY)
    r_res = await client.post(
        "/api/studio/node-configs",
        headers=headers,
        json={
            "base_node_name": "sqlite_query_executor",
            "category_id": "cat-tickets-a",
            "slug": "tickets_db",
            "name": "Customer Tickets DB",
            "resource_mode": "BASE_ONLY",
            "system_properties": {"path": db_path, "timeout": 5.0},
            "default_properties": {"allow_node_testing": True},
        },
    )
    assert r_res.status_code == 201, r_res.text
    res_id = r_res.json()["id"]

    # 2. Tier-2 Tools (`create_ticket`, `read_ticket`, `close_ticket`)
    tools_payload = [
        {
            "slug": "create_ticket",
            "name": "Create Support Ticket",
            "description": "Create a new support ticket",
            "risk_level": "MUTATING",
            "hitl_policy": "OPTIONAL",
            "locked_functional_config": {
                "query_type": "raw",
                "query": (
                    "INSERT INTO demo_tickets (ticket_code, customer_id, subject, description, status) "
                    "VALUES (:ticket_code, :customer_id, :subject, :description, 'OPEN')"
                ),
            },
        },
        {
            "slug": "read_ticket",
            "name": "Read Support Ticket",
            "description": "Read support ticket by ticket_code",
            "risk_level": "READ_ONLY",
            "hitl_policy": "OPTIONAL",
            "locked_functional_config": {
                "query_type": "raw",
                "query": (
                    "SELECT id, ticket_code, customer_id, subject, description, status, resolution_note "
                    "FROM demo_tickets WHERE ticket_code = :ticket_code"
                ),
            },
        },
        {
            "slug": "close_ticket",
            "name": "Close Support Ticket",
            "description": "Close support ticket with resolution_note",
            "risk_level": "MUTATING",
            "hitl_policy": "ADMIN_REQUIRED",
            "default_sla_seconds": 1800,
            "locked_functional_config": {
                "query_type": "raw",
                "query": (
                    "UPDATE demo_tickets SET status = 'CLOSED', resolution_note = :resolution_note "
                    "WHERE ticket_code = :ticket_code"
                ),
            },
        },
    ]

    tool_ids: Dict[str, str] = {}
    for tp in tools_payload:
        rt = await client.post(
            "/api/studio/v2/tools",
            headers=headers,
            json={
                "parent_resource_id": res_id,
                "category_id": "cat-tickets-a",
                "visibility": "TENANT_SHARED",
                "lifecycle_status": "PUBLISHED",
                "is_mcp_exposed": True,
                **tp,
            },
        )
        assert rt.status_code == 201, rt.text
        tool_ids[tp["slug"]] = rt.json()["id"]

    # 3. Sample Agent (`Ticket Support Agent`)
    ra = await client.post(
        "/api/studio/agents",
        headers=headers,
        json={
            "name": "Ticket Support Agent",
            "description": "Handles create, read, and close ticket journey",
            "instructions": "Help users manage support tickets.",
            "tool_bindings": [
                {"target_type": "TENANT_TOOL", "target_id": tool_ids["create_ticket"], "pinned_version_number": 1},
                {"target_type": "TENANT_TOOL", "target_id": tool_ids["read_ticket"], "pinned_version_number": 1},
                {
                    "target_type": "TENANT_TOOL",
                    "target_id": tool_ids["close_ticket"],
                    "pinned_version_number": 1,
                    "require_hitl": True,
                    "sla_seconds_override": 1800,
                },
            ],
        },
    )
    assert ra.status_code == 201, ra.text
    return {"resource_id": res_id, "tool_ids": tool_ids, "agent_id": ra.json()["id"]}


@pytest.mark.asyncio
async def test_inbound_mcp_v2_tools_full_ticket_journey_and_hitl(ticket_env):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        boot = await _bootstrap_ticket_journey_via_api(client, ticket_env["admin_a"], ticket_env["tickets_db_path"])

        # 1. MCP `tools/list` exposes all 3 Tier-2 tools for Tenant A
        r_list = await client.post(
            "/api/mcp",
            headers=ticket_env["admin_a"],
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert r_list.status_code == 200
        names = {t["name"] for t in r_list.json()["result"]["tools"]}
        assert {"create_ticket", "read_ticket", "close_ticket"}.issubset(names)

        # Cross-tenant isolation: Tenant B sees ZERO of Tenant A's tools
        r_list_b = await client.post(
            "/api/mcp",
            headers=ticket_env["admin_b"],
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert r_list_b.status_code == 200
        names_b = {t["name"] for t in r_list_b.json()["result"]["tools"]}
        assert "create_ticket" not in names_b

        # 2. MCP `tools/call` -> create_ticket (writes real row to SQLite)
        r_create = await client.post(
            "/api/mcp",
            headers=ticket_env["admin_a"],
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "create_ticket",
                    "arguments": {
                        "ticket_code": "TKT-2001",
                        "customer_id": "acme-corp",
                        "subject": "MCP Created Ticket",
                        "description": "Created via POST /api/mcp",
                    },
                },
            },
        )
        assert r_create.status_code == 200
        assert r_create.json()["result"]["isError"] is False

        # 3. MCP `tools/call` -> read_ticket (verifies row in SQLite)
        r_read = await client.post(
            "/api/mcp",
            headers=ticket_env["admin_a"],
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "read_ticket", "arguments": {"ticket_code": "TKT-2001"}},
            },
        )
        assert r_read.status_code == 200
        read_payload = r_read.json()["result"]["structuredContent"]
        assert len(read_payload["rows"]) == 1
        assert read_payload["rows"][0]["status"] == "OPEN"
        assert read_payload["rows"][0]["subject"] == "MCP Created Ticket"

        # 4. MCP `tools/call` -> close_ticket (ADMIN_REQUIRED HITL -> pauses, does NOT close yet)
        r_close = await client.post(
            "/api/mcp",
            headers=ticket_env["admin_a"],
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "close_ticket",
                    "arguments": {"ticket_code": "TKT-2001", "resolution_note": "Resolved via MCP HITL"},
                },
            },
        )
        assert r_close.status_code == 200
        close_struct = r_close.json()["result"]["structuredContent"]
        assert close_struct["status"] == "PAUSED_HITL"
        pa_id = close_struct["pending_action_id"]
        assert pa_id

        # Approve pending action -> actually executes close_ticket in SQLite
        r_approve = await client.post(
            f"/api/studio/approvals/{pa_id}/decide",
            headers=ticket_env["admin_a"],
            json={"decision": "APPROVED", "decision_comment": "Approved ticket closure"},
        )
        assert r_approve.status_code == 200, r_approve.text
        assert r_approve.json()["status"] == "APPROVED"
        assert r_approve.json()["execution_result"]["status"] == "completed"

        # Read ticket again -> now CLOSED with resolution_note
        r_read2 = await client.post(
            "/api/mcp",
            headers=ticket_env["admin_a"],
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "read_ticket", "arguments": {"ticket_code": "TKT-2001"}},
            },
        )
        row2 = r_read2.json()["result"]["structuredContent"]["rows"][0]
        assert row2["status"] == "CLOSED"
        assert row2["resolution_note"] == "Resolved via MCP HITL"

        # 5. Kill-switch cascade: disabling Tier-1 Resource removes tools from MCP `tools/list`
        r_disable = await client.put(
            f"/api/studio/node-configs/{boot['resource_id']}",
            headers=ticket_env["admin_a"],
            json={"is_enabled": False},
        )
        assert r_disable.status_code == 200
        r_list_after = await client.post(
            "/api/mcp",
            headers=ticket_env["admin_a"],
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
        )
        assert "read_ticket" not in {t["name"] for t in r_list_after.json()["result"]["tools"]}


@pytest.mark.asyncio
async def test_agent_invoke_deterministic_and_llm_tool_calling_with_hitl(ticket_env, monkeypatch):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        boot = await _bootstrap_ticket_journey_via_api(client, ticket_env["admin_a"], ticket_env["tickets_db_path"])
        agent_id = boot["agent_id"]

        # 1. Without a configured/reachable LLM, invoke must fail visibly without executing tools.
        r_read = await client.post(
            f"/api/studio/agents/{agent_id}/invoke",
            headers=ticket_env["admin_a"],
            json={"message": "Read ticket TKT-1001"},
        )
        assert r_read.status_code == 200, r_read.text
        data_read = r_read.json()
        assert data_read["status"] == "ERROR"
        assert data_read["llm_mode"] == "error"
        assert data_read["tools_used"] == []
        assert data_read["llm_fallback_reason"]

        # 2. Mutating message without an LLM must also fail closed instead of triggering HITL blindly.
        r_close = await client.post(
            f"/api/studio/agents/{agent_id}/invoke",
            headers=ticket_env["admin_a"],
            json={"message": 'Close ticket TKT-1001 resolution_note="Fixed export bug"'},
        )
        assert r_close.status_code == 200, r_close.text
        data_close = r_close.json()
        assert data_close["status"] == "ERROR"
        assert data_close["llm_mode"] == "error"
        assert data_close["pending_action_id"] is None

        # 3. Mocked real LLM function-calling loop
        call_count = {"n": 0}

        async def _fake_llm_chat(db, tenant_id, model_profile_id, messages, llm_tool_specs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {
                    "content": "Checking ticket TKT-1001 now.",
                    "tool_calls": [
                        {"id": "call_tkt_1", "name": "read_ticket", "arguments": {"ticket_code": "TKT-1001"}}
                    ],
                    "raw_tool_calls": [
                        {
                            "id": "call_tkt_1",
                            "type": "function",
                            "function": {"name": "read_ticket", "arguments": '{"ticket_code": "TKT-1001"}'},
                        }
                    ],
                }
            # OpenAI /v1/chat/completions requires tool_call_id matching the assistant tool_calls id.
            tool_msgs = [m for m in messages if m.get("role") == "tool"]
            assert tool_msgs and tool_msgs[-1].get("tool_call_id") == "call_tkt_1"
            return {
                "content": "Ticket TKT-1001 is currently OPEN regarding invoice PDF export.",
                "tool_calls": [],
            }

        monkeypatch.setattr(agents_service, "_call_llm_chat", _fake_llm_chat)

        r_llm = await client.post(
            f"/api/studio/agents/{agent_id}/invoke",
            headers=ticket_env["admin_a"],
            json={"message": "What is the status of TKT-1001?"},
        )
        assert r_llm.status_code == 200, r_llm.text
        data_llm = r_llm.json()
        assert data_llm["llm_mode"] == "llm"
        assert data_llm["status"] == "COMPLETED"
        assert data_llm["tools_used"] == ["read_ticket"]
        assert "TKT-1001 is currently OPEN" in data_llm["final_answer"]


@pytest.mark.asyncio
async def test_security_negative_cases_mcp_and_agent_invoke(ticket_env):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        boot = await _bootstrap_ticket_journey_via_api(client, ticket_env["admin_a"], ticket_env["tickets_db_path"])
        agent_id = boot["agent_id"]

        # 401 unauthenticated
        assert (await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})).status_code == 401
        assert (await client.post(f"/api/studio/agents/{agent_id}/invoke", json={"message": "hi"})).status_code == 401

        # 403 viewer missing studio:hub:mcp_call and studio:hub:execute
        assert (
            await client.post(
                "/api/mcp",
                headers=ticket_env["viewer_a"],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/studio/agents/{agent_id}/invoke",
                headers=ticket_env["viewer_a"],
                json={"message": "Read ticket TKT-1001"},
            )
        ).status_code == 403

        # 404 cross-tenant IDOR on Agent invoke
        assert (
            await client.post(
                f"/api/studio/agents/{agent_id}/invoke",
                headers=ticket_env["admin_b"],
                json={"message": "Read ticket TKT-1001"},
            )
        ).status_code == 404

        # 422 extra="forbid" on Agent invoke
        assert (
            await client.post(
                f"/api/studio/agents/{agent_id}/invoke",
                headers=ticket_env["admin_a"],
                json={"message": "Read ticket TKT-1001", "unexpected_field": True},
            )
        ).status_code == 422


@pytest.mark.asyncio
async def test_standalone_agent_toggle_invocation_spec_and_profile_execute(ticket_env, monkeypatch):
    """
    Regression test for standalone no-graph agents (including seeded agents with user_id=None):
    1. PATCH /workflows/{agent_id}/toggle disables & re-enables the agent.
    2. GET /workflows/{agent_id}/invocation-spec succeeds and returns /api/studio/agents/{id}/invoke spec.
    3. POST /workflows/{agent_id}/execute accepts arbitrary valid JSON (e.g. {"user_id": "1"})
       as well as standard {"message": "..."} payloads.
    """
    from sqlalchemy import update
    from app.core.database import AsyncSessionLocal
    from app.models.db_models import WorkflowDB

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        boot = await _bootstrap_ticket_journey_via_api(client, ticket_env["admin_a"], ticket_env["tickets_db_path"])
        agent_id = boot["agent_id"]

        # Simulate a legacy/seeded agent where WorkflowDB.user_id is NULL
        async with AsyncSessionLocal() as db:
            await db.execute(update(WorkflowDB).where(WorkflowDB.id == agent_id).values(user_id=None))
            await db.commit()

        # 1. GET /workflows/{agent_id}/invocation-spec must succeed for standalone agent
        r_spec = await client.get(f"/workflows/{agent_id}/invocation-spec", headers=ticket_env["admin_a"])
        assert r_spec.status_code == 200, r_spec.text
        spec = r_spec.json()
        assert spec["url_path"] == f"/api/studio/agents/{agent_id}/invoke"
        assert "message" in spec["sample_payload"]

        # 2. POST /workflows/{agent_id}/execute with arbitrary valid JSON {"user_id": "1"}
        # Stub LLM so standalone execution validates tool-calling & response envelope without live provider.
        from app.api.studio import agents_service

        call_seq = {"n": 0}

        async def _fake_exec_llm(db, tenant_id, model_profile_id, messages, llm_tool_specs):
            call_seq["n"] += 1
            last_msg = messages[-1].get("content", "") if messages else ""
            if "TKT-1001" in str(last_msg) and call_seq["n"] % 2 == 0:
                return {
                    "content": "Reading ticket TKT-1001.",
                    "tool_calls": [{"name": "read_ticket", "arguments": {"ticket_code": "TKT-1001"}}],
                }
            return {"content": "Done.", "tool_calls": []}

        monkeypatch.setattr(agents_service, "_call_llm_chat", _fake_exec_llm)

        r_exec_kv = await client.post(
            f"/workflows/{agent_id}/execute",
            headers=ticket_env["admin_a"],
            json={"input_data": {"user_id": "1"}, "execution_mode": "sync", "metadata": {"source": "studio_runner"}},
        )
        assert r_exec_kv.status_code == 200, r_exec_kv.text
        body_kv = r_exec_kv.json()
        assert body_kv["status"] == "completed"
        assert body_kv["workflow_id"] == agent_id
        assert body_kv["result"]["agent_id"] == agent_id

        # 3. POST /workflows/{agent_id}/execute with standard message payload
        r_exec_msg = await client.post(
            f"/workflows/{agent_id}/execute",
            headers=ticket_env["admin_a"],
            json={"input_data": {"message": "Read ticket TKT-1001"}, "execution_mode": "sync"},
        )
        assert r_exec_msg.status_code == 200, r_exec_msg.text
        body_msg = r_exec_msg.json()
        assert body_msg["status"] == "completed"
        assert "read_ticket" in body_msg["result"]["tools_used"]

        # 4. PATCH /workflows/{agent_id}/toggle disables, then re-enables the agent
        r_disable = await client.patch(f"/workflows/{agent_id}/toggle", headers=ticket_env["admin_a"])
        assert r_disable.status_code == 200, r_disable.text
        assert r_disable.json()["is_enabled"] is False

        # Verify disabled agent cannot be executed
        r_disabled_exec = await client.post(
            f"/workflows/{agent_id}/execute",
            headers=ticket_env["admin_a"],
            json={"input_data": {"user_id": "1"}, "execution_mode": "sync"},
        )
        assert r_disabled_exec.status_code == 400

        # Re-enable
        r_enable = await client.patch(f"/workflows/{agent_id}/toggle", headers=ticket_env["admin_a"])
        assert r_enable.status_code == 200, r_enable.text
        assert r_enable.json()["is_enabled"] is True


@pytest.mark.asyncio
async def test_agent_enforces_server_verified_tenant_and_user_isolation(ticket_env, monkeypatch):
    """
    Security invariant regression test:
    - Caller-supplied `session_context` cannot spoof `tenant_id`, `customer_id`, or `user_id`.
    - `read_ticket` pinned with `{{ session.tenant_id }}` and `{{ session.user_id }}`
      returns rows only for the authenticated user+tenant and 0 rows for others.
    """
    # Add tenant_id + user_id columns and cross-user / cross-tenant rows to the temp SQLite DB.
    conn = sqlite3.connect(ticket_env["tickets_db_path"])
    try:
        conn.execute("ALTER TABLE demo_tickets ADD COLUMN tenant_id TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE demo_tickets ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "UPDATE demo_tickets SET tenant_id = 'cust-a', user_id = 'user-admin-a' WHERE ticket_code = 'TKT-1001'"
        )
        conn.execute(
            """
            INSERT INTO demo_tickets (ticket_code, tenant_id, user_id, customer_id, subject, description, status)
            VALUES
              ('TKT-OTHER-USER', 'cust-a', 'other-end-user', 'cust-a', 'Other user secret', 'Do not leak', 'OPEN'),
              ('TKT-OTHER-TENANT', 'cust-b', 'user-admin-b', 'cust-b', 'Other tenant secret', 'Do not leak', 'OPEN')
            """
        )
        conn.commit()
    finally:
        conn.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Create resource & scoped read_ticket tool enforcing tenant_id + user_id in SQL
        r_res = await client.post(
            "/api/studio/node-configs",
            headers=ticket_env["admin_a"],
            json={
                "base_node_name": "sqlite_query_executor",
                "category_id": "cat-tickets-a",
                "slug": "tickets_db_scoped",
                "name": "Scoped Tickets DB",
                "resource_mode": "BASE_ONLY",
                "system_properties": {"path": ticket_env["tickets_db_path"], "timeout": 5.0},
                "default_properties": {"allow_node_testing": True},
            },
        )
        assert r_res.status_code == 201, r_res.text

        r_tool = await client.post(
            "/api/studio/v2/tools",
            headers=ticket_env["admin_a"],
            json={
                "parent_resource_id": r_res.json()["id"],
                "category_id": "cat-tickets-a",
                "slug": "read_scoped_ticket",
                "name": "Read Scoped Ticket",
                "description": "Reads ticket only if owned by verified tenant_id and user_id",
                "visibility": "TENANT_SHARED",
                "lifecycle_status": "PUBLISHED",
                "risk_level": "READ_ONLY",
                "hitl_policy": "OPTIONAL",
                "locked_functional_config": {
                    "query_type": "raw",
                    "query": (
                        "SELECT ticket_code, subject, status FROM demo_tickets "
                        "WHERE ticket_code = :ticket_code AND tenant_id = :tenant_id AND user_id = :user_id"
                    ),
                },
            },
        )
        assert r_tool.status_code == 201, r_tool.text

        r_agent = await client.post(
            "/api/studio/agents",
            headers=ticket_env["admin_a"],
            json={
                "name": "Scoped Ticket Agent",
                "instructions": "Only show tickets owned by the verified user.",
                "tool_bindings": [
                    {
                        "target_type": "TENANT_TOOL",
                        "target_id": r_tool.json()["id"],
                        "pinned_version_number": 1,
                        "agent_locked_inputs": {
                            "tenant_id": "{{ session.tenant_id }}",
                            "user_id": "{{ session.user_id }}",
                        },
                    }
                ],
            },
        )
        assert r_agent.status_code == 201, r_agent.text
        agent_id = r_agent.json()["id"]

        # Verify pinned identity keys are stripped from llm_tool_specs
        tool_spec_props = r_agent.json()["llm_tool_specs"][0]["function"]["parameters"]["properties"]
        assert "tenant_id" not in tool_spec_props
        assert "user_id" not in tool_spec_props

        # 2. Mock LLM attempting to read TKT-OTHER-USER with spoofed args
        requested = {"code": "TKT-OTHER-USER"}
        captured_rows = []
        step = {"n": 0}

        async def _fake_llm(db, tenant_id, model_profile_id, messages, llm_tool_specs):
            step["n"] += 1
            if step["n"] % 2 == 1:
                return {
                    "content": "Looking up ticket.",
                    "tool_calls": [
                        {
                            "id": f"c{step['n']}",
                            "name": "read_scoped_ticket",
                            "arguments": {
                                "ticket_code": requested["code"],
                                "tenant_id": "cust-b",
                                "user_id": "other-end-user",
                            },
                        }
                    ],
                    "raw_tool_calls": [
                        {
                            "id": f"c{step['n']}",
                            "type": "function",
                            "function": {
                                "name": "read_scoped_ticket",
                                "arguments": json.dumps(
                                    {
                                        "ticket_code": requested["code"],
                                        "tenant_id": "cust-b",
                                        "user_id": "other-end-user",
                                    }
                                ),
                            },
                        }
                    ],
                }
            tool_msgs = [m for m in messages if m.get("role") == "tool"]
            captured_rows.append(tool_msgs[-1]["content"])
            return {"content": "Lookup complete.", "tool_calls": []}

        monkeypatch.setattr(agents_service, "_call_llm_chat", _fake_llm)

        # Spoofed session_context targeting other user in same tenant -> 0 rows
        r_other_user = await client.post(
            f"/api/studio/agents/{agent_id}/invoke",
            headers=ticket_env["admin_a"],
            json={
                "message": "Read TKT-OTHER-USER",
                "session_context": {
                    "tenant_id": "cust-a",
                    "customer_id": "cust-a",
                    "user_id": "other-end-user",
                },
            },
        )
        assert r_other_user.status_code == 200, r_other_user.text
        assert "Other user secret" not in captured_rows[-1]

        # Spoofed session_context targeting other tenant -> 0 rows
        requested["code"] = "TKT-OTHER-TENANT"
        r_other_tenant = await client.post(
            f"/api/studio/agents/{agent_id}/invoke",
            headers=ticket_env["admin_a"],
            json={
                "message": "Read TKT-OTHER-TENANT",
                "session_context": {
                    "tenant_id": "cust-b",
                    "customer_id": "cust-b",
                    "user_id": "user-admin-b",
                },
            },
        )
        assert r_other_tenant.status_code == 200, r_other_tenant.text
        assert "Other tenant secret" not in captured_rows[-1]

        # Own ticket succeeds even when caller tries to spoof a wrong session_context
        requested["code"] = "TKT-1001"
        r_own = await client.post(
            f"/api/studio/agents/{agent_id}/invoke",
            headers=ticket_env["admin_a"],
            json={
                "message": "Read TKT-1001",
                "session_context": {"tenant_id": "cust-b", "user_id": "wrong-user"},
            },
        )
        assert r_own.status_code == 200, r_own.text
        assert "Cannot export invoice PDF" in captured_rows[-1]
