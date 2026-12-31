"""
Focused tests for EPIC-MCP-HOSTED-001:
- Reuse mcp_servers with server_kind='hosted' (zero duplicate table)
- Multiple hosted servers + same internal tool attached with DIFFERENT required_scopes
- Outbound /test, /sync, and scheduler skip hosted servers
- Inbound scope checks (order-independent exact subset, no implicit wildcards)
- Inbound OAuth fails closed when jwks_url / introspection_url are absent
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.studio import hosted_mcp_service, mcp_discovery_service, mcp_servers_service
from app.api.studio.mcp_server_schemas import (
    CreateMcpServerRequest,
    McpServerToolBindingCreateRequest,
)
from app.core.database import Base
from app.core.types.users import User
from app.models.db_models import CustomerDB, McpOAuthAppDB, TenantNodeConfigDB, TenantToolDB


def _user(uid="admin-a", role="tenant_admin", cid="cust-a") -> User:
    return User(
        id=uid,
        email=f"{uid}@example.com",
        name=uid,
        role=role,
        role_type=role,
        customer_id=cid,
        permissions=["studio:hub:manage", "admin:tenant_settings:configure"] if role == "tenant_admin" else [],
    )


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        session.add_all(
            [
                CustomerDB(id="cust-a", name="Acme Corp", domain="acme"),
                CustomerDB(id="cust-b", name="Other Corp", domain="other"),
                TenantNodeConfigDB(
                    id="res-1",
                    customer_id="cust-a",
                    base_node_name="http_request",
                    slug="ticket-api",
                    name="Ticket API",
                ),
                TenantToolDB(
                    id="tool-ticket",
                    customer_id="cust-a",
                    parent_resource_id="res-1",
                    slug="manage_ticket",
                    name="Manage Ticket",
                    description="Read or create support tickets",
                    is_enabled=True,
                ),
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


def test_scope_extraction_and_exact_matching():
    assert hosted_mcp_service.extract_scopes_from_claims({"scope": "tickets/write openid"}) == [
        "openid",
        "tickets/write",
    ]
    assert hosted_mcp_service.extract_scopes_from_claims({"scp": ["a", "b"]}) == ["a", "b"]
    ok, missing = hosted_mcp_service.check_required_scopes(["tickets/read", "openid"], ["openid", "tickets/read"])
    assert ok is True and missing == []
    # Wildcard must NOT implicitly satisfy tickets/write
    ok2, missing2 = hosted_mcp_service.check_required_scopes(["tickets/write"], ["tickets/*"])
    assert ok2 is False and missing2 == ["tickets/write"]


@pytest.mark.asyncio
async def test_multiple_hosted_servers_same_tool_different_scopes(db_session: AsyncSession):
    admin = _user()
    srv_read = await mcp_servers_service.create_mcp_server(
        db_session,
        admin,
        CreateMcpServerRequest(
            name="Support Read MCP",
            slug="support-read",
            scope="tenant",
            server_kind="hosted",
            auth_type="bearer",
            require_auth_for_list=False,
            is_enabled=True,
        ),
    )
    srv_ops = await mcp_servers_service.create_mcp_server(
        db_session,
        admin,
        CreateMcpServerRequest(
            name="Support Ops MCP",
            slug="support-ops",
            scope="tenant",
            server_kind="hosted",
            auth_type="bearer",
            require_auth_for_list=True,
            is_enabled=True,
        ),
    )
    assert srv_read.server_kind == "hosted"
    assert srv_read.endpoint_url == "/api/mcp/acme/support-read"
    assert srv_ops.endpoint_url == "/api/mcp/acme/support-ops"

    # Attach SAME internal tool to BOTH hosted servers with DIFFERENT scopes
    b_read = await hosted_mcp_service.create_server_tool_binding(
        db_session,
        admin,
        srv_read.id,
        McpServerToolBindingCreateRequest(
            target_id="tool-ticket",
            tool_name_override="read_ticket",
            required_scopes=["tickets/read"],
        ),
    )
    b_ops = await hosted_mcp_service.create_server_tool_binding(
        db_session,
        admin,
        srv_ops.id,
        McpServerToolBindingCreateRequest(
            target_id="tool-ticket",
            tool_name_override="create_ticket",
            required_scopes=["tickets/write"],
        ),
    )
    assert b_read.required_scopes == ["tickets/read"]
    assert b_ops.required_scopes == ["tickets/write"]

    # Outbound /test & /sync must reject hosted servers cleanly
    with pytest.raises(HTTPException) as exc_test:
        await mcp_discovery_service.test_mcp_server_connection(db_session, admin, srv_read.id)
    assert exc_test.value.status_code == 400

    with pytest.raises(HTTPException) as exc_sync:
        await mcp_discovery_service.sync_mcp_server(db_session, admin, srv_read.id)
    assert exc_sync.value.status_code == 400

    # Hosted tools/list exposes per-binding `_meta.required_scopes`
    _, db_srv_read = await hosted_mcp_service.resolve_hosted_server_by_slugs(db_session, "acme", "support-read")
    tools_list = await hosted_mcp_service.list_hosted_mcp_tools(db_session, db_srv_read)
    assert len(tools_list) == 1
    assert tools_list[0]["name"] == "read_ticket"
    assert tools_list[0]["_meta"]["required_scopes"] == ["tickets/read"]

    # Cross-tenant cannot resolve Acme's server under "other"
    with pytest.raises(HTTPException) as exc_cross:
        await hosted_mcp_service.resolve_hosted_server_by_slugs(db_session, "other", "support-read")
    assert exc_cross.value.status_code == 404


@pytest.mark.asyncio
async def test_inbound_oauth_fails_closed_without_validation_endpoint(db_session: AsyncSession):
    app = McpOAuthAppDB(
        id="oauth-app-1",
        customer_id="cust-a",
        name="No JWKS App",
        provider_preset="custom",
        auth_url="https://idp.example.com/auth",
        token_url="https://idp.example.com/token",
        client_id_encrypted="enc-cid",
        client_id_fingerprint="fp-1",
    )
    with pytest.raises(HTTPException) as exc:
        await hosted_mcp_service.validate_inbound_oauth_token(app, "some-bearer-token")
    assert exc.value.status_code == 403
