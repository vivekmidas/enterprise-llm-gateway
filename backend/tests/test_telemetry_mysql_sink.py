"""Tests for MySQL telemetry schema & non-blocking async sink (DASH-P1-01 / #43)."""

import time
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.core.telemetry import TelemetryRecord, _registered_sinks
from app.core.telemetry_mysql_sink import (
    build_execution_row,
    build_tool_invocation_row,
    classify_error_code,
    install_mysql_telemetry_sink,
    persist_telemetry_record,
    uninstall_mysql_telemetry_sink,
)
from app.models.db_models import ExecutionTelemetryDB, ToolInvocationTelemetryDB


def _make_record(**overrides) -> TelemetryRecord:
    now = time.time()
    defaults = dict(
        trace_id="trace-1",
        span_id="span-1",
        parent_span_id=None,
        span_type="workflow",
        name="invoice_pipeline",
        started_at=now - 0.5,
        started_at_iso="2026-12-25T00:00:00Z",
        ended_at=now,
        ended_at_iso="2026-12-25T00:00:00.5Z",
        latency_ms=500.0,
        status="completed",
        customer_id="cust-1",
        user_id="user-1",
        entity_type="workflow",
        entity_id="wf-1",
        entity_slug="invoice_pipeline",
        entity_name="Invoice Pipeline",
        source="api",
        input_payload={"secret_prompt": "do not store"},
        output_payload={"secret_output": "do not store"},
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
        model_name="gpt-4o",
        model_provider="openai",
    )
    defaults.update(overrides)
    return TelemetryRecord(**defaults)


@pytest.mark.parametrize(
    ("error_type", "error_message", "expected"),
    [
        ("TimeoutError", "request timed out", "timeout"),
        ("RateLimitError", "HTTP 429 too many requests", "rate_limit_429"),
        ("AuthError", "401 unauthorized api key", "auth_error"),
        ("ValidationError", "schema mismatch", "validation_error"),
        ("ToolError", "mcp server failed", "tool_error"),
        ("UpstreamError", "503 service unavailable", "provider_error"),
        ("RuntimeError", "unexpected failure", "unknown"),
        (None, None, None),
    ],
)
def test_classify_error_code(error_type, error_message, expected):
    assert classify_error_code(error_type, error_message) == expected


def test_build_execution_row_excludes_raw_payloads_and_maps_fields():
    rec = _make_record(
        violations=["pii_redacted"],
        metadata={"workflow_id": "wf-99", "environment": "sandbox", "estimated_cost_usd": 0.0123},
        status="paused_hitl",
    )
    row = build_execution_row(rec)
    assert isinstance(row, ExecutionTelemetryDB)
    assert row.customer_id == "cust-1"
    assert row.workflow_id == "wf-99"
    assert row.environment == "sandbox"
    assert row.guardrail_triggered is True
    assert row.guardrail_type == "pii_redacted"
    assert row.hitl_pending is True
    assert row.estimated_cost_usd == 0.0123
    assert row.total_tokens == 150
    assert not hasattr(row, "input_payload")
    assert not hasattr(row, "output_payload")


def test_build_tool_invocation_row_maps_tool_and_agent():
    rec = _make_record(
        span_id="span-tool-1",
        span_type="mcp",
        name="search_docs",
        entity_slug="search_docs",
        status="failed",
        error_type="TimeoutError",
        error_message="read timed out",
        metadata={"workflow_id": "wf-1", "agent_id": "agent-alpha"},
    )
    assert build_execution_row(rec) is None
    row = build_tool_invocation_row(rec)
    assert isinstance(row, ToolInvocationTelemetryDB)
    assert row.tool_name == "search_docs"
    assert row.tool_type == "mcp"
    assert row.agent_id == "agent-alpha"
    assert row.error_code == "timeout"


def test_build_rows_ignore_untracked_span_type():
    rec = _make_record(span_type="hitl")
    assert build_execution_row(rec) is None
    assert build_tool_invocation_row(rec) is None


@pytest.mark.asyncio
async def test_persist_telemetry_record_idempotent_and_queryable():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    exec_rec = _make_record(span_id="span-exec-1")
    tool_rec = _make_record(span_id="span-tool-1", span_type="tool", entity_slug="sql_query")

    await persist_telemetry_record(exec_rec, session_factory=factory)
    # Duplicate emit must be safely ignored
    await persist_telemetry_record(exec_rec, session_factory=factory)
    await persist_telemetry_record(tool_rec, session_factory=factory)

    async with factory() as session:
        exec_rows = (await session.execute(select(ExecutionTelemetryDB))).scalars().all()
        tool_rows = (await session.execute(select(ToolInvocationTelemetryDB))).scalars().all()

    assert len(exec_rows) == 1
    assert exec_rows[0].span_id == "span-exec-1"
    assert len(tool_rows) == 1
    assert tool_rows[0].tool_name == "sql_query"
    await engine.dispose()


@pytest.mark.asyncio
async def test_persist_telemetry_record_swallows_db_errors():
    def broken_factory():
        raise RuntimeError("MySQL down")

    # Must never raise into live execution
    await persist_telemetry_record(_make_record(), session_factory=broken_factory)


def test_install_and_uninstall_mysql_telemetry_sink():
    uninstall_mysql_telemetry_sink()
    assert persist_telemetry_record not in _registered_sinks
    install_mysql_telemetry_sink()
    assert persist_telemetry_record in _registered_sinks
    uninstall_mysql_telemetry_sink()
    assert persist_telemetry_record not in _registered_sinks
