import uuid
import pytest
from httpx import AsyncClient
from sqlalchemy import select, delete

from app.core.config import Settings
from app.core.database import AsyncSessionLocal
from app.core.security.jwt import create_access_token
from app.models.db_models import CustomerDB, CustomerNodeDB, UserDB


async def _cleanup_customers(customer_ids: list[str]) -> None:
    """Force-remove test tenants directly from DB so tests leave zero residual state."""
    if not customer_ids:
        return
    async with AsyncSessionLocal() as session:
        await session.execute(delete(UserDB).where(UserDB.customer_id.in_(customer_ids)))
        await session.execute(delete(CustomerNodeDB).where(CustomerNodeDB.customer_id.in_(customer_ids)))
        await session.execute(delete(CustomerDB).where(CustomerDB.id.in_(customer_ids)))
        await session.commit()


@pytest.mark.asyncio(loop_scope="module")
async def test_is_protected_defaults_coercion_and_single_delete_guard(
    client: AsyncClient,
    system_admin_headers: dict,
):
    suffix = uuid.uuid4().hex[:8]
    created_ids: list[str] = []

    try:
        # 1. Newly created tenant defaults to is_protected = False
        create_res = await client.post(
            "/admin/customers",
            json={"name": f"ProtectTest-{suffix}", "domain": f"protect-{suffix}.test"},
            headers=system_admin_headers,
        )
        assert create_res.status_code == 201
        tenant = create_res.json()
        tenant_id = tenant["id"]
        created_ids.append(tenant_id)
        assert tenant["is_protected"] is False

        # 2. Verify GET detail and list both expose is_protected as boolean False
        detail_res = await client.get(f"/admin/customers/{tenant_id}", headers=system_admin_headers)
        assert detail_res.status_code == 200
        assert detail_res.json()["is_protected"] is False

        list_res = await client.get("/admin/customers", headers=system_admin_headers)
        assert list_res.status_code == 200
        listed = next((c for c in list_res.json() if c["id"] == tenant_id), None)
        assert listed is not None
        assert listed["is_protected"] is False

        # 3. Lock tenant using numeric 1 -> coerced to boolean True
        lock_res = await client.put(
            f"/admin/customers/{tenant_id}",
            json={"is_protected": 1},
            headers=system_admin_headers,
        )
        assert lock_res.status_code == 200
        assert lock_res.json()["is_protected"] is True

        # 4. Negative: deleting a protected tenant must fail with 403 Forbidden
        blocked_del = await client.delete(
            f"/admin/customers/{tenant_id}",
            headers=system_admin_headers,
        )
        assert blocked_del.status_code == 403
        assert "protected" in blocked_del.json()["detail"].lower()

        # Confirm tenant still exists in DB
        still_there = await client.get(f"/admin/customers/{tenant_id}", headers=system_admin_headers)
        assert still_there.status_code == 200
        assert still_there.json()["is_protected"] is True

        # 5. Negative validation: invalid is_protected value returns 422
        bad_val = await client.put(
            f"/admin/customers/{tenant_id}",
            json={"is_protected": "maybe"},
            headers=system_admin_headers,
        )
        assert bad_val.status_code == 422

        # 6. Unlock tenant using string "false" -> coerced to boolean False
        unlock_res = await client.put(
            f"/admin/customers/{tenant_id}",
            json={"is_protected": "false"},
            headers=system_admin_headers,
        )
        assert unlock_res.status_code == 200
        assert unlock_res.json()["is_protected"] is False

        # 7. Deleting the now-unlocked tenant succeeds with 204
        ok_del = await client.delete(
            f"/admin/customers/{tenant_id}",
            headers=system_admin_headers,
        )
        assert ok_del.status_code == 204
        created_ids.remove(tenant_id)

        gone_res = await client.get(f"/admin/customers/{tenant_id}", headers=system_admin_headers)
        assert gone_res.status_code == 404
    finally:
        await _cleanup_customers(created_ids)


@pytest.mark.asyncio(loop_scope="module")
async def test_bulk_delete_exempts_protected_tenants_and_respects_config(
    client: AsyncClient,
    system_admin_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    suffix = uuid.uuid4().hex[:8]
    created_ids: list[str] = []

    try:
        # Ensure dev + bulk delete enabled for happy path
        dev_settings = Settings(ENVIRONMENT="development", ALLOW_BULK_TENANT_DELETE=True)
        monkeypatch.setattr("app.api.admin.router.get_settings", lambda: dev_settings)

        # Verify system-settings endpoint reports enabled in dev
        settings_res = await client.get(
            "/admin/customers/system-settings",
            headers=system_admin_headers,
        )
        assert settings_res.status_code == 200
        assert settings_res.json()["allow_bulk_tenant_delete"] is True

        # Create two unprotected tenants and one protected tenant
        res_u1 = await client.post(
            "/admin/customers",
            json={"name": f"BulkFree1-{suffix}", "is_protected": 0},
            headers=system_admin_headers,
        )
        res_u2 = await client.post(
            "/admin/customers",
            json={"name": f"BulkFree2-{suffix}", "is_protected": False},
            headers=system_admin_headers,
        )
        res_p = await client.post(
            "/admin/customers",
            json={"name": f"BulkLocked-{suffix}", "is_protected": "true"},
            headers=system_admin_headers,
        )
        assert res_u1.status_code == 201
        assert res_u2.status_code == 201
        assert res_p.status_code == 201

        id_u1 = res_u1.json()["id"]
        id_u2 = res_u2.json()["id"]
        id_p = res_p.json()["id"]
        created_ids.extend([id_u1, id_u2, id_p])
        assert res_p.json()["is_protected"] is True

        # Bulk delete with unprotected + protected + missing ID
        missing_id = f"missing-{suffix}"
        bulk_res = await client.post(
            "/admin/customers/bulk-delete",
            json={"customer_ids": [id_u1, id_p, id_u2, missing_id]},
            headers=system_admin_headers,
        )
        assert bulk_res.status_code == 200
        body = bulk_res.json()
        assert set(body["deleted_ids"]) == {id_u1, id_u2}

        skipped_by_id = {item["id"]: item for item in body["skipped"]}
        assert id_p in skipped_by_id
        assert "protected" in skipped_by_id[id_p]["reason"].lower()
        assert missing_id in skipped_by_id

        # Protected tenant must still exist; unprotected tenants must be gone
        assert (await client.get(f"/admin/customers/{id_p}", headers=system_admin_headers)).status_code == 200
        assert (await client.get(f"/admin/customers/{id_u1}", headers=system_admin_headers)).status_code == 404
        assert (await client.get(f"/admin/customers/{id_u2}", headers=system_admin_headers)).status_code == 404
        created_ids = [id_p]

        # Negative: strict DTO rejects extra fields and empty list with 422
        extra_field_res = await client.post(
            "/admin/customers/bulk-delete",
            json={"customer_ids": [id_p], "force": True},
            headers=system_admin_headers,
        )
        assert extra_field_res.status_code == 422

        empty_res = await client.post(
            "/admin/customers/bulk-delete",
            json={"customer_ids": []},
            headers=system_admin_headers,
        )
        assert empty_res.status_code == 422

        # Negative: production environment blocks bulk delete even if ALLOW_BULK_TENANT_DELETE=True
        prod_settings = Settings(ENVIRONMENT="production", ALLOW_BULK_TENANT_DELETE=True)
        monkeypatch.setattr("app.api.admin.router.get_settings", lambda: prod_settings)

        prod_flags = await client.get("/admin/customers/system-settings", headers=system_admin_headers)
        assert prod_flags.status_code == 200
        assert prod_flags.json()["allow_bulk_tenant_delete"] is False

        prod_bulk = await client.post(
            "/admin/customers/bulk-delete",
            json={"customer_ids": [id_p]},
            headers=system_admin_headers,
        )
        assert prod_bulk.status_code == 403

        # Negative: dev environment with ALLOW_BULK_TENANT_DELETE=False blocks bulk delete
        disabled_dev = Settings(ENVIRONMENT="development", ALLOW_BULK_TENANT_DELETE=False)
        monkeypatch.setattr("app.api.admin.router.get_settings", lambda: disabled_dev)
        disabled_bulk = await client.post(
            "/admin/customers/bulk-delete",
            json={"customer_ids": [id_p]},
            headers=system_admin_headers,
        )
        assert disabled_bulk.status_code == 403
    finally:
        await _cleanup_customers(created_ids)


@pytest.mark.asyncio(loop_scope="module")
async def test_tenant_protection_authn_and_authz_boundaries(
    client: AsyncClient,
    system_admin_headers: dict,
):
    suffix = uuid.uuid4().hex[:8]
    created_ids: list[str] = []

    try:
        # 1. AuthN Negative: unauthenticated requests rejected with 401
        assert (await client.get("/admin/customers/system-settings")).status_code == 401
        assert (
            await client.post("/admin/customers/bulk-delete", json={"customer_ids": ["non-existent"]})
        ).status_code == 401

        # 2. AuthZ Negative: tenant_admin / non-system_admin user rejected with 403
        cust_res = await client.post(
            "/admin/customers",
            json={"name": f"AuthzTenant-{suffix}"},
            headers=system_admin_headers,
        )
        assert cust_res.status_code == 201
        cust_id = cust_res.json()["id"]
        created_ids.append(cust_id)

        user_res = await client.post(
            f"/admin/customers/{cust_id}/users",
            json={
                "name": "Tenant Admin",
                "email": f"tadmin-{suffix}@authz.test",
                "password": "Password123!",
                "role": "tenant_admin",
            },
            headers=system_admin_headers,
        )
        assert user_res.status_code == 201
        tadmin_id = user_res.json()["id"]

        tadmin_token = create_access_token(
            {
                "user_id": str(tadmin_id),
                "email": f"tadmin-{suffix}@authz.test",
                "role": "tenant_admin",
                "customer_id": cust_id,
            }
        )
        tadmin_headers = {"Authorization": f"Bearer {tadmin_token}"}

        assert (await client.get("/admin/customers/system-settings", headers=tadmin_headers)).status_code == 403
        assert (
            await client.put(
                f"/admin/customers/{cust_id}",
                json={"is_protected": True},
                headers=tadmin_headers,
            )
        ).status_code == 403
        assert (
            await client.post(
                "/admin/customers/bulk-delete",
                json={"customer_ids": [cust_id]},
                headers=tadmin_headers,
            )
        ).status_code == 403
    finally:
        await _cleanup_customers(created_ids)


@pytest.mark.asyncio(loop_scope="module")
async def test_default_customer_is_protected_after_migration(
    client: AsyncClient,
    system_admin_headers: dict,
):
    """Built-in Default Customer must be marked is_protected=True after migration/seeding."""
    async with AsyncSessionLocal() as session:
        res = await session.execute(
            select(CustomerDB.id, CustomerDB.name, CustomerDB.is_protected).where(
                CustomerDB.name == "Default Customer"
            )
        )
        row = res.mappings().first()
    if row is not None:
        assert bool(row["is_protected"]) is True
