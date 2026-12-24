"""
Non-blocking MySQL Telemetry Sink (`app.core.telemetry_mysql_sink`).

Reference: EPIC-DASHBOARD-001 / DASH-P1-01 / GitHub Issue #43.

Subscribes to `app.core.telemetry.register_sink` and persists structured,
indexed execution summaries (`execution_telemetry`) and tool invocations
(`tool_invocation_telemetry`) without storing large raw prompt/output JSON
payloads. Any DB write error is logged and swallowed so live LLM execution is
never stalled or failed by telemetry persistence.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

import structlog
from sqlalchemy.exc import IntegrityError

from app.core.database import AsyncSessionLocal
from app.core.telemetry import TelemetryRecord, register_sink, unregister_sink
from app.models.db_models import ExecutionTelemetryDB, ToolInvocationTelemetryDB

logger = structlog.get_logger("enterprise_llm_gateway.telemetry_mysql_sink")

EXECUTION_SPAN_TYPES = frozenset({"workflow", "agent", "llm_call"})
TOOL_SPAN_TYPES = frozenset({"tool", "mcp", "resource", "node", "workflow_node"})


def classify_error_code(error_type: Optional[str], error_message: Optional[str]) -> Optional[str]:
    """Map raw exception type/message to a canonical dashboard error category."""
    if not error_type and not error_message:
        return None
    haystack = f"{error_type or ''} {error_message or ''}".lower()
    if "timeout" in haystack or "timed out" in haystack:
        return "timeout"
    if "429" in haystack or "rate limit" in haystack or "too many requests" in haystack:
        return "rate_limit_429"
    if any(tok in haystack for tok in ("401", "403", "unauthorized", "forbidden", "api key", "auth")):
        return "auth_error"
    if any(tok in haystack for tok in ("validation", "schema", "pydantic", "invalid")):
        return "validation_error"
    if "tool" in haystack or "mcp" in haystack:
        return "tool_error"
    if any(tok in haystack for tok in ("500", "502", "503", "504", "provider", "upstream")):
        return "provider_error"
    return "unknown"


def _epoch_to_utc_naive(ts: Optional[float]) -> Optional[datetime]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


def _normalize_environment(record: TelemetryRecord) -> str:
    env = (record.metadata or {}).get("environment") or (record.source or "")
    return "sandbox" if "sandbox" in str(env).lower() else "production"


def _estimate_cost_usd(record: TelemetryRecord) -> float:
    """Use explicit metadata cost if supplied; otherwise compute a conservative placeholder estimate."""
    explicit = (record.metadata or {}).get("estimated_cost_usd")
    if isinstance(explicit, (int, float)) and explicit >= 0:
        return round(float(explicit), 6)
    prompt_tokens = max(0, int(record.prompt_tokens or 0))
    completion_tokens = max(0, int(record.completion_tokens or 0))
    if prompt_tokens == 0 and completion_tokens == 0:
        return 0.0
    # Conservative default blend when provider pricing metadata is absent
    return round((prompt_tokens * 0.000001) + (completion_tokens * 0.000002), 6)


def _sanitize_error_message(message: Optional[str]) -> Optional[str]:
    if not message:
        return None
    return str(message)[:512]


def build_execution_row(record: TelemetryRecord) -> Optional[ExecutionTelemetryDB]:
    """Map a TelemetryRecord into an ExecutionTelemetryDB row (no raw payloads)."""
    if record.span_type not in EXECUTION_SPAN_TYPES:
        return None

    violations = record.violations or []
    guardrail_triggered = bool(violations)
    guardrail_type = str(violations[0])[:64] if violations else None

    metadata = record.metadata or {}
    workflow_id = metadata.get("workflow_id") or (record.entity_id if record.entity_type == "workflow" else None)
    agent_id = metadata.get("agent_id") or (
        record.entity_slug or record.entity_id if record.entity_type == "agent" or record.span_type == "agent" else None
    )

    prompt_tokens = max(0, int(record.prompt_tokens or 0))
    completion_tokens = max(0, int(record.completion_tokens or 0))
    total_tokens = max(prompt_tokens + completion_tokens, int(record.total_tokens or 0))

    status = (record.status or "completed").lower()
    if status == "paused_hitl":
        hitl_pending = True
    else:
        hitl_pending = bool(record.pending_action_id)

    error_code = classify_error_code(record.error_type, record.error_message) if status == "failed" or record.error_type else None

    return ExecutionTelemetryDB(
        trace_id=record.trace_id[:64],
        span_id=record.span_id[:64],
        span_type=record.span_type[:32],
        customer_id=str(record.customer_id)[:36] if record.customer_id else None,
        user_id=str(record.user_id)[:36] if record.user_id else None,
        workflow_id=str(workflow_id)[:128] if workflow_id else None,
        agent_id=str(agent_id)[:128] if agent_id else None,
        entity_name=(record.entity_name or record.name or "")[:255] or None,
        environment=_normalize_environment(record),
        status=status[:32],
        error_code=error_code,
        error_message=_sanitize_error_message(record.error_message),
        latency_ms=max(0.0, float(record.latency_ms or 0.0)),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        estimated_cost_usd=_estimate_cost_usd(record),
        model_name=str(record.model_name)[:128] if record.model_name else None,
        provider_name=str(record.model_provider)[:128] if record.model_provider else None,
        guardrail_triggered=guardrail_triggered,
        guardrail_type=guardrail_type,
        hitl_pending=hitl_pending,
        source=str(record.source)[:64] if record.source else None,
        started_at=_epoch_to_utc_naive(record.started_at) or datetime.utcnow(),
        completed_at=_epoch_to_utc_naive(record.ended_at),
    )


def build_tool_invocation_row(record: TelemetryRecord) -> Optional[ToolInvocationTelemetryDB]:
    """Map a TelemetryRecord into a ToolInvocationTelemetryDB row (no raw payloads)."""
    if record.span_type not in TOOL_SPAN_TYPES:
        return None

    metadata = record.metadata or {}
    workflow_id = metadata.get("workflow_id")
    agent_id = metadata.get("agent_id") or metadata.get("parent_agent_slug")
    tool_name = record.entity_slug or record.base_node_name or record.entity_name or record.name or "unknown"
    status = (record.status or "completed").lower()
    error_code = classify_error_code(record.error_type, record.error_message) if status == "failed" or record.error_type else None

    return ToolInvocationTelemetryDB(
        trace_id=record.trace_id[:64],
        span_id=record.span_id[:64],
        parent_span_id=record.parent_span_id[:64] if record.parent_span_id else None,
        customer_id=str(record.customer_id)[:36] if record.customer_id else None,
        workflow_id=str(workflow_id)[:128] if workflow_id else None,
        agent_id=str(agent_id)[:128] if agent_id else None,
        tool_name=str(tool_name)[:255],
        tool_type=record.span_type[:32],
        environment=_normalize_environment(record),
        status=status[:32],
        error_code=error_code,
        latency_ms=max(0.0, float(record.latency_ms or 0.0)),
        started_at=_epoch_to_utc_naive(record.started_at) or datetime.utcnow(),
        completed_at=_epoch_to_utc_naive(record.ended_at),
    )


async def persist_telemetry_record(
    record: TelemetryRecord,
    *,
    session_factory: Optional[Callable[[], Any]] = None,
) -> None:
    """
    Persist a single TelemetryRecord asynchronously into MySQL.
    Swallows all errors so live LLM execution is never stalled or failed.
    Duplicate `span_id` inserts are ignored idempotently.
    """
    row = build_execution_row(record) or build_tool_invocation_row(record)
    if row is None:
        return

    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as session:
            session.add(row)
            await session.commit()
    except IntegrityError:
        # Idempotent ignore when the same span_id is emitted more than once
        logger.debug("telemetry_mysql_duplicate_span_ignored", span_id=record.span_id)
    except Exception as exc:
        logger.warning(
            "telemetry_mysql_write_failed",
            span_id=record.span_id,
            span_type=record.span_type,
            error=str(exc),
        )


def install_mysql_telemetry_sink() -> None:
    """Register the non-blocking MySQL telemetry sink globally."""
    register_sink(persist_telemetry_record)


def uninstall_mysql_telemetry_sink() -> None:
    """Unregister the MySQL telemetry sink (used in tests/shutdown)."""
    unregister_sink(persist_telemetry_record)
