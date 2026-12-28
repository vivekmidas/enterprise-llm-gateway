"""
`agent_invoke_node` — Thin DAG-to-Studio-Agent Handover Bridge (#65 / EPIC-SHOWCASE-001).

Delegates directly to the existing `app.api.studio.agents_service.invoke_agent(..., source="workflow_dag")`
with zero duplicated agent loop. Enforces:
- Strict tenant isolation (`customer_id` derived from execution context)
- Recursion/cycle guard (`call_stack` + `max_depth`)
- Safe `{{ field }}` prompt templating (no `eval()`)
- Optional JSON extraction into `structured_output`
- HITL pause propagation (`paused_hitl=True`, `pending_action_id`)
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import structlog
from fastapi import HTTPException

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

logger = structlog.get_logger(__name__)

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.\-]+)\s*\}\}")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)
_RESERVED_CONTEXT_KEYS = {"_agent_call_stack", "_parent_trace_id"}
DEFAULT_MAX_DEPTH = 3
MAX_ALLOWED_DEPTH = 10
DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_TIMEOUT_SECONDS = 300.0


def _lookup_path(env: Dict[str, Any], path: str) -> Any:
    cur: Any = env
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def render_prompt_template(template: str, data: Dict[str, Any]) -> str:
    """Safely substitute `{{ key }}` placeholders from upstream JSON data."""
    if not template or not template.strip():
        return json.dumps(data) if data else ""

    def _replace(match: re.Match[str]) -> str:
        val = _lookup_path(data, match.group(1))
        if val is None:
            return ""
        if isinstance(val, (dict, list)):
            return json.dumps(val)
        return str(val)

    return _PLACEHOLDER_RE.sub(_replace, template).strip()


def try_extract_json(text: str) -> Optional[Any]:
    """Parse raw JSON object/array or fenced ```json``` block from Agent answer."""
    if not text or not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass
    m = _FENCED_JSON_RE.search(stripped)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            return None
    return None


def _build_runtime_user(inp: NodeInput, customer_id: str) -> Any:
    """Build a minimal User-like object from verified execution context."""
    ctx = inp.context or {}
    raw = ctx.get("user_data") or {}
    if isinstance(raw, dict):
        return SimpleNamespace(
            id=str(raw.get("id") or "workflow-system"),
            customer_id=str(raw.get("customer_id") or customer_id),
            role=str(raw.get("role") or "tenant_user"),
            role_type=str(raw.get("role_type") or raw.get("role") or "tenant_user"),
            email_id=str(raw.get("email_id") or ""),
            status=bool(raw.get("status", True)),
        )
    return raw


class AgentInvokeNode(BaseNode):
    """Bridge node that invokes a saved Studio Agent inside a Workflow DAG."""

    def _parse_input_data(self, inp: NodeInput) -> Dict[str, Any]:
        if isinstance(inp.data, dict):
            return inp.data
        if isinstance(inp.data, str) and inp.data.strip():
            try:
                parsed = json.loads(inp.data)
                return parsed if isinstance(parsed, dict) else {"message": inp.data}
            except json.JSONDecodeError:
                return {"message": inp.data}
        return {}

    def _fail(self, trace_id: str, code: int, message: str, violation: str, body: Optional[Dict[str, Any]] = None) -> NodeOutput:
        payload = body or {}
        return NodeOutput(
            trace_id=trace_id,
            data=json.dumps(payload),
            response=payload,
            status="failure",
            error_code=code,
            error_message=message,
            violations=[violation],
        )

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        config = inp.config or {}
        if not str(config.get("agent_id") or "").strip():
            return self._fail(inp.trace_id, 400, "agent_id is required.", "missing_agent_id")
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        t0 = time.perf_counter()
        config = inp.config or {}
        ctx = inp.context or {}
        meta = inp.metadata or {}
        data = self._parse_input_data(inp)

        agent_id = str(config.get("agent_id") or "").strip()
        if not agent_id:
            return self._fail(inp.trace_id, 400, "agent_id is required.", "missing_agent_id")

        customer_id = str(
            ctx.get("customer_id")
            or ctx.get("tenant_id")
            or meta.get("customer_id")
            or config.get("customer_id")
            or ""
        ).strip()
        if not customer_id:
            return self._fail(inp.trace_id, 400, "Missing tenant customer_id in execution context.", "missing_tenant_id")

        # Validate & bound recursion depth (prevents DAG -> Agent -> Tool -> DAG infinite loops)
        raw_max_depth = config.get("max_depth", DEFAULT_MAX_DEPTH)
        try:
            max_depth = int(DEFAULT_MAX_DEPTH if raw_max_depth in (None, "") else raw_max_depth)
        except (TypeError, ValueError):
            return self._fail(inp.trace_id, 400, "max_depth must be a positive integer.", "invalid_max_depth")
        if max_depth < 1 or max_depth > MAX_ALLOWED_DEPTH:
            return self._fail(inp.trace_id, 400, f"max_depth must be between 1 and {MAX_ALLOWED_DEPTH}.", "invalid_max_depth")

        call_stack: List[str] = list(ctx.get("agent_call_stack") or ctx.get("_agent_call_stack") or [])
        if agent_id in call_stack or len(call_stack) >= max_depth:
            return self._fail(
                inp.trace_id,
                400,
                f"Recursion/cycle guard triggered for agent {agent_id!r} (depth={len(call_stack)}, max_depth={max_depth}).",
                "recursion_limit_exceeded",
            )

        raw_timeout = config.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        try:
            timeout_seconds = float(DEFAULT_TIMEOUT_SECONDS if raw_timeout in (None, "") else raw_timeout)
        except (TypeError, ValueError):
            return self._fail(inp.trace_id, 400, "timeout_seconds must be a finite number.", "invalid_timeout_seconds")
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0.0 or timeout_seconds > MAX_TIMEOUT_SECONDS:
            return self._fail(
                inp.trace_id,
                400,
                f"timeout_seconds must be finite and between 0 and {int(MAX_TIMEOUT_SECONDS)}.",
                "invalid_timeout_seconds",
            )

        template = str(config.get("prompt_template") or "{{ message }}").strip()
        prompt = render_prompt_template(template, data)
        if not prompt:
            prompt = json.dumps(data) if data else ""

        raw_ctx = data.get("structured_context")
        source_ctx = raw_ctx if isinstance(raw_ctx, dict) else data
        # Strip only reserved internal keys so legitimate fields (e.g. _id, _source) remain intact.
        structured_context = {k: v for k, v in source_ctx.items() if k not in _RESERVED_CONTEXT_KEYS}
        structured_context["_parent_trace_id"] = inp.trace_id
        structured_context["_agent_call_stack"] = call_stack + [agent_id]

        parse_json_output = bool(config.get("parse_json_output", True))
        on_error = str(config.get("on_error") or "fail").strip().lower()
        invoke_fn: Optional[Callable[..., Any]] = config.get("_invoke_fn")

        async def _run_invoke():
            if invoke_fn is not None:
                return await invoke_fn(
                    agent_id=agent_id,
                    customer_id=customer_id,
                    message=prompt,
                    context=structured_context,
                    trace_id=inp.trace_id,
                    source="workflow_dag",
                )
            from app.api.studio.agent_schemas import AgentTestRequest
            from app.api.studio.agents_service import invoke_agent
            from app.core.database import AsyncSessionLocal

            req = AgentTestRequest(
                message=prompt,
                context=structured_context,
            )
            user = _build_runtime_user(inp, customer_id)
            async with AsyncSessionLocal() as db:
                return await invoke_agent(
                    db=db,
                    current_user=user,
                    agent_id=agent_id,
                    payload=req,
                    requested_customer_id=customer_id,
                    source="workflow_dag",
                )

        try:
            if timeout_seconds > 0:
                resp = await asyncio.wait_for(_run_invoke(), timeout=timeout_seconds)
            else:
                resp = await _run_invoke()
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if isinstance(exc, asyncio.TimeoutError):
                err_code = 504
                violation = "agent_invoke_timeout"
                err_msg = f"Agent invocation timed out after {timeout_seconds:g}s."
            elif isinstance(exc, HTTPException):
                err_code = exc.status_code
                violation = "agent_invoke_failed"
                err_msg = f"Agent invocation failed: {exc.detail}"
            else:
                logger.error("agent_invoke_node_failed", trace_id=inp.trace_id, agent_id=agent_id, error=str(exc), exc_info=True)
                err_code = 502
                violation = "agent_invoke_failed"
                err_msg = "Agent invocation failed due to an internal error."
            err_body = {
                "schema_version": "1.0",
                "agent_id": agent_id,
                "status": "error",
                "response_text": "",
                "structured_output": None,
                "tools_used": [],
                "paused_hitl": False,
                "pending_action_id": None,
                "pending_action_short_code": None,
                "token_usage": None,
                "latency_ms": latency_ms,
                "error": err_msg,
            }
            if on_error == "fallback_route":
                return NodeOutput(
                    trace_id=inp.trace_id,
                    status="success",
                    data=json.dumps(err_body),
                    response=err_body,
                    metadata={"agent_error": True},
                )
            return self._fail(inp.trace_id, err_code, err_msg, violation, err_body)

        # Normalize dict or AgentTestResponse object
        def _get(attr: str, default: Any = None) -> Any:
            if isinstance(resp, dict):
                return resp.get(attr, default)
            return getattr(resp, attr, default)

        raw_status = str(_get("status") or "COMPLETED").upper()
        final_answer = str(_get("final_answer") or "")
        tools_used = list(_get("tools_used") or [])
        pending_action_id = _get("pending_action_id")
        pending_action_short_code = _get("pending_action_short_code")
        token_usage = _get("token_usage")
        latency_ms = float(_get("total_latency_ms") or round((time.perf_counter() - t0) * 1000.0, 1))
        paused_hitl = raw_status == "PAUSED_HITL"

        status_lower = (
            "paused_hitl"
            if paused_hitl
            else "error"
            if raw_status == "ERROR"
            else "completed"
        )
        structured_output = try_extract_json(final_answer) if (parse_json_output and not paused_hitl) else None
        # Manifest contract declares structured_output as object; wrap top-level JSON arrays cleanly.
        if isinstance(structured_output, list):
            structured_output = {"items": structured_output}

        result = {
            "schema_version": "1.0",
            "agent_id": agent_id,
            "status": status_lower,
            "response_text": final_answer,
            "structured_output": structured_output,
            "tools_used": tools_used,
            "paused_hitl": paused_hitl,
            "pending_action_id": pending_action_id,
            "pending_action_short_code": pending_action_short_code,
            "token_usage": token_usage,
            "latency_ms": latency_ms,
        }

        if status_lower == "error" and on_error != "fallback_route":
            return self._fail(
                inp.trace_id,
                502,
                final_answer or "Agent returned ERROR status.",
                "agent_returned_error",
                result,
            )

        out_meta: Dict[str, Any] = {}
        if paused_hitl:
            out_meta["paused_hitl"] = True
            out_meta["pending_action_id"] = pending_action_id
        if status_lower == "error":
            out_meta["agent_error"] = True

        return NodeOutput(
            trace_id=inp.trace_id,
            status="success",
            data=json.dumps(result),
            response=result,
            metadata=out_meta,
        )
