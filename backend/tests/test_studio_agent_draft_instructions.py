"""
Isolated API tests for `POST /api/studio/agents/draft-instructions`.
Covers happy path (LLM mode), deterministic fallback, 401 unauthenticated,
422 extra="forbid", and tenant isolation (non-system_admin cannot spoof customer_id).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth.dependencies import dynamic_api_guard, get_current_user
from app.api.studio.router import require_studio_access
from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app
from app.core.types.users import User


def _auth_headers(
    user_id: str = "user-1",
    role: str = "workflow_designer",
    customer_id: str = "cust-a",
) -> dict[str, str]:
    token = create_access_token(
        {
            "user_id": user_id,
            "role": role,
            "customer_id": customer_id,
            "status": True,
        }
    )
    return {"Authorization": f"Bearer {token}"}


def _make_user(
    role: str = "workflow_designer",
    customer_id: str = "cust-a",
    permissions: list[str] | None = None,
) -> User:
    return User(
        id="user-1",
        username="designer",
        email="designer@example.com",
        role=role,
        customer_id=customer_id,
        permissions=permissions if permissions is not None else ["studio:hub:tools"],
        is_active=True,
    )


@pytest_asyncio.fixture
async def async_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_draft_instructions_requires_auth():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/studio/agents/draft-instructions", json={"name": "Triage"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_draft_instructions_forbids_unauthorized_role(async_session: AsyncSession):
    low_priv_user = _make_user(role="tenant_user", customer_id="cust-a", permissions=[])
    app.dependency_overrides[get_db] = lambda: async_session
    app.dependency_overrides[get_current_user] = lambda: low_priv_user
    app.dependency_overrides[dynamic_api_guard] = lambda: low_priv_user
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/studio/agents/draft-instructions",
                headers=_auth_headers(role="tenant_user", customer_id="cust-a"),
                json={"name": "Triage"},
            )
        assert resp.status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_draft_instructions_rejects_extra_fields(async_session: AsyncSession):
    user = _make_user()
    app.dependency_overrides[get_db] = lambda: async_session
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[dynamic_api_guard] = lambda: user
    app.dependency_overrides[require_studio_access] = lambda: user
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/studio/agents/draft-instructions",
                headers=_auth_headers(),
                json={"name": "Triage", "unexpected_field": "boom"},
            )
        assert resp.status_code == 422
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_draft_instructions_llm_happy_path_and_tenant_isolation(async_session: AsyncSession):
    user = _make_user(role="workflow_designer", customer_id="cust-a")
    app.dependency_overrides[get_db] = lambda: async_session
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[dynamic_api_guard] = lambda: user
    app.dependency_overrides[require_studio_access] = lambda: user
    mock_call = AsyncMock(
        return_value={"content": "You are Support Triage Agent. Always check get_customer_tickets first."}
    )
    try:
        with patch("app.api.studio.agents_service._call_llm_chat", mock_call):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/studio/agents/draft-instructions",
                    headers=_auth_headers(),
                    json={
                        "name": "Support Triage Agent",
                        "goal": "Triage inbound customer tickets and draft guarded replies",
                        "model_profile_id": "prof-1",
                        "customer_id": "cust-other-tenant",  # Must be ignored for non-system_admin
                        "tools": [
                            {
                                "name": "Get Customer Tickets",
                                "slug": "get_customer_tickets",
                                "description": "Fetches open tickets",
                                "exposed_params": ["customer_email"],
                                "require_hitl": False,
                            }
                        ],
                    },
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["llm_mode"] == "llm"
        assert "get_customer_tickets" in body["instructions"]
        # Verify tenant isolation: _call_llm_chat received caller's tenant_id ("cust-a"), NOT spoofed "cust-other-tenant"
        assert mock_call.await_count == 1
        called_args = mock_call.await_args.args
        assert called_args[1] == "cust-a"
        assert called_args[2] == "prof-1"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_draft_instructions_deterministic_fallback_without_model(async_session: AsyncSession):
    user = _make_user()
    app.dependency_overrides[get_db] = lambda: async_session
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[dynamic_api_guard] = lambda: user
    app.dependency_overrides[require_studio_access] = lambda: user
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/studio/agents/draft-instructions",
                headers=_auth_headers(),
                json={
                    "name": "Refund Helper",
                    "goal": "Verify order history before initiating refunds",
                    "tools": [
                        {
                            "name": "Process Refund",
                            "slug": "process_refund",
                            "description": "Triggers refund workflow",
                            "exposed_params": ["order_id"],
                            "require_hitl": True,
                        }
                    ],
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["llm_mode"] == "deterministic_fallback"
        assert "Refund Helper" in body["instructions"]
        assert "process_refund" in body["instructions"]
        assert "human approval" in body["instructions"].lower()
    finally:
        app.dependency_overrides.clear()
