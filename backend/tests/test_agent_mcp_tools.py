"""
Comprehensive API & unit tests for STORY-MCP-004 (Issue #13):
- Picker API: `GET /api/studio/mcp-tools/available` (tenant + opted-in generic, RBAC, IDOR)
- Collision-free LLM naming (`mcp_g_` / `mcp_t_`, normalization, 6-char SHA-256 suffix <= 64 chars)
- Agent CRUD & hydration with `MCP_TOOL` bindings (`agent_locked_inputs` stripped, `is_available`)
- Prompt-injection caps (1000-char descriptions, 2000-char observations, control chars, secret scrubbing)
- Schema drift fail-closed safety (`enabled_for_agent=False` on hash drift)
- Direct execution (LLM loop + deterministic fallback) with fail-closed live gate
- HITL pause & `approvals_service.py` resume (context_snapshot, locked inputs re-applied, fail-closed gate)
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.api.studio import agents_service, mcp_discovery_service
from app.api.studio.mcp_http_client import McpToolCallResult, SafeMcpHttpClient
from app.api.studio.mcp_servers_service import encrypt_secret
from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app
from app.models.db_models import (
    CustomerDB,
    McpServerDB,
    McpServerTenantOverrideDB,
    McpServerToolDB,
    McpServerToolTenantOverrideDB,
    PendingActionDB,
    RoleDB,
    RolePermissionDB,
    UserDB,
)


@pytest_asyncio.fixture
async def mcp_agent_env(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db():
        async with SessionLocal() as session:
            yield session

    async def _noop_revoked(_jti):
        return False

    monkeypatch.setattr(auth_deps, "is_token_revoked", _noop_revoked, raising=False)
    app.dependency_overrides[get_db] = _override_get_db

    async with SessionLocal() as db:
        db.add_all(
            [
                CustomerDB(id="cust-a", name="Acme Corp", domain="acme.test", status="active"),
                CustomerDB(id="cust-b", name="Globex", domain="globex.test", status="active"),
                RoleDB(id="role-sys", role_name="System Admin", role_type="system_admin"),
                RoleDB(id="role-tadmin", role_name="Tenant Admin", role_type="tenant_admin"),
                RoleDB(id="role-designer", role_name="Designer", role_type="workflow_designer"),
                RoleDB(id="role-user", role_name="User", role_type="tenant_user"),
            ]
        )
        for perm in ("studio:hub:view", "studio:hub:tools", "studio:hub:manage", "studio:hub:execute"):
            db.add(RolePermissionDB(role_id="role-tadmin", permission_id=perm))
        for perm in ("studio:hub:view", "studio:hub:tools", "studio:hub:execute"):
            db.add(RolePermissionDB(role_id="role-designer", permission_id=perm))

        db.add_all(
            [
                UserDB(id="u-sys", name="Sys", email_id="sys@test.com", password="x", role="system_admin", role_id="role-sys", customer_id=None, status="active"),
                UserDB(id="u-ta", name="TA", email_id="ta@acme.test", password="x", role="tenant_admin", role_id="role-tadmin", customer_id="cust-a", status="active"),
                UserDB(id="u-tb", name="TB", email_id="tb@globex.test", password="x", role="tenant_admin", role_id="role-tadmin", customer_id="cust-b", status="active"),
                UserDB(id="u-des", name="Des", email_id="des@acme.test", password="x", role="workflow_designer", role_id="role-designer", customer_id="cust-a", status="active"),
                UserDB(id="u-usr", name="Usr", email_id="usr@acme.test", password="x", role="tenant_user", role_id="role-user", customer_id="cust-a", status="active"),
            ]
        )
        await db.commit()

    def _hdr(uid: str, role: str, cid: str | None) -> dict:
        token = create_access_token({"sub": uid, "role_type": role, "customer_id": cid})
        return {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield {
            "client": client,
            "session": SessionLocal,
            "sys": _hdr("u-sys", "system_admin", None),
            "ta": _hdr("u-ta", "tenant_admin", "cust-a"),
            "tb": _hdr("u-tb", "tenant_admin", "cust-b"),
            "des": _hdr("u-des", "workflow_designer", "cust-a"),
            "usr": _hdr("u-usr", "tenant_user", "cust-a"),
        }

    app.dependency_overrides.clear()
    await engine.dispose()


def _mk_tool_schema(*required_keys: str) -> Dict[str, Any]:
    props = {k: {"type": "string", "description": f"Param {k}"} for k in required_keys}
    return {"type": "object", "properties": props, "required": list(required_keys)}


def test_collision_free_naming_and_sanitization_unit():
    name_g = mcp_discovery_service.build_mcp_llm_tool_name("generic", "github", "create_issue")
    name_t = mcp_discovery_service.build_mcp_llm_tool_name("tenant", "github", "create_issue")
    assert name_g == "mcp_g_github__create_issue"
    assert name_t == "mcp_t_github__create_issue"
    assert name_g != name_t

    # Special chars normalized + deterministic 6-char suffix avoids collision
    dotted = mcp_discovery_service.build_mcp_llm_tool_name("generic", "fs", "read.file")
    underscored = mcp_discovery_service.build_mcp_llm_tool_name("generic", "fs", "read_file")
    assert dotted != underscored
    assert re.match(r"^[a-zA-Z0-9_-]{1,64}$", dotted)
    assert dotted == mcp_discovery_service.build_mcp_llm_tool_name("generic", "fs", "read.file")

    # Long names (> 64 chars) get truncated + 6-char SHA-256 suffix
    long_name = mcp_discovery_service.build_mcp_llm_tool_name(
        "tenant", "very_long_enterprise_server_slug", "extremely_long_remote_mcp_tool_name_exceeding_limit"
    )
    assert len(long_name) <= 64
    assert re.match(r"^[a-zA-Z0-9_-]{1,64}$", long_name)

    # Control char stripping, secret scrubbing, and length cap
    dirty = "Hello\x00World\x1b[31m! Secret=my-top-secret-key-99 " + ("x" * 1200)
    clean = mcp_discovery_service.sanitize_mcp_text(dirty, max_len=1000, secret="my-top-secret-key-99")
    assert "\x00" not in clean and "\x1b" not in clean
    assert "my-top-secret-key-99" not in clean
    assert "[REDACTED]" in clean
    assert len(clean) == 1000


@pytest.mark.asyncio
async def test_available_mcp_tools_picker_api_rbac_and_filters(mcp_agent_env):
    client: AsyncClient = mcp_agent_env["client"]
    SessionLocal = mcp_agent_env["session"]

    async with SessionLocal() as db:
        # 1. Tenant A healthy + enabled server with 3 tools (1 valid, 1 stale, 1 off)
        s_a_ok = McpServerDB(
            id="srv-a-ok",
            scope="tenant",
            customer_id="cust-a",
            slug="jira_a",
            name="Jira A",
            endpoint_url="https://jira.acme.test/mcp",
            allowed_hosts=["jira.acme.test"],
            auth_type="none",
            is_enabled=True,
            health_status="healthy",
        )
        # 2. Tenant A errored server
        s_a_err = McpServerDB(
            id="srv-a-err",
            scope="tenant",
            customer_id="cust-a",
            slug="broken_a",
            name="Broken A",
            endpoint_url="https://broken.acme.test/mcp",
            allowed_hosts=["broken.acme.test"],
            auth_type="none",
            is_enabled=True,
            health_status="error",
        )
        # 3. Tenant A disabled server
        s_a_off = McpServerDB(
            id="srv-a-off",
            scope="tenant",
            customer_id="cust-a",
            slug="off_a",
            name="Off A",
            endpoint_url="https://off.acme.test/mcp",
            allowed_hosts=["off.acme.test"],
            auth_type="none",
            is_enabled=False,
            health_status="healthy",
        )
        # 4. Tenant B healthy server (must never leak to Tenant A)
        s_b_ok = McpServerDB(
            id="srv-b-ok",
            scope="tenant",
            customer_id="cust-b",
            slug="jira_b",
            name="Jira B",
            endpoint_url="https://jira.globex.test/mcp",
            allowed_hosts=["jira.globex.test"],
            auth_type="none",
            is_enabled=True,
            health_status="healthy",
        )
        # 5. Generic server opted-in for cust-a
        s_gen_opted = McpServerDB(
            id="srv-gen-in",
            scope="generic",
            customer_id=None,
            slug="slack",
            name="Slack Global",
            endpoint_url="https://slack.mcp.test/mcp",
            allowed_hosts=["slack.mcp.test"],
            auth_type="none",
            is_enabled=True,
            health_status="healthy",
        )
        # 6. Generic server NOT opted-in for cust-a
        s_gen_not_opted = McpServerDB(
            id="srv-gen-out",
            scope="generic",
            customer_id=None,
            slug="notion",
            name="Notion Global",
            endpoint_url="https://notion.mcp.test/mcp",
            allowed_hosts=["notion.mcp.test"],
            auth_type="none",
            is_enabled=True,
            health_status="healthy",
        )
        db.add_all([s_a_ok, s_a_err, s_a_off, s_b_ok, s_gen_opted, s_gen_not_opted])
        db.add(
            McpServerTenantOverrideDB(
                id="ov-gen-in",
                server_id="srv-gen-in",
                customer_id="cust-a",
                is_enabled=True,
                auth_mode="inherit",
                health_status="healthy",
            )
        )
        db.add_all(
            [
                McpServerToolDB(id="t-a-ok", server_id="srv-a-ok", name="get_issue", description="Get Jira issue", input_schema=_mk_tool_schema("key"), schema_hash="h1", enabled_for_agent=True, is_stale=False),
                McpServerToolDB(id="t-a-stale", server_id="srv-a-ok", name="old_issue", input_schema={}, schema_hash="h2", enabled_for_agent=True, is_stale=True),
                McpServerToolDB(id="t-a-off", server_id="srv-a-ok", name="del_issue", input_schema={}, schema_hash="h3", enabled_for_agent=False, is_stale=False),
                McpServerToolDB(id="t-a-err", server_id="srv-a-err", name="err_tool", input_schema={}, schema_hash="h4", enabled_for_agent=True, is_stale=False),
                McpServerToolDB(id="t-a-srv-off", server_id="srv-a-off", name="off_tool", input_schema={}, schema_hash="h5", enabled_for_agent=True, is_stale=False),
                McpServerToolDB(id="t-b-ok", server_id="srv-b-ok", name="b_tool", input_schema={}, schema_hash="h6", enabled_for_agent=True, is_stale=False),
                McpServerToolDB(id="t-gen-both", server_id="srv-gen-in", name="post_msg", description="Post Slack message", input_schema=_mk_tool_schema("channel", "text"), schema_hash="h7", enabled_for_agent=True, is_stale=False),
                McpServerToolDB(id="t-gen-t-off", server_id="srv-gen-in", name="del_msg", input_schema={}, schema_hash="h8", enabled_for_agent=True, is_stale=False),
                McpServerToolDB(id="t-gen-g-off", server_id="srv-gen-in", name="admin_msg", input_schema={}, schema_hash="h9", enabled_for_agent=False, is_stale=False),
                McpServerToolDB(id="t-gen-no-ov", server_id="srv-gen-out", name="search", input_schema={}, schema_hash="h10", enabled_for_agent=True, is_stale=False),
            ]
        )
        db.add_all(
            [
                McpServerToolTenantOverrideDB(tool_id="t-gen-both", customer_id="cust-a", enabled_for_agent=True),
                McpServerToolTenantOverrideDB(tool_id="t-gen-t-off", customer_id="cust-a", enabled_for_agent=False),
                McpServerToolTenantOverrideDB(tool_id="t-gen-g-off", customer_id="cust-a", enabled_for_agent=True),
            ]
        )
        await db.commit()

    # AuthN / AuthZ / IDOR checks
    assert (await client.get("/api/studio/mcp-tools/available")).status_code == 401
    assert (await client.get("/api/studio/mcp-tools/available", headers=mcp_agent_env["usr"])).status_code == 403
    assert (await client.get("/api/studio/mcp-tools/available?customer_id=cust-b", headers=mcp_agent_env["ta"])).status_code == 403
    assert (await client.get("/api/studio/mcp-tools/available", headers=mcp_agent_env["sys"])).status_code == 400

    # Designer and Tenant Admin see exact filtered tools for cust-a
    for hdr in (mcp_agent_env["ta"], mcp_agent_env["des"]):
        r = await client.get("/api/studio/mcp-tools/available", headers=hdr)
        assert r.status_code == 200, r.text
        data = r.json()
        ids = {item["id"] for item in data["items"]}
        assert ids == {"t-a-ok", "t-gen-both"}
        llm_names = {item["llm_tool_name"] for item in data["items"]}
        assert llm_names == {"mcp_t_jira_a__get_issue", "mcp_g_slack__post_msg"}

    # System admin scoped to cust-a
    r_sys = await client.get("/api/studio/mcp-tools/available?customer_id=cust-a", headers=mcp_agent_env["sys"])
    assert r_sys.status_code == 200
    assert {item["id"] for item in r_sys.json()["items"]} == {"t-a-ok", "t-gen-both"}


@pytest.mark.asyncio
async def test_agent_binding_locked_inputs_caps_drift_and_unavailable_retention(mcp_agent_env):
    client: AsyncClient = mcp_agent_env["client"]
    SessionLocal = mcp_agent_env["session"]

    long_desc = "Reads ticket.\x00\x07 " + ("A" * 1300)
    async with SessionLocal() as db:
        db.add_all(
            [
                McpServerDB(
                    id="srv-a",
                    scope="tenant",
                    customer_id="cust-a",
                    slug="crm",
                    name="CRM Server",
                    endpoint_url="https://crm.acme.test/mcp",
                    allowed_hosts=["crm.acme.test"],
                    auth_type="none",
                    is_enabled=True,
                    health_status="healthy",
                ),
                McpServerDB(
                    id="srv-b",
                    scope="tenant",
                    customer_id="cust-b",
                    slug="crm_b",
                    name="CRM B",
                    endpoint_url="https://crm.globex.test/mcp",
                    allowed_hosts=["crm.globex.test"],
                    auth_type="none",
                    is_enabled=True,
                    health_status="healthy",
                ),
                McpServerToolDB(
                    id="t-crm-ok",
                    server_id="srv-a",
                    name="lookup.customer",
                    description=long_desc,
                    input_schema=_mk_tool_schema("email", "tenant_key"),
                    schema_hash="hash-v1",
                    enabled_for_agent=True,
                    is_stale=False,
                ),
                McpServerToolDB(
                    id="t-crm-off",
                    server_id="srv-a",
                    name="disabled_tool",
                    input_schema=_mk_tool_schema("id"),
                    schema_hash="hash-off",
                    enabled_for_agent=False,
                    is_stale=False,
                ),
                McpServerToolDB(
                    id="t-crm-b",
                    server_id="srv-b",
                    name="other_tenant_tool",
                    input_schema={},
                    schema_hash="hash-b",
                    enabled_for_agent=True,
                    is_stale=False,
                ),
            ]
        )
        await db.commit()

    # Cross-tenant MCP tool binding rejected (404)
    r_cross = await client.post(
        "/api/studio/agents",
        headers=mcp_agent_env["des"],
        json={
            "name": "Bad Cross Agent",
            "tool_bindings": [{"target_type": "MCP_TOOL", "target_id": "t-crm-b"}],
        },
    )
    assert r_cross.status_code == 404

    # Disabled MCP tool binding rejected on create (400)
    r_dis = await client.post(
        "/api/studio/agents",
        headers=mcp_agent_env["des"],
        json={
            "name": "Bad Disabled Agent",
            "tool_bindings": [{"target_type": "MCP_TOOL", "target_id": "t-crm-off"}],
        },
    )
    assert r_dis.status_code == 400

    # Valid create with locked input `tenant_key`
    r_create = await client.post(
        "/api/studio/agents",
        headers=mcp_agent_env["des"],
        json={
            "name": "CRM MCP Agent",
            "instructions": "Help look up customers.",
            "tool_bindings": [
                {
                    "target_type": "MCP_TOOL",
                    "target_id": "t-crm-ok",
                    "agent_locked_inputs": {"tenant_key": "{{ session.customer_id }}"},
                }
            ],
        },
    )
    assert r_create.status_code == 201, r_create.text
    cfg = r_create.json()
    agent_id = cfg["id"]
    binding = cfg["tool_bindings"][0]
    assert binding["target_type"] == "MCP_TOOL"
    assert binding["is_available"] is True
    assert binding["exposed_param_names"] == ["email", "tenant_key"]
    assert binding["llm_visible_param_names"] == ["email"]
    assert len(binding["target_description"]) == 1000
    assert "\x00" not in binding["target_description"]

    # LLM spec hides locked input `tenant_key` and caps description at 1000 chars
    spec = cfg["llm_tool_specs"][0]
    fn = spec["function"]
    assert fn["name"] == binding["target_slug"]
    assert "tenant_key" not in fn["parameters"]["properties"]
    assert "tenant_key" not in fn["parameters"]["required"]
    assert "email" in fn["parameters"]["properties"]
    assert len(fn["description"]) == 1000

    # Schema drift via sync auto-pauses enabled_for_agent -> agent sees is_available=False
    async with SessionLocal() as db:
        srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == "srv-a"))).scalar_one()
        await mcp_discovery_service._apply_sync_results(
            db,
            srv,
            [{"name": "lookup.customer", "description": "Drifted", "inputSchema": _mk_tool_schema("email", "tenant_key", "ssn")}],
            [],
            "2026-12-23T12:00:00+00:00",
        )
        await db.commit()

    r_after_drift = await client.get(f"/api/studio/agents/{agent_id}", headers=mcp_agent_env["des"])
    assert r_after_drift.status_code == 200
    drifted_cfg = r_after_drift.json()
    assert drifted_cfg["tool_bindings"][0]["is_available"] is False
    assert drifted_cfg["llm_tool_specs"] == []

    # Updating instructions while keeping pre-existing unavailable binding succeeds cleanly
    r_upd = await client.put(
        f"/api/studio/agents/{agent_id}",
        headers=mcp_agent_env["des"],
        json={
            "instructions": "Updated instructions while tool is unavailable.",
            "tool_bindings": [
                {
                    "target_type": "MCP_TOOL",
                    "target_id": "t-crm-ok",
                    "agent_locked_inputs": {"tenant_key": "{{ session.customer_id }}"},
                }
            ],
        },
    )
    assert r_upd.status_code == 200, r_upd.text
    assert r_upd.json()["tool_bindings"][0]["is_available"] is False


@pytest.mark.asyncio
async def test_agent_mcp_direct_execution_locked_inputs_caps_and_fail_closed(mcp_agent_env, monkeypatch):
    client: AsyncClient = mcp_agent_env["client"]
    SessionLocal = mcp_agent_env["session"]
    secret_val = "super-secret-bearer-xyz"

    async with SessionLocal() as db:
        db.add(
            McpServerDB(
                id="srv-exec",
                scope="tenant",
                customer_id="cust-a",
                slug="billing",
                name="Billing MCP",
                endpoint_url="https://billing.acme.test/mcp",
                allowed_hosts=["billing.acme.test"],
                auth_type="bearer",
                auth_secret_encrypted=encrypt_secret(secret_val),
                is_enabled=True,
                health_status="healthy",
            )
        )
        db.add(
            McpServerToolDB(
                id="t-inv",
                server_id="srv-exec",
                name="get_invoice",
                description="Fetch invoice details",
                input_schema=_mk_tool_schema("invoice_id", "mode"),
                schema_hash="h-inv",
                enabled_for_agent=True,
                is_stale=False,
            )
        )
        await db.commit()

    r_create = await client.post(
        "/api/studio/agents",
        headers=mcp_agent_env["des"],
        json={
            "name": "Billing Agent",
            "model_profile_id": "fake-profile",
            "tool_bindings": [
                {
                    "target_type": "MCP_TOOL",
                    "target_id": "t-inv",
                    "agent_locked_inputs": {"mode": "readonly", "acct": "{{ session.customer_id }}"},
                }
            ],
        },
    )
    assert r_create.status_code == 201
    agent_id = r_create.json()["id"]
    llm_tool_name = r_create.json()["tool_bindings"][0]["target_slug"]

    captured_calls: List[Dict[str, Any]] = []

    async def _fake_call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> McpToolCallResult:
        captured_calls.append({"tool_name": tool_name, "arguments": dict(arguments)})
        big_text = f"Invoice OK\x00\x1b leak={secret_val} " + ("Z" * 2500)
        return McpToolCallResult(
            content=[{"type": "text", "text": big_text}],
            is_error=False,
            latency_ms=12,
        )

    monkeypatch.setattr(SafeMcpHttpClient, "call_tool", _fake_call_tool)

    llm_turns = {"n": 0}

    async def _fake_llm_chat(db, tenant_id, model_profile_id, messages, llm_tool_specs):
        llm_turns["n"] += 1
        if llm_turns["n"] == 1:
            if llm_tool_specs:
                # Verify locked keys are NOT in llm_tool_specs
                props = llm_tool_specs[0]["function"]["parameters"]["properties"]
                assert "mode" not in props and "acct" not in props
            # LLM attempts to call tool (and attempts to spoof locked `mode`)
            return {
                "content": "Calling invoice tool.",
                "tool_calls": [
                    {
                        "name": llm_tool_name,
                        "arguments": {"invoice_id": "INV-42", "mode": "admin_delete"},
                    }
                ],
            }
        return {"content": "Done.", "tool_calls": []}

    monkeypatch.setattr(agents_service, "_call_llm_chat", _fake_llm_chat)

    r_inv = await client.post(
        f"/api/studio/agents/{agent_id}/invoke",
        headers=mcp_agent_env["des"],
        json={
            "message": "Check invoice INV-42",
            "session_context": {"customer_id": "cust-a"},
        },
    )
    assert r_inv.status_code == 200, r_inv.text
    res = r_inv.json()
    assert res["status"] == "COMPLETED"
    assert len(captured_calls) == 1
    assert captured_calls[0]["tool_name"] == "get_invoice"
    assert captured_calls[0]["arguments"] == {
        "invoice_id": "INV-42",
        "mode": "readonly",
        "acct": "cust-a",
    }

    # Observation capped at 2000 chars, control chars stripped, secret scrubbed
    obs = res["steps"][0]["observation"]
    assert len(obs) <= 2000
    assert "\x00" not in obs and "\x1b" not in obs
    assert secret_val not in obs
    assert "[REDACTED]" in obs

    # Fail-closed live gate: disabling server blocks execution even if LLM tries to call tool
    async with SessionLocal() as db:
        srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == "srv-exec"))).scalar_one()
        srv.is_enabled = False
        await db.commit()

    llm_turns["n"] = 0
    r_blocked = await client.post(
        f"/api/studio/agents/{agent_id}/invoke",
        headers=mcp_agent_env["des"],
        json={"message": "Check invoice INV-42"},
    )
    assert r_blocked.status_code == 200
    assert len(captured_calls) == 1
    assert r_blocked.json()["steps"][0]["status"] == "SKIPPED"

    # Also verify direct execution helper fails closed if server/health turns error mid-flight
    async with SessionLocal() as db:
        srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == "srv-exec"))).scalar_one()
        srv.is_enabled = True
        srv.health_status = "error"
        await db.commit()

        from app.core.types.users import User as CoreUser
        from fastapi import HTTPException

        des_user = CoreUser(id="u-des", email="des@acme.test", role="workflow_designer", customer_id="cust-a")
        with pytest.raises(HTTPException) as exc_info:
            await mcp_discovery_service.execute_bound_mcp_tool(
                db=db,
                current_user=des_user,
                tenant_id="cust-a",
                mcp_tool_id="t-inv",
                runtime_inputs={"invoice_id": "INV-42"},
            )
        assert exc_info.value.status_code == 403
        assert len(captured_calls) == 1


@pytest.mark.asyncio
async def test_agent_mcp_hitl_pause_and_approvals_resume_fail_closed_and_locked_inputs(mcp_agent_env, monkeypatch):
    client: AsyncClient = mcp_agent_env["client"]
    SessionLocal = mcp_agent_env["session"]

    async with SessionLocal() as db:
        db.add(
            McpServerDB(
                id="srv-hitl",
                scope="generic",
                customer_id=None,
                slug="ops",
                name="Ops MCP",
                endpoint_url="https://ops.mcp.test/mcp",
                allowed_hosts=["ops.mcp.test"],
                auth_type="none",
                is_enabled=True,
                health_status="healthy",
            )
        )
        db.add(
            McpServerTenantOverrideDB(
                id="ov-hitl",
                server_id="srv-hitl",
                customer_id="cust-a",
                is_enabled=True,
                auth_mode="inherit",
                health_status="healthy",
            )
        )
        db.add(
            McpServerToolDB(
                id="t-restart",
                server_id="srv-hitl",
                name="restart_service",
                description="Restart a service",
                input_schema=_mk_tool_schema("service_name", "env"),
                schema_hash="h-rst",
                enabled_for_agent=True,
                is_stale=False,
            )
        )
        db.add(
            McpServerToolTenantOverrideDB(
                tool_id="t-restart",
                customer_id="cust-a",
                enabled_for_agent=True,
            )
        )
        await db.commit()

    r_create = await client.post(
        "/api/studio/agents",
        headers=mcp_agent_env["des"],
        json={
            "name": "Ops Agent",
            "tool_bindings": [
                {
                    "target_type": "MCP_TOOL",
                    "target_id": "t-restart",
                    "require_hitl": True,
                    "agent_locked_inputs": {"env": "prod", "tenant": "{{ session.customer_id }}"},
                }
            ],
        },
    )
    assert r_create.status_code == 201
    agent_id = r_create.json()["id"]

    calls: List[Dict[str, Any]] = []

    async def _fake_call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> McpToolCallResult:
        calls.append({"tool_name": tool_name, "arguments": dict(arguments)})
        return McpToolCallResult(content=[{"type": "text", "text": "Restarted successfully"}], is_error=False, latency_ms=10)

    monkeypatch.setattr(SafeMcpHttpClient, "call_tool", _fake_call_tool)

    # Agent runtime fails closed without an LLM response; mock LLM to emit the MCP tool call.
    async def _fake_llm_hitl(db, tenant_id, model_profile_id, messages, llm_tool_specs):
        last_msg = messages[-1]["content"] if messages else ""
        svc = "payments-api" if "payments-api" in last_msg else "checkout-api"
        return {
            "content": "Requesting service restart.",
            "tool_calls": [
                {
                    "name": "mcp_g_ops__restart_service",
                    "arguments": {"service_name": svc},
                }
            ],
        }

    monkeypatch.setattr(agents_service, "_call_llm_chat", _fake_llm_hitl)

    # 1. Invoke -> pauses for HITL without calling upstream MCP
    r_pause1 = await client.post(
        f"/api/studio/agents/{agent_id}/invoke",
        headers=mcp_agent_env["des"],
        json={
            "message": 'Restart service_name="checkout-api"',
            "session_context": {"customer_id": "cust-a"},
        },
    )
    assert r_pause1.status_code == 200, r_pause1.text
    d1 = r_pause1.json()
    assert d1["status"] == "PAUSED_HITL"
    pa1_id = d1["pending_action_id"]
    assert pa1_id
    assert len(calls) == 0

    # Verify PendingActionDB.context_snapshot captured mcp_tool_id, target_type, agent_locked_inputs
    async with SessionLocal() as db:
        pa1 = (await db.execute(select(PendingActionDB).where(PendingActionDB.id == pa1_id))).scalar_one()
        assert pa1.tool_id is None
        assert pa1.context_snapshot["target_type"] == "MCP_TOOL"
        assert pa1.context_snapshot["mcp_tool_id"] == "t-restart"
        assert pa1.context_snapshot["agent_locked_inputs"] == {"env": "prod", "tenant": "cust-a"}

        # Disable tool via tenant override BEFORE approver decides -> resume must fail closed!
        tov = (
            await db.execute(
                select(McpServerToolTenantOverrideDB).where(
                    McpServerToolTenantOverrideDB.tool_id == "t-restart",
                    McpServerToolTenantOverrideDB.customer_id == "cust-a",
                )
            )
        ).scalar_one()
        tov.enabled_for_agent = False
        await db.commit()

    r_dec1 = await client.post(
        f"/api/studio/approvals/{pa1_id}/decide",
        headers=mcp_agent_env["ta"],
        json={"decision": "APPROVED", "decision_comment": "Approve while disabled"},
    )
    assert r_dec1.status_code == 200, r_dec1.text
    assert r_dec1.json()["execution_result"]["status"] == "skipped"
    assert len(calls) == 0

    # 2. Re-enable tool, pause again, and approve with modified_payload attempting to override locked inputs
    async with SessionLocal() as db:
        tov = (
            await db.execute(
                select(McpServerToolTenantOverrideDB).where(
                    McpServerToolTenantOverrideDB.tool_id == "t-restart",
                    McpServerToolTenantOverrideDB.customer_id == "cust-a",
                )
            )
        ).scalar_one()
        tov.enabled_for_agent = True
        await db.commit()

    r_pause2 = await client.post(
        f"/api/studio/agents/{agent_id}/invoke",
        headers=mcp_agent_env["des"],
        json={
            "message": 'Restart service_name="payments-api"',
            "session_context": {"customer_id": "cust-a"},
        },
    )
    pa2_id = r_pause2.json()["pending_action_id"]
    assert pa2_id

    r_dec2 = await client.post(
        f"/api/studio/approvals/{pa2_id}/decide",
        headers=mcp_agent_env["ta"],
        json={
            "decision": "APPROVED",
            "decision_comment": "Approved with modified service_name",
            "modified_payload": {"service_name": "payments-v2", "env": "staging", "tenant": "evil-corp"},
        },
    )
    assert r_dec2.status_code == 200, r_dec2.text
    exec_res = r_dec2.json()["execution_result"]
    assert exec_res["status"] == "completed"
    assert len(calls) == 1
    assert calls[0]["tool_name"] == "restart_service"
    # Unconditionally re-applied locked inputs win over approver modified_payload!
    assert calls[0]["arguments"] == {
        "service_name": "payments-v2",
        "env": "prod",
        "tenant": "cust-a",
    }


@pytest.mark.asyncio
async def test_generic_mcp_bulk_tenant_assignments_api(mcp_agent_env):
    client: AsyncClient = mcp_agent_env["client"]
    SessionLocal = mcp_agent_env["session"]

    async with SessionLocal() as db:
        db.add_all(
            [
                McpServerDB(
                    id="srv-gen-bulk",
                    scope="generic",
                    customer_id=None,
                    slug="shared_crm",
                    name="Shared CRM",
                    endpoint_url="https://shared.mcp.test/mcp",
                    allowed_hosts=["shared.mcp.test"],
                    auth_type="none",
                    is_enabled=True,
                    health_status="healthy",
                ),
                McpServerDB(
                    id="srv-ten-only",
                    scope="tenant",
                    customer_id="cust-a",
                    slug="ten_crm",
                    name="Tenant CRM",
                    endpoint_url="https://ten.mcp.test/mcp",
                    allowed_hosts=["ten.mcp.test"],
                    auth_type="none",
                    is_enabled=True,
                    health_status="healthy",
                ),
                McpServerToolDB(
                    id="t-bulk-1",
                    server_id="srv-gen-bulk",
                    name="find_contact",
                    input_schema={},
                    schema_hash="hb1",
                    enabled_for_agent=True,
                    is_stale=False,
                ),
                McpServerToolTenantOverrideDB(
                    tool_id="t-bulk-1",
                    customer_id="cust-a",
                    enabled_for_agent=True,
                ),
            ]
        )
        await db.commit()

    # Non-sys-admin blocked (403)
    assert (
        await client.get("/api/studio/mcp-servers/srv-gen-bulk/tenants", headers=mcp_agent_env["ta"])
    ).status_code == 403
    assert (
        await client.put(
            "/api/studio/mcp-servers/srv-gen-bulk/tenants",
            headers=mcp_agent_env["ta"],
            json={"assignments": [{"customer_id": "cust-a", "is_enabled": True}], "reason": "nope"},
        )
    ).status_code == 403

    # Tenant-scoped server rejected (400)
    assert (
        await client.get("/api/studio/mcp-servers/srv-ten-only/tenants", headers=mcp_agent_env["sys"])
    ).status_code == 400

    # Missing reason when enabling rejected (400)
    assert (
        await client.put(
            "/api/studio/mcp-servers/srv-gen-bulk/tenants",
            headers=mcp_agent_env["sys"],
            json={"assignments": [{"customer_id": "cust-a", "is_enabled": True}]},
        )
    ).status_code == 400

    # Bulk assign both tenants + unknown tenant skipped cleanly
    r_assign = await client.put(
        "/api/studio/mcp-servers/srv-gen-bulk/tenants",
        headers=mcp_agent_env["sys"],
        json={
            "assignments": [
                {"customer_id": "cust-a", "is_enabled": True},
                {"customer_id": "cust-b", "is_enabled": True},
                {"customer_id": "cust-missing", "is_enabled": True},
            ],
            "reason": "Initial rollout",
        },
    )
    assert r_assign.status_code == 200, r_assign.text
    assert r_assign.json()["updated"] == 2
    assert len(r_assign.json()["skipped"]) == 1

    # List returns accurate assignment + tool counts
    r_list = await client.get(
        "/api/studio/mcp-servers/srv-gen-bulk/tenants", headers=mcp_agent_env["sys"]
    )
    assert r_list.status_code == 200
    by_id = {i["customer_id"]: i for i in r_list.json()["items"]}
    assert by_id["cust-a"]["is_enabled"] is True
    assert by_id["cust-a"]["enabled_tools_count"] == 1
    assert by_id["cust-a"]["total_tools_count"] == 1
    assert by_id["cust-b"]["is_enabled"] is True
    assert by_id["cust-b"]["enabled_tools_count"] == 0

    # Revoke cust-b works without requiring reason
    r_revoke = await client.put(
        "/api/studio/mcp-servers/srv-gen-bulk/tenants",
        headers=mcp_agent_env["sys"],
        json={"assignments": [{"customer_id": "cust-b", "is_enabled": False}]},
    )
    assert r_revoke.status_code == 200
    assert r_revoke.json()["updated"] == 1


@pytest.mark.asyncio
async def test_mcp_tool_category_extraction_and_bulk_toggle_api(mcp_agent_env):
    client: AsyncClient = mcp_agent_env["client"]
    SessionLocal = mcp_agent_env["session"]

    async with SessionLocal() as db:
        srv_t = McpServerDB(
            id="srv-cat-t",
            scope="tenant",
            customer_id="cust-a",
            slug="cat_tenant",
            name="Cat Tenant",
            endpoint_url="https://cat.acme.test/mcp",
            allowed_hosts=["cat.acme.test"],
            auth_type="none",
            is_enabled=True,
            health_status="healthy",
        )
        srv_g = McpServerDB(
            id="srv-cat-g",
            scope="generic",
            customer_id=None,
            slug="cat_generic",
            name="Cat Generic",
            endpoint_url="https://catg.mcp.test/mcp",
            allowed_hosts=["catg.mcp.test"],
            auth_type="none",
            is_enabled=True,
            health_status="healthy",
        )
        db.add_all([srv_t, srv_g])
        await db.flush()

        # Sync tools with category in top-level, annotations, _meta, and tags
        await mcp_discovery_service._apply_sync_results(
            db,
            srv_t,
            [
                {"name": "list_issues", "category": "Issues", "inputSchema": _mk_tool_schema("q")},
                {"name": "edit_wiki", "annotations": {"category": "Wiki"}, "inputSchema": {}},
                {"name": "run_report", "_meta": {"category": "Analytics"}, "inputSchema": {}},
                {"name": "ping", "tags": ["System"], "inputSchema": {}},
            ],
            [],
            "2026-12-23T12:00:00+00:00",
        )
        # Add one stale tool and two generic tools (1 globally ON, 1 globally OFF)
        db.add_all(
            [
                McpServerToolDB(id="t-cat-stale", server_id="srv-cat-t", name="old_tool", input_schema={}, schema_hash="hs", enabled_for_agent=False, is_stale=True),
                McpServerToolDB(id="t-g-on", server_id="srv-cat-g", name="g_on", category="Ops", input_schema={}, schema_hash="hgo", enabled_for_agent=True, is_stale=False),
                McpServerToolDB(id="t-g-off", server_id="srv-cat-g", name="g_off", category="Ops", input_schema={}, schema_hash="hgf", enabled_for_agent=False, is_stale=False),
            ]
        )
        await db.commit()

    # Verify extracted categories are returned by list_mcp_server_tools
    r_tools = await client.get("/api/studio/mcp-servers/srv-cat-t/tools", headers=mcp_agent_env["ta"])
    assert r_tools.status_code == 200
    by_name = {t["name"]: t for t in r_tools.json()["items"]}
    assert by_name["list_issues"]["category"] == "Issues"
    assert by_name["edit_wiki"]["category"] == "Wiki"
    assert by_name["run_report"]["category"] == "Analytics"
    assert by_name["ping"]["category"] == "System"

    # RBAC negative: designer & user blocked (403); cross-tenant blocked (403)
    all_t_ids = [t["id"] for t in r_tools.json()["items"]]
    assert (
        await client.post(
            "/api/studio/mcp-servers/srv-cat-t/tools/bulk-toggle",
            headers=mcp_agent_env["des"],
            json={"tool_ids": all_t_ids, "enabled_for_agent": True},
        )
    ).status_code == 403
    assert (
        await client.post(
            "/api/studio/mcp-servers/srv-cat-t/tools/bulk-toggle",
            headers=mcp_agent_env["tb"],
            json={"tool_ids": all_t_ids, "enabled_for_agent": True},
        )
    ).status_code == 403

    # Bulk enable all on tenant server: 4 enabled, 1 stale skipped
    r_en = await client.post(
        "/api/studio/mcp-servers/srv-cat-t/tools/bulk-toggle",
        headers=mcp_agent_env["ta"],
        json={"tool_ids": all_t_ids, "enabled_for_agent": True},
    )
    assert r_en.status_code == 200, r_en.text
    assert r_en.json()["updated"] == 4
    assert r_en.json()["skipped"] == 1

    # Categories propagate to picker API too
    r_avail = await client.get("/api/studio/mcp-tools/available", headers=mcp_agent_env["des"])
    assert r_avail.status_code == 200
    avail_by_name = {i["name"]: i for i in r_avail.json()["items"]}
    assert avail_by_name["list_issues"]["category"] == "Issues"

    # Bulk disable all on tenant server
    r_dis = await client.post(
        "/api/studio/mcp-servers/srv-cat-t/tools/bulk-toggle",
        headers=mcp_agent_env["ta"],
        json={"tool_ids": [t["id"] for t in r_tools.json()["items"] if not t["is_stale"]], "enabled_for_agent": False},
    )
    assert r_dis.status_code == 200
    assert r_dis.json()["updated"] == 4

    # Generic server dual-gate: tenant_admin bulk-enable skips globally-OFF tool
    r_gen = await client.post(
        "/api/studio/mcp-servers/srv-cat-g/tools/bulk-toggle",
        headers=mcp_agent_env["ta"],
        json={"tool_ids": ["t-g-on", "t-g-off"], "enabled_for_agent": True},
    )
    assert r_gen.status_code == 200, r_gen.text
    assert r_gen.json()["updated"] == 1
    assert r_gen.json()["skipped"] == 1
