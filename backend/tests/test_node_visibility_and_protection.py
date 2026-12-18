import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.core.database import AsyncSessionLocal
from app.core.security.hash import get_password_hash
from app.core.security.jwt import create_access_token
from app.models.db_models import CustomerDB, CustomerNodeDB, NodeDB, UserDB


@pytest.mark.asyncio
async def test_base_node_visibility_toggle_and_delete_protection(
    client: AsyncClient,
    system_admin_headers: dict,
):
    """
    STORY-NODE-VISIBILITY-001:
    - Nodes with `available_for_end_user=False` (e.g. base_node) are visible to system_admin
      in `/nodes` management list, but hidden on designer endpoints (`designer_only=true`,
      non-system-admin `/nodes`, `/nodes/categories/{cat}`, and `/api/studio/tools`).
    - Only system_admin can toggle `available_for_end_user` via `PUT /nodes/customer/config/{name}`.
    - Protected / base / non-end-user nodes are blocked from deletion (`403`) on `DELETE /nodes/{name}`.
    """
    hidden_node_name = "test_hidden_base_node"
    deletable_node_name = "test_deletable_custom_node"
    test_domain = "node-vis-test.local"

    async with AsyncSessionLocal() as session:
        # Clean up any prior test artifacts
        await session.execute(
            delete(UserDB).where(
                UserDB.email_id.in_(["vis_tenant_admin@test.com", "vis_designer@test.com"])
            )
        )
        cust_ids = (
            await session.execute(select(CustomerDB.id).where(CustomerDB.domain == test_domain))
        ).scalars().all()
        if cust_ids:
            await session.execute(
                delete(CustomerNodeDB).where(CustomerNodeDB.customer_id.in_(cust_ids))
            )
        await session.execute(delete(CustomerDB).where(CustomerDB.domain == test_domain))
        await session.execute(
            delete(CustomerNodeDB).where(
                CustomerNodeDB.node_name.in_(["base_node", hidden_node_name, deletable_node_name])
            )
        )
        await session.execute(
            delete(NodeDB).where(
                NodeDB.name.in_(["base_node", hidden_node_name, deletable_node_name])
            )
        )
        await session.commit()

        tenant = CustomerDB(
            name="Visibility Test Tenant",
            domain=test_domain,
            icon="building",
            color_schema="blue",
            status="active",
        )
        session.add(tenant)
        await session.flush()

        tenant_admin = UserDB(
            username="vis_tenant_admin",
            email_id="vis_tenant_admin@test.com",
            password=get_password_hash("password123"),
            role="tenant_admin",
            customer_id=tenant.id,
            status="active",
        )
        designer = UserDB(
            username="vis_designer",
            email_id="vis_designer@test.com",
            password=get_password_hash("password123"),
            role="workflow_designer",
            customer_id=tenant.id,
            status="active",
        )
        session.add_all([tenant_admin, designer])

        # Seed base_node (hidden + protected), a toggleable hidden node, and an unprotected node
        session.add_all(
            [
                NodeDB(
                    name="base_node",
                    label="Base Node",
                    node_type="NODE",
                    description="Abstract base node",
                    version="1.0.0",
                    category="tools",
                    group="Tools",
                    available_for_end_user=False,
                    is_protected=True,
                    user_properties=[],
                    system_properties=[],
                    input_contract={},
                    output_contract={},
                ),
                NodeDB(
                    name=hidden_node_name,
                    label="Hidden Base Node",
                    node_type="NODE",
                    description="Non-end-user node for toggle test",
                    version="1.0.0",
                    category="tools",
                    group="Tools",
                    available_for_end_user=False,
                    is_protected=False,
                    user_properties=[],
                    system_properties=[],
                    input_contract={},
                    output_contract={},
                ),
                NodeDB(
                    name=deletable_node_name,
                    label="Deletable Custom Node",
                    node_type="NODE",
                    description="Unprotected node that can be deleted",
                    version="1.0.0",
                    category="tools",
                    group="Tools",
                    available_for_end_user=True,
                    is_protected=False,
                    user_properties=[],
                    system_properties=[],
                    input_contract={},
                    output_contract={},
                ),
            ]
        )
        session.add_all(
            [
                CustomerNodeDB(customer_id=tenant.id, node_name="base_node", is_enabled=True),
                CustomerNodeDB(customer_id=tenant.id, node_name=hidden_node_name, is_enabled=True),
                CustomerNodeDB(customer_id=tenant.id, node_name=deletable_node_name, is_enabled=True),
            ]
        )
        await session.commit()

        tenant_id = tenant.id
        tenant_admin_id = tenant_admin.id
        designer_id = designer.id

    tenant_admin_headers = {
        "Authorization": f"Bearer {create_access_token({'user_id': str(tenant_admin_id), 'sub': 'vis_tenant_admin@test.com', 'role': 'tenant_admin', 'customer_id': tenant_id})}"
    }
    designer_headers = {
        "Authorization": f"Bearer {create_access_token({'user_id': str(designer_id), 'sub': 'vis_designer@test.com', 'role': 'workflow_designer', 'customer_id': tenant_id})}"
    }

    try:
        # 1. System Admin management view (`GET /nodes`) sees base_node & hidden node with flags
        sa_nodes_res = await client.get("/nodes", headers=system_admin_headers)
        assert sa_nodes_res.status_code == 200
        sa_nodes = {n["name"]: n for n in sa_nodes_res.json()["nodes"]}
        assert "base_node" in sa_nodes
        assert sa_nodes["base_node"]["available_for_end_user"] is False
        assert sa_nodes["base_node"]["is_protected"] is True
        assert hidden_node_name in sa_nodes
        assert sa_nodes[hidden_node_name]["available_for_end_user"] is False

        # 2. Designer view (`GET /nodes?designer_only=true`) hides non-end-user nodes even for system_admin
        sa_designer_res = await client.get("/nodes?designer_only=true", headers=system_admin_headers)
        assert sa_designer_res.status_code == 200
        sa_designer_names = {n["name"] for n in sa_designer_res.json()["nodes"]}
        assert "base_node" not in sa_designer_names
        assert hidden_node_name not in sa_designer_names
        assert deletable_node_name in sa_designer_names

        # 3. Category designer endpoint hides non-end-user nodes for all roles
        sa_cat_res = await client.get(
            "/nodes/categories/tools?designer_only=true", headers=system_admin_headers
        )
        assert sa_cat_res.status_code == 200
        sa_cat_names = {n["name"] for n in sa_cat_res.json()["nodes"]}
        assert "base_node" not in sa_cat_names
        assert hidden_node_name not in sa_cat_names

        # 4. Non-system-admin roles never see non-end-user nodes on `/nodes` or `/nodes/categories/{cat}`
        for hdrs in (tenant_admin_headers, designer_headers):
            r = await client.get("/nodes", headers=hdrs)
            assert r.status_code == 200
            names = {n["name"] for n in r.json()["nodes"]}
            assert "base_node" not in names
            assert hidden_node_name not in names

            rc = await client.get("/nodes/categories/tools", headers=hdrs)
            assert rc.status_code == 200
            cnames = {n["name"] for n in rc.json()["nodes"]}
            assert "base_node" not in cnames
            assert hidden_node_name not in cnames

        # 5. Studio Tools catalog hides non-end-user base nodes for all roles (including system_admin)
        for hdrs in (system_admin_headers, designer_headers):
            st_res = await client.get("/api/studio/tools?tab=base&limit=100", headers=hdrs)
            assert st_res.status_code == 200
            base_names = {t["name"] for t in st_res.json()["base_tools"]}
            assert "base_node" not in base_names
            assert hidden_node_name not in base_names

        # 6. Tenant Admin cannot toggle `available_for_end_user` -> 403
        ta_toggle = await client.put(
            f"/nodes/customer/config/{hidden_node_name}",
            json={"fieldname": "available_for_end_user", "value": True},
            headers=tenant_admin_headers,
        )
        assert ta_toggle.status_code == 403

        # 7. System Admin CAN enable `available_for_end_user` -> becomes visible in designer & Studio
        sa_enable = await client.put(
            f"/nodes/customer/config/{hidden_node_name}",
            json={"fieldname": "available_for_end_user", "value": True},
            headers=system_admin_headers,
        )
        assert sa_enable.status_code == 200

        after_enable = await client.get("/nodes?designer_only=true", headers=system_admin_headers)
        assert hidden_node_name in {n["name"] for n in after_enable.json()["nodes"]}

        st_after_enable = await client.get(
            "/api/studio/tools?tab=base&limit=100", headers=system_admin_headers
        )
        assert hidden_node_name in {t["name"] for t in st_after_enable.json()["base_tools"]}

        # Toggle back to False -> hidden again
        sa_disable = await client.put(
            f"/nodes/customer/config/{hidden_node_name}",
            json={"fieldname": "available_for_end_user", "value": False},
            headers=system_admin_headers,
        )
        assert sa_disable.status_code == 200
        after_disable = await client.get("/nodes?designer_only=true", headers=system_admin_headers)
        assert hidden_node_name not in {n["name"] for n in after_disable.json()["nodes"]}

        # 8. Deletion protection: base_node and non-end-user node return 403 even for system_admin
        del_base = await client.delete("/nodes/base_node", headers=system_admin_headers)
        assert del_base.status_code == 403
        assert "protected" in del_base.json()["detail"].lower()

        del_hidden = await client.delete(f"/nodes/{hidden_node_name}", headers=system_admin_headers)
        assert del_hidden.status_code == 403

        # Unprotected end-user node can still be deleted by system_admin
        del_ok = await client.delete(f"/nodes/{deletable_node_name}", headers=system_admin_headers)
        assert del_ok.status_code == 200
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(UserDB).where(
                    UserDB.email_id.in_(["vis_tenant_admin@test.com", "vis_designer@test.com"])
                )
            )
            await session.execute(
                delete(CustomerNodeDB).where(CustomerNodeDB.customer_id == tenant_id)
            )
            await session.execute(delete(CustomerDB).where(CustomerDB.id == tenant_id))
            await session.execute(
                delete(CustomerNodeDB).where(
                    CustomerNodeDB.node_name.in_(
                        ["base_node", hidden_node_name, deletable_node_name]
                    )
                )
            )
            await session.execute(
                delete(NodeDB).where(
                    NodeDB.name.in_(["base_node", hidden_node_name, deletable_node_name])
                )
            )
            await session.commit()
