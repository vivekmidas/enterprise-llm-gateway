"""
Targeted API & unit tests for STORY-MCP-003 (Issue #12):
Discovery, Sync, Schema Drift, Stale Marking, Per-Tool Dual-Gate Toggles,
Optional Auto-Sync Schedule, In-UI Tool Tester, URL-Change Cascade & SSRF Guards.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.api.studio import mcp_discovery_service
from app.api.studio.mcp_http_client import (
    McpClientError,
    McpDiscoveryResult,
    McpToolCallResult,
    _resolve_and_pin_url,
    scrub_secret,
)
from app.core.config import get_settings
from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app
from app.models.db_models import (
    CustomerDB,
    McpServerAuditLogDB,
    McpServerDB,
    McpServerResourceDB,
    McpServerTenantOverrideDB,
    McpServerToolDB,
    RoleDB,
    RolePermissionDB,
    UserDB,
)


@pytest_asyncio.fixture
async def disc_env(monkeypatch):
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
        for perm in ("studio:hub:view", "studio:hub:tools", "studio:hub:manage"):
            db.add(RolePermissionDB(role_id="role-tadmin", permission_id=perm))
        db.add(RolePermissionDB(role_id="role-designer", permission_id="studio:hub:view"))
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


@pytest.mark.asyncio
async def test_ssrf_and_secret_scrubbing(monkeypatch):
    monkeypatch.setattr(get_settings(), "MCP_ALLOW_PRIVATE_NETWORKS", False)

    for url, hosts in [
        ("http://127.0.0.1:9000/mcp", ["127.0.0.1"]),
        ("http://10.0.0.5/mcp", ["10.0.0.5"]),
        ("http://169.254.169.254/latest/meta-data/", ["169.254.169.254"]),
        ("http://[::ffff:127.0.0.1]/mcp", ["::ffff:127.0.0.1"]),
        ("http://100.64.0.1/mcp", ["100.64.0.1"]),
        ("http://0177.0.0.1/mcp", ["0177.0.0.1"]),
        ("https://example.com/api/mcp/sse", ["example.com"]),
        ("https://example.com/api/foo/../mcp", ["example.com"]),
        ("https://evil.com/mcp", ["allowed.com"]),
    ]:
        with pytest.raises(McpClientError):
            await _resolve_and_pin_url(url, hosts)

    # Even with MCP_ALLOW_PRIVATE_NETWORKS=True, cloud metadata and self-loop stay blocked
    monkeypatch.setattr(get_settings(), "MCP_ALLOW_PRIVATE_NETWORKS", True)
    with pytest.raises(McpClientError):
        await _resolve_and_pin_url("http://169.254.169.254/latest/meta-data/", ["169.254.169.254"])
    with pytest.raises(McpClientError):
        await _resolve_and_pin_url("http://127.0.0.1:8000/api/mcp", ["127.0.0.1"])

    assert "sk-supersecret" not in scrub_secret("Upstream echoed sk-supersecret token", "sk-supersecret")


@pytest.mark.asyncio
async def test_sync_drift_stale_dual_gate_and_designer_rbac(disc_env, monkeypatch):
    c = disc_env["client"]
    monkeypatch.setattr(mcp_discovery_service, "_active_syncs", set())
    monkeypatch.setattr(mcp_discovery_service, "_rate_buckets", {})

    # Create & enable generic server
    r = await c.post(
        "/api/studio/mcp-servers",
        headers=disc_env["sys"],
        json={
            "name": "Jira Generic",
            "slug": "jira-generic",
            "scope": "generic",
            "endpoint_url": "https://jira.example.com/mcp",
            "allowed_hosts": ["jira.example.com"],
            "auth_type": "bearer",
            "auth_secret": "tok-global-1234",
            "is_enabled": True,
        },
    )
    assert r.status_code == 201, r.text
    srv_id = r.json()["id"]

    # Mock discovery v1
    class FakeClient:
        mode = "v1"

        def __init__(self, **kwargs):
            pass

        async def test_connection(self):
            return McpDiscoveryResult(protocol_version="2025-06-18", capabilities={"tools": {}, "resources": {}}, latency_ms=12)

        async def discover(self):
            if FakeClient.mode == "v1":
                return McpDiscoveryResult(
                    protocol_version="2025-06-18",
                    capabilities={"tools": {}, "resources": {}},
                    tools=[
                        {"name": "get_issue", "description": "Read issue", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
                        {"name": "delete_issue", "description": "Delete issue", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
                    ],
                    resources=[{"uri": "jira://projects", "name": "Projects", "mimeType": "application/json"}],
                    latency_ms=25,
                )
            return McpDiscoveryResult(
                protocol_version="2025-06-18",
                capabilities={"tools": {}},
                tools=[
                    # Schema drift on get_issue
                    {"name": "get_issue", "description": "Read issue v2", "inputSchema": {"type": "object", "properties": {"key": {"type": "string"}}}},
                ],
                resources=[],
                latency_ms=20,
            )

        async def call_tool(self, tool_name, arguments):
            return McpToolCallResult(
                content=[{"type": "text", "text": f"ok:{tool_name}"}],
                is_error=False,
                latency_ms=18,
            )

    monkeypatch.setattr(mcp_discovery_service, "SafeMcpHttpClient", FakeClient)

    # Test Connection
    r = await c.post(f"/api/studio/mcp-servers/{srv_id}/test", headers=disc_env["sys"], json={})
    assert r.status_code == 200
    assert r.json()["health_status"] == "healthy"

    # Sync v1 (new tools default OFF)
    r = await c.post(f"/api/studio/mcp-servers/{srv_id}/sync", headers=disc_env["sys"], json={})
    assert r.status_code == 200
    assert r.json()["added"] == 2
    assert r.json()["resources_count"] == 1

    tools = (await c.get(f"/api/studio/mcp-servers/{srv_id}/tools", headers=disc_env["sys"])).json()["items"]
    assert all(not t["enabled_for_agent"] and not t["exposed_via_gateway"] for t in tools)
    by_name = {t["name"]: t for t in tools}

    # Tenant admin opts in to generic server
    await c.put(
        f"/api/studio/mcp-servers/{srv_id}/override",
        headers=disc_env["ta"],
        json={"is_enabled": True, "auth_mode": "inherit"},
    )

    # Tenant admin blocked from enabling tool while global allow is OFF
    r = await c.patch(
        f"/api/studio/mcp-servers/{srv_id}/tools/{by_name['get_issue']['id']}",
        headers=disc_env["ta"],
        json={"enabled_for_agent": True},
    )
    assert r.status_code == 403

    # System admin enables global allow for get_issue & delete_issue
    r = await c.patch(
        f"/api/studio/mcp-servers/{srv_id}/tools/{by_name['get_issue']['id']}",
        headers=disc_env["sys"],
        json={"enabled_for_agent": True},
    )
    assert r.status_code == 200

    # Tenant admin enables get_issue for own tenant
    r = await c.patch(
        f"/api/studio/mcp-servers/{srv_id}/tools/{by_name['get_issue']['id']}",
        headers=disc_env["ta"],
        json={"enabled_for_agent": True},
    )
    assert r.status_code == 200
    assert r.json()["enabled_for_agent"] is True

    # workflow_designer sees ONLY get_issue (enabled_for_agent=True) and gets 403 on mutations/tests
    des_tools = (await c.get(f"/api/studio/mcp-servers/{srv_id}/tools", headers=disc_env["des"])).json()["items"]
    assert [t["name"] for t in des_tools] == ["get_issue"]
    assert (await c.post(f"/api/studio/mcp-servers/{srv_id}/test", headers=disc_env["des"], json={})).status_code == 403
    assert (await c.post(f"/api/studio/mcp-servers/{srv_id}/sync", headers=disc_env["des"], json={})).status_code == 403
    assert (await c.post(f"/api/studio/mcp-servers/{srv_id}/tools/{by_name['get_issue']['id']}/test", headers=disc_env["des"], json={"arguments": {}})).status_code == 403

    # Live tool test call works for tenant admin
    r = await c.post(
        f"/api/studio/mcp-servers/{srv_id}/tools/{by_name['get_issue']['id']}/test",
        headers=disc_env["ta"],
        json={"arguments": {"id": "ABC-1"}},
    )
    assert r.status_code == 200
    assert r.json()["content"][0]["text"] == "ok:get_issue"
    assert r.json()["trace_id"]

    # Sync v2 -> get_issue schema drift auto-pauses; delete_issue soft-marked stale
    FakeClient.mode = "v2"
    r = await c.post(f"/api/studio/mcp-servers/{srv_id}/sync", headers=disc_env["sys"], json={})
    assert r.status_code == 200
    assert r.json()["schema_changed"] == 1
    assert r.json()["marked_stale"] == 1

    tools_after = {t["name"]: t for t in (await c.get(f"/api/studio/mcp-servers/{srv_id}/tools", headers=disc_env["sys"])).json()["items"]}
    assert tools_after["get_issue"]["global_enabled_for_agent"] is False
    assert tools_after["get_issue"]["schema_changed_at"] is not None
    assert tools_after["delete_issue"]["is_stale"] is True

    # Cannot enable or run stale tool; can manually remove it
    assert (await c.patch(f"/api/studio/mcp-servers/{srv_id}/tools/{by_name['delete_issue']['id']}", headers=disc_env["sys"], json={"enabled_for_agent": True})).status_code == 400
    assert (await c.delete(f"/api/studio/mcp-servers/{srv_id}/tools/{by_name['delete_issue']['id']}", headers=disc_env["sys"])).status_code == 200

    # Tenant admin cannot change generic server's schedule
    assert (await c.patch(f"/api/studio/mcp-servers/{srv_id}/schedule", headers=disc_env["ta"], json={"auto_sync_enabled": True, "auto_sync_interval_hours": 24})).status_code == 403

    # System admin enables schedule, then runs due auto-sync
    r = await c.patch(f"/api/studio/mcp-servers/{srv_id}/schedule", headers=disc_env["sys"], json={"auto_sync_enabled": True, "auto_sync_interval_hours": 24})
    assert r.status_code == 200
    async with disc_env["session"]() as db:
        srv = (await db.execute(select(McpServerDB).where(McpServerDB.id == srv_id))).scalar_one()
        srv.next_sync_at = "2020-01-01T00:00:00+00:00"
        await db.commit()

    synced_count = await mcp_discovery_service.run_due_auto_syncs(disc_env["session"])
    assert synced_count == 1
    async with disc_env["session"]() as db:
        sched_log = (await db.execute(select(McpServerAuditLogDB).where(McpServerAuditLogDB.action == "server.auto_synced"))).scalar_one()
        assert sched_log.actor_role == "system_scheduler"

    # URL change cascade: resets health, pauses auto-sync, marks tools stale, resets tenant override
    await c.put(
        f"/api/studio/mcp-servers/{srv_id}/override",
        headers=disc_env["ta"],
        json={"is_enabled": True, "auth_mode": "override", "auth_type": "bearer", "auth_secret": "tenant-secret-xyz"},
    )
    r = await c.put(
        f"/api/studio/mcp-servers/{srv_id}",
        headers=disc_env["sys"],
        json={"endpoint_url": "https://new-jira.example.com/mcp"},
    )
    assert r.status_code == 200
    assert r.json()["health_status"] == "untested"
    assert r.json()["auto_sync_enabled"] is False
    assert r.json()["allowed_hosts"] == ["new-jira.example.com"]

    async with disc_env["session"]() as db:
        ov = (await db.execute(select(McpServerTenantOverrideDB).where(McpServerTenantOverrideDB.server_id == srv_id, McpServerTenantOverrideDB.customer_id == "cust-a"))).scalar_one()
        assert ov.is_enabled is False
        assert ov.auth_mode == "inherit"
        assert ov.auth_secret_encrypted is None
        t_rows = (await db.execute(select(McpServerToolDB).where(McpServerToolDB.server_id == srv_id))).scalars().all()
        assert all(t.is_stale for t in t_rows)
        r_rows = (await db.execute(select(McpServerResourceDB).where(McpServerResourceDB.server_id == srv_id))).scalars().all()
        assert all(rr.is_stale for rr in r_rows)
