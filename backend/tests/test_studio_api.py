"""
Automated API Test Suite for Unified Studio Control Panel (STORY-AGENT-001).
Runs in isolated in-memory SQLite (`sqlite+aiosqlite:///:memory:`) with mocked
in-memory Redis/TraceStore — never touches dev/live databases.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.core.cache import studio_cache, trace_store
from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app
from app.models.db_models import (
    CustomerDB,
    CustomerNodeDB,
    LLMProfileDB,
    NodeDB,
    RoleDB,
    RolePermissionDB,
    UserDB,
    WorkflowDB,
    WorkflowNodeDB,
    WorkflowNodePropertyDB,
)


class FakeAsyncRedis:
    """Minimal async Redis fake supporting get/setex/mget/zadd/zrevrangebyscore/pipeline for unit isolation."""

    def __init__(self):
        self.kv: Dict[str, Any] = {}
        self.zsets: Dict[str, Dict[str, float]] = {}
        self.mget_calls = 0
        self.get_calls = 0

    async def get(self, key: str):
        self.get_calls += 1
        return self.kv.get(key)

    async def setex(self, key: str, ttl: int, value: str):
        self.kv[key] = value
        return True

    async def mget(self, keys: List[str]):
        self.mget_calls += 1
        return [self.kv.get(k) for k in keys]

    async def zadd(self, key: str, mapping: Dict[str, float]):
        z = self.zsets.setdefault(key, {})
        z.update(mapping)

    async def zremrangebyscore(self, key: str, min_s: float, max_s: float):
        z = self.zsets.get(key, {})
        for member in [m for m, score in z.items() if min_s <= score <= max_s]:
            z.pop(member, None)

    async def zrevrangebyscore(self, key: str, max_s: Any, min_s: float, start: int = 0, num: int = 100):
        z = self.zsets.get(key, {})
        upper = float("inf") if max_s == "+inf" else float(max_s)
        matched = sorted(
            [(m, s) for m, s in z.items() if float(min_s) <= s <= upper],
            key=lambda x: x[1],
            reverse=True,
        )
        return [m for m, _ in matched[start : start + num]]

    def pipeline(self):
        redis_self = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def incr(self, k: str):
                self.ops.append(("incr", k))

            def expire(self, k: str, ttl: int):
                self.ops.append(("expire", k, ttl))

            async def execute(self):
                out = []
                for op in self.ops:
                    if op[0] == "incr":
                        cur = int(redis_self.kv.get(op[1]) or 0) + 1
                        redis_self.kv[op[1]] = str(cur)
                        out.append(cur)
                    else:
                        out.append(True)
                return out

        return _Pipe()


@pytest_asyncio.fixture
async def studio_env(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    TestingSessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake_redis = FakeAsyncRedis()

    # Override FastAPI DB dependency + AsyncSessionLocal used by store/router helpers
    async def _override_get_db():
        async with TestingSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.workflows.store.AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.core.cache.get_redis_client", lambda: fake_redis)
    monkeypatch.setattr(auth_deps, "_CACHED_ROUTE_RULES", [])

    async with TestingSessionLocal() as session:
        # 1. Tenants
        t_alpha = CustomerDB(id="tenant-alpha", name="Alpha Corp", domain="alpha.io")
        t_beta = CustomerDB(id="tenant-beta", name="Beta Corp", domain="beta.io")
        session.add_all([t_alpha, t_beta])

        # 2. Roles & Permissions
        r_sys = RoleDB(id="role-sys", role_name="System Super Admin", role_type="system_admin", is_system_preset=True)
        r_tadmin = RoleDB(id="role-tadmin", role_name="Tenant Admin", role_type="tenant_admin", is_system_preset=True)
        r_designer = RoleDB(id="role-designer", role_name="Workflow Designer", role_type="workflow_designer", is_system_preset=True)
        r_user = RoleDB(id="role-user", role_name="Tenant User", role_type="tenant_user", is_system_preset=True)
        session.add_all([r_sys, r_tadmin, r_designer, r_user])

        perms_data = [
            ("role-sys", "*:*:*"),
            ("role-tadmin", "studio:hub:view"),
            ("role-tadmin", "studio:hub:execute"),
            ("role-tadmin", "studio:hub:manage"),
            ("role-tadmin", "admin:workflows:view"),
            ("role-tadmin", "admin:workflows:create"),
            ("role-tadmin", "admin:workflows:edit"),
            ("role-tadmin", "admin:workflows:manage"),
            ("role-tadmin", "workflows:builder:view"),
            ("role-tadmin", "workflows:builder:create"),
            ("role-tadmin", "workflows:builder:edit"),
            ("role-tadmin", "workflows:builder:manage"),
            ("role-tadmin", "admin:dashboard:view"),
            ("role-designer", "studio:hub:view"),
            ("role-designer", "studio:hub:execute"),
            ("role-designer", "workflows:builder:view"),
            ("role-designer", "workflows:builder:create"),
            ("role-designer", "workflows:builder:edit"),
            ("role-designer", "workflows:builder:execute"),
            ("role-user", "admin:knowledge:view"),
        ]
        for idx, (rid, pid) in enumerate(perms_data):
            session.add(RolePermissionDB(id=f"rp-{idx}", role_id=rid, permission_id=pid))

        # 3. Users
        u_sys = UserDB(
            id="u-sys", username="sys@gw.io", email_id="sys@gw.io", password="x",
            name="Sys Admin", role="system_admin", role_id="role-sys", customer_id=None, status="active",
        )
        u_alpha_admin = UserDB(
            id="u-alpha-admin", username="admin@alpha.io", email_id="admin@alpha.io", password="x",
            name="Alpha Admin", role="tenant_admin", role_id="role-tadmin", customer_id="tenant-alpha", status="active",
        )
        u_alpha_designer = UserDB(
            id="u-alpha-designer", username="designer@alpha.io", email_id="designer@alpha.io", password="x",
            name="Alpha Designer", role="workflow_designer", role_id="role-designer", customer_id="tenant-alpha", status="active",
        )
        u_alpha_user = UserDB(
            id="u-alpha-user", username="user@alpha.io", email_id="user@alpha.io", password="x",
            name="Alpha Standard User", role="tenant_user", role_id="role-user", customer_id="tenant-alpha", status="active",
        )
        u_beta_admin = UserDB(
            id="u-beta-admin", username="admin@beta.io", email_id="admin@beta.io", password="x",
            name="Beta Admin", role="tenant_admin", role_id="role-tadmin", customer_id="tenant-beta", status="active",
        )
        session.add_all([u_sys, u_alpha_admin, u_alpha_designer, u_alpha_user, u_beta_admin])

        # 4. LLM Profile
        prof_gpt = LLMProfileDB(
            id="prof-gpt4o",
            customer_id="tenant-alpha",
            name="Enterprise GPT-4o",
            created_by="u-alpha-admin",
            settings={"generation": {"model": "gpt-4o", "provider": "openai"}},
        )
        session.add(prof_gpt)

        # 5. Nodes (Base Tools) including a secret_to_non_admin property
        n_crm = NodeDB(
            id="node-crm",
            name="crm_lookup",
            label="CRM Lookup",
            node_type="TOOL",
            description="Fetches customer ticket records from CRM",
            category="Enterprise",
            group="Tools",
            version="1.0.0",
            user_properties=[{"key": "customer_email", "type": "string"}],
            system_properties=[
                {"key": "system_prompt", "type": "textarea", "value": "TOP_SECRET_PROMPT", "secret_to_non_admin": True},
                {"key": "api_key", "type": "password", "value": "sk-super-secret"},
            ],
            input_contract={"type": "object", "properties": {"customer_email": {"type": "string"}}},
            output_contract={"type": "object", "properties": {"tickets": {"type": "array"}}},
        )
        n_disabled = NodeDB(
            id="node-disabled",
            name="legacy_ftp",
            label="Legacy FTP",
            node_type="TOOL",
            description="Disabled connector for alpha",
            category="Enterprise",
            group="Tools",
            version="1.0.0",
            user_properties=[],
            system_properties=[],
            input_contract={},
            output_contract={},
        )
        session.add_all([n_crm, n_disabled])
        session.add(CustomerNodeDB(id="cn-1", customer_id="tenant-alpha", node_name="legacy_ftp", is_enabled=False))

        # 6. Workflows & Agents across tenants
        wf_agent_alpha = WorkflowDB(
            id="wf-agent-alpha",
            name="Support Triage Agent",
            description="Autonomous customer triage agent",
            version=2,
            is_enabled=True,
            is_runnable=True,
            asset_type="agent",
            tags=["support", "triage"],
            customer_id="tenant-alpha",
            user_id="u-alpha-designer",
            updated_at="2026-12-10T10:00:00Z",
            definition={
                "nodes": [
                    {
                        "id": "trig-1",
                        "type": "trigger",
                        "data": {"name": "api_webhook", "properties": {"base_path": "support-triage"}},
                    }
                ],
                "edges": [],
            },
        )
        wf_det_alpha = WorkflowDB(
            id="wf-det-alpha",
            name="Invoice Parser Flow",
            description="Deterministic invoice extraction pipeline",
            version=1,
            is_enabled=False,
            is_runnable=True,
            asset_type="workflow",
            tags=["finance"],
            customer_id="tenant-alpha",
            user_id="u-alpha-admin",
            updated_at="2026-12-09T10:00:00Z",
            definition={"nodes": [], "edges": []},
        )
        wf_beta = WorkflowDB(
            id="wf-beta-secret",
            name="Beta Confidential Flow",
            description="Private to Beta tenant",
            version=1,
            is_enabled=True,
            is_runnable=True,
            asset_type="workflow",
            tags=["confidential"],
            customer_id="tenant-beta",
            user_id="u-beta-admin",
            updated_at="2026-12-10T09:00:00Z",
            definition={"nodes": [], "edges": []},
        )
        session.add_all([wf_agent_alpha, wf_det_alpha, wf_beta])

        session.add(
            WorkflowNodeDB(
                id="wn-1",
                workflow_id="wf-agent-alpha",
                agent_node_id="node-1",
                agent_name="crm_lookup",
            )
        )
        session.add(
            WorkflowNodePropertyDB(
                id="wnp-1",
                workflow_id="wf-agent-alpha",
                agent_node_id="node-1",
                agent_name="crm_lookup",
                properties={"llm_profile_id": "prof-gpt4o", "base_path": "support-triage"},
            )
        )
        # Stale/unresolvable UUID profile reference on wf-det-alpha must NOT leak raw UUID as bound_model
        session.add(
            WorkflowNodePropertyDB(
                id="wnp-2",
                workflow_id="wf-det-alpha",
                agent_node_id="node-2",
                agent_name="openai_llm",
                properties={"llm_profile_id": "11111111-2222-3333-4444-555555555555"},
            )
        )
        await session.commit()

    # Seed traces in FakeAsyncRedis
    now = time.time()
    traces_seed = [
        {
            "trace_id": "trace-alpha-1",
            "workflow_id": "wf-agent-alpha",
            "workflow_name": "Support Triage Agent",
            "customer_id": "tenant-alpha",
            "user_id": "u-alpha-designer",
            "status": "completed",
            "latency_ms": 220.0,
            "timestamp": now - 120,
            "agents_executed": [
                {
                    "node_id": "node-1",
                    "agent_name": "crm_lookup",
                    "label": "CRM Lookup",
                    "status": "success",
                    "metadata": {"latency_ms": 110.0, "usage": {"total_tokens": 350}},
                }
            ],
        },
        {
            "trace_id": "trace-alpha-2",
            "workflow_id": "wf-agent-alpha",
            "workflow_name": "Support Triage Agent",
            "customer_id": "tenant-alpha",
            "user_id": "u-alpha-admin",
            "status": "error",
            "error": "CRM timeout",
            "latency_ms": 840.0,
            "timestamp": now - 60,
            "agents_executed": [
                {
                    "node_id": "node-1",
                    "agent_name": "crm_lookup",
                    "label": "CRM Lookup",
                    "status": "failure",
                    "metadata": {"latency_ms": 800.0},
                }
            ],
        },
        {
            "trace_id": "trace-beta-1",
            "workflow_id": "wf-beta-secret",
            "workflow_name": "Beta Confidential Flow",
            "customer_id": "tenant-beta",
            "user_id": "u-beta-admin",
            "status": "completed",
            "latency_ms": 150.0,
            "timestamp": now - 30,
            "agents_executed": [],
        },
    ]
    for tr in traces_seed:
        await trace_store.save_trace(tr["trace_id"], tr)

    def make_headers(user_id: str, role: str, customer_id: Optional[str]) -> Dict[str, str]:
        token = create_access_token(
            {
                "user_id": user_id,
                "role": role,
                "customer_id": customer_id,
                "status": True,
            }
        )
        return {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield {
            "client": client,
            "session_factory": TestingSessionLocal,
            "fake_redis": fake_redis,
            "headers": {
                "sys": make_headers("u-sys", "system_admin", None),
                "alpha_admin": make_headers("u-alpha-admin", "tenant_admin", "tenant-alpha"),
                "alpha_designer": make_headers("u-alpha-designer", "workflow_designer", "tenant-alpha"),
                "alpha_user": make_headers("u-alpha-user", "tenant_user", "tenant-alpha"),
                "beta_admin": make_headers("u-beta-admin", "tenant_admin", "tenant-beta"),
            },
        }

    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_studio_auth_and_rbac_negative(studio_env):
    client = studio_env["client"]
    h = studio_env["headers"]

    # 401: missing & malformed tokens
    r_missing = await client.get("/api/studio/overview")
    assert r_missing.status_code == 401
    r_bad = await client.get("/api/studio/overview", headers={"Authorization": "Bearer not-a-valid-jwt"})
    assert r_bad.status_code == 401

    # 403: tenant_user lacks studio permissions
    r_forbidden = await client.get("/api/studio/overview", headers=h["alpha_user"])
    assert r_forbidden.status_code == 403
    r_pin_forbidden = await client.post(
        "/api/studio/pins",
        json={"workflow_id": "wf-agent-alpha"},
        headers=h["alpha_user"],
    )
    assert r_pin_forbidden.status_code == 403


@pytest.mark.asyncio
async def test_studio_overview_kpis_cache_and_tenant_isolation(studio_env):
    client = studio_env["client"]
    h = studio_env["headers"]
    fake_redis = studio_env["fake_redis"]

    # Alpha admin tries passing Beta tenant customer_id — must stay locked to Alpha
    res = await client.get("/api/studio/overview?customer_id=tenant-beta", headers=h["alpha_admin"])
    assert res.status_code == 200
    body = res.json()
    assert body["tenant_id"] == "tenant-alpha"
    assert body["tenant_name"] == "Alpha Corp"
    assert body["kpis"]["active_agents"] == 1
    assert body["kpis"]["total_agents"] == 1
    assert body["kpis"]["active_workflows"] == 0
    assert body["kpis"]["total_workflows"] == 1
    assert body["kpis"]["runs_24h"] == 2
    assert body["kpis"]["success_rate_24h"] == 50.0
    # Verify MGET was used (no N+1 Redis GET loop for traces)
    assert fake_redis.mget_calls >= 1

    # Verify Beta workflow never leaks into Alpha quick_launch or recent_runs
    ql_ids = {item["id"] for item in body["quick_launch"]}
    assert "wf-beta-secret" not in ql_ids
    run_ids = {r["trace_id"] for r in body["recent_runs"]}
    assert "trace-beta-1" not in run_ids

    # Second call hits Redis overview cache
    before_mget = fake_redis.mget_calls
    res_cached = await client.get("/api/studio/overview", headers=h["alpha_admin"])
    assert res_cached.status_code == 200
    assert fake_redis.mget_calls == before_mget  # Cache hit bypassed TraceStore


@pytest.mark.asyncio
async def test_studio_assets_filters_pagination_and_validation(studio_env):
    client = studio_env["client"]
    h = studio_env["headers"]

    # Filter agents only + enrichment fields
    r_agents = await client.get("/api/studio/assets?asset_type=agent", headers=h["alpha_designer"])
    assert r_agents.status_code == 200
    data = r_agents.json()
    assert data["total"] == 1
    agent = data["items"][0]
    assert agent["id"] == "wf-agent-alpha"
    assert agent["bound_model"] == "gpt-4o"
    assert agent["bound_profile_id"] == "prof-gpt4o"
    assert agent["attached_tools"] == ["crm_lookup"]
    assert agent["attached_tools_count"] == 1
    assert agent["runs_24h"] == 2

    # Scope=mine returns only designer's created assets
    r_mine = await client.get("/api/studio/assets?scope=mine", headers=h["alpha_designer"])
    assert r_mine.status_code == 200
    assert [i["id"] for i in r_mine.json()["items"]] == ["wf-agent-alpha"]

    # Status=disabled returns Invoice Parser Flow; unresolved profile UUID must NOT appear as bound_model
    r_dis = await client.get("/api/studio/assets?status=disabled", headers=h["alpha_admin"])
    assert r_dis.status_code == 200
    dis_items = r_dis.json()["items"]
    assert [i["id"] for i in dis_items] == ["wf-det-alpha"]
    assert dis_items[0]["bound_profile_id"] == "11111111-2222-3333-4444-555555555555"
    assert dis_items[0]["bound_model"] is None

    # Validation negative: limit bounds & invalid asset_type
    assert (await client.get("/api/studio/assets?limit=0", headers=h["alpha_admin"])).status_code == 422
    assert (await client.get("/api/studio/assets?limit=500", headers=h["alpha_admin"])).status_code == 422
    assert (await client.get("/api/studio/assets?asset_type=invalid", headers=h["alpha_admin"])).status_code == 422


@pytest.mark.asyncio
async def test_studio_asset_profile_and_idor_protection(studio_env):
    client = studio_env["client"]
    h = studio_env["headers"]

    # Happy path: metrics, P95, token totals, tool breakdown
    res = await client.get("/api/studio/assets/wf-agent-alpha/profile", headers=h["alpha_admin"])
    assert res.status_code == 200
    body = res.json()
    assert body["asset"]["id"] == "wf-agent-alpha"
    assert body["metrics"]["total_runs"] == 2
    assert body["metrics"]["success_count"] == 1
    assert body["metrics"]["failure_count"] == 1
    assert body["metrics"]["total_tokens"] == 350
    assert body["metrics"]["p95_latency_ms"] == 840.0
    assert len(body["tool_utilization"]) == 1
    assert body["tool_utilization"][0]["node_name"] == "crm_lookup"
    assert body["tool_utilization"][0]["calls"] == 2
    assert body["tool_utilization"][0]["failure_rate_pct"] == 50.0

    # Cross-tenant IDOR blocked (uniform 404 — zero existence leakage)
    r_idor = await client.get("/api/studio/assets/wf-beta-secret/profile", headers=h["alpha_admin"])
    assert r_idor.status_code == 404

    # Non-existent ID returns 404
    r_missing = await client.get("/api/studio/assets/does-not-exist/profile", headers=h["alpha_admin"])
    assert r_missing.status_code == 404


@pytest.mark.asyncio
async def test_studio_tools_catalog_and_secret_scrubbing(studio_env):
    client = studio_env["client"]
    h = studio_env["headers"]

    res = await client.get("/api/studio/tools", headers=h["alpha_designer"])
    assert res.status_code == 200
    body = res.json()
    # Disabled tenant tool ('legacy_ftp') must be hidden for non-sysadmin
    tool_names = [t["name"] for t in body["base_tools"]]
    assert "crm_lookup" in tool_names
    assert "legacy_ftp" not in tool_names
    # Usage count computed via WorkflowNodeDB join
    crm = next(t for t in body["base_tools"] if t["name"] == "crm_lookup")
    assert crm["usage_count"] == 1
    # STORY-AGENT-002 live; Phase 1.5 MCP client connector still pre-005
    assert body["configured_tools_feature_ready"] is True
    assert body["mcp_servers_feature_ready"] is False
    # Zero secret values or secret_to_non_admin keys leaked
    raw_text = json.dumps(body)
    assert "TOP_SECRET_PROMPT" not in raw_text
    assert "sk-super-secret" not in raw_text
    assert "system_prompt" not in crm["parameter_names"]


@pytest.mark.asyncio
async def test_studio_pins_search_runs_and_cache_invalidation(studio_env):
    client = studio_env["client"]
    h = studio_env["headers"]

    # Reject extra fields via extra="forbid"
    r_extra = await client.post(
        "/api/studio/pins",
        json={"workflow_id": "wf-det-alpha", "user_id": "spoofed"},
        headers=h["alpha_admin"],
    )
    assert r_extra.status_code == 422

    # Reject cross-tenant pin attempt
    r_cross = await client.post(
        "/api/studio/pins",
        json={"workflow_id": "wf-beta-secret"},
        headers=h["alpha_admin"],
    )
    assert r_cross.status_code == 404

    # Pin wf-det-alpha -> should become first Quick Launch item after cache invalidation
    r_pin = await client.post(
        "/api/studio/pins",
        json={"workflow_id": "wf-det-alpha"},
        headers=h["alpha_admin"],
    )
    assert r_pin.status_code == 200
    assert r_pin.json()["is_pinned"] is True

    ov = (await client.get("/api/studio/overview", headers=h["alpha_admin"])).json()
    assert ov["quick_launch"][0]["id"] == "wf-det-alpha"
    assert ov["quick_launch"][0]["is_pinned"] is True

    # Unpin
    r_unpin = await client.delete("/api/studio/pins/wf-det-alpha", headers=h["alpha_admin"])
    assert r_unpin.status_code == 200
    assert r_unpin.json()["is_pinned"] is False

    # Global search
    r_search = await client.get("/api/studio/search?q=triage", headers=h["alpha_admin"])
    assert r_search.status_code == 200
    assert len(r_search.json()["agents"]) == 1
    assert r_search.json()["agents"][0]["id"] == "wf-agent-alpha"

    # Runs list with status filter
    r_runs = await client.get("/api/studio/runs?status=failed", headers=h["alpha_admin"])
    assert r_runs.status_code == 200
    assert r_runs.json()["total"] == 1
    assert r_runs.json()["items"][0]["trace_id"] == "trace-alpha-2"

    # Save an older trace AFTER newer ones -> /api/studio/runs must still return strict reverse chronological order
    older_saved_late = {
        "trace_id": "trace-alpha-0-oldest",
        "workflow_id": "wf-det-alpha",
        "workflow_name": "Invoice Parser Flow",
        "customer_id": "tenant-alpha",
        "user_id": "u-alpha-admin",
        "status": "completed",
        "latency_ms": 95.0,
        "timestamp": time.time() - 600,
        "agents_executed": [],
    }
    await trace_store.save_trace(older_saved_late["trace_id"], older_saved_late)

    r_all_runs = await client.get("/api/studio/runs", headers=h["alpha_admin"])
    assert r_all_runs.status_code == 200
    ordered_ids = [item["trace_id"] for item in r_all_runs.json()["items"]]
    assert ordered_ids == ["trace-alpha-2", "trace-alpha-1", "trace-alpha-0-oldest"]


@pytest.mark.asyncio
async def test_workflow_duplicate_and_cross_tenant_guard(studio_env):
    client = studio_env["client"]
    h = studio_env["headers"]

    with patch("app.workflows.service.get_compiled_workflow", new_callable=AsyncMock):
        # Cross-tenant duplicate must fail with 403
        r_cross = await client.post("/workflows/wf-beta-secret/duplicate", headers=h["alpha_admin"])
        assert r_cross.status_code == 403

        # Duplicate alpha agent -> gets "(Copy)" name, preserves asset_type='agent', fresh ID
        r_dup = await client.post("/workflows/wf-agent-alpha/duplicate", headers=h["alpha_designer"])
        assert r_dup.status_code == 201
        dup_body = r_dup.json()
        assert dup_body["name"] == "Support Triage Agent (Copy)"
        assert dup_body["asset_type"] == "agent"
        assert dup_body["id"] != "wf-agent-alpha"

        # Duplicate again -> gets "(Copy 2)" without collision
        r_dup2 = await client.post("/workflows/wf-agent-alpha/duplicate", headers=h["alpha_designer"])
        assert r_dup2.status_code == 201
        assert r_dup2.json()["name"] == "Support Triage Agent (Copy 2)"


@pytest.mark.asyncio
async def test_post_login_default_route_by_persona(studio_env):
    session_factory = studio_env["session_factory"]
    async with session_factory() as session:
        sys_u = await session.get(UserDB, "u-sys")
        tadmin_u = await session.get(UserDB, "u-alpha-admin")
        designer_u = await session.get(UserDB, "u-alpha-designer")

        sys_ctx = await auth_deps.resolve_user_rbac_and_modules(session, sys_u)
        tadmin_ctx = await auth_deps.resolve_user_rbac_and_modules(session, tadmin_u)
        designer_ctx = await auth_deps.resolve_user_rbac_and_modules(session, designer_u)

        assert sys_ctx["default_route"] == "/admin"
        assert tadmin_ctx["default_route"] == "/studio"
        assert designer_ctx["default_route"] == "/studio"
