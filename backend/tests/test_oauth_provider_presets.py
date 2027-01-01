"""Tests for central DB-backed OAuth provider presets (Issue #84)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.studio import mcp_oauth_service
from app.api.studio.mcp_oauth_service import (
    McpOAuthAppCreateRequest,
    McpOAuthAppUpdateRequest,
    McpOAuthPresetCreateRequest,
    McpOAuthPresetUpdateRequest,
)
from app.core.types.users import User
from app.db.migrations import DEFAULT_OAUTH_PROVIDER_PRESETS, seed_oauth_provider_presets
from app.models.db_models import Base, CustomerDB, McpOAuthAppDB, OAuthProviderPresetDB


def _user(*, user_id: str, role: str, customer_id: str | None) -> User:
    return User(
        id=user_id,
        email=f"{user_id}@test.local",
        role=role,
        role_type=role,
        customer_id=customer_id,
        is_system_admin=(role == "system_admin"),
        permissions=["studio:hub:view", "studio:hub:manage"],
    )


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with Session() as session:
        session.add(CustomerDB(id="tenant-a", name="Tenant A"))
        await session.commit()
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_auto_seed_and_idempotent_preserve_admin_edits(db_session: AsyncSession):
    sys_admin = _user(user_id="sys-1", role="system_admin", customer_id=None)
    tenant_admin = _user(user_id="ta-1", role="tenant_admin", customer_id="tenant-a")

    presets = await mcp_oauth_service.list_oauth_presets(db_session, tenant_admin)
    assert len(presets) == len(DEFAULT_OAUTH_PROVIDER_PRESETS)
    assert {p.key for p in presets} == {p["key"] for p in DEFAULT_OAUTH_PROVIDER_PRESETS}

    # Admin customizes google preset label and disables apple.
    updated = await mcp_oauth_service.update_oauth_preset(
        db_session,
        sys_admin,
        "google",
        McpOAuthPresetUpdateRequest(label="Google Enterprise SSO"),
    )
    assert updated.label == "Google Enterprise SSO"
    await mcp_oauth_service.update_oauth_preset(
        db_session,
        sys_admin,
        "apple",
        McpOAuthPresetUpdateRequest(is_enabled=False),
    )

    # Re-running non-forced seed must preserve admin edits.
    seeded_count = await seed_oauth_provider_presets(db_session, force=False)
    assert seeded_count == 0
    row_google = (
        await db_session.execute(select(OAuthProviderPresetDB).where(OAuthProviderPresetDB.key == "google"))
    ).scalar_one()
    assert row_google.label == "Google Enterprise SSO"

    # Tenant only sees enabled presets; system_admin with include_disabled sees all.
    tenant_visible = await mcp_oauth_service.list_oauth_presets(db_session, tenant_admin, include_disabled=False)
    assert "apple" not in {p.key for p in tenant_visible}
    admin_all = await mcp_oauth_service.list_oauth_presets(db_session, sys_admin, include_disabled=True)
    assert "apple" in {p.key for p in admin_all}

    # Force seed restores canonical defaults.
    forced_count = await seed_oauth_provider_presets(db_session, force=True)
    assert forced_count == len(DEFAULT_OAUTH_PROVIDER_PRESETS)
    await db_session.refresh(row_google)
    assert row_google.label == "Google / Workspace"


@pytest.mark.asyncio
async def test_preset_rbac_and_validation(db_session: AsyncSession):
    sys_admin = _user(user_id="sys-1", role="system_admin", customer_id=None)
    tenant_admin = _user(user_id="ta-1", role="tenant_admin", customer_id="tenant-a")
    designer = _user(user_id="des-1", role="workflow_designer", customer_id="tenant-a")

    for actor in (tenant_admin, designer):
        with pytest.raises(HTTPException) as exc_inc:
            await mcp_oauth_service.list_oauth_presets(db_session, actor, include_disabled=True)
        assert exc_inc.value.status_code == 403

        with pytest.raises(HTTPException) as exc_c:
            await mcp_oauth_service.create_oauth_preset(
                db_session,
                actor,
                McpOAuthPresetCreateRequest(key="salesforce", label="Salesforce"),
            )
        assert exc_c.value.status_code == 403

        with pytest.raises(HTTPException) as exc_u:
            await mcp_oauth_service.update_oauth_preset(
                db_session,
                actor,
                "google",
                McpOAuthPresetUpdateRequest(label="Nope"),
            )
        assert exc_u.value.status_code == 403

        with pytest.raises(HTTPException) as exc_d:
            await mcp_oauth_service.delete_oauth_preset(db_session, actor, "google")
        assert exc_d.value.status_code == 403

        with pytest.raises(HTTPException) as exc_s:
            await mcp_oauth_service.seed_oauth_presets_action(db_session, actor)
        assert exc_s.value.status_code == 403

    # Reject unknown fields (extra="forbid")
    with pytest.raises(ValidationError):
        McpOAuthPresetCreateRequest(key="sf", label="SF", unexpected="boom")  # type: ignore[call-arg]

    # Reject invalid key, wildcard URL, and bad allowed_hosts
    with pytest.raises(HTTPException) as exc_key:
        await mcp_oauth_service.create_oauth_preset(
            db_session,
            sys_admin,
            McpOAuthPresetCreateRequest(key="Bad Key!", label="Bad"),
        )
    assert exc_key.value.status_code == 400

    with pytest.raises(HTTPException) as exc_wild:
        await mcp_oauth_service.create_oauth_preset(
            db_session,
            sys_admin,
            McpOAuthPresetCreateRequest(key="wild", label="Wild", auth_url="https://*.example.com/auth"),
        )
    assert exc_wild.value.status_code == 400

    with pytest.raises(HTTPException) as exc_host:
        await mcp_oauth_service.create_oauth_preset(
            db_session,
            sys_admin,
            McpOAuthPresetCreateRequest(key="badhost", label="Bad Host", allowed_hosts=["https://evil.com/path"]),
        )
    assert exc_host.value.status_code == 400

    # Placeholder template URLs are allowed
    tpl = await mcp_oauth_service.create_oauth_preset(
        db_session,
        sys_admin,
        McpOAuthPresetCreateRequest(
            key="auth0_custom",
            label="Auth0 Tenant",
            auth_url="https://<tenant>.auth0.com/authorize",
            token_url="https://<tenant>.auth0.com/oauth/token",
            default_scopes="openid profile email",
            hint="Replace <tenant> with your Auth0 domain.",
        ),
    )
    assert tpl.key == "auth0_custom"
    assert tpl.hint == "Replace <tenant> with your Auth0 domain."

    # Duplicate key -> 409; missing key -> 404
    with pytest.raises(HTTPException) as exc_dup:
        await mcp_oauth_service.create_oauth_preset(
            db_session,
            sys_admin,
            McpOAuthPresetCreateRequest(key="auth0_custom", label="Dup"),
        )
    assert exc_dup.value.status_code == 409

    with pytest.raises(HTTPException) as exc_404:
        await mcp_oauth_service.update_oauth_preset(
            db_session,
            sys_admin,
            "does-not-exist",
            McpOAuthPresetUpdateRequest(label="Missing"),
        )
    assert exc_404.value.status_code == 404

    with pytest.raises(HTTPException) as exc_del_404:
        await mcp_oauth_service.delete_oauth_preset(db_session, sys_admin, "does-not-exist")
    assert exc_del_404.value.status_code == 404


@pytest.mark.asyncio
async def test_editing_or_deleting_preset_does_not_break_existing_tenant_oauth_app(db_session: AsyncSession):
    sys_admin = _user(user_id="sys-1", role="system_admin", customer_id=None)
    tenant_admin = _user(user_id="ta-1", role="tenant_admin", customer_id="tenant-a")

    await mcp_oauth_service.create_oauth_preset(
        db_session,
        sys_admin,
        McpOAuthPresetCreateRequest(
            key="salesforce",
            label="Salesforce",
            auth_url="https://login.salesforce.com/services/oauth2/authorize",
            token_url="https://login.salesforce.com/services/oauth2/token",
            default_scopes="api refresh_token",
            allowed_hosts=["login.salesforce.com"],
        ),
    )

    # Non-dev mix-up guard rejects mismatched host against DB preset allowed_hosts.
    with patch("app.api.studio.mcp_oauth_service._is_dev_mode", return_value=False):
        with pytest.raises(HTTPException) as exc_mixup:
            await mcp_oauth_service.create_oauth_app(
                db_session,
                tenant_admin,
                McpOAuthAppCreateRequest(
                    name="Bad SF",
                    provider_preset="salesforce",
                    auth_url="https://evil.example.com/authorize",
                    token_url="https://login.salesforce.com/services/oauth2/token",
                    client_id="sf-client-bad",
                    client_secret="sf-secret-bad",
                ),
            )
        assert exc_mixup.value.status_code == 400

        # Valid tenant app copies snapshot fields from preset.
        app = await mcp_oauth_service.create_oauth_app(
            db_session,
            tenant_admin,
            McpOAuthAppCreateRequest(
                name="Prod Salesforce App",
                provider_preset="salesforce",
                auth_url="https://login.salesforce.com/services/oauth2/authorize",
                token_url="https://login.salesforce.com/services/oauth2/token",
                scopes="api refresh_token",
                client_id="sf-client-123456",
                client_secret="sf-secret-value",
            ),
        )

    original_auth = app.auth_url
    original_token = app.token_url
    original_scopes = app.scopes

    # System admin changes preset URLs and allowed_hosts, then deletes the preset.
    await mcp_oauth_service.update_oauth_preset(
        db_session,
        sys_admin,
        "salesforce",
        McpOAuthPresetUpdateRequest(
            auth_url="https://new-idp.salesforce.com/authorize",
            token_url="https://new-idp.salesforce.com/token",
            allowed_hosts=["new-idp.salesforce.com"],
        ),
    )
    del_res = await mcp_oauth_service.delete_oauth_preset(db_session, sys_admin, "salesforce")
    assert del_res == {"key": "salesforce", "deleted": True}

    # Existing tenant OAuth app snapshot is completely intact.
    stored = (
        await db_session.execute(select(McpOAuthAppDB).where(McpOAuthAppDB.id == app.id))
    ).scalar_one()
    assert stored.auth_url == original_auth
    assert stored.token_url == original_token
    assert stored.scopes == original_scopes
    assert stored.provider_preset == "salesforce"

    # Unrelated updates (even when UI submits unchanged URLs/preset) still succeed
    # both after preset allowed_hosts changes AND after preset deletion.
    with patch("app.api.studio.mcp_oauth_service._is_dev_mode", return_value=False):
        renamed = await mcp_oauth_service.update_oauth_app(
            db_session,
            tenant_admin,
            app.id,
            McpOAuthAppUpdateRequest(
                name="Prod Salesforce App v2",
                provider_preset="salesforce",
                auth_url=original_auth,
                token_url=original_token,
                client_secret="rotated-secret",
            ),
        )
    assert renamed.name == "Prod Salesforce App v2"
    assert renamed.auth_url == original_auth
    assert renamed.token_url == original_token

    # Changing preset allowed_hosts also does not block renaming an existing tenant app that resubmits unchanged URLs.
    await mcp_oauth_service.create_oauth_preset(
        db_session,
        sys_admin,
        McpOAuthPresetCreateRequest(
            key="salesforce",
            label="Salesforce v2",
            auth_url="https://new-idp.salesforce.com/authorize",
            token_url="https://new-idp.salesforce.com/token",
            allowed_hosts=["new-idp.salesforce.com"],
        ),
    )
    with patch("app.api.studio.mcp_oauth_service._is_dev_mode", return_value=False):
        renamed2 = await mcp_oauth_service.update_oauth_app(
            db_session,
            tenant_admin,
            app.id,
            McpOAuthAppUpdateRequest(
                name="Prod Salesforce App v3",
                provider_preset="salesforce",
                auth_url=original_auth,
                token_url=original_token,
            ),
        )
        assert renamed2.name == "Prod Salesforce App v3"
        # Actually changing auth_url to a host outside the updated preset's allowed_hosts still fails closed.
        with pytest.raises(HTTPException) as exc_changed:
            await mcp_oauth_service.update_oauth_app(
                db_session,
                tenant_admin,
                app.id,
                McpOAuthAppUpdateRequest(auth_url="https://evil.example.com/authorize"),
            )
        assert exc_changed.value.status_code == 400
