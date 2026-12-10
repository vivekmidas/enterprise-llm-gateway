import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select, delete

from app.main import app
from app.core.database import AsyncSessionLocal, init_db
from app.core.security.hash import get_password_hash
from app.core.security.jwt import decode_access_token
from app.db.seed_rbac import seed_rbac
from app.api.auth.dependencies import reload_route_permissions_cache
from app.models.db_models import CustomerDB, ModuleDB, PermissionDB, RoleDB, RolePermissionDB, UserDB, generate_uuid


@pytest.mark.asyncio(loop_scope="module")
async def test_login_and_me_return_authorized_modules_and_workflow_split():
    await init_db()
    cust_id = "test_cust_step1_rbac"
    role_wf_admin_id = "test_role_wf_admin_only"
    role_wf_builder_id = "test_role_wf_builder_only"
    role_empty_id = "test_role_empty_perms"
    user_wf_admin_id = "test_user_wf_admin_only"
    user_wf_builder_id = "test_user_wf_builder_only"
    user_empty_id = "test_user_empty_perms"

    async with AsyncSessionLocal() as session:
        await seed_rbac(session)

        # Verify domain-specific modules and roles are removed
        for rem_mod in ("legal_platform", "legal_autopilot"):
            assert await session.get(ModuleDB, rem_mod) is None
        for rem_rt in ("para_legal", "legal_analyst"):
            res_rt = await session.execute(select(RoleDB).where(RoleDB.role_type == rem_rt, RoleDB.customer_id.is_(None)))
            assert res_rt.scalar_one_or_none() is None

        cust = await session.get(CustomerDB, cust_id)
        if not cust:
            cust = CustomerDB(id=cust_id, name="Step1 RBAC Org", domain="step1rbac.test", status="active")
            session.add(cust)
            await session.flush()

        # Clean up prior test records if re-run
        for uid in (user_wf_admin_id, user_wf_builder_id, user_empty_id):
            await session.execute(delete(UserDB).where(UserDB.id == uid))
        for rid in (role_wf_admin_id, role_wf_builder_id, role_empty_id):
            await session.execute(delete(RolePermissionDB).where(RolePermissionDB.role_id == rid))
            await session.execute(delete(RoleDB).where(RoleDB.id == rid))
        await session.flush()

        # Role 1: ONLY admin_workflows with GET-only
        session.add(RoleDB(
            id=role_wf_admin_id,
            customer_id=cust_id,
            role_name="Workflow Admin Viewer",
            role_type="workflow_admin_viewer",
            description="Only /admin/workflows GET",
            is_system_preset=False,
        ))
        session.add(RolePermissionDB(
            id=generate_uuid(),
            role_id=role_wf_admin_id,
            permission_id="admin:workflows:view",
            allowed_methods=["GET"],
        ))

        # Role 2: ONLY workflow_builder
        session.add(RoleDB(
            id=role_wf_builder_id,
            customer_id=cust_id,
            role_name="Builder Only",
            role_type="builder_only",
            description="Only /workflow-builder",
            is_system_preset=False,
        ))
        session.add(RolePermissionDB(
            id=generate_uuid(),
            role_id=role_wf_builder_id,
            permission_id="workflows:builder:view",
            allowed_methods=["GET"],
        ))

        # Role 3: Empty permissions (must NOT fall back to preset)
        session.add(RoleDB(
            id=role_empty_id,
            customer_id=cust_id,
            role_name="Empty Role",
            role_type="tenant_admin",  # even with tenant_admin role_type, explicit [] must stay []
            description="Zero permissions",
            is_system_preset=False,
        ))

        pw_hash = get_password_hash("Secret123!")
        session.add(UserDB(
            id=user_wf_admin_id,
            username="wf_admin_only@example.com",
            email_id="wf_admin_only@example.com",
            password=pw_hash,
            name="WF Admin Only",
            customer_id=cust_id,
            role="workflow_admin_viewer",
            role_id=role_wf_admin_id,
            status="active",
        ))
        session.add(UserDB(
            id=user_wf_builder_id,
            username="wf_builder_only@example.com",
            email_id="wf_builder_only@example.com",
            password=pw_hash,
            name="WF Builder Only",
            customer_id=cust_id,
            role="builder_only",
            role_id=role_wf_builder_id,
            status="active",
        ))
        session.add(UserDB(
            id=user_empty_id,
            username="empty_perms@example.com",
            email_id="empty_perms@example.com",
            password=pw_hash,
            name="Empty Perms",
            customer_id=cust_id,
            role="tenant_admin",
            role_id=role_empty_id,
            status="active",
        ))
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Login as Workflow Admin Viewer -> sees admin_workflows ONLY, not workflow_builder
        login_res1 = await client.post("/auth/login", json={
            "email": "wf_admin_only@example.com",
            "password": "Secret123!",
        })
        assert login_res1.status_code == 200
        d1 = login_res1.json()
        mod_ids_1 = [m["id"] for m in d1["modules"]]
        assert "admin_workflows" in mod_ids_1
        assert "workflow_builder" not in mod_ids_1
        assert d1["permission_methods"] == {"admin:workflows:view": ["GET"]}
        wf_mod_1 = next(m for m in d1["modules"] if m["id"] == "admin_workflows")
        assert wf_mod_1["allowed_methods"] == ["GET"]
        assert "route_patterns" not in wf_mod_1
        assert "_route_patterns" not in wf_mod_1
        assert "guard_permission" not in wf_mod_1

        # Verify JWT token does not carry route_patterns
        jwt_claims = decode_access_token(d1["token"])
        assert jwt_claims is not None
        assert "route_patterns" not in jwt_claims
        assert "modules" not in jwt_claims

        # Check /auth/me matches and omits route_patterns
        me_res1 = await client.get("/auth/me", headers={"Authorization": f"Bearer {d1['token']}"})
        assert me_res1.status_code == 200
        me1 = me_res1.json()
        assert [m["id"] for m in me1["modules"]] == mod_ids_1
        assert me1["permission_methods"] == {"admin:workflows:view": ["GET"]}
        assert all("route_patterns" not in m for m in me1["modules"])

        # 2. Login as Builder Only -> sees workflow_builder ONLY, not admin_workflows
        login_res2 = await client.post("/auth/login", json={
            "email": "wf_builder_only@example.com",
            "password": "Secret123!",
        })
        assert login_res2.status_code == 200
        d2 = login_res2.json()
        mod_ids_2 = [m["id"] for m in d2["modules"]]
        assert "workflow_builder" in mod_ids_2
        assert "admin_workflows" not in mod_ids_2

        # 3. Login as Empty Role -> permissions=[], modules=[], NO preset fallback
        login_res3 = await client.post("/auth/login", json={
            "email": "empty_perms@example.com",
            "password": "Secret123!",
        })
        assert login_res3.status_code == 200
        d3 = login_res3.json()
        assert d3["permissions"] == []
        assert d3["modules"] == []
        assert d3["default_route"] == "/"


@pytest.mark.asyncio(loop_scope="module")
async def test_step2_route_guard_and_canonical_delete_permissions():
    await init_db()
    cust_id = "test_cust_step2_rbac"
    role_del_id = "test_role_wf_delete_only"
    role_get_mgr_id = "test_role_wf_manage_get_only"
    user_del_id = "test_user_wf_delete_only"
    user_get_mgr_id = "test_user_wf_manage_get_only"

    async with AsyncSessionLocal() as session:
        await seed_rbac(session, force=True)
        await reload_route_permissions_cache(session)

        cust = await session.get(CustomerDB, cust_id)
        if not cust:
            session.add(CustomerDB(id=cust_id, name="Step2 RBAC Org", domain="step2rbac.test", status="active"))
            await session.flush()

        for uid in (user_del_id, user_get_mgr_id):
            await session.execute(delete(UserDB).where(UserDB.id == uid))
        for rid in (role_del_id, role_get_mgr_id):
            await session.execute(delete(RolePermissionDB).where(RolePermissionDB.role_id == rid))
            await session.execute(delete(RoleDB).where(RoleDB.id == rid))
        await session.flush()

        # Role with canonical admin:workflows:delete ONLY (no :view)
        session.add(RoleDB(
            id=role_del_id,
            customer_id=cust_id,
            role_name="WF Delete Only",
            role_type="wf_delete_only",
            is_system_preset=False,
        ))
        session.add(RolePermissionDB(
            id=generate_uuid(),
            role_id=role_del_id,
            permission_id="admin:workflows:delete",
            allowed_methods=["DELETE"],
        ))

        # Role with admin:workflows:manage restricted to GET ONLY
        session.add(RoleDB(
            id=role_get_mgr_id,
            customer_id=cust_id,
            role_name="WF Manage Get Only",
            role_type="wf_manage_get_only",
            is_system_preset=False,
        ))
        session.add(RolePermissionDB(
            id=generate_uuid(),
            role_id=role_get_mgr_id,
            permission_id="admin:workflows:manage",
            allowed_methods=["GET"],
        ))

        pw_hash = get_password_hash("Secret123!")
        session.add(UserDB(
            id=user_del_id,
            username="wf_del_only@example.com",
            email_id="wf_del_only@example.com",
            password=pw_hash,
            name="WF Del Only",
            customer_id=cust_id,
            role="wf_singular_delete",
            role_id=role_del_id,
            status="active",
        ))
        session.add(UserDB(
            id=user_get_mgr_id,
            username="wf_mgr_get@example.com",
            email_id="wf_mgr_get@example.com",
            password=pw_hash,
            name="WF Mgr Get",
            customer_id=cust_id,
            role="wf_manage_get_only",
            role_id=role_get_mgr_id,
            status="active",
        ))
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Previously unauthenticated endpoints must now return 401
        for method, path in [
            ("GET", "/admin/triggers"),
            ("GET", "/admin/oauth/providers"),
            ("GET", "/api/jobs"),
            ("GET", "/api/observability/traces"),
        ]:
            unauth_res = await client.request(method, path)
            assert unauth_res.status_code == 401, f"{method} {path} should require auth"

        # 2. User with admin:workflow:delete ONLY sees admin_workflows in /auth/me, passes DELETE guard, blocked on GET/POST
        del_login = await client.post("/auth/login", json={
            "email": "wf_del_only@example.com",
            "password": "Secret123!",
        })
        assert del_login.status_code == 200
        del_data = del_login.json()
        assert "admin_workflows" in [m["id"] for m in del_data["modules"]]
        del_headers = {"Authorization": f"Bearer {del_data['token']}"}

        assert (await client.get("/workflows", headers=del_headers)).status_code == 403
        assert (await client.post("/workflows", headers=del_headers, json={})).status_code == 403
        # DELETE passes dynamic_api_guard (hits 404 because wf-nonexistent doesn't exist, NOT 403)
        del_wf_res = await client.delete("/workflows/wf-nonexistent", headers=del_headers)
        assert del_wf_res.status_code != 403

        # 3. User with admin:workflows:manage restricted to GET ONLY -> GET 200, POST/DELETE 403 (even with require_permission)
        mgr_login = await client.post("/auth/login", json={
            "email": "wf_mgr_get@example.com",
            "password": "Secret123!",
        })
        assert mgr_login.status_code == 200
        mgr_headers = {"Authorization": f"Bearer {mgr_login.json()['token']}"}

        assert (await client.get("/workflows", headers=mgr_headers)).status_code == 200
        assert (await client.post("/workflows", headers=mgr_headers, json={})).status_code == 403
        assert (await client.post("/workflows/wf-1/execute", headers=mgr_headers)).status_code == 403
        assert (await client.delete("/workflows/wf-1", headers=mgr_headers)).status_code == 403
        assert (await client.get("/admin/triggers", headers=mgr_headers)).status_code == 200
        assert (await client.get("/admin/users", headers=mgr_headers)).status_code == 403

