"""
Targeted API tests for External MCP Server Registry (EPIC-MCP-001 / STORY-MCP-002 / Issue #11).
Covers: generic default OFF, tenant opt-in, global OFF preserves opt-in, URL-change pause,
all-or-nothing credential override + reset, secret encryption/purge, SSRF/header denylist,
BYOC guard, slug scoping, RBAC, workflow_designer redaction, audit logs, and delete.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app
from app.models.db_models import (
    CustomerDB,
    McpServerAuditLogDB,
    McpServerDB,
    RoleDB,
    RolePermissionDB,
    UserDB,
)


@pytest_asyncio.fixture
async def mcp_env(monkeypatch):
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
async def test_generic_default_off_override_url_change_and_global_toggle(mcp_env):
    c = mcp_env["client"]

    # System admin creates generic server (defaults to OFF)
    r = await c.post(
        "/api/studio/mcp-servers",
        headers=mcp_env["sys"],
        json={
            "name": "Atlassian Jira",
            "slug": "atlassian_jira",
            "scope": "generic",
            "endpoint_url": "https://mcp.atlassian.com/v1/mcp",
            "auth_type": "bearer",
            "auth_secret": "global-secret-123",
        },
    )
    assert r.status_code == 201, r.text
    srv = r.json()
    assert srv["scope"] == "generic"
    assert srv["is_enabled"] is False
    assert srv["effective_enabled"] is False
    assert srv["has_secret"] is True
    assert "global-secret-123" not in r.text
    assert srv["allowed_hosts"] == ["mcp.atlassian.com"]
    srv_id = srv["id"]

    # Turn generic server globally ON for tenant opt-in tests below
    await c.post(f"/api/studio/mcp-servers/{srv_id}/toggle", headers=mcp_env["sys"], json={"is_enabled": True})

    # Verify secret encrypted in DB
    async with mcp_env["session"]() as db:
        row = (await db.execute(select(McpServerDB).where(McpServerDB.id == srv_id))).scalar_one()
        assert row.auth_secret_encrypted and "global-secret-123" not in row.auth_secret_encrypted

    # Tenant A sees generic server as OFF by default
    list_a = (await c.get("/api/studio/mcp-servers", headers=mcp_env["ta"])).json()
    assert list_a["total"] == 1
    assert list_a["items"][0]["tenant_enabled"] is False
    assert list_a["items"][0]["effective_enabled"] is False

    # Workflow designer sees ZERO servers while OFF
    list_des = (await c.get("/api/studio/mcp-servers", headers=mcp_env["des"])).json()
    assert list_des["total"] == 0

    # Tenant A cannot downgrade required auth to 'none'
    bad_ov = await c.put(
        f"/api/studio/mcp-servers/{srv_id}/override",
        headers=mcp_env["ta"],
        json={"auth_mode": "override", "auth_type": "none"},
    )
    assert bad_ov.status_code == 400

    # Tenant A opts in + sets credential override
    ov = await c.put(
        f"/api/studio/mcp-servers/{srv_id}/override",
        headers=mcp_env["ta"],
        json={
            "is_enabled": True,
            "auth_mode": "override",
            "auth_type": "api_key_header",
            "auth_header_name": "X-Jira-Token",
            "auth_secret": "tenant-a-token",
        },
    )
    assert ov.status_code == 200, ov.text
    assert ov.json()["effective_enabled"] is True
    assert ov.json()["override_has_secret"] is True
    assert "tenant-a-token" not in ov.text

    # Tenant B is unaffected (still OFF)
    list_b = (await c.get("/api/studio/mcp-servers", headers=mcp_env["tb"])).json()
    assert list_b["items"][0]["tenant_enabled"] is False
    assert list_b["items"][0]["auth_mode"] == "inherit"

    # Workflow designer now sees server, with sensitive fields redacted
    list_des2 = (await c.get("/api/studio/mcp-servers", headers=mcp_env["des"])).json()
    assert list_des2["total"] == 1
    item_des = list_des2["items"][0]
    assert item_des["auth_type"] is None
    assert item_des["allowed_hosts"] is None
    assert item_des["has_secret"] is None

    # System admin global OFF preserves Tenant A's opt-in preference
    gtog = await c.post(
        f"/api/studio/mcp-servers/{srv_id}/toggle",
        headers=mcp_env["sys"],
        json={"is_enabled": False},
    )
    assert gtog.status_code == 200
    a_after_off = (await c.get("/api/studio/mcp-servers", headers=mcp_env["ta"])).json()["items"][0]
    assert a_after_off["tenant_enabled"] is True
    assert a_after_off["effective_enabled"] is False
    assert a_after_off["disabled_globally"] is True

    # Restore global ON -> Tenant A active again
    await c.post(f"/api/studio/mcp-servers/{srv_id}/toggle", headers=mcp_env["sys"], json={"is_enabled": True})
    a_restored = (await c.get("/api/studio/mcp-servers", headers=mcp_env["ta"])).json()["items"][0]
    assert a_restored["effective_enabled"] is True

    # URL change pauses tenant opt-in
    url_upd = await c.put(
        f"/api/studio/mcp-servers/{srv_id}",
        headers=mcp_env["sys"],
        json={"endpoint_url": "https://new-mcp.atlassian.com/v2/mcp"},
    )
    assert url_upd.status_code == 200, url_upd.text
    a_after_url = (await c.get("/api/studio/mcp-servers", headers=mcp_env["ta"])).json()["items"][0]
    assert a_after_url["tenant_enabled"] is False
    assert a_after_url["effective_enabled"] is False

    # System admin force-enable requires explicit reason
    no_reason = await c.post(
        f"/api/studio/mcp-servers/{srv_id}/toggle",
        headers=mcp_env["sys"],
        json={"is_enabled": True, "customer_id": "cust-b"},
    )
    assert no_reason.status_code == 400

    # Reset Tenant A override to global default purges override secret
    rst = await c.put(
        f"/api/studio/mcp-servers/{srv_id}/override",
        headers=mcp_env["ta"],
        json={"is_enabled": False, "auth_mode": "inherit"},
    )
    assert rst.status_code == 200
    assert rst.json()["auth_mode"] == "inherit"
    assert rst.json()["override_has_secret"] is False

    # Audit trail recorded all mutations without leaking secrets
    audits = (await c.get("/api/studio/mcp-servers/audit-logs", headers=mcp_env["sys"])).json()
    assert audits["total"] >= 6
    assert "global-secret-123" not in str(audits)
    assert "tenant-a-token" not in str(audits)


@pytest.mark.asyncio
async def test_validation_ssrf_headers_rbac_and_delete(mcp_env):
    c = mcp_env["client"]

    # Unauthorized roles blocked
    assert (await c.get("/api/studio/mcp-servers", headers=mcp_env["usr"])).status_code == 403
    assert (
        await c.post(
            "/api/studio/mcp-servers",
            headers=mcp_env["des"],
            json={"name": "X", "slug": "x_srv", "scope": "tenant", "endpoint_url": "https://example.com/mcp", "auth_type": "none"},
        )
    ).status_code == 403
    # Tenant admin cannot create generic server
    assert (
        await c.post(
            "/api/studio/mcp-servers",
            headers=mcp_env["ta"],
            json={"name": "Gen", "slug": "gen_srv", "scope": "generic", "endpoint_url": "https://example.com/mcp", "auth_type": "none"},
        )
    ).status_code == 403

    # SSRF / loopback / self-loop / reserved header rejected
    for bad_url in (
        "http://localhost:8000/mcp",
        "https://169.254.169.254/latest/meta-data",
        "https://gw.example.com/api/mcp",
    ):
        resp = await c.post(
            "/api/studio/mcp-servers",
            headers=mcp_env["ta"],
            json={"name": "Bad", "slug": "bad_srv", "scope": "tenant", "endpoint_url": bad_url, "auth_type": "none"},
        )
        assert resp.status_code == 400, (bad_url, resp.text)

    bad_hdr = await c.post(
        "/api/studio/mcp-servers",
        headers=mcp_env["ta"],
        json={
            "name": "Bad Hdr",
            "slug": "bad_hdr",
            "scope": "tenant",
            "endpoint_url": "https://api.example.com/mcp",
            "auth_type": "api_key_header",
            "auth_header_name": "X-Tenant-Id",
            "auth_secret": "s3cr3t",
        },
    )
    assert bad_hdr.status_code == 400

    # BYOC: cannot enable tenant server with auth != none and no secret
    no_secret = await c.post(
        "/api/studio/mcp-servers",
        headers=mcp_env["ta"],
        json={"name": "NoSec", "slug": "nosec_srv", "scope": "tenant", "endpoint_url": "https://api.example.com/mcp", "auth_type": "bearer", "is_enabled": True},
    )
    assert no_secret.status_code == 400

    # Tenant A & B can use same slug independently (no cross-tenant leakage)
    ok_a = await c.post(
        "/api/studio/mcp-servers",
        headers=mcp_env["ta"],
        json={"name": "CRM A", "slug": "crm_mcp", "scope": "tenant", "endpoint_url": "https://crm-a.example.com/mcp", "auth_type": "none"},
    )
    ok_b = await c.post(
        "/api/studio/mcp-servers",
        headers=mcp_env["tb"],
        json={"name": "CRM B", "slug": "crm_mcp", "scope": "tenant", "endpoint_url": "https://crm-b.example.com/mcp", "auth_type": "none"},
    )
    assert ok_a.status_code == 201 and ok_b.status_code == 201
    assert ok_a.json()["is_enabled"] is False
    assert ok_b.json()["is_enabled"] is False
    srv_a_id = ok_a.json()["id"]

    # Cross-tenant delete blocked
    assert (await c.delete(f"/api/studio/mcp-servers/{srv_a_id}", headers=mcp_env["tb"])).status_code == 403

    # Hard delete works + audit row survives
    assert (await c.delete(f"/api/studio/mcp-servers/{srv_a_id}", headers=mcp_env["ta"])).status_code == 200
    async with mcp_env["session"]() as db:
        logs = (await db.execute(select(McpServerAuditLogDB).where(McpServerAuditLogDB.action == "server.deleted"))).scalars().all()
        assert len(logs) == 1
