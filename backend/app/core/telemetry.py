"""
Unified Execution Telemetry Capture Layer (`app.core.telemetry`).

Provides a single `contextvars`-backed `telemetry_span(...)` context manager that
captures structured execution spans across:
  - Studio V2 Agents (`invoke_agent`, `_call_llm_chat`, `_execute_bound_tool`)
  - Tier-2 Tools (`execute_v2_tool`, `execute_mcp_v2_tool`)
  - Tier-1 Runnable Resources (`execute_runnable_resource`)
  - BaseNode lifecycle (`BaseNode.run`)
  - Workflows (`WorkflowExecutor.execute_async`, `workflows/service.py`)
  - MCP JSON-RPC requests (`mcp/router.py`)
  - HITL pause & decision lifecycle (`approvals_service.py`)

Features:
  - Automatic parent-child `trace_id` / `parent_span_id` propagation via `contextvars`
  - Recursive secret/credential redaction and payload size capping
  - OpenTelemetry GenAI Semantic Conventions (`gen_ai.*`, `input.value`, `output.value`)
  - Prometheus execution & token usage metrics
  - Pluggable sink registry (`register_sink` / `unregister_sink`) so storage sinks
    (e.g., MySQL for Grafana dashboards) can subscribe without touching callers.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, List, Optional

import structlog
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from app.core.observability import (
    EXECUTION_COUNTER,
    EXECUTION_LATENCY,
    HITL_EVENTS_COUNTER,
    TOKEN_USAGE,
)
from app.utils.time_utils import to_iso_utc

logger = structlog.get_logger("enterprise_llm_gateway.telemetry")
tracer = trace.get_tracer("enterprise_llm_gateway.telemetry")

# Context variables for automatic parent-child nesting across async calls
_current_trace_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("telemetry_trace_id", default=None)
_current_span_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("telemetry_span_id", default=None)
_current_session_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(   "telemetry_session_id", default=None)

REDACTED = "***REDACTED***"
DEFAULT_MAX_PAYLOAD_BYTES = int(os.getenv("TELEMETRY_MAX_PAYLOAD_BYTES", "65536"))

# Substrings in dictionary keys that must always be masked in telemetry payloads
_SENSITIVE_KEY_MARKERS = (
    "api_key",
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "private_key",
    "client_secret",
    "access_key",
    "dsn",
    "connection_string",
    "credentials",
    "bearer",
)


def _is_sensitive_key(key: str) -> bool:
    low = key.lower().strip()
    return any(marker in low for marker in _SENSITIVE_KEY_MARKERS)


def sanitize_payload(
    value: Any,
    *,
    max_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
    _depth: int = 0,
) -> Any:
    """
    Recursively masks sensitive keys and caps serialized payload size.
    Never raises on non-JSON-serializable objects.
    """
    if _depth > 8:
        return "[max-depth]"

    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        # Attempt to parse JSON strings so embedded secret keys are also redacted
        stripped = value.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                parsed = json.loads(stripped)
                return sanitize_payload(parsed, max_bytes=max_bytes, _depth=_depth + 1)
            except Exception:
                pass
        if len(value.encode("utf-8", errors="ignore")) > max_bytes:
            return value[: max(256, max_bytes // 2)] + "...[truncated]"
        return value

    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_sensitive_key(ks):
                cleaned[ks] = REDACTED
            else:
                cleaned[ks] = sanitize_payload(v, max_bytes=max_bytes, _depth=_depth + 1)
        return _cap_serialized(cleaned, max_bytes=max_bytes)

    if isinstance(value, (list, tuple)):
        cleaned_list = [
            sanitize_payload(item, max_bytes=max_bytes, _depth=_depth + 1)
            for item in value[:200]
        ]
        if len(value) > 200:
            cleaned_list.append(f"...[{len(value) - 200} more items truncated]")
        return _cap_serialized(cleaned_list, max_bytes=max_bytes)

    # Fallback for Pydantic models or arbitrary objects
    if hasattr(value, "model_dump"):
        try:
            return sanitize_payload(value.model_dump(), max_bytes=max_bytes, _depth=_depth + 1)
        except Exception:
            pass
    return sanitize_payload(str(value), max_bytes=max_bytes, _depth=_depth + 1)


def _cap_serialized(obj: Any, *, max_bytes: int) -> Any:
    try:
        raw = json.dumps(obj, default=str)
    except Exception:
        return str(obj)[: max(256, max_bytes // 2)]
    if len(raw.encode("utf-8", errors="ignore")) <= max_bytes:
        return obj
    return {
        "_truncated": True,
        "_original_bytes": len(raw.encode("utf-8", errors="ignore")),
        "_preview": raw[: max(512, max_bytes // 2)] + "...[truncated]",
    }


def _to_otel_attr_str(value: Any, limit: int = 8192) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        s = value
    else:
        try:
            s = json.dumps(value, default=str)
        except Exception:
            s = str(value)
    return s if len(s) <= limit else s[:limit] + "...[truncated]"


def get_current_trace_id() -> Optional[str]:
    return _current_trace_id.get()


def get_current_span_id() -> Optional[str]:
    return _current_span_id.get()


def get_current_session_id() -> Optional[str]:
    return _current_session_id.get()


@dataclass
class TelemetryRecord:
    """Canonical telemetry event produced by every instrumented execution point."""

    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    span_type: str  # agent | llm_call | tool | resource | mcp | workflow | workflow_node | node | hitl
    name: str
    started_at: float
    started_at_iso: str
    ended_at: Optional[float] = None
    ended_at_iso: Optional[str] = None
    latency_ms: float = 0.0
    status: str = "running"  # running | completed | failed | paused_hitl | cancelled | skipped
    session_id: Optional[str] = None
    customer_id: Optional[str] = None
    user_id: Optional[str] = None
    auth_method: Optional[str] = None
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    entity_slug: Optional[str] = None
    entity_name: Optional[str] = None
    entity_version: Optional[str] = None
    base_node_name: Optional[str] = None
    source: Optional[str] = None
    iteration: Optional[int] = None
    input_payload: Any = None
    output_payload: Any = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    error_stack: Optional[str] = None
    model_provider: Optional[str] = None
    model_name: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    pending_action_id: Optional[str] = None
    violations: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# Pluggable sink registry (callable accepting TelemetryRecord; sync or async)
TelemetrySinkFn = Callable[[TelemetryRecord], Any]
_registered_sinks: List[TelemetrySinkFn] = []


def register_sink(sink: TelemetrySinkFn) -> None:
    if sink not in _registered_sinks:
        _registered_sinks.append(sink)


def unregister_sink(sink: TelemetrySinkFn) -> None:
    if sink in _registered_sinks:
        _registered_sinks.remove(sink)


def _dispatch_sinks(record: TelemetryRecord) -> None:
    """
    Emit completed TelemetryRecord to built-in sinks (structlog + Prometheus)
    and any registered downstream sinks (e.g., MySQL sink or test capture sink).
    Never raises.
    """
    # 1. Built-in structured log sink
    try:
        log_kwargs: Dict[str, Any] = {
            "trace_id": record.trace_id,
            "span_id": record.span_id,
            "parent_span_id": record.parent_span_id,
            "span_type": record.span_type,
            "span_name": record.name,
            "status": record.status,
            "latency_ms": record.latency_ms,
            "started_at": record.started_at_iso,
            "ended_at": record.ended_at_iso,
            "customer_id": record.customer_id,
            "user_id": record.user_id,
            "entity_type": record.entity_type,
            "entity_id": record.entity_id,
            "entity_slug": record.entity_slug,
            "entity_version": record.entity_version,
            "base_node_name": record.base_node_name,
            "source": record.source,
        }
        if record.session_id:
            log_kwargs["session_id"] = record.session_id
        if record.model_name:
            log_kwargs["model_provider"] = record.model_provider
            log_kwargs["model_name"] = record.model_name
        if record.total_tokens is not None:
            log_kwargs["prompt_tokens"] = record.prompt_tokens
            log_kwargs["completion_tokens"] = record.completion_tokens
            log_kwargs["total_tokens"] = record.total_tokens
        if record.pending_action_id:
            log_kwargs["pending_action_id"] = record.pending_action_id
        if record.violations:
            log_kwargs["violations"] = record.violations
        if record.error_message:
            log_kwargs["error_type"] = record.error_type
            log_kwargs["error_message"] = record.error_message
            logger.error("telemetry_span_completed", **log_kwargs)
        else:
            logger.info("telemetry_span_completed", **log_kwargs)
    except Exception:
        pass

    # 2. Built-in Prometheus metrics sink
    try:
        e_type = record.entity_type or record.span_type or "unknown"
        e_slug = record.entity_slug or record.base_node_name or record.name or "unknown"
        src = record.source or "internal"
        EXECUTION_COUNTER.labels(
            entity_type=e_type,
            entity_slug=e_slug,
            source=src,
            status=record.status,
        ).inc()
        EXECUTION_LATENCY.labels(
            entity_type=e_type,
            entity_slug=e_slug,
            source=src,
        ).observe(max(0.0, record.latency_ms / 1000.0))

        if record.span_type == "llm_call" or (record.prompt_tokens or record.completion_tokens):
            prov = record.model_provider or "unknown"
            mdl = record.model_name or "unknown"
            if record.prompt_tokens and record.prompt_tokens > 0:
                TOKEN_USAGE.labels(provider=prov, model=mdl, direction="input").inc(record.prompt_tokens)
            if record.completion_tokens and record.completion_tokens > 0:
                TOKEN_USAGE.labels(provider=prov, model=mdl, direction="output").inc(record.completion_tokens)

        if record.span_type == "hitl":
            HITL_EVENTS_COUNTER.labels(
                event=record.name,
                tool_slug=record.entity_slug or "unknown",
            ).inc()
    except Exception:
        pass

    # 3. Registered external/storage sinks (sync or async fire-and-forget)
    for sink in list(_registered_sinks):
        try:
            res = sink(record)
            if asyncio.iscoroutine(res):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(res)
                except RuntimeError:
                    pass
        except Exception as exc:
            logger.warning("telemetry_sink_failed", sink=getattr(sink, "__name__", str(sink)), error=str(exc))


class TelemetrySpanHandle:
    """Mutable handle yielded inside `async with telemetry_span(...) as sp:`."""

    def __init__(self, record: TelemetryRecord, otel_span: Any):
        self.record = record
        self._otel_span = otel_span

    @property
    def trace_id(self) -> str:
        return self.record.trace_id

    @property
    def span_id(self) -> str:
        return self.record.span_id

    @property
    def parent_span_id(self) -> Optional[str]:
        return self.record.parent_span_id

    def set_input(self, value: Any) -> None:
        self.record.input_payload = sanitize_payload(value)

    def set_output(self, value: Any) -> None:
        self.record.output_payload = sanitize_payload(value)

    def set_status(self, status: str) -> None:
        self.record.status = status

    def set_error(
        self,
        message: str,
        *,
        error_type: Optional[str] = None,
        stack: Optional[str] = None,
    ) -> None:
        self.record.status = "failed"
        self.record.error_message = str(message)
        if error_type:
            self.record.error_type = error_type
        if stack:
            self.record.error_stack = stack

    def set_llm_usage(
        self,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        total_tokens: Optional[int] = None,
    ) -> None:
        if provider:
            self.record.model_provider = provider
        if model:
            self.record.model_name = model
        if prompt_tokens is not None:
            self.record.prompt_tokens = int(prompt_tokens)
        if completion_tokens is not None:
            self.record.completion_tokens = int(completion_tokens)
        if total_tokens is not None:
            self.record.total_tokens = int(total_tokens)
        elif prompt_tokens is not None or completion_tokens is not None:
            self.record.total_tokens = int(prompt_tokens or 0) + int(completion_tokens or 0)

    def set_hitl(self, pending_action_id: Optional[str]) -> None:
        self.record.pending_action_id = pending_action_id

    def set_violations(self, violations: Optional[List[Any]]) -> None:
        if violations:
            self.record.violations = [str(v) for v in violations]

    def set_metadata(self, **kwargs: Any) -> None:
        for k, v in kwargs.items():
            if v is not None:
                self.record.metadata[k] = sanitize_payload(v)


def _populate_otel_attributes(otel_span: Any, record: TelemetryRecord) -> None:
    """Attach standard OpenTelemetry + GenAI Semantic Convention attributes."""
    attrs: Dict[str, Any] = {
        "gateway.trace_id": record.trace_id,
        "gateway.span_id": record.span_id,
        "gateway.span_type": record.span_type,
        "gateway.status": record.status,
        "gateway.latency_ms": record.latency_ms,
    }
    if record.parent_span_id:
        attrs["gateway.parent_span_id"] = record.parent_span_id
    if record.customer_id:
        attrs["tenant.id"] = str(record.customer_id)
    if record.user_id:
        attrs["user.id"] = str(record.user_id)
    if record.session_id:
        attrs["session.id"] = str(record.session_id)
    if record.auth_method:
        attrs["auth.method"] = record.auth_method
    if record.entity_type:
        attrs["entity.type"] = record.entity_type
    if record.entity_id:
        attrs["entity.id"] = str(record.entity_id)
    if record.entity_slug:
        attrs["entity.slug"] = record.entity_slug
    if record.entity_name:
        attrs["entity.name"] = record.entity_name
    if record.entity_version:
        attrs["entity.version"] = str(record.entity_version)
    if record.base_node_name:
        attrs["node.base_name"] = record.base_node_name
    if record.source:
        attrs["gateway.source"] = record.source
    if record.iteration is not None:
        attrs["agent.iteration"] = int(record.iteration)
    if record.pending_action_id:
        attrs["hitl.pending_action_id"] = str(record.pending_action_id)

    # OpenTelemetry GenAI Semantic Conventions (Langfuse v3 / Phoenix / Tempo compatible)
    if record.model_provider:
        attrs["gen_ai.system"] = record.model_provider
    if record.model_name:
        attrs["gen_ai.request.model"] = record.model_name
    if record.prompt_tokens is not None:
        attrs["gen_ai.usage.input_tokens"] = int(record.prompt_tokens)
    if record.completion_tokens is not None:
        attrs["gen_ai.usage.output_tokens"] = int(record.completion_tokens)
    if record.total_tokens is not None:
        attrs["gen_ai.usage.total_tokens"] = int(record.total_tokens)

    if record.input_payload is not None:
        attrs["input.value"] = _to_otel_attr_str(record.input_payload)
    if record.output_payload is not None:
        attrs["output.value"] = _to_otel_attr_str(record.output_payload)

    if record.error_type:
        attrs["error.type"] = record.error_type
    if record.error_message:
        attrs["error.message"] = record.error_message[:2048]
    if record.violations:
        attrs["gateway.violations"] = _to_otel_attr_str(record.violations)

    for k, v in attrs.items():
        try:
            otel_span.set_attribute(k, v)
        except Exception:
            pass

    if record.status == "failed" or record.error_message:
        try:
            otel_span.set_status(Status(StatusCode.ERROR, record.error_message or "Execution failed"))
        except Exception:
            pass


@asynccontextmanager
async def telemetry_span(
    name: str,
    *,
    span_type: str,
    trace_id: Optional[str] = None,
    session_id: Optional[str] = None,
    customer_id: Optional[Any] = None,
    user_id: Optional[Any] = None,
    auth_method: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[Any] = None,
    entity_slug: Optional[str] = None,
    entity_name: Optional[str] = None,
    entity_version: Optional[Any] = None,
    base_node_name: Optional[str] = None,
    source: Optional[str] = None,
    iteration: Optional[int] = None,
    input_payload: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
):
    """
    Async context manager that creates a nested TelemetryRecord + OTel span,
    auto-propagates trace_id/span_id to child spans via contextvars, stamps timing,
    captures unhandled exceptions, and dispatches to all sinks on exit.
    """
    parent_trace_id = _current_trace_id.get()
    parent_span_id = _current_span_id.get()
    parent_session_id = _current_session_id.get()

    resolved_trace_id = trace_id or parent_trace_id or f"tr_{uuid.uuid4().hex[:16]}"
    resolved_span_id = f"sp_{uuid.uuid4().hex[:16]}"
    resolved_session_id = session_id or parent_session_id

    start_ts = time.time()
    perf_start = time.perf_counter()

    record = TelemetryRecord(
        trace_id=resolved_trace_id,
        span_id=resolved_span_id,
        parent_span_id=parent_span_id,
        span_type=span_type,
        name=name,
        started_at=start_ts,
        started_at_iso=to_iso_utc(start_ts),
        status="running",
        session_id=resolved_session_id,
        customer_id=str(customer_id) if customer_id is not None else None,
        user_id=str(user_id) if user_id is not None else None,
        auth_method=auth_method,
        entity_type=entity_type or span_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        entity_slug=entity_slug,
        entity_name=entity_name,
        entity_version=str(entity_version) if entity_version is not None else None,
        base_node_name=base_node_name,
        source=source,
        iteration=iteration,
        input_payload=sanitize_payload(input_payload) if input_payload is not None else None,
        metadata=sanitize_payload(metadata) if isinstance(metadata, dict) else {},
    )

    tok_trace = _current_trace_id.set(resolved_trace_id)
    tok_span = _current_span_id.set(resolved_span_id)
    tok_sess = _current_session_id.set(resolved_session_id)

    with tracer.start_as_current_span(name) as otel_span:
        handle = TelemetrySpanHandle(record, otel_span)
        try:
            yield handle
            if record.status == "running":
                record.status = "completed"
        except asyncio.CancelledError:
            record.status = "cancelled"
            record.error_type = "CancelledError"
            record.error_message = "Execution cancelled"
            raise
        except Exception as exc:
            record.status = "failed"
            record.error_type = type(exc).__name__
            record.error_message = str(exc)
            record.error_stack = traceback.format_exc()
            try:
                otel_span.record_exception(exc)
            except Exception:
                pass
            raise
        finally:
            end_ts = time.time()
            record.ended_at = end_ts
            record.ended_at_iso = to_iso_utc(end_ts)
            record.latency_ms = round((time.perf_counter() - perf_start) * 1000.0, 2)
            _populate_otel_attributes(otel_span, record)
            _current_trace_id.reset(tok_trace)
            _current_span_id.reset(tok_span)
            _current_session_id.reset(tok_sess)
            _dispatch_sinks(record)


def emit_instant_event(
    name: str,
    *,
    span_type: str,
    trace_id: Optional[str] = None,
    session_id: Optional[str] = None,
    customer_id: Optional[Any] = None,
    user_id: Optional[Any] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[Any] = None,
    entity_slug: Optional[str] = None,
    entity_name: Optional[str] = None,
    source: Optional[str] = None,
    status: str = "completed",
    input_payload: Any = None,
    output_payload: Any = None,
    pending_action_id: Optional[str] = None,
    error_message: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> TelemetryRecord:
    """Emit a point-in-time telemetry event (e.g., HITL pause or approval decision)."""
    now = time.time()
    iso = to_iso_utc(now)
    record = TelemetryRecord(
        trace_id=trace_id or _current_trace_id.get() or f"tr_{uuid.uuid4().hex[:16]}",
        span_id=f"sp_{uuid.uuid4().hex[:16]}",
        parent_span_id=_current_span_id.get(),
        span_type=span_type,
        name=name,
        started_at=now,
        started_at_iso=iso,
        ended_at=now,
        ended_at_iso=iso,
        latency_ms=0.0,
        status=status,
        session_id=session_id or _current_session_id.get(),
        customer_id=str(customer_id) if customer_id is not None else None,
        user_id=str(user_id) if user_id is not None else None,
        entity_type=entity_type or span_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        entity_slug=entity_slug,
        entity_name=entity_name,
        source=source,
        input_payload=sanitize_payload(input_payload) if input_payload is not None else None,
        output_payload=sanitize_payload(output_payload) if output_payload is not None else None,
        pending_action_id=pending_action_id,
        error_message=error_message,
        metadata=sanitize_payload(metadata) if isinstance(metadata, dict) else {},
    )
    with tracer.start_as_current_span(name) as otel_span:
        _populate_otel_attributes(otel_span, record)
    _dispatch_sinks(record)
    return record
