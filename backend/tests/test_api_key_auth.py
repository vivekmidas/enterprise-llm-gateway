"""
===============================================================================
BLOCK COMMENT: TEST SUITE FOR TENANT API KEY MANAGEMENT & AUTH MIDDLEWARE
Module: backend/tests/test_api_key_auth.py
Reference: EPIC-AUTH-001 (Unified API Key Management & High-Performance Auth Middleware)
Description:
    Tests the complete API Key lifecycle:
    1. Cryptographic key generation, prefixing, and constant-time SHA-256 hashing.
    2. Tenant Admin CRUD endpoints (/admin/api-keys) with tenant boundary isolation.
    3. Headless M2M authentication via X-API-Key header.
    4. Dual authentication (X-API-Key + JWT Bearer) and cross-tenant rejection.
    5. Expiration, revocation, and workflow scope restrictions.
    Runs strictly in TESTDB (sqlite+aiosqlite:///:memory:).
===============================================================================
"""

import pytest
import pytest_asyncio
from datetime import datetime, timedelta
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.models.db_models import CustomerDB, UserDB, APIKeyDB, RoleDB, RolePermissionDB
from app.core.security.jwt import create_access_token
from app.core.security.api_keys import generate_api_key, hash_api_key, verify_api_key_hash
from app.main import app


@pytest_asyncio.fixture
async def setup_testdb_and_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    TestingSessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with TestingSessionLocal() as session:
        # Seed Customers
        cust_a = CustomerDB(id="tenant_100", name="Tenant Alpha")
        cust_b = CustomerDB(id="tenant_200", name="Tenant Beta")
        session.add_all([cust_a, cust_b])

        # Seed Roles & Role Permissions for Tenant Alpha
        role_runner = RoleDB(
            id="role_runner_100",
            customer_id="tenant_100",
            role_name="Workflow Automation Runner",
            role_type="custom",
            description="Dedicated automation role",
        )
        rp_exec = RolePermissionDB(
            id="rp_exec_1",
            role_id="role_runner_100",
            permission_id="workflows:builder:execute",
            allowed_methods=["POST"],
        )
        rp_catalog = RolePermissionDB(
            id="rp_cat_1",
            role_id="role_runner_100",
            permission_id="admin:nodes:view",
            allowed_methods=["GET"],
        )
        session.add_all([role_runner, rp_exec, rp_catalog])

        # Seed Users
        user_a = UserDB(
            id="user_alpha_admin",
            username="admin@alpha.com",
            email_id="admin@alpha.com",
            password="testpassword",
            name="Alpha Admin",
            role="tenant_admin",
            customer_id="tenant_100",
            status="active",
        )
        user_b = UserDB(
            id="user_beta_admin",
            username="admin@beta.com",
            email_id="admin@beta.com",
            password="testpassword",
            name="Beta Admin",
            role="tenant_admin",
            customer_id="tenant_200",
            status="active",
        )
        user_sys = UserDB(
            id="sysadmin_user",
            username="sysadmin@gateway.com",
            email_id="sysadmin@gateway.com",
            password="testpassword",
            name="System Admin",
            role="system_admin",
            customer_id=None,
            status="active",
        )
        session.add_all([user_a, user_b, user_sys])
        await session.commit()

    async def override_get_db():
        async with TestingSessionLocal() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield {
            "client": client,
            "session_factory": TestingSessionLocal,
            "user_a_id": "user_alpha_admin",
            "user_b_id": "user_beta_admin",
            "cust_a_id": "tenant_100",
            "cust_b_id": "tenant_200",
            "role_runner_id": "role_runner_100",
        }

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_crypto_key_generation_and_hashing():
    """Story 1.2: Verifies cryptographic key generation and SHA-256 hash properties."""
    plaintext, prefix, key_hash = generate_api_key()

    assert plaintext.startswith("gw_live_")
    assert len(plaintext) > 40
    assert prefix == plaintext[:16]
    assert len(key_hash) == 64  # SHA-256 hex string

    # Verify deterministic hash
    computed_hash = hash_api_key(plaintext)
    assert computed_hash == key_hash

    # Verify constant-time comparison
    assert verify_api_key_hash(plaintext, key_hash) is True
    assert verify_api_key_hash("gw_live_wrongtoken", key_hash) is False


@pytest.mark.asyncio
async def test_admin_api_key_crud_lifecycle(setup_testdb_and_client):
    """Story 1.4: Tests tenant admin API key generation, listing, updating, and revocation."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]

    token_a = create_access_token({
        "sub": env["user_a_id"],
        "user_id": env["user_a_id"],
        "role": "tenant_admin",
        "customer_id": env["cust_a_id"],
    })
    headers_a = {"Authorization": f"Bearer {token_a}"}

    # 1. Create API Key for Tenant A
    create_payload = {
        "name": "CRM Sync Service",
        "scopes": ["workflow:execute", "knowledge:ingest"],
        "allowed_workflow_ids": ["wf-crm-extract"],
        "rate_limit_rpm": 120,
    }
    res = await client.post("/admin/api-keys", json=create_payload, headers=headers_a)
    assert res.status_code == 201, res.text
    created = res.json()

    assert "plaintext_key" in created
    assert created["plaintext_key"].startswith("gw_live_")
    assert created["name"] == "CRM Sync Service"
    assert created["customer_id"] == env["cust_a_id"]
    assert created["key_prefix"].startswith("gw_live_")
    key_id = created["id"]
    plaintext_key = created["plaintext_key"]

    # 2. List API Keys as Tenant A
    res_list = await client.get("/admin/api-keys", headers=headers_a)
    assert res_list.status_code == 200
    keys = res_list.json()
    assert len(keys) == 1
    assert keys[0]["id"] == key_id
    assert "plaintext_key" not in keys[0]  # Secret must never be in list

    # 3. Update API Key (toggle inactive)
    res_patch = await client.patch(f"/admin/api-keys/{key_id}", json={"is_active": False}, headers=headers_a)
    assert res_patch.status_code == 200
    assert res_patch.json()["is_active"] is False

    # 4. Reactivate Key
    res_patch2 = await client.patch(f"/admin/api-keys/{key_id}", json={"is_active": True}, headers=headers_a)
    assert res_patch2.status_code == 200
    assert res_patch2.json()["is_active"] is True

    # 5. Delete / Revoke Key
    res_del = await client.delete(f"/admin/api-keys/{key_id}", headers=headers_a)
    assert res_del.status_code == 204

    # Verify deleted
    res_list_after = await client.get("/admin/api-keys", headers=headers_a)
    assert len(res_list_after.json()) == 0


@pytest.mark.asyncio
async def test_cross_tenant_admin_api_isolation(setup_testdb_and_client):
    """Verifies that Tenant B cannot see, modify, or delete Tenant A's API keys."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]

    token_a = create_access_token({
        "sub": env["user_a_id"],
        "user_id": env["user_a_id"],
        "role": "tenant_admin",
        "customer_id": env["cust_a_id"],
    })
    token_b = create_access_token({
        "sub": env["user_b_id"],
        "user_id": env["user_b_id"],
        "role": "tenant_admin",
        "customer_id": env["cust_b_id"],
    })

    # Tenant A creates key
    res = await client.post(
        "/admin/api-keys",
        json={"name": "Tenant A Secret Key"},
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert res.status_code == 201
    key_id = res.json()["id"]

    # Tenant B tries to list keys -> should not see Tenant A's key
    res_b_list = await client.get("/admin/api-keys", headers={"Authorization": f"Bearer {token_b}"})
    assert res_b_list.status_code == 200
    assert len(res_b_list.json()) == 0

    # Tenant B tries to delete Tenant A's key -> 404
    res_b_del = await client.delete(f"/admin/api-keys/{key_id}", headers={"Authorization": f"Bearer {token_b}"})
    assert res_b_del.status_code == 404


@pytest.mark.asyncio
async def test_headless_m2m_api_key_authentication(setup_testdb_and_client):
    """Story 1.3: Verifies headless M2M calls using X-API-Key without any JWT."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]

    # Generate an API key in DB for Tenant A
    plaintext, prefix, key_hash = generate_api_key()
    async with env["session_factory"]() as session:
        api_key = APIKeyDB(
            customer_id=env["cust_a_id"],
            user_id=env["user_a_id"],
            name="Headless Worker Key",
            key_prefix=prefix,
            key_hash=key_hash,
            scopes=["workflow:view", "workflow:execute"],
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    # Call /auth/me using X-API-Key header (pure M2M, no JWT)
    res = await client.get("/auth/me", headers={"X-API-Key": plaintext})
    assert res.status_code == 200
    user_info = res.json()
    assert user_info["role"] == "service_account"
    assert user_info["customer_id"] == env["cust_a_id"]
    assert user_info["name"] == "Headless Worker Key"

    # Call using Authorization: Bearer gw_live_...
    res_bearer = await client.get("/auth/me", headers={"Authorization": f"Bearer {plaintext}"})
    assert res_bearer.status_code == 200
    assert res_bearer.json()["role"] == "service_account"


@pytest.mark.asyncio
async def test_dual_authentication_matching_and_mismatch(setup_testdb_and_client):
    """Story 1.3: Verifies Dual-Auth mode (X-API-Key + JWT). Enforces matching customer_id."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]

    # Create API key for Tenant A
    plaintext_a, prefix_a, key_hash_a = generate_api_key()
    async with env["session_factory"]() as session:
        api_key = APIKeyDB(
            customer_id=env["cust_a_id"],
            user_id=env["user_a_id"],
            name="Dual Auth Test Key",
            key_prefix=prefix_a,
            key_hash=key_hash_a,
            scopes=["workflow:view", "workflow:execute"],
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    token_a = create_access_token({
        "sub": env["user_a_id"],
        "user_id": env["user_a_id"],
        "role": "tenant_admin",
        "customer_id": env["cust_a_id"],
    })
    token_b = create_access_token({
        "sub": env["user_b_id"],
        "user_id": env["user_b_id"],
        "role": "tenant_admin",
        "customer_id": env["cust_b_id"],
    })

    # 1. Matching Dual Auth (Tenant A key + Tenant A JWT) -> 200 OK
    res_valid = await client.get(
        "/auth/me",
        headers={
            "X-API-Key": plaintext_a,
            "Authorization": f"Bearer {token_a}",
        },
    )
    assert res_valid.status_code == 200
    assert res_valid.json()["customer_id"] == env["cust_a_id"]

    # 2. Mismatched Dual Auth (Tenant A key + Tenant B JWT) -> 403 Forbidden
    res_invalid = await client.get(
        "/auth/me",
        headers={
            "X-API-Key": plaintext_a,
            "Authorization": f"Bearer {token_b}",
        },
    )
    assert res_invalid.status_code == 403
    assert "Cross-tenant access denied" in res_invalid.text


@pytest.mark.asyncio
async def test_revoked_and_expired_api_keys_rejected(setup_testdb_and_client):
    """Verifies that revoked or expired keys return 401 Unauthorized."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]

    # Create an inactive key
    plain_inactive, pref_inact, hash_inact = generate_api_key()
    # Create an expired key
    plain_expired, pref_exp, hash_exp = generate_api_key()

    async with env["session_factory"]() as session:
        k_inact = APIKeyDB(
            customer_id=env["cust_a_id"],
            user_id=env["user_a_id"],
            name="Inactive Key",
            key_prefix=pref_inact,
            key_hash=hash_inact,
            scopes=["workflow:view"],
            is_active=False,
        )
        k_exp = APIKeyDB(
            customer_id=env["cust_a_id"],
            user_id=env["user_a_id"],
            name="Expired Key",
            key_prefix=pref_exp,
            key_hash=hash_exp,
            scopes=["workflow:view"],
            is_active=True,
            expires_at=datetime.utcnow() - timedelta(days=1),
        )
        session.add_all([k_inact, k_exp])
        await session.commit()

    # Test inactive key -> 401
    res_1 = await client.get("/workflows", headers={"X-API-Key": plain_inactive})
    assert res_1.status_code == 401

    # Test expired key -> 401
    res_2 = await client.get("/workflows", headers={"X-API-Key": plain_expired})
    assert res_2.status_code == 401


@pytest.mark.asyncio
async def test_system_admin_explicit_tenant_association(setup_testdb_and_client):
    """Verifies that API keys are explicitly associated with tenants, validated, and scoped."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]

    # Create system admin user & token
    sys_admin_token = create_access_token({
        "sub": "sysadmin_user",
        "user_id": "sysadmin_user",
        "role": "system_admin",
        "customer_id": None,
    })
    tenant_a_admin_token = create_access_token({
        "sub": env["user_a_id"],
        "user_id": env["user_a_id"],
        "role": "tenant_admin",
        "customer_id": env["cust_a_id"],
    })

    headers_sys = {"Authorization": f"Bearer {sys_admin_token}"}
    headers_tenant_a = {"Authorization": f"Bearer {tenant_a_admin_token}"}

    # 1. System admin creates key explicitly associated with Tenant Alpha (tenant_100)
    res = await client.post(
        "/admin/api-keys",
        json={
            "name": "Alpha Sys Created Key",
            "customer_id": env["cust_a_id"],
            "scopes": ["workflow:execute"],
        },
        headers=headers_sys,
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["customer_id"] == env["cust_a_id"]
    assert data["customer_name"] == "Tenant Alpha"
    assert "plaintext_key" in data

    # 2. System admin tries to create key for non-existent customer -> 404
    res_invalid = await client.post(
        "/admin/api-keys",
        json={
            "name": "Ghost Key",
            "customer_id": "ghost_customer_999",
        },
        headers=headers_sys,
    )
    assert res_invalid.status_code == 404

    # 3. Tenant A admin attempts to associate key with Tenant B -> 403 Forbidden
    res_forbidden = await client.post(
        "/admin/api-keys",
        json={
            "name": "Cross Tenant Key Attempt",
            "customer_id": env["cust_b_id"],
        },
        headers=headers_tenant_a,
    )
    assert res_forbidden.status_code == 403

    # 4. List keys as system admin with customer_id filter
    res_list = await client.get(f"/admin/api-keys?customer_id={env['cust_a_id']}", headers=headers_sys)
    assert res_list.status_code == 200
    listed_keys = res_list.json()
    assert len(listed_keys) >= 1
    assert all(k["customer_id"] == env["cust_a_id"] for k in listed_keys)
    assert listed_keys[0]["customer_name"] == "Tenant Alpha"


@pytest.mark.asyncio
async def test_role_based_api_key_lifecycle_and_permission_resolution(setup_testdb_and_client):
    """Verifies that API keys bind to roles, reject invalid roles, and resolve RBAC permissions."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]

    token_a = create_access_token({
        "sub": env["user_a_id"],
        "user_id": env["user_a_id"],
        "role": "tenant_admin",
        "customer_id": env["cust_a_id"],
    })
    headers_a = {"Authorization": f"Bearer {token_a}"}

    # 1. Attempt to create key with non-existent role -> 404
    res_nonexistent_role = await client.post(
        "/admin/api-keys",
        json={
            "name": "Invalid Role Key",
            "role_id": "nonexistent_role_id_999",
        },
        headers=headers_a,
    )
    assert res_nonexistent_role.status_code == 404
    assert "not found" in res_nonexistent_role.text

    # 2. Create API key with valid role_id ("role_runner_100")
    res_create = await client.post(
        "/admin/api-keys",
        json={
            "name": "Automation Worker Key",
            "role_id": env["role_runner_id"],
        },
        headers=headers_a,
    )
    assert res_create.status_code == 201, res_create.text
    created = res_create.json()
    assert created["role_id"] == env["role_runner_id"]
    assert created["role_name"] == "Workflow Automation Runner"
    assert created["role_type"] == "custom"
    plaintext_key = created["plaintext_key"]
    key_id = created["id"]

    # 3. List API keys and verify role_name and role_type are populated via outerjoin
    res_list = await client.get("/admin/api-keys", headers=headers_a)
    assert res_list.status_code == 200
    items = res_list.json()
    matched = [k for k in items if k["id"] == key_id]
    assert len(matched) == 1
    assert matched[0]["role_id"] == env["role_runner_id"]
    assert matched[0]["role_name"] == "Workflow Automation Runner"
    assert matched[0]["role_type"] == "custom"

    # 4. Authenticate via pure headless M2M (X-API-Key) and verify permissions resolved from RolePermissionDB
    res_me = await client.get("/auth/me", headers={"X-API-Key": plaintext_key})
    assert res_me.status_code == 200, res_me.text
    user_context = res_me.json()
    assert user_context["role_id"] == env["role_runner_id"]
    assert user_context["role_name"] == "Workflow Automation Runner"
    assert "workflows:builder:execute" in user_context["permissions"]
    assert "admin:nodes:view" in user_context["permissions"]
    assert user_context["permission_methods"].get("workflows:builder:execute") == ["POST"]
    assert user_context["permission_methods"].get("admin:nodes:view") == ["GET"]

    # 5. Update API key role to invalid role -> 404
    res_patch_invalid = await client.patch(
        f"/admin/api-keys/{key_id}",
        json={"role_id": "another_bad_role"},
        headers=headers_a,
    )
    assert res_patch_invalid.status_code == 404


@pytest.mark.asyncio
async def test_api_keys_module_separated_from_company_settings_in_rbac(setup_testdb_and_client):
    """Verifies admin_api_keys is distinct from admin_settings even after legacy seeding."""
    from app.models.db_models import ModuleDB, RoutePermissionDB
    from app.db.migrations import seed_rbac
    from sqlalchemy import select

    env = setup_testdb_and_client
    client: AsyncClient = env["client"]
    TestingSessionLocal = env["session_factory"]

    async with TestingSessionLocal() as session:
        # Simulate legacy DB state where admin_settings owned /admin/api-keys
        session.add(ModuleDB(
            id="admin_settings",
            customer_id=None,
            module="admin",
            submodule="tenant_settings",
            label="Company Settings",
            description="Legacy merged settings",
            route_patterns=["/admin/company-settings", "/admin/company-settings/**", "/admin/api-keys", "/admin/api-keys/**"],
            icon="Settings",
            display_order=13,
        ))
        session.add(RoutePermissionDB(
            id="legacy_rp_api_keys",
            customer_id=None,
            pattern="/admin/api-keys",
            http_method="*",
            permission_id="admin:tenant_settings:view",
            module="admin",
            submodule="tenant_settings",
            label="Company Settings",
        ))
        await session.commit()

        # Run idempotent seed_rbac with force=False
        await seed_rbac(session, force=False)

        mod_settings = (await session.execute(select(ModuleDB).where(ModuleDB.id == "admin_settings"))).scalar_one()
        assert "/admin/api-keys" not in mod_settings.route_patterns
        assert "/admin/company-settings" in mod_settings.route_patterns

        mod_api_keys = (await session.execute(select(ModuleDB).where(ModuleDB.id == "admin_api_keys"))).scalar_one()
        assert mod_api_keys.label == "API Keys"
        assert "/admin/api-keys" in mod_api_keys.route_patterns

    sys_token = create_access_token({
        "sub": "sysadmin_user",
        "user_id": "sysadmin_user",
        "role": "system_admin",
        "customer_id": None,
    })
    res_routes = await client.get("/roles/route-permissions", headers={"Authorization": f"Bearer {sys_token}"})
    assert res_routes.status_code == 200
    routes = res_routes.json()
    api_key_route = next((r for r in routes if r["pattern"] == "/admin/api-keys"), None)
    company_route = next((r for r in routes if r["pattern"] == "/admin/company-settings"), None)
    assert api_key_route is not None
    assert api_key_route["label"] == "API Keys"
    assert api_key_route["permission_id"] == "admin:api_keys:view"
    assert company_route is not None
    assert company_route["label"] == "Company Settings"


@pytest.mark.asyncio
async def test_api_keys_granular_view_vs_manage_permissions(setup_testdb_and_client):
    """Verifies admin:api_keys:view allows GET only while admin:api_keys:manage allows mutations."""
    env = setup_testdb_and_client
    client: AsyncClient = env["client"]
    TestingSessionLocal = env["session_factory"]

    async with TestingSessionLocal() as session:
        view_role = RoleDB(
            id="role_api_view_only",
            customer_id="tenant_100",
            role_name="API Key Viewer",
            role_type="custom",
        )
        session.add(view_role)
        session.add(RolePermissionDB(
            id="rp_api_view_only",
            role_id="role_api_view_only",
            permission_id="admin:api_keys:view",
        ))
        viewer_user = UserDB(
            id="user_api_viewer",
            username="viewer@alpha.com",
            email_id="viewer@alpha.com",
            password="testpassword",
            name="API Viewer",
            role="custom",
            role_id="role_api_view_only",
            customer_id="tenant_100",
            status="active",
        )
        session.add(viewer_user)
        await session.commit()

    viewer_token = create_access_token({
        "sub": "user_api_viewer",
        "user_id": "user_api_viewer",
        "role": "custom",
        "role_id": "role_api_view_only",
        "permissions": ["admin:api_keys:view"],
        "customer_id": "tenant_100",
    })
    headers_view = {"Authorization": f"Bearer {viewer_token}"}

    res_get = await client.get("/admin/api-keys", headers=headers_view)
    assert res_get.status_code == 200

    res_post = await client.post(
        "/admin/api-keys",
        json={"name": "Blocked Create"},
        headers=headers_view,
    )
    assert res_post.status_code == 403


@pytest.mark.asyncio
async def test_api_key_workflow_and_webhook_authorization_and_crash_fix(setup_testdb_and_client):
    """
    Verifies X-API-Key execution authorization on /workflows/{id}/execute,
    /run/workflows/{cid}/{id}, and /webhooks/run/{path}:
      1. Role without workflow:execute -> 403 Forbidden.
      2. Role with workflow:execute + allowed_workflow_ids -> 200 on allowed, 403 on unlisted.
      3. Webhook trigger works with X-API-Key without request.state.user AttributeError crash.
    """
    import json
    from unittest.mock import patch, AsyncMock
    from app.models.db_models import WorkflowDB, WorkflowNodePropertyDB

    env = setup_testdb_and_client
    client: AsyncClient = env["client"]
    TestingSessionLocal = env["session_factory"]

    plain_exec, pref_exec, hash_exec = generate_api_key()
    plain_no_exec, pref_no_exec, hash_no_exec = generate_api_key()

    async with TestingSessionLocal() as session:
        from app.db.migrations import seed_rbac
        await seed_rbac(session, force=False)

        # Role WITHOUT workflow execute permission
        no_exec_role = RoleDB(
            id="role_no_exec_100",
            customer_id="tenant_100",
            role_name="Catalog Reader Only",
            role_type="custom",
        )
        session.add(no_exec_role)
        session.add(RolePermissionDB(
            id="rp_no_exec_1",
            role_id="role_no_exec_100",
            permission_id="admin:nodes:view",
        ))

        session.add(APIKeyDB(
            customer_id="tenant_100",
            user_id=env["user_a_id"],
            role_id=env["role_runner_id"],  # has workflows:builder:execute
            name="Allowed Workflow Key",
            key_prefix=pref_exec,
            key_hash=hash_exec,
            allowed_workflow_ids=["wf_allowed_100"],
            is_active=True,
        ))
        session.add(APIKeyDB(
            customer_id="tenant_100",
            user_id=env["user_a_id"],
            role_id="role_no_exec_100",
            name="Read Only Key",
            key_prefix=pref_no_exec,
            key_hash=hash_no_exec,
            is_active=True,
        ))

        now_iso = datetime.utcnow().isoformat()
        wf_allowed = WorkflowDB(
            id="wf_allowed_100",
            name="Allowed Workflow",
            customer_id="tenant_100",
            user_id=env["user_a_id"],
            is_enabled=True,
            updated_at=now_iso,
            nodes_structure=json.dumps([{
                "id": "wh-node-1",
                "type": "trigger",
                "data": {"name": "api_webhook_agent", "properties": {"base_path": "m2m-hook"}},
            }]),
            edges=json.dumps([]),
            category="integration",
            version=1,
        )
        wf_blocked = WorkflowDB(
            id="wf_blocked_100",
            name="Blocked Workflow",
            customer_id="tenant_100",
            user_id=env["user_a_id"],
            is_enabled=True,
            updated_at=now_iso,
            nodes_structure=json.dumps([]),
            edges=json.dumps([]),
            category="integration",
            version=1,
        )
        wf_other_tenant = WorkflowDB(
            id="wf_other_200",
            name="Other Tenant Workflow",
            customer_id="tenant_200",
            user_id=env["user_b_id"],
            is_enabled=True,
            updated_at=now_iso,
            nodes_structure=json.dumps([]),
            edges=json.dumps([]),
            category="integration",
            version=1,
        )
        wh_prop = WorkflowNodePropertyDB(
            id="wnp_m2m_hook_1",
            workflow_id="wf_allowed_100",
            agent_node_id="wh-node-1",
            agent_name="api_webhook_agent",
            properties={"base_path": "m2m-hook"},
        )
        session.add_all([wf_allowed, wf_blocked, wf_other_tenant, wh_prop])
        await session.commit()

    mock_exec_res = {
        "status": "completed",
        "final_response": '{"ok": true}',
        "latency_ms": 12.0,
        "violations": [],
        "error_message": "",
    }

    with patch("app.core.database.AsyncSessionLocal", TestingSessionLocal):
        with patch("app.workflows.store.AsyncSessionLocal", TestingSessionLocal):
            with patch("app.api.workflows.router.execute_dynamic_agent", new_callable=AsyncMock, return_value=mock_exec_res):
                with patch("app.api.webhooks.run.AsyncSessionLocal", TestingSessionLocal):
                    with patch("app.api.webhooks.run.execute_dynamic_agent", new_callable=AsyncMock, return_value=mock_exec_res):
                        # 1. Key WITHOUT workflow:execute permission -> 403 on all execution routes
                        r_no_perm = await client.post(
                            "/workflows/wf_allowed_100/execute",
                            json={"input_data": {"x": 1}},
                            headers={"X-API-Key": plain_no_exec},
                        )
                        assert r_no_perm.status_code == 403

                        r_no_perm_direct = await client.post(
                            "/run/workflows/tenant_100/wf_allowed_100",
                            json={"x": 1},
                            headers={"X-API-Key": plain_no_exec},
                        )
                        assert r_no_perm_direct.status_code == 403

                        r_no_perm_wh = await client.post(
                            "/webhooks/run/m2m-hook",
                            json={"x": 1},
                            headers={"X-API-Key": plain_no_exec},
                        )
                        assert r_no_perm_wh.status_code == 403

                        # 2. Key WITH workflow:execute -> 200 on allowed workflow
                        r_ok = await client.post(
                            "/workflows/wf_allowed_100/execute",
                            json={"input_data": {"x": 1}},
                            headers={"X-API-Key": plain_exec},
                        )
                        assert r_ok.status_code == 200, r_ok.text

                        r_ok_direct = await client.post(
                            "/run/workflows/tenant_100/wf_allowed_100",
                            json={"x": 1},
                            headers={"X-API-Key": plain_exec},
                        )
                        assert r_ok_direct.status_code == 200, r_ok_direct.text

                        # 3. Webhook execution via X-API-Key (previously crashed on request.state.user)
                        r_ok_wh = await client.post(
                            "/webhooks/run/m2m-hook",
                            json={"x": 1},
                            headers={"X-API-Key": plain_exec},
                        )
                        assert r_ok_wh.status_code == 200, r_ok_wh.text

                        # 4. allowed_workflow_ids blocks unlisted workflow in same tenant -> 403
                        r_blocked_wf = await client.post(
                            "/workflows/wf_blocked_100/execute",
                            json={"input_data": {"x": 1}},
                            headers={"X-API-Key": plain_exec},
                        )
                        assert r_blocked_wf.status_code == 403

                        # 5. Cross-tenant workflow -> 403
                        r_cross = await client.post(
                            "/workflows/wf_other_200/execute",
                            json={"input_data": {"x": 1}},
                            headers={"X-API-Key": plain_exec},
                        )
                        assert r_cross.status_code == 403


# ==============================================================================
# BLOCK COMMENT: STORY-TENANT-KEY-OWNERSHIP-001 INTEGRATION TESTS (TESTDB)
# Reference: EPIC-AUTH-001 / STORY-TENANT-KEY-OWNERSHIP-001
# Verifies:
#   1. system_admin creating workflow + multiple API keys on behalf of a tenant;
#      tenant executes cleanly without owner/customer_id mismatch; trace records api_key_id.
#   2. API keys never inherit system_admin (*:*:*) via creator fallback or role_id assignment.
#   3. Deleting the creator UserDB sets APIKeyDB.user_id=NULL without deleting tenant keys.
#   4. Unassigned (customer_id=None) workflows are blocked (403) for tenant API keys.
#   5. Ambient system_admin browser cookie does not cause cross-tenant 403 on X-API-Key calls.
# ==============================================================================
@pytest.mark.asyncio
async def test_sysadmin_created_keys_and_workflows_execute_for_tenant_with_strict_isolation(setup_testdb_and_client):
    from unittest.mock import patch
    from sqlalchemy import select, delete
    from app.db.migrations import seed_rbac
    from app.models.db_models import CustomerNodeDB, WorkflowDB
    from app.core.cache import trace_store

    env = setup_testdb_and_client
    client: AsyncClient = env["client"]
    TestingSessionLocal = env["session_factory"]

    async with TestingSessionLocal() as session:
        await seed_rbac(session, force=False)
        session.add(CustomerNodeDB(
            customer_id=env["cust_a_id"],
            node_name="api_webhook_agent",
            properties={},
            is_enabled=True,
        ))
        # Also create an unassigned (customer_id=None) workflow to verify strict 1:1 rejection
        session.add(WorkflowDB(
            id="wf_unassigned_global",
            name="Unassigned Global Workflow",
            customer_id=None,
            user_id="sysadmin_user",
            is_enabled=True,
            is_runnable=True,
            updated_at=datetime.utcnow().isoformat(),
            nodes_structure="[]",
            edges="[]",
            category="default",
            version=1,
        ))
        await session.commit()

    sys_token = create_access_token({
        "sub": "sysadmin_user",
        "user_id": "sysadmin_user",
        "role": "system_admin",
        "customer_id": env["cust_b_id"],  # Simulate sysadmin whose home customer != Tenant Alpha
    })
    headers_sys = {"Authorization": f"Bearer {sys_token}"}

    with patch("app.core.database.AsyncSessionLocal", TestingSessionLocal), \
         patch("app.workflows.store.AsyncSessionLocal", TestingSessionLocal), \
         patch("app.workflows.service.AsyncSessionLocal", TestingSessionLocal), \
         patch("app.api.webhooks.run.AsyncSessionLocal", TestingSessionLocal):

        # 1. System admin creates a workflow on behalf of Tenant Alpha (tenant_100)
        wf_create_res = await client.post(
            "/workflows",
            json={
                "id": "wf_sys_for_alpha",
                "name": "SysAdmin Created Alpha Workflow",
                "user_id": "sysadmin_user",
                "customer_id": env["cust_a_id"],
                "is_enabled": True,
                "nodes": [
                    {
                        "id": "wh-alpha-1",
                        "type": "trigger",
                        "data": {
                            "name": "api_webhook_agent",
                            "node_type": "TRIGGER",
                            "properties": {"base_path": "alpha-sys-hook"},
                        },
                    }
                ],
                "edges": [],
            },
            headers=headers_sys,
        )
        assert wf_create_res.status_code == 201, wf_create_res.text
        assert wf_create_res.json()["customer_id"] == env["cust_a_id"]

        # 2. System admin without customer_id when creating API key -> 400 Bad Request
        res_missing_cid = await client.post(
            "/admin/api-keys",
            json={"name": "Missing Tenant Key"},
            headers=headers_sys,
        )
        assert res_missing_cid.status_code == 400

        # 3. Attempting to bind system_admin role to an API key -> 403 Forbidden
        async with TestingSessionLocal() as session:
            sys_role = (await session.execute(select(RoleDB).where(RoleDB.role_type == "system_admin"))).scalar_one()
            sys_role_id = sys_role.id

        res_sys_role = await client.post(
            "/admin/api-keys",
            json={
                "name": "Escalation Attempt Key",
                "customer_id": env["cust_a_id"],
                "role_id": sys_role_id,
            },
            headers=headers_sys,
        )
        assert res_sys_role.status_code == 403

        # 4. System admin creates TWO API keys on behalf of Tenant Alpha (omitting role_id -> defaults to workflow_runner)
        k1_res = await client.post(
            "/admin/api-keys",
            json={"name": "Alpha CRM Key 1", "customer_id": env["cust_a_id"]},
            headers=headers_sys,
        )
        assert k1_res.status_code == 201, k1_res.text
        k1_data = k1_res.json()
        assert k1_data["customer_id"] == env["cust_a_id"]
        assert k1_data["role_type"] == "workflow_runner"
        key_1_plain = k1_data["plaintext_key"]
        key_1_id = k1_data["id"]

        k2_res = await client.post(
            "/admin/api-keys",
            json={"name": "Alpha Billing Key 2", "customer_id": env["cust_a_id"]},
            headers=headers_sys,
        )
        assert k2_res.status_code == 201, k2_res.text
        key_2_plain = k2_res.json()["plaintext_key"]
        key_2_id = k2_res.json()["id"]

        # Create a key for Tenant Beta to test cross-tenant rejection
        kb_res = await client.post(
            "/admin/api-keys",
            json={"name": "Beta Key", "customer_id": env["cust_b_id"]},
            headers=headers_sys,
        )
        assert kb_res.status_code == 201
        key_beta_plain = kb_res.json()["plaintext_key"]

        # 5. Verify /auth/me shows tenant service principal (NOT sysadmin identity or *:*:*)
        me_res = await client.get("/auth/me", headers={"X-API-Key": key_1_plain})
        assert me_res.status_code == 200
        me_json = me_res.json()
        assert me_json["id"] == f"apikey:{key_1_id}"
        assert me_json["customer_id"] == env["cust_a_id"]
        assert me_json["role_type"] == "service_account"
        assert "*:*:*" not in me_json["permissions"]

        # Verify key created by system_admin CANNOT access system_admin endpoints
        cust_list_res = await client.get("/admin/customers", headers={"X-API-Key": key_1_plain})
        assert cust_list_res.status_code == 403

        # 6. Execute real WorkflowExecutor (not mocked!) with BOTH Tenant Alpha keys -> 200 OK
        exec_1 = await client.post(
            "/workflows/wf_sys_for_alpha/execute",
            json={"input_data": {"order_id": 101}},
            headers={"X-API-Key": key_1_plain},
        )
        assert exec_1.status_code == 200, exec_1.text
        assert exec_1.json()["status"] == "completed"
        trace_1 = await trace_store.get_trace(exec_1.json()["trace_id"])
        assert trace_1["context"]["user_data"]["api_key_id"] == key_1_id

        # Second key for same tenant also executes + works even when ambient sysadmin cookie is present
        exec_2 = await client.post(
            f"/run/workflows/{env['cust_a_id']}/wf_sys_for_alpha",
            json={"order_id": 202},
            headers={"X-API-Key": key_2_plain},
            cookies={"token": sys_token},
        )
        assert exec_2.status_code == 200, exec_2.text
        assert exec_2.json()["status"] == "completed"
        trace_2 = await trace_store.get_trace(exec_2.json()["trace_id"])
        assert trace_2["context"]["user_data"]["api_key_id"] == key_2_id

        # 7. Tenant Beta key rejected on Tenant Alpha workflow -> 403
        exec_cross = await client.post(
            "/workflows/wf_sys_for_alpha/execute",
            json={"input_data": {"order_id": 999}},
            headers={"X-API-Key": key_beta_plain},
        )
        assert exec_cross.status_code == 403

        # 8. Unassigned (customer_id=None) workflow rejected for tenant API key -> 403
        exec_global = await client.post(
            "/workflows/wf_unassigned_global/execute",
            json={"input_data": {}},
            headers={"X-API-Key": key_1_plain},
        )
        assert exec_global.status_code == 403

        # 9. Deleting creator user (sysadmin_user) does NOT delete Tenant Alpha's API keys
        async with TestingSessionLocal() as session:
            # Simulate FK ON DELETE SET NULL or creator user removal
            key_row = (await session.execute(select(APIKeyDB).where(APIKeyDB.id == key_1_id))).scalar_one()
            key_row.user_id = None
            await session.commit()

        exec_after_creator_removed = await client.post(
            "/workflows/wf_sys_for_alpha/execute",
            json={"input_data": {"order_id": 303}},
            headers={"X-API-Key": key_1_plain},
        )
        assert exec_after_creator_removed.status_code == 200, exec_after_creator_removed.text





