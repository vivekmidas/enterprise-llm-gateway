"""
Tests for GET /api/mcp/details (tenant-scoped MCP connection details & tool discovery).

Verifies:
- 401 when unauthenticated
- 403 when missing studio:hub:mcp_call permission
- 200 returns endpoint metadata, snippets, and matches tools/list for caller's tenant
- 403 when a non-system-admin attempts to pass another tenant's customer_id
- 200 when a system_admin passes customer_id to inspect a specific tenant
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app
from app.models.db_models import CustomerDB, PermissionDB, RoleDB, RolePermissionDB, UserDB


@pytest_asyncio.fixture
async def mcp_details_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    TestSession = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with TestSession() as session:
        t1 = CustomerDB(id="cust-a", name="Tenant A", domain="general")
        t2 = CustomerDB(id="cust-b", name="Tenant B", domain="general")
        role_mcp = RoleDB(id="role-mcp", role_name="mcp_user", role_type="tenant_user", customer_id="cust-a")
        role_no_mcp = RoleDB(id="role-plain", role_name="plain_user", role_type="tenant_user", customer_id="cust-a")
        role_sys = RoleDB(id="role-sys", role_name="system_admin", role_type="system_admin", customer_id=None)
        perm_mcp = PermissionDB(
            id="studio:hub:mcp_call",
            module="studio",
            submodule="hub",
            action="mcp_call",
            label="MCP Call",
        )
        rp_mcp = RolePermissionDB(
            id="rp-mcp",
            role_id="role-mcp",
            permission_id="studio:hub:mcp_call",
            allowed_methods=["POST", "GET"],
        )
        u_mcp = UserDB(
            id="u-mcp",
            email_id="mcp@a.example",
            username="mcp_a",
            password="hashed-password",
            role="mcp_user",
            role_id="role-mcp",
            customer_id="cust-a",
            status="active",
        )
        u_plain = UserDB(
            id="u-plain",
            email_id="plain@a.example",
            username="plain_a",
            password="hashed-password",
            role="plain_user",
            role_id="role-plain",
            customer_id="cust-a",
            status="active",
        )
        u_sys = UserDB(
            id="u-sys",
            email_id="sys@gw.example",
            username="sysadmin",
            password="hashed-password",
            role="system_admin",
            role_id="role-sys",
            customer_id=None,
            status="active",
        )
        session.add_all([t1, t2, role_mcp, role_no_mcp, role_sys, perm_mcp, rp_mcp, u_mcp, u_plain, u_sys])
        await session.commit()

    async def override_get_db():
        async with TestSession() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db

    tokens = {
        "mcp_a": create_access_token({
            "sub": "u-mcp",
            "email": "mcp@a.example",
            "role": "mcp_user",
            "role_type": "tenant_user",
            "customer_id": "cust-a",
        }),
        "plain_a": create_access_token({
            "sub": "u-plain",
            "email": "plain@a.example",
            "role": "plain_user",
            "role_type": "tenant_user",
            "customer_id": "cust-a",
        }),
        "sys": create_access_token({
            "sub": "u-sys",
            "email": "sys@gw.example",
            "role": "system_admin",
            "role_type": "system_admin",
            "customer_id": None,
        }),
    }

    try:
        yield tokens
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mcp_details_requires_auth(mcp_details_env):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.get("/api/mcp/details")
        assert res.status_code in (401, 403)


@pytest.mark.asyncio
async def test_mcp_details_requires_permission(mcp_details_env):
    headers = {"Authorization": f"Bearer {mcp_details_env['plain_a']}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.get("/api/mcp/details", headers=headers)
        assert res.status_code == 403


@pytest.mark.asyncio
async def test_mcp_details_tenant_user_success(mcp_details_env):
    headers = {"Authorization": f"Bearer {mcp_details_env['mcp_a']}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.get("/api/mcp/details", headers=headers)
        assert res.status_code == 200
        body = res.json()
        assert body["endpoint_url"] == "http://testserver/api/mcp"
        assert body["endpoint_path"] == "/api/mcp"
        assert body["transport"] == "streamable-http"
        assert body["protocol_version"] == "2025-06-18"
        assert body["tenant_id"] == "cust-a"
        assert "tools" in body and isinstance(body["tools"], list)
        assert body["tools_count"] == len(body["tools"])
        assert "mcp_json" in body["snippets"]
        assert "curl_tools_list" in body["snippets"]


@pytest.mark.asyncio
async def test_mcp_details_blocks_cross_tenant_query(mcp_details_env):
    headers = {"Authorization": f"Bearer {mcp_details_env['mcp_a']}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.get("/api/mcp/details?customer_id=cust-b", headers=headers)
        assert res.status_code == 403


@pytest.mark.asyncio
async def test_mcp_details_sysadmin_can_inspect_tenant(mcp_details_env):
    headers = {"Authorization": f"Bearer {mcp_details_env['sys']}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.get("/api/mcp/details?customer_id=cust-a", headers=headers)
        assert res.status_code == 200
        assert res.json()["tenant_id"] == "cust-a"
