"""
Unit + real WorkflowExecutor DAG tests for `agent_invoke_node` (#65 / EPIC-SHOWCASE-001).
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict

import pytest

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode
from app.nodes.built_in.agent_invoke_node.agent_invoke_node import (
    AgentInvokeNode,
    render_prompt_template,
    try_extract_json,
)
from app.nodes.registry import NodesRegistry
from app.workflows.executor import WorkflowExecutor


def _inp(
    data: Dict[str, Any],
    config: Dict[str, Any],
    customer_id: str = "tenant-a",
    call_stack: list[str] | None = None,
) -> NodeInput:
    ctx: Dict[str, Any] = {}
    if customer_id:
        ctx["customer_id"] = customer_id
    if call_stack is not None:
        ctx["agent_call_stack"] = call_stack
    return NodeInput(
        trace_id="trace-65",
        data=json.dumps(data),
        config=config,
        context=ctx,
        metadata={"customer_id": customer_id} if customer_id else {},
    )


def _body(out: NodeOutput) -> Dict[str, Any]:
    return out.response if isinstance(out.response, dict) else json.loads(out.data)


def test_helpers_template_and_json_extraction():
    rendered = render_prompt_template(
        "Investigate {{ incident.service }}: {{ incident.error_code }}",
        {"incident": {"service": "checkout-api", "error_code": "DB_POOL_EXHAUSTED"}},
    )
    assert rendered == "Investigate checkout-api: DB_POOL_EXHAUSTED"

    fenced = 'Here is the RCA:\n```json\n{"severity": "sev1", "citations": ["RB-1"]}\n```'
    assert try_extract_json(fenced) == {"severity": "sev1", "citations": ["RB-1"]}
    assert try_extract_json("plain text reply") is None


@pytest.mark.asyncio
async def test_agent_invoke_happy_path_and_structured_output():
    seen: Dict[str, Any] = {}

    async def _fake_invoke(**kwargs):
        seen.update(kwargs)
        return {
            "status": "COMPLETED",
            "final_answer": '{"severity":"sev1","root_cause":"DB pool exhausted"}',
            "tools_used": ["search_runbooks"],
            "token_usage": {"total_tokens": 210},
            "total_latency_ms": 145.5,
        }

    node = AgentInvokeNode()
    out = await node.execute(
        _inp(
            data={"service": "checkout-api", "error_code": "DB_POOL_EXHAUSTED"},
            config={
                "agent_id": "agent-sre-1",
                "prompt_template": "Analyze {{ service }} ({{ error_code }})",
                "_invoke_fn": _fake_invoke,
            },
            customer_id="tenant-a",
        )
    )
    assert out.status == "success"
    assert seen["customer_id"] == "tenant-a"
    assert seen["source"] == "workflow_dag"
    assert seen["message"] == "Analyze checkout-api (DB_POOL_EXHAUSTED)"
    assert seen["context"]["_agent_call_stack"] == ["agent-sre-1"]

    b = _body(out)
    assert b["status"] == "completed"
    assert b["structured_output"] == {"severity": "sev1", "root_cause": "DB pool exhausted"}
    assert b["tools_used"] == ["search_runbooks"]
    assert b["paused_hitl"] is False


@pytest.mark.asyncio
async def test_agent_invoke_propagates_hitl_pause():
    async def _hitl_invoke(**kwargs):
        return {
            "status": "PAUSED_HITL",
            "final_answer": "Action requires approval",
            "tools_used": ["restart_service"],
            "pending_action_id": "pa-999",
            "pending_action_short_code": "PA-999",
            "total_latency_ms": 80.0,
        }

    node = AgentInvokeNode()
    out = await node.execute(
        _inp(
            data={"message": "restart checkout-api"},
            config={"agent_id": "agent-sre-1", "_invoke_fn": _hitl_invoke},
        )
    )
    assert out.status == "success"
    assert out.metadata.get("paused_hitl") is True
    assert out.metadata.get("pending_action_id") == "pa-999"
    b = _body(out)
    assert b["paused_hitl"] is True
    assert b["pending_action_id"] == "pa-999"
    assert b["status"] == "paused_hitl"


@pytest.mark.asyncio
async def test_recursion_cycle_guard_and_error_modes():
    node = AgentInvokeNode()

    # Cycle detection
    cyc = await node.execute(
        _inp(data={}, config={"agent_id": "agent-a"}, call_stack=["agent-a"])
    )
    assert cyc.status == "failure"
    assert "recursion_limit_exceeded" in cyc.violations

    # Max depth detection
    deep = await node.execute(
        _inp(data={}, config={"agent_id": "agent-d", "max_depth": 2}, call_stack=["agent-a", "agent-b"])
    )
    assert deep.status == "failure"
    assert "recursion_limit_exceeded" in deep.violations

    # Error mode: fail vs fallback_route
    async def _boom(**kwargs):
        raise RuntimeError("LLM 429 rate limited")

    fail_out = await node.execute(
        _inp(data={}, config={"agent_id": "agent-x", "on_error": "fail", "_invoke_fn": _boom})
    )
    assert fail_out.status == "failure"
    assert fail_out.error_code == 502

    fb_out = await node.execute(
        _inp(data={}, config={"agent_id": "agent-x", "on_error": "fallback_route", "_invoke_fn": _boom})
    )
    assert fb_out.status == "success"
    assert fb_out.metadata.get("agent_error") is True
    assert _body(fb_out)["status"] == "error"


@pytest.mark.asyncio
async def test_agent_invoke_node_inside_real_workflow_dag():
    captured: Dict[str, Any] = {}

    async def _fake_invoke(**kwargs):
        return {
            "status": "COMPLETED",
            "final_answer": '{"severity": "sev1", "action": "page_oncall"}',
            "tools_used": ["search_runbooks"],
            "total_latency_ms": 55.0,
        }

    class _DownstreamNode(BaseNode):
        name: str = "dag_downstream_65"

        async def init(self) -> None:
            pass

        async def validate_input(self, inp: NodeInput):
            return None

        async def execute(self, inp: NodeInput) -> NodeOutput:
            captured["payload"] = json.loads(inp.data)
            return NodeOutput(trace_id=inp.trace_id, data=inp.data, response=captured["payload"], status="success")

    await NodesRegistry.register(AgentInvokeNode())
    await NodesRegistry.register(_DownstreamNode())

    wf = {
        "id": f"wf-agent-bridge-{uuid.uuid4()}",
        "nodes_structure": [
            {
                "id": "invoke-sre",
                "type": "custom",
                "name": "agent_invoke_node",
                "config": {
                    "agent_id": "agent-sre-1",
                    "prompt_template": "Investigate {{ message }}",
                    "customer_id": "tenant-a",
                    "_invoke_fn": _fake_invoke,
                },
            },
            {"id": "notify", "type": "custom", "name": "dag_downstream_65"},
        ],
        "edges": [
            {"source": "invoke-sre", "target": "notify", "condition": "success"},
        ],
    }

    ctx = {
        "customer_id": "tenant-a",
        "user_data": {"id": "u-1", "customer_id": "tenant-a", "status": True, "role": "system_admin"},
    }
    res = await WorkflowExecutor(wf).execute_async(
        input_content=json.dumps({"message": "DB_POOL_EXHAUSTED"}),
        trace_id=f"trace-65-dag-{uuid.uuid4()}",
        context=ctx,
    )
    executed = [r["node_id"] for r in res.get("agents_executed", [])]
    assert executed == ["invoke-sre", "notify"]
    assert captured["payload"]["structured_output"] == {"severity": "sev1", "action": "page_oncall"}


@pytest.mark.asyncio
async def test_agent_invoke_timeout_validation_sanitization_and_array_wrap():
    import asyncio
    from fastapi import HTTPException

    node = AgentInvokeNode()

    # 1. Invalid timeout_seconds / max_depth fail cleanly with 400 (no crash, no silent NaN->0)
    for bad_timeout in (-1, float("nan"), float("inf"), "abc", 999):
        out = await node.execute(_inp({}, {"agent_id": "a1", "timeout_seconds": bad_timeout}))
        assert out.status == "failure" and out.error_code == 400 and "invalid_timeout_seconds" in out.violations
    for bad_depth in (0, -2, 99, "bad"):
        out = await node.execute(_inp({}, {"agent_id": "a1", "max_depth": bad_depth}))
        assert out.status == "failure" and out.error_code == 400 and "invalid_max_depth" in out.violations

    # 2. Timeout -> 504 agent_invoke_timeout (+ fallback_route returns success/error body)
    async def _slow(**kwargs):
        await asyncio.sleep(1.0)

    out_to = await node.execute(_inp({}, {"agent_id": "a1", "timeout_seconds": 0.05, "_invoke_fn": _slow}))
    assert out_to.status == "failure" and out_to.error_code == 504 and "agent_invoke_timeout" in out_to.violations

    out_to_fb = await node.execute(
        _inp({}, {"agent_id": "a1", "timeout_seconds": 0.05, "on_error": "fallback_route", "_invoke_fn": _slow})
    )
    assert out_to_fb.status == "success" and _body(out_to_fb)["status"] == "error" and out_to_fb.metadata.get("agent_error") is True

    # 3. HTTPException preserves status code; unexpected exception is sanitized as generic 502
    async def _raise_404(**kwargs):
        raise HTTPException(status_code=404, detail="Agent not found")

    out_404 = await node.execute(_inp({}, {"agent_id": "a1", "_invoke_fn": _raise_404}))
    assert out_404.status == "failure" and out_404.error_code == 404

    async def _raise_secret(**kwargs):
        raise RuntimeError("SELECT * FROM secret_table password=leak")

    out_502 = await node.execute(_inp({}, {"agent_id": "a1", "_invoke_fn": _raise_secret}))
    assert out_502.status == "failure" and out_502.error_code == 502
    assert "secret_table" not in (out_502.error_message or "") and "password=leak" not in (out_502.error_message or "")

    # 4. Upstream data.agent_id ignored when config.agent_id is empty
    out_no_id = await node.execute(_inp({"agent_id": "evil"}, {}))
    assert out_no_id.status == "failure" and out_no_id.error_code == 400 and "missing_agent_id" in out_no_id.violations

    # 5. Reserved _agent_call_stack/_parent_trace_id stripped while _id is preserved; JSON array wrapped
    seen: Dict[str, Any] = {}

    async def _array_ok(**kwargs):
        seen.update(kwargs)
        return {"status": "COMPLETED", "final_answer": '[{"severity":"sev1"}]', "tools_used": [], "total_latency_ms": 1.0}

    out_arr = await node.execute(
        _inp(
            {"_id": "doc-1", "_agent_call_stack": ["spoof"], "_parent_trace_id": "spoof"},
            {"agent_id": "a1", "_invoke_fn": _array_ok},
        )
    )
    assert out_arr.status == "success"
    assert _body(out_arr)["structured_output"] == {"items": [{"severity": "sev1"}]}
    assert seen["context"]["_id"] == "doc-1"
    assert seen["context"]["_agent_call_stack"] == ["a1"]
    assert seen["context"]["_parent_trace_id"] == "trace-65"

    # 6. ctx["_agent_call_stack"] also triggers cycle guard
    cyc_inp = NodeInput(
        trace_id="trace-cyc",
        data="{}",
        config={"agent_id": "a1", "_invoke_fn": _array_ok},
        context={"customer_id": "tenant-a", "_agent_call_stack": ["a1"]},
    )
    out_cyc = await node.execute(cyc_inp)
    assert out_cyc.status == "failure" and "recursion_limit_exceeded" in out_cyc.violations
