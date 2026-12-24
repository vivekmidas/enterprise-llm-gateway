"""Tests for Metrics / KPI aggregated backend API (DASH-P1-02 / #44)."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth.dependencies import dynamic_api_guard, get_current_user
from app.core.security.jwt import create_access_token
from app.api.observability.metrics_service import (
    RANGE_CONFIG,
    check_rate_limit,
    reset_rate_limiter,
)
from app.core.database import Base, get_db
from app.core.types.users import User
from app.main import app
from app.models.db_models import ExecutionTelemetryDB, ToolInvocationTelemetryDB


def _user(role: str, customer_id: str | None = "cust-a", user_id: str = "u-1") -> User:
    return User(id=user_id, email=f"{role}@test.local", role=role, customer_id=customer_id, name=role)


@pytest.fixture
async def seeded_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    now = datetime.utcnow()
    async with factory() as session:
        session.add_all(
            [
                ExecutionTelemetryDB(
                    trace_id="t1",
                    span_id="s1",
                    span_type="workflow",
                    customer_id="cust-a",
                    workflow_id="wf-1",
                    agent_id="agent-1",
                    status="completed",
                    latency_ms=120.0,
                    prompt_tokens=100,
                    completion_tokens=50,
                    total_tokens=150,
                    estimated_cost_usd=0.01,
                    provider_name="openai",
                    guardrail_triggered=True,
                    guardrail_type="pii",
                    started_at=now - timedelta(minutes=10),
                ),
                ExecutionTelemetryDB(
                    trace_id="t2",
                    span_id="s2",
                    span_type="workflow",
                    customer_id="cust-a",
                    workflow_id="wf-1",
                    agent_id="agent-1",
                    status="failed",
                    error_code="timeout",
                    latency_ms=900.0,
                    prompt_tokens=50,
                    completion_tokens=0,
                    total_tokens=50,
                    estimated_cost_usd=0.002,
                    provider_name="openai",
                    started_at=now - timedelta(minutes=5),
                ),
                ExecutionTelemetryDB(
                    trace_id="t3",
                    span_id="s3",
                    span_type="workflow",
                    customer_id="cust-b",
                    workflow_id="wf-2",
                    agent_id="agent-2",
                    status="completed",
                    latency_ms=200.0,
                    prompt_tokens=200,
                    completion_tokens=100,
                    total_tokens=300,
                    estimated_cost_usd=0.02,
                    provider_name="anthropic",
                    started_at=now - timedelta(minutes=15),
                ),
            ]
        )
        # 10 tools to verify top-8 + "Other" capping
        for idx in range(10):
            session.add(
                ToolInvocationTelemetryDB(
                    trace_id="t1",
                    span_id=f"tool-{idx}",
                    customer_id="cust-a",
                    workflow_id="wf-1",
                    agent_id="agent-1",
                    tool_name=f"tool_{idx:02d}",
                    tool_type="tool",
                    status="completed",
                    latency_ms=float((idx + 1) * 10),
                    started_at=now - timedelta(minutes=8),
                )
            )
        await session.commit()

    yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def _clean_overrides_and_limits():
    reset_rate_limiter()
    yield
    app.dependency_overrides.clear()
    reset_rate_limiter()


async def _call_with_user(factory, user: User | None, url: str):
    async def override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    headers = {}
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[dynamic_api_guard] = lambda: None
        token = create_access_token(
            {"user_id": user.id, "role": user.role, "customer_id": user.customer_id, "sub": user.email}
        )
        headers["Authorization"] = f"Bearer {token}"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(url, headers=headers)


@pytest.mark.asyncio
async def test_unauthenticated_returns_401(seeded_db):
    resp = await _call_with_user(seeded_db, None, "/api/observability/metrics-kpi")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_sysadmin_global_metrics_and_fleet(seeded_db):
    with patch("app.api.observability.router.trace_store") as mock_ts:
        mock_ts.client = None
        resp = await _call_with_user(seeded_db, _user("system_admin", None), "/api/observability/metrics-kpi?range=24h")
    assert resp.status_code == 200
    body = resp.json()
    assert body["range_preset"] == "24h"
    assert body["bucket_minutes"] == 60
    assert body["kpi"]["total_executions"] == 3
    assert body["fleet"] is not None
    assert len(body["fleet"]["top_tenants"]) == 2
    assert "Other" in body["tool_activity_stacked"]["series_keys"]
    assert len(body["tool_activity_stacked"]["series_keys"]) == 9
    assert len(body["tool_latency_timeseries"]["active_series"]) == 5


@pytest.mark.asyncio
async def test_tenant_admin_isolated_and_no_fleet(seeded_db):
    with patch("app.api.observability.router.trace_store") as mock_ts:
        mock_ts.client = None
        resp = await _call_with_user(seeded_db, _user("tenant_admin", "cust-a"), "/api/observability/metrics-kpi?range=1h")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bucket_minutes"] == 1
    assert body["kpi"]["total_executions"] == 2
    assert body["kpi"]["error_rate_pct"] == 50.0
    assert body["kpi"]["guardrail_triggers"] == 1
    assert body["fleet"] is None


@pytest.mark.asyncio
async def test_tenant_admin_idor_blocked(seeded_db):
    resp = await _call_with_user(
        seeded_db,
        _user("tenant_admin", "cust-a"),
        "/api/observability/metrics-kpi?customer_id=cust-b",
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_non_admin_denied(seeded_db):
    resp = await _call_with_user(seeded_db, _user("tenant_user", "cust-a"), "/api/observability/metrics-kpi")
    assert resp.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("preset,bucket_min", [(k, v[1]) for k, v in RANGE_CONFIG.items()])
async def test_all_range_presets(seeded_db, preset, bucket_min):
    with patch("app.api.observability.router.trace_store") as mock_ts:
        mock_ts.client = None
        resp = await _call_with_user(
            seeded_db,
            _user("tenant_admin", "cust-a"),
            f"/api/observability/metrics-kpi?range={preset}",
        )
    assert resp.status_code == 200
    assert resp.json()["bucket_minutes"] == bucket_min


@pytest.mark.asyncio
async def test_invalid_range_returns_422(seeded_db):
    resp = await _call_with_user(
        seeded_db,
        _user("system_admin", None),
        "/api/observability/metrics-kpi?range=99d",
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_sysadmin_cross_tenant_emits_audit_log(seeded_db):
    with (
        patch("app.api.observability.router.trace_store") as mock_ts,
        patch("structlog.get_logger") as mock_get_logger,
    ):
        mock_ts.client = None
        audit_logger = mock_get_logger.return_value
        resp = await _call_with_user(
            seeded_db,
            _user("system_admin", None, user_id="sys-1"),
            "/api/observability/metrics-kpi?customer_id=cust-b",
        )
    assert resp.status_code == 200
    assert resp.json()["kpi"]["total_executions"] == 1
    audit_logger.info.assert_any_call(
        "system_admin_cross_tenant_metrics_view",
        actor_user_id="sys-1",
        target_customer_id="cust-b",
        range_preset="24h",
    )


@pytest.mark.asyncio
async def test_rate_limit_returns_429(seeded_db):
    # Exhaust limiter for u-limit
    for _ in range(30):
        assert check_rate_limit("metrics_kpi:u-limit") is None

    resp = await _call_with_user(
        seeded_db,
        _user("tenant_admin", "cust-a", user_id="u-limit"),
        "/api/observability/metrics-kpi",
    )
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers


@pytest.mark.asyncio
async def test_db_outage_returns_503_not_zeros(seeded_db):
    with (
        patch("app.api.observability.router.trace_store") as mock_ts,
        patch("app.api.observability.metrics_service.query_metrics_kpi", new=AsyncMock(side_effect=RuntimeError("DB down"))),
    ):
        mock_ts.client = None
        resp = await _call_with_user(
            seeded_db,
            _user("system_admin", None),
            "/api/observability/metrics-kpi",
        )
    assert resp.status_code == 503
    assert "unavailable" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_redis_cache_failure_falls_back_to_mysql(seeded_db):
    broken_redis = AsyncMock()
    broken_redis.get.side_effect = RuntimeError("Redis down")
    broken_redis.set.side_effect = RuntimeError("Redis down")

    with patch("app.api.observability.router.trace_store") as mock_ts:
        mock_ts.client = broken_redis
        resp = await _call_with_user(
            seeded_db,
            _user("tenant_admin", "cust-a"),
            "/api/observability/metrics-kpi?range=24h",
        )
    assert resp.status_code == 200
    assert resp.json()["kpi"]["total_executions"] == 2
