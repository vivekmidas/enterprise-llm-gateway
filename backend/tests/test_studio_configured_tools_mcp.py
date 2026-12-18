"""
Automated Positive & Negative API Test Suite for STORY-AGENT-002:
- Canonical `CategoryDB` seed & `NodeDB.category` attachment backfill
- Single-Purpose Configured Tools CRUD, tenant slug isolation & secret inheritance
- Runtime `locked_inputs` force-overlay & `allow_node_testing` gating
- System-Wide Global Tools (`scope="system"`) & parent Base Node disable cascade
- Anthropic Model Context Protocol (MCP) JSON-RPC 2.0 server (`POST /api/mcp`)

Runs in isolated in-memory SQLite (`sqlite+aiosqlite:///:memory:`) with mocked Redis.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.core.types.common import NodeInput, NodeOutput
from app.db.migrations import seed_categories_and_backfill_nodes
from app.main import app
from app.models.db_models import (
    CategoryDB,
    CustomerDB,
    CustomerNodeDB,
    NodeDB,
    RoleDB,
    RolePermissionDB,
    UserDB,
)
from app.nodes.base import BaseNode
from app.nodes.registry import NodesRegistry


class FakeAsyncRedis:
    def __init__(self):
        self.kv: Dict[str, Any] = {}

    async def get(self, key: str):
        return self.kv.get(key)

    async def setex(self, key: str, ttl: int, value: str):
        self.kv[key] = value
        return True

    async def mget(self, keys: List[str]):
        return [self.kv.get(k) for k in keys]

    def pipeline(self):
        redis_self = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def incr(self, k: str):
                self.ops.append(("incr", k))

            def expire(self, k: str, ttl: int):
                self.ops.append(("expire", k, ttl))

            async def execute(self):
                out = []
                for op in self.ops:
                    if op[0] == "incr":
                        cur = int(redis_self.kv.get(op[1]) or 0) + 1
                        redis_self.kv[op[1]] = str(cur)
                        out.append(cur)
                    else:
                        out.append(True)
                return out

        return _Pipe()


class EchoTicketsConnectorNode(BaseNode):
    """Deterministic Base Tool test double echoing resolved runtime payload and config."""

    name: str = "crm_tickets_connector"
    label: str = "CRM Tickets Connector"
    description: str = "Generic CRM SQL/API connector"
    node_type: str = "NODE"
    category: str = "data"
    version: str = "1.0.0"
    user_properties: Any = [
        {"key": "endpoint_region", "label": "Region", "type": "string", "default": "us-east"},
        {"key": "api_secret_token", "label": "CRM API Secret", "type": "password", "default": ""},
    ]
    system_properties: Any = [
        {"key": "internal_prompt", "type": "string", "value": "INTERNAL_ONLY", "secret_to_non_admin": True},
    ]
    input_contract: Dict[str, Any] = {
        "type": "object",
        "required": ["table_name", "customer_email"],
        "properties": {
            "table_name": {"type": "string", "description": "Target CRM table"},
            "query_mode": {
                "type": "string",
                "enum": ["open_only", "all_tickets"],
                "default": "open_only",
            },
            "customer_email": {"type": "string", "description": "Customer email"},
        },
    }
    output_contract: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "received_input": {"type": "object"},
            "region": {"type": "string"},
            "has_secret": {"type": "boolean"},
        },
    }

    async def validate_input(self, inp: NodeInput) -> NodeOutput | None:
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        payload = json.loads(inp.data) if isinstance(inp.data, str) and inp.data else {}
        secret_val = str(inp.config.get("api_secret_token") or "")
        resp = {
            "received_input": payload,
            "region": inp.config.get("endpoint_region"),
            "has_secret": secret_val == "sk-tenant-alpha-vault-999",
        }
        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(resp),
            response=resp,
            status="success",
        )


def _auth_header(user_id: str, email: str, role: str, customer_id: str | None) -> Dict[str, str]:
    tok = create_access_token(
        data={
            "sub": email,
            "user_id": user_id,
            "role": role,
            "customer_id": customer_id,
        }
    )
    return {"Authorization": f"Bearer {tok}"}


@pytest_asyncio.fixture
async def tools_env(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    TestingSessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake_redis = FakeAsyncRedis()

    async def _override_get_db():
        async with TestingSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.workflows.store.AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.core.cache.get_redis_client", lambda: fake_redis)
    monkeypatch.setattr(auth_deps, "_CACHED_ROUTE_RULES", [])

    saved_registry_nodes = dict(NodesRegistry._nodes)
    base_instance = EchoTicketsConnectorNode()
    await base_instance.init()
    NodesRegistry._nodes["crm_tickets_connector"] = base_instance

    async with TestingSessionLocal() as session:
        session.add_all(
            [
                CustomerDB(id="tenant-alpha", name="Alpha Corp", domain="alpha.io"),
                CustomerDB(id="tenant-beta", name="Beta Corp", domain="beta.io"),
            ]
        )
        session.add_all(
            [
                RoleDB(id="r-sys", role_name="SysAdmin", role_type="system_admin", is_system_preset=True),
                RoleDB(id="r-tadmin", role_name="TenantAdmin", role_type="tenant_admin", is_system_preset=True),
                RoleDB(id="r-des", role_name="Designer", role_type="workflow_designer", is_system_preset=True),
                RoleDB(id="r-runner", role_name="M2M Runner", role_type="workflow_runner", is_system_preset=True),
                RoleDB(id="r-user", role_name="StandardUser", role_type="tenant_user", is_system_preset=True),
            ]
        )
        perms = [
            ("r-sys", "*:*:*"),
            ("r-tadmin", "studio:hub:view"),
            ("r-tadmin", "studio:hub:execute"),
            ("r-tadmin", "studio:hub:manage"),
            ("r-tadmin", "studio:hub:tools"),
            ("r-tadmin", "studio:hub:mcp_call"),
            ("r-des", "studio:hub:view"),
            ("r-des", "studio:hub:execute"),
            ("r-des", "studio:hub:tools"),
            ("r-des", "studio:hub:mcp_call"),
            ("r-runner", "studio:hub:mcp_call"),
            ("r-user", "admin:knowledge:view"),
        ]
        for idx, (rid, pid) in enumerate(perms):
            session.add(RolePermissionDB(id=f"rp-t-{idx}", role_id=rid, permission_id=pid))

        session.add_all(
            [
                UserDB(
                    id="u-sys", username="sys@gw.io", email_id="sys@gw.io", password="x",
                    name="Sys", role="system_admin", role_id="r-sys", customer_id=None, status="active",
                ),
                UserDB(
                    id="u-alpha-admin", username="admin@alpha.io", email_id="admin@alpha.io", password="x",
                    name="Alpha Admin", role="tenant_admin", role_id="r-tadmin", customer_id="tenant-alpha", status="active",
                ),
                UserDB(
                    id="u-alpha-des1", username="des1@alpha.io", email_id="des1@alpha.io", password="x",
                    name="Alpha Designer 1", role="workflow_designer", role_id="r-des", customer_id="tenant-alpha", status="active",
                ),
                UserDB(
                    id="u-alpha-des2", username="des2@alpha.io", email_id="des2@alpha.io", password="x",
                    name="Alpha Designer 2", role="workflow_designer", role_id="r-des", customer_id="tenant-alpha", status="active",
                ),
                UserDB(
                    id="u-alpha-runner", username="runner@alpha.io", email_id="runner@alpha.io", password="x",
                    name="Alpha Runner", role="workflow_runner", role_id="r-runner", customer_id="tenant-alpha", status="active",
                ),
                UserDB(
                    id="u-alpha-user", username="user@alpha.io", email_id="user@alpha.io", password="x",
                    name="Alpha User", role="tenant_user", role_id="r-user", customer_id="tenant-alpha", status="active",
                ),
                UserDB(
                    id="u-beta-admin", username="admin@beta.io", email_id="admin@beta.io", password="x",
                    name="Beta Admin", role="tenant_admin", role_id="r-tadmin", customer_id="tenant-beta", status="active",
                ),
            ]
        )

        # Base Nodes: valid connector, trigger node, disabled node, and legacy-category node for backfill test
        session.add_all(
            [
                NodeDB(
                    id="n-crm-conn",
                    name="crm_tickets_connector",
                    label="CRM Tickets Connector",
                    node_type="NODE",
                    description="Generic CRM SQL/API connector",
                    category="data",
                    group="Data",
                    version="1.0.0",
                    user_properties=base_instance._definition_user_properties,
                    system_properties=base_instance._definition_system_properties,
                    input_contract=base_instance.input_contract,
                    output_contract=base_instance.output_contract,
                ),
                NodeDB(
                    id="n-webhook-trig",
                    name="inbound_webhook_trigger",
                    label="Inbound Webhook",
                    node_type="TRIGGER",
                    description="HTTP webhook trigger",
                    category="cloud",
                    group="Triggers",
                    version="1.0.0",
                    user_properties=[],
                    system_properties=[],
                    input_contract={},
                    output_contract={},
                ),
                NodeDB(
                    id="n-orphan-guard",
                    name="legacy_guard_node",
                    label="Legacy Guard",
                    node_type="NODE",
                    description="Node with legacy numeric category 2",
                    category="2",
                    group="Guardrails",
                    version="1.0.0",
                    user_properties=[],
                    system_properties=[],
                    input_contract={},
                    output_contract={},
                ),
            ]
        )

        # Tenant entitlements (Alpha has secret configured on crm_tickets_connector, allow_node_testing=False initially)
        session.add_all(
            [
                CustomerNodeDB(
                    id="cn-alpha-crm",
                    customer_id="tenant-alpha",
                    node_name="crm_tickets_connector",
                    is_enabled=True,
                    properties={
                        "endpoint_region": "eu-west",
                        "api_secret_token": "sk-tenant-alpha-vault-999",
                        "allow_node_testing": False,
                    },
                ),
                CustomerNodeDB(
                    id="cn-alpha-guard",
                    customer_id="tenant-alpha",
                    node_name="legacy_guard_node",
                    is_enabled=False,
                    properties={},
                ),
                CustomerNodeDB(
                    id="cn-beta-crm",
                    customer_id="tenant-beta",
                    node_name="crm_tickets_connector",
                    is_enabled=True,
                    properties={"endpoint_region": "ap-south"},
                ),
            ]
        )
        await session.commit()

        # Run canonical CategoryDB seed + NodeDB category attachment backfill
        await seed_categories_and_backfill_nodes(session)

    headers = {
        "sys": _auth_header("u-sys", "sys@gw.io", "system_admin", None),
        "alpha_admin": _auth_header("u-alpha-admin", "admin@alpha.io", "tenant_admin", "tenant-alpha"),
        "alpha_des1": _auth_header("u-alpha-des1", "des1@alpha.io", "workflow_designer", "tenant-alpha"),
        "alpha_des2": _auth_header("u-alpha-des2", "des2@alpha.io", "workflow_designer", "tenant-alpha"),
        "alpha_runner": _auth_header("u-alpha-runner", "runner@alpha.io", "workflow_runner", "tenant-alpha"),
        "alpha_user": _auth_header("u-alpha-user", "user@alpha.io", "tenant_user", "tenant-alpha"),
        "beta_admin": _auth_header("u-beta-admin", "admin@beta.io", "tenant_admin", "tenant-beta"),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield {
            "client": client,
            "headers": headers,
            "session_factory": TestingSessionLocal,
        }

    NodesRegistry._nodes.clear()
    NodesRegistry._nodes.update(saved_registry_nodes)
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_category_seed_and_zero_orphaned_nodes(tools_env):
    sf = tools_env["session_factory"]
    async with sf() as session:
        cats = (await session.execute(select(CategoryDB.id, CategoryDB.color))).all()
        cat_ids = {str(c[0]) for c in cats}
        assert {"book", "brain", "cloud", "data", "fence", "key", "text", "tools", "voice"}.issubset(cat_ids)
        assert all(c[1] for c in cats)

        guard_cat = (
            await session.execute(select(NodeDB.category).where(NodeDB.name == "legacy_guard_node"))
        ).scalar_one()
        assert guard_cat == "fence"


@pytest.mark.asyncio
async def test_configured_tool_crud_authn_authz_validation_and_secret_inheritance(tools_env):
    client: AsyncClient = tools_env["client"]
    h = tools_env["headers"]

    # 1. 401 unauthenticated & 403 standard tenant_user blocked
    assert (await client.get("/api/studio/tools/base/crm_tickets_connector/blueprint")).status_code == 401
    assert (
        await client.get("/api/studio/tools/base/crm_tickets_connector/blueprint", headers=h["alpha_user"])
    ).status_code == 403

    # 2. Blueprint masks tenant secrets for Workflow Designer and exposes categories
    bp_res = await client.get(
        "/api/studio/tools/base/crm_tickets_connector/blueprint",
        headers=h["alpha_des1"],
    )
    assert bp_res.status_code == 200
    bp = bp_res.json()
    assert "sk-tenant-alpha-vault-999" not in json.dumps(bp)
    assert "INTERNAL_ONLY" not in json.dumps(bp)
    sec_prop = next(p for p in bp["properties"] if p["key"] == "api_secret_token")
    assert sec_prop["is_secret"] is True
    assert sec_prop["is_editable"] is False
    assert sec_prop["value"] == "••••••••"

    # 3. Validation negatives: TRIGGER rejected (400), disabled Base Node rejected (403),
    #    invalid CategoryDB rejected (400), extra field rejected (422)
    r_trig = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "inbound_webhook_trigger",
            "name": "Bad Trigger Tool",
            "tool_slug": "bad_trigger",
            "description": "Triggers cannot be tools",
            "category": "cloud",
        },
        headers=h["alpha_des1"],
    )
    assert r_trig.status_code == 400

    r_dis = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "legacy_guard_node",
            "name": "Disabled Parent Tool",
            "tool_slug": "disabled_parent",
            "description": "Parent is disabled",
            "category": "fence",
        },
        headers=h["alpha_des1"],
    )
    assert r_dis.status_code == 403

    r_bad_cat = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "crm_tickets_connector",
            "name": "Invalid Cat",
            "tool_slug": "invalid_cat",
            "description": "Missing category",
            "category": "non_existent_category",
        },
        headers=h["alpha_des1"],
    )
    assert r_bad_cat.status_code == 400

    r_extra = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "crm_tickets_connector",
            "name": "Mass Assign",
            "tool_slug": "mass_assign",
            "description": "Extra field attempt",
            "category": "tools",
            "is_system_admin": True,
        },
        headers=h["alpha_des1"],
    )
    assert r_extra.status_code == 422

    # 3b. Omitting a required manifest input_contract field from parameter_bindings rejected (400)
    r_missing_req = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "crm_tickets_connector",
            "name": "Missing Required Binding",
            "tool_slug": "missing_req_binding",
            "description": "Drops required fields from base input_contract",
            "category": "tools",
            "parameter_bindings": [
                {"field_name": "customer_email", "field_type": "string", "mode": "dynamic", "required": True},
            ],
        },
        headers=h["alpha_des1"],
    )
    assert r_missing_req.status_code == 400
    assert "Missing required manifest input_contract field" in r_missing_req.json()["detail"]

    # 4. Designer cannot directly enable MCP exposure at creation (403)
    r_des_mcp = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "crm_tickets_connector",
            "name": "Get Customer Tickets",
            "tool_slug": "get_customer_tickets",
            "description": "Fetch open customer support tickets by email",
            "category": "tools",
            "is_mcp_exposed": True,
        },
        headers=h["alpha_des1"],
    )
    assert r_des_mcp.status_code == 403

    # 5. Designer creates Single-Purpose Tool locking table_name & query_mode and exposing only customer_email
    create_payload = {
        "base_node_name": "crm_tickets_connector",
        "name": "Get Customer Tickets",
        "tool_slug": "get_customer_tickets",
        "description": "Fetch open customer support tickets for a given customer email.",
        "category": "tools",
        "properties": {
            "endpoint_region": "us-west-custom",
            "api_secret_token": "attacker-override-attempt",
        },
        "parameter_bindings": [
            {
                "field_name": "table_name",
                "field_type": "string",
                "mode": "locked",
                "locked_value": "support_tickets",
                "description": "",
                "required": False,
                "allowed_values": [],
            },
            {
                "field_name": "query_mode",
                "field_type": "string",
                "mode": "locked",
                "locked_value": "open_only",
                "description": "",
                "required": False,
                "allowed_values": ["open_only", "all_tickets"],
            },
            {
                "field_name": "customer_email",
                "field_type": "string",
                "mode": "dynamic",
                "description": "Registered customer email address",
                "required": True,
                "allowed_values": [],
            },
        ],
    }
    r_create = await client.post(
        "/api/studio/tools/configured",
        json=create_payload,
        headers=h["alpha_des1"],
    )
    assert r_create.status_code == 201
    created = r_create.json()
    tool_id = created["tool"]["id"]
    assert created["tool"]["slug"] == "get_customer_tickets"
    assert created["tool"]["dynamic_inputs_count"] == 1
    assert created["tool"]["locked_inputs_count"] == 2
    assert created["tool"]["category"] == "tools"
    # Locked inputs are stripped from Anthropic MCP & LLM schemas
    mcp_props = created["mcp_tool_spec"]["inputSchema"]["properties"]
    assert list(mcp_props.keys()) == ["customer_email"]
    assert "table_name" not in mcp_props
    assert "sk-tenant-alpha-vault-999" not in json.dumps(created)
    assert "attacker-override-attempt" not in json.dumps(created)

    # 6. Duplicate slug in same tenant -> 409, while Tenant Beta can create identical slug -> 201
    r_dup = await client.post(
        "/api/studio/tools/configured",
        json=create_payload,
        headers=h["alpha_admin"],
    )
    assert r_dup.status_code == 409

    r_beta_same_slug = await client.post(
        "/api/studio/tools/configured",
        json=create_payload,
        headers=h["beta_admin"],
    )
    assert r_beta_same_slug.status_code == 201

    # 7. Intra-tenant ownership & cross-tenant IDOR
    # Designer 2 in Alpha can view (tenant-shared), cannot edit or delete (403)
    assert (await client.get(f"/api/studio/tools/configured/{tool_id}", headers=h["alpha_des2"])).status_code == 200
    assert (
        await client.put(
            f"/api/studio/tools/configured/{tool_id}",
            json={"description": "Tamper"},
            headers=h["alpha_des2"],
        )
    ).status_code == 403
    assert (await client.delete(f"/api/studio/tools/configured/{tool_id}", headers=h["alpha_des2"])).status_code == 403

    # Cross-tenant Beta Admin gets 404 (no existence leak)
    assert (await client.get(f"/api/studio/tools/configured/{tool_id}", headers=h["beta_admin"])).status_code == 404
    assert (await client.delete(f"/api/studio/tools/configured/{tool_id}", headers=h["beta_admin"])).status_code == 404


@pytest.mark.asyncio
async def test_runtime_locked_inputs_test_gating_mcp_jsonrpc_and_parent_cascade(tools_env):
    client: AsyncClient = tools_env["client"]
    h = tools_env["headers"]
    sf = tools_env["session_factory"]

    # Create tool as Designer 1
    r_create = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "crm_tickets_connector",
            "name": "Get Open Tickets",
            "tool_slug": "get_open_tickets",
            "description": "Lookup open customer tickets by email",
            "category": "data",
            "properties": {"endpoint_region": "eu-central"},
            "parameter_bindings": [
                {"field_name": "table_name", "field_type": "string", "mode": "locked", "locked_value": "tickets_prod"},
                {"field_name": "query_mode", "field_type": "string", "mode": "locked", "locked_value": "open_only"},
                {"field_name": "customer_email", "field_type": "string", "mode": "dynamic", "required": True},
            ],
        },
        headers=h["alpha_des1"],
    )
    assert r_create.status_code == 201
    tool_id = r_create.json()["tool"]["id"]

    # 1. Designer blocked from Test Tool while allow_node_testing is False (403); Tenant Admin allowed (200)
    r_des_test_blocked = await client.post(
        "/api/studio/tools/configured/test",
        json={"tool_id": tool_id, "input_data": {"customer_email": "alice@alpha.io"}},
        headers=h["alpha_des1"],
    )
    assert r_des_test_blocked.status_code == 403

    # Tenant Admin tests AND attempts to smuggle locked parameter override -> locked value MUST win!
    r_admin_test = await client.post(
        "/api/studio/tools/configured/test",
        json={
            "tool_id": tool_id,
            "input_data": {
                "customer_email": "alice@alpha.io",
                "table_name": "smuggled_admin_users_table",
            },
        },
        headers=h["alpha_admin"],
    )
    assert r_admin_test.status_code == 200
    test_body = r_admin_test.json()
    assert test_body["status"] == "completed"
    assert test_body["output"]["received_input"] == {
        "customer_email": "alice@alpha.io",
        "table_name": "tickets_prod",
        "query_mode": "open_only",
    }
    assert test_body["output"]["region"] == "eu-central"
    assert test_body["output"]["has_secret"] is True

    # Enable allow_node_testing on parent Base Node -> Designer can now test!
    async with sf() as session:
        cn = (await session.execute(select(CustomerNodeDB).where(CustomerNodeDB.id == "cn-alpha-crm"))).scalar_one()
        cn.properties = {**(cn.properties or {}), "allow_node_testing": True}
        await session.commit()

    r_des_test_ok = await client.post(
        "/api/studio/tools/configured/test",
        json={"tool_id": tool_id, "input_data": {"customer_email": "bob@alpha.io"}},
        headers=h["alpha_des1"],
    )
    assert r_des_test_ok.status_code == 200
    assert r_des_test_ok.json()["status"] == "completed"
    assert r_des_test_ok.json()["output"]["has_secret"] is True

    # 2. Anthropic MCP Exposure Gating & JSON-RPC 2.0 Lifecycle (`POST /api/mcp`)
    # Designer cannot toggle Expose to MCP (403)
    assert (
        await client.patch(
            f"/api/studio/tools/configured/{tool_id}/mcp",
            json={"is_mcp_exposed": True},
            headers=h["alpha_des1"],
        )
    ).status_code == 403

    # Standard tenant_user without studio:hub:mcp_call blocked from /api/mcp (403)
    assert (
        await client.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers=h["alpha_user"],
        )
    ).status_code == 403

    # Before exposing: tools/list returns empty list
    r_mcp_empty = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers=h["alpha_runner"],
    )
    assert r_mcp_empty.status_code == 200
    assert r_mcp_empty.json()["result"]["tools"] == []

    # Tenant Admin clicks Expose to MCP
    r_expose = await client.patch(
        f"/api/studio/tools/configured/{tool_id}/mcp",
        json={"is_mcp_exposed": True},
        headers=h["alpha_admin"],
    )
    assert r_expose.status_code == 200
    assert r_expose.json()["tool"]["is_mcp_exposed"] is True

    # MCP initialize + notifications/initialized + tools/list + tools/call
    r_init = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {}},
        headers=h["alpha_runner"],
    )
    assert r_init.status_code == 200
    assert "protocolVersion" in r_init.json()["result"]

    r_notif = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=h["alpha_runner"],
    )
    assert r_notif.status_code == 202

    r_list = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
        headers=h["alpha_runner"],
    )
    mcp_tools = r_list.json()["result"]["tools"]
    assert len(mcp_tools) == 1
    assert mcp_tools[0]["name"] == "get_open_tickets"
    assert list(mcp_tools[0]["inputSchema"]["properties"].keys()) == ["customer_email"]

    # Cross-tenant isolation: Tenant Beta sees 0 tools on /api/mcp
    r_beta_list = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 12, "method": "tools/list"},
        headers=h["beta_admin"],
    )
    assert r_beta_list.json()["result"]["tools"] == []

    # MCP tools/call executes with locked parameters enforced
    r_call = await client.post(
        "/api/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "get_open_tickets",
                "arguments": {"customer_email": "mcp@alpha.io", "table_name": "ignored_override"},
            },
        },
        headers=h["alpha_runner"],
    )
    assert r_call.status_code == 200
    call_res = r_call.json()["result"]
    assert call_res["isError"] is False
    assert call_res["structuredContent"]["received_input"]["table_name"] == "tickets_prod"
    assert call_res["structuredContent"]["received_input"]["customer_email"] == "mcp@alpha.io"

    # 3. Parent Base Node disable cascade: disabling crm_tickets_connector hides & blocks tool immediately
    async with sf() as session:
        cn = (await session.execute(select(CustomerNodeDB).where(CustomerNodeDB.id == "cn-alpha-crm"))).scalar_one()
        cn.is_enabled = False
        await session.commit()

    r_list_after_disable = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 14, "method": "tools/list"},
        headers=h["alpha_runner"],
    )
    assert r_list_after_disable.json()["result"]["tools"] == []

    r_call_blocked = await client.post(
        "/api/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tools/call",
            "params": {"name": "get_open_tickets", "arguments": {"customer_email": "mcp@alpha.io"}},
        },
        headers=h["alpha_runner"],
    )
    assert "error" in r_call_blocked.json()


@pytest.mark.asyncio
async def test_system_admin_global_tool_requires_tenant_assignment(tools_env):
    client: AsyncClient = tools_env["client"]
    h = tools_env["headers"]
    sf = tools_env["session_factory"]

    # Tenant Admin cannot publish scope="system" (403)
    r_forbid = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "crm_tickets_connector",
            "name": "Global Lookup",
            "tool_slug": "global_crm_lookup",
            "description": "System-wide tool",
            "category": "tools",
            "scope": "system",
        },
        headers=h["alpha_admin"],
    )
    assert r_forbid.status_code == 403

    # System Admin publishes System-Wide Global Tool
    r_sys = await client.post(
        "/api/studio/tools/configured",
        json={
            "base_node_name": "crm_tickets_connector",
            "name": "Global CRM Lookup",
            "tool_slug": "global_crm_lookup",
            "description": "System-wide CRM ticket tool",
            "category": "tools",
            "scope": "system",
            "is_mcp_exposed": True,
        },
        headers=h["sys"],
    )
    assert r_sys.status_code == 201
    sys_tool_node_name = r_sys.json()["tool"]["node_name"]
    assert sys_tool_node_name == "tool_global_global_crm_lookup"

    # Unassigned to Tenant Alpha initially -> invisible to Alpha Designer
    r_alpha_before = await client.get("/api/studio/tools", headers=h["alpha_des1"])
    assert all(t["slug"] != "global_crm_lookup" for t in r_alpha_before.json()["configured_tools"])

    # Assign in customer_nodes for Tenant Alpha -> immediately visible to Alpha, still invisible to Beta
    async with sf() as session:
        session.add(
            CustomerNodeDB(
                id="cn-alpha-global-tool",
                customer_id="tenant-alpha",
                node_name=sys_tool_node_name,
                is_enabled=True,
                properties={},
            )
        )
        await session.commit()

    r_alpha_after = await client.get("/api/studio/tools", headers=h["alpha_des1"])
    assert any(t["slug"] == "global_crm_lookup" for t in r_alpha_after.json()["configured_tools"])

    r_beta = await client.get("/api/studio/tools", headers=h["beta_admin"])
    assert all(t["slug"] != "global_crm_lookup" for t in r_beta.json()["configured_tools"])
