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
