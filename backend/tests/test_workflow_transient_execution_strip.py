"""
Isolated API & Store Tests for STORY-OBS-CLEAR-001:
Verifies transient node execution fields (`executionStatus`, `output`, `error`)
are stripped both when saving workflows and when hydrating existing/legacy rows.
Uses in-memory SQLite + FakeRedis so live/dev databases are never touched.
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
    RoleDB,
    RolePermissionDB,
    UserDB,
    WorkflowDB,
)


class _FakeRedis:
    """Minimal in-memory async Redis stub for isolated cache calls."""

    def __init__(self):
        self.kv: dict[str, str] = {}

    async def get(self, key: str):
        return self.kv.get(key)

    async def setex(self, key: str, ttl: int, value: str):
        self.kv[key] = value
        return True

    async def delete(self, *keys: str):
        for k in keys:
            self.kv.pop(k, None)
        return len(keys)

    def pipeline(self):
        redis_self = self

        class _Pipe:
            def __init__(self):
                self.ops: list[tuple[str, str]] = []

            def incr(self, k: str):
                self.ops.append(("incr", k))

            def expire(self, k: str, ttl: int):
                self.ops.append(("expire", k))

            async def execute(self):
                out = []
                for op, key in self.ops:
                    if op == "incr":
                        nxt = int(redis_self.kv.get(key) or 0) + 1
                        redis_self.kv[key] = str(nxt)
                        out.append(nxt)
                    else:
                        out.append(True)
                return out

        return _Pipe()


@pytest_asyncio.fixture
async def isolated_env(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    TestingSessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    fake_redis = _FakeRedis()

    async def _override_get_db():
        async with TestingSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.workflows.store.AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.core.cache.get_redis_client", lambda: fake_redis)
    monkeypatch.setattr(auth_deps, "_CACHED_ROUTE_RULES", [])

    async with TestingSessionLocal() as session:
        session.add_all(
            [
                CustomerDB(id="tenant-alpha", name="Alpha Corp", domain="alpha.io"),
                CustomerDB(id="tenant-beta", name="Beta Corp", domain="beta.io"),
                RoleDB(
                    id="role-designer",
                    role_name="Workflow Designer",
                    role_type="workflow_designer",
                    is_system_preset=True,
                ),
            ]
        )
        for idx, perm in enumerate(
            (
                "workflows:builder:view",
                "workflows:builder:create",
                "workflows:builder:edit",
                "workflows:builder:execute",
            )
        ):
            session.add(
                RolePermissionDB(id=f"rp-{idx}", role_id="role-designer", permission_id=perm)
            )
        session.add(
            UserDB(
                id="u-alpha-designer",
                username="designer@alpha.io",
                email_id="designer@alpha.io",
                password="x",
                name="Alpha Designer",
                role="workflow_designer",
                role_id="role-designer",
                customer_id="tenant-alpha",
                status="active",
            )
        )
        await session.commit()

    token = create_access_token(
        {
            "user_id": "u-alpha-designer",
            "email": "designer@alpha.io",
            "role": "workflow_designer",
            "customer_id": "tenant-alpha",
        }
    )
    headers = {"Authorization": f"Bearer {token}"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield {"client": ac, "headers": headers, "session_factory": TestingSessionLocal}

    app.dependency_overrides.pop(get_db, None)
    await engine.dispose()


@pytest.mark.asyncio
async def test_save_and_load_strips_transient_node_execution_state(isolated_env):
    """
    STORY-OBS-CLEAR-001: Saving a workflow whose ReactFlow nodes carry transient
    executionStatus/output/error fields strips those fields before persisting
    and returns clean idle nodes on GET /workflows/{id}.
    """
    client: AsyncClient = isolated_env["client"]
    headers: dict = isolated_env["headers"]
    session_factory = isolated_env["session_factory"]

    workflow_id = "test-strip-transient-exec-wf-1"
    payload = {
        "id": workflow_id,
        "name": "Transient Execution Strip Workflow",
        "user_id": "u-alpha-designer",
        "customer_id": "tenant-alpha",
        "is_enabled": False,
        "nodes": [
            {
                "id": "trigger-1",
                "type": "custom",
                "position": {"x": 100, "y": 120},
                "data": {
                    "name": "api_webhook_agent",
                    "label": "Webhook Entry",
                    "node_type": "TRIGGER",
                    "category": "Trigger",
                    "executionStatus": "success",
                    "output": {"message": "Stale simulated output"},
                    "error": "Stale error text",
                    "properties": {"base_path": "strip-transient-test"},
                },
            }
        ],
        "edges": [],
        "category": "testing",
        "description": "Verifies transient execution state is not persisted",
    }

    save_res = await client.post("/workflows", json=payload, headers=headers)
    assert save_res.status_code == 201

    # Verify raw persisted JSON column in DB has zero transient execution keys
    async with session_factory() as session:
        raw_def = (
            await session.execute(
                select(WorkflowDB.definition).where(WorkflowDB.id == workflow_id)
            )
        ).scalar_one()
        saved_node_data = raw_def["nodes"][0]["data"]
        assert "executionStatus" not in saved_node_data
        assert "output" not in saved_node_data
        assert "error" not in saved_node_data
        assert saved_node_data["label"] == "Webhook Entry"

    # Verify GET /workflows/{id} returns clean node data without executionStatus/output/error
    get_res = await client.get(f"/workflows/{workflow_id}", headers=headers)
    assert get_res.status_code == 200
    hydrated_node_data = get_res.json()["nodes_structure"][0]["data"]
    assert "executionStatus" not in hydrated_node_data
    assert "output" not in hydrated_node_data
    assert "error" not in hydrated_node_data
    assert hydrated_node_data["label"] == "Webhook Entry"


@pytest.mark.asyncio
async def test_legacy_persisted_execution_status_stripped_on_hydration(isolated_env):
    """
    STORY-OBS-CLEAR-001: Existing DB rows containing legacy executionStatus='success'
    and output payloads hydrate cleanly without those transient fields.
    """
    client: AsyncClient = isolated_env["client"]
    headers: dict = isolated_env["headers"]
    session_factory = isolated_env["session_factory"]

    workflow_id = "test-legacy-exec-status-wf-2"
    create_payload = {
        "id": workflow_id,
        "name": "Legacy Persisted Status Workflow",
        "user_id": "u-alpha-designer",
        "customer_id": "tenant-alpha",
        "is_enabled": False,
        "nodes": [
            {
                "id": "node-legacy-1",
                "type": "custom",
                "data": {
                    "name": "Start",
                    "label": "Legacy Node",
                    "group": "Start",
                },
            }
        ],
        "edges": [],
    }
    res = await client.post("/workflows", json=create_payload, headers=headers)
    assert res.status_code == 201

    # Simulate pre-fix DB row containing persisted executionStatus='success' and output
    async with session_factory() as session:
        async with session.begin():
            db_wf = (
                await session.execute(select(WorkflowDB).where(WorkflowDB.id == workflow_id))
            ).scalar_one()
            legacy_def = dict(db_wf.definition)
            legacy_nodes = list(legacy_def.get("nodes", []))
            legacy_nodes[0] = {
                **legacy_nodes[0],
                "data": {
                    **legacy_nodes[0]["data"],
                    "executionStatus": "success",
                    "output": {"legacy": True},
                    "error": "legacy error",
                },
            }
            legacy_def["nodes"] = legacy_nodes
            db_wf.definition = legacy_def

    get_res = await client.get(f"/workflows/{workflow_id}", headers=headers)
    assert get_res.status_code == 200
    hydrated_data = get_res.json()["nodes_structure"][0]["data"]
    assert "executionStatus" not in hydrated_data
    assert "output" not in hydrated_data
    assert "error" not in hydrated_data
    assert hydrated_data["label"] == "Legacy Node"


@pytest.mark.asyncio
async def test_workflow_endpoints_enforce_authn_and_tenant_scope(isolated_env):
    """Negative AuthN (401) and cross-tenant AuthZ (403) checks on workflow endpoints."""
    client: AsyncClient = isolated_env["client"]
    headers: dict = isolated_env["headers"]

    unauth_get = await client.get("/workflows/test-strip-transient-exec-wf-1")
    assert unauth_get.status_code == 401

    cross_tenant_post = await client.post(
        "/workflows",
        json={
            "id": "cross-tenant-wf",
            "name": "Cross Tenant",
            "user_id": "u-alpha-designer",
            "customer_id": "tenant-beta",
            "nodes": [],
            "edges": [],
        },
        headers=headers,
    )
    assert cross_tenant_post.status_code == 403
