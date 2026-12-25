"""Tests for External MCP OAuth 2.0 (EPIC-MCP-001 / STORY-MCP-007 / Issue #16)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.studio import mcp_oauth_service, mcp_servers_service
from app.api.studio.mcp_oauth_service import (
    McpOAuthAppCreateRequest,
    McpOAuthAppUpdateRequest,
    McpOAuthAuthorizeRequest,
    McpOAuthDisconnectRequest,
)
from app.api.studio.mcp_server_schemas import CreateMcpServerRequest
from app.core.types.users import User
from app.models.db_models import (
    Base,
    CustomerDB,
    McpOAuthAppDB,
    McpOAuthConnectionDB,
    McpServerAuditLogDB,
    McpServerDB,
)


def _user(*, user_id: str, role: str, customer_id: str | None) -> User:
    return User(
        id=user_id,
        email=f"{user_id}@test.local",
        role=role,
        role_type=role,
        customer_id=customer_id,
        is_system_admin=(role == "system_admin"),
        permissions=["studio:hub:view", "studio:hub:tools", "studio:hub:manage"] if role != "workflow_designer" else ["studio:hub:view"],
    )


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with Session() as session:
        session.add(CustomerDB(id="tenant-a", name="Tenant A"))
        session.add(CustomerDB(id="tenant-b", name="Tenant B"))
        await session.commit()
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_multiple_named_oauth_apps_per_tenant_and_rbac(db_session: AsyncSession):
    admin_a = _user(user_id="admin-a", role="tenant_admin", customer_id="tenant-a")
    admin_b = _user(user_id="admin-b", role="tenant_admin", customer_id="tenant-b")
    designer_a = _user(user_id="des-a", role="workflow_designer", customer_id="tenant-a")

    # Tenant A creates two distinct named OAuth apps with different client_id/client_secret
    app1 = await mcp_oauth_service.create_oauth_app(
        db_session,
        admin_a,
        McpOAuthAppCreateRequest(
            name="Support Gmail App",
            provider_preset="google",
            auth_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            revocation_url="https://oauth2.googleapis.com/revoke",
            scopes="openid email gmail.readonly",
            client_id="client-id-support-1234",
            client_secret="super-secret-support",
        ),
    )
    app2 = await mcp_oauth_service.create_oauth_app(
        db_session,
        admin_a,
        McpOAuthAppCreateRequest(
            name="Legal Drive App",
            provider_preset="google",
            auth_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            scopes="openid email drive.readonly",
            client_id="client-id-legal-5678",
            client_secret="super-secret-legal",
        ),
    )

    assert app1.id != app2.id
    assert app1.client_id_hint == "••••1234"
    assert app2.client_id_hint == "••••5678"
    assert "super-secret-support" not in json.dumps(app1.model_dump())
    assert "client-id-support-1234" not in json.dumps(app1.model_dump())

    # Verify DB stores ciphertext, not plaintext
    raw_app = (await db_session.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == app1.id))).scalar_one()
    assert "client-id-support-1234" not in raw_app.client_id_encrypted
    assert "super-secret-support" not in (raw_app.client_secret_encrypted or "")

    # Designer cannot list/create OAuth apps
    with pytest.raises(HTTPException) as exc_des:
        await mcp_oauth_service.list_oauth_apps(db_session, designer_a)
    assert exc_des.value.status_code == 403

    # Tenant B cannot access Tenant A's OAuth app
    with pytest.raises(HTTPException) as exc_cross:
        await mcp_oauth_service.update_oauth_app(
            db_session,
            admin_b,
            app1.id,
            McpOAuthAppUpdateRequest(name="Hijacked"),
        )
    assert exc_cross.value.status_code == 403


@pytest.mark.asyncio
async def test_oauth_authorize_callback_refresh_expiry_and_disconnect(db_session: AsyncSession):
    admin_a = _user(user_id="admin-a", role="tenant_admin", customer_id="tenant-a")
    app = await mcp_oauth_service.create_oauth_app(
        db_session,
        admin_a,
        McpOAuthAppCreateRequest(
            name="Workspace App",
            provider_preset="google",
            auth_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            revocation_url="https://oauth2.googleapis.com/revoke",
            scopes="openid email",
            use_pkce=True,
            client_id="cid-workspace-9999",
            client_secret="csec-workspace",
        ),
    )
    srv = await mcp_servers_service.create_mcp_server(
        db_session,
        admin_a,
        CreateMcpServerRequest(
            name="Gmail MCP",
            slug="gmail_mcp",
            scope="tenant",
            endpoint_url="https://mcp.example.com/v1/mcp",
            auth_type="oauth2",
            oauth_app_id=app.id,
        ),
    )

    # 1. Start authorize flow (PKCE + state)
    auth_res = await mcp_oauth_service.start_oauth_authorize(
        db_session,
        admin_a,
        srv.id,
        McpOAuthAuthorizeRequest(),
        request_base_url="http://localhost:8000",
    )
    assert "code_challenge=" in auth_res.authorize_url
    assert "code_challenge_method=S256" in auth_res.authorize_url
    assert "state=" in auth_res.authorize_url

    from urllib.parse import parse_qs, urlparse
    state = parse_qs(urlparse(auth_res.authorize_url).query)["state"][0]

    # 2. Callback exchanges code -> stores encrypted bearer + refresh tokens
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "access_token": "tok-initial-111",
        "refresh_token": "ref-initial-222",
        "expires_in": 3600,
        "token_type": "Bearer",
    }
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client

    with (
        patch("app.api.studio.mcp_oauth_service._validate_backend_oauth_target", new=AsyncMock()),
        patch("app.api.studio.mcp_oauth_service.httpx.AsyncClient", return_value=mock_cm),
    ):
        html_out = await mcp_oauth_service.handle_oauth_callback(db_session, code="auth-code-1", state=state)
    assert "MCP_OAUTH_CONNECTED" in html_out

    # Replay state fails
    with pytest.raises(HTTPException) as exc_replay:
        await mcp_oauth_service.handle_oauth_callback(db_session, code="auth-code-1", state=state)
    assert exc_replay.value.status_code == 400

    # Verify token encrypted in DB
    conn = (
        await db_session.execute(
            select(McpOAuthConnectionDB).where(
                McpOAuthConnectionDB.server_id == srv.id,
                McpOAuthConnectionDB.customer_id == "tenant-a",
            )
        )
    ).scalar_one()
    assert conn.status == "connected"
    assert "tok-initial-111" not in (conn.access_token_encrypted or "")
    assert "ref-initial-222" not in (conn.refresh_token_encrypted or "")

    # 3. Rotating client_secret (same client_id) keeps connection connected
    await mcp_oauth_service.update_oauth_app(
        db_session,
        admin_a,
        app.id,
        McpOAuthAppUpdateRequest(client_secret="csec-rotated"),
    )
    await db_session.refresh(conn)
    assert conn.status == "connected"

    # 4. Resolve valid token strictly for admin-a (other users must fail closed with 401)
    srv_db = (await db_session.execute(select(McpServerDB).where(McpServerDB.id == srv.id))).scalar_one()
    tok = await mcp_oauth_service.resolve_oauth_bearer_token(
        db_session, server=srv_db, customer_id="tenant-a", oauth_app_id=app.id, user_id="admin-a"
    )
    assert tok == "tok-initial-111"

    with pytest.raises(HTTPException) as exc_other_user:
        await mcp_oauth_service.resolve_oauth_bearer_token(
            db_session, server=srv_db, customer_id="tenant-a", oauth_app_id=app.id, user_id="user-b"
        )
    assert exc_other_user.value.status_code == 401

    # 5. Proactive refresh when expiring soon
    conn.expires_at = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
    await db_session.commit()
    mock_resp_ref = MagicMock(status_code=200)
    mock_resp_ref.json.return_value = {"access_token": "tok-refreshed-333", "expires_in": 3600}
    mock_client.post = AsyncMock(return_value=mock_resp_ref)
    with (
        patch("app.api.studio.mcp_oauth_service._validate_backend_oauth_target", new=AsyncMock()),
        patch("app.api.studio.mcp_oauth_service.httpx.AsyncClient", return_value=mock_cm),
    ):
        tok2 = await mcp_oauth_service.resolve_oauth_bearer_token(
            db_session, server=srv_db, customer_id="tenant-a", oauth_app_id=app.id, user_id="admin-a"
        )
    assert tok2 == "tok-refreshed-333"

    # 6. Disconnect calls revocation_url, purges tokens, preserves OAuth app
    mock_rev = MagicMock(status_code=200)
    mock_client.post = AsyncMock(return_value=mock_rev)
    with (
        patch("app.api.studio.mcp_oauth_service._validate_backend_oauth_target", new=AsyncMock()),
        patch("app.api.studio.mcp_oauth_service.httpx.AsyncClient", return_value=mock_cm),
    ):
        disc = await mcp_oauth_service.disconnect_mcp_server_oauth(
            db_session, admin_a, srv.id, McpOAuthDisconnectRequest()
        )
    assert disc.status == "disconnected"
    assert disc.revoked_upstream is True
    await db_session.refresh(conn)
    assert conn.access_token_encrypted is None
    assert conn.refresh_token_encrypted is None

    # App still exists for easy reconnect
    apps_after = await mcp_oauth_service.list_oauth_apps(db_session, admin_a)
    assert apps_after.total == 1

    # Audit log recorded
    actions = {
        r.action
        for r in (
            await db_session.execute(
                select(McpServerAuditLogDB).where(McpServerAuditLogDB.customer_id == "tenant-a")
            )
        )
        .scalars()
        .all()
    }
    assert {"oauth_app_created", "oauth_connected", "oauth_disconnected"}.issubset(actions)


@pytest.mark.asyncio
async def test_client_id_change_and_expired_token_without_refresh_mark_needs_reauth(db_session: AsyncSession):
    admin_a = _user(user_id="admin-a", role="tenant_admin", customer_id="tenant-a")
    app = await mcp_oauth_service.create_oauth_app(
        db_session,
        admin_a,
        McpOAuthAppCreateRequest(
            name="Bearer Browser App",
            provider_preset="custom",
            auth_url="https://auth.example.com/authorize",
            token_url="https://auth.example.com/token",
            client_id="cid-old-1111",
            client_secret="sec-1",
        ),
    )
    srv = await mcp_servers_service.create_mcp_server(
        db_session,
        admin_a,
        CreateMcpServerRequest(
            name="Custom OAuth MCP",
            slug="custom_oauth_mcp",
            scope="tenant",
            endpoint_url="https://mcp.example.com/v1/mcp",
            auth_type="oauth2",
            oauth_app_id=app.id,
        ),
    )

    # Seed connected token with NO refresh_token and expired timestamp
    conn = McpOAuthConnectionDB(
        server_id=srv.id,
        customer_id="tenant-a",
        oauth_app_id=app.id,
        client_id_fingerprint=mcp_oauth_service._client_id_fingerprint("cid-old-1111"),
        status="connected",
        access_token_encrypted=mcp_servers_service.encrypt_secret("expired-bearer"),
        refresh_token_encrypted=None,
        expires_at=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
    )
    db_session.add(conn)
    await db_session.commit()

    srv_db = (await db_session.execute(select(McpServerDB).where(McpServerDB.id == srv.id))).scalar_one()
    with pytest.raises(HTTPException) as exc_exp:
        await mcp_oauth_service.resolve_oauth_bearer_token(
            db_session, server=srv_db, customer_id="tenant-a", oauth_app_id=app.id
        )
    assert exc_exp.value.status_code == 401
    await db_session.refresh(conn)
    await db_session.refresh(srv_db)
    assert conn.status == "needs_reauth"
    assert srv_db.health_status == "needs_reauth"
    assert conn.access_token_encrypted is None

    # Now re-seed connected token and change client_id -> must invalidate to needs_reauth
    conn.status = "connected"
    conn.access_token_encrypted = mcp_servers_service.encrypt_secret("fresh-bearer")
    conn.expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    await db_session.commit()

    await mcp_oauth_service.update_oauth_app(
        db_session,
        admin_a,
        app.id,
        McpOAuthAppUpdateRequest(client_id="cid-new-2222"),
    )
    await db_session.refresh(conn)
    assert conn.status == "needs_reauth"
    assert conn.access_token_encrypted is None
