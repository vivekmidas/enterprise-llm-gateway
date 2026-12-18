"""
Unit tests for unified telemetry capture (`app.core.telemetry`) and injection points
(`BaseNode.run`, nested `agent` -> `llm_call`/`tool` -> `node` spans, secret redaction,
and sink fault isolation).
"""

import json
import pytest

from app.core.telemetry import (
    REDACTED,
    TelemetryRecord,
    emit_instant_event,
    register_sink,
    sanitize_payload,
    telemetry_span,
    unregister_sink,
)
from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode


class _EchoTestNode(BaseNode):
    name: str = "echo_test_node"
    label: str = "Echo Test Node"
    node_type: str = "TOOL"

    async def validate_input(self, inp: NodeInput):
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        parsed = json.loads(inp.data) if inp.data else {}
        if parsed.get("boom"):
            raise RuntimeError("simulated node crash")
        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps({"echoed": parsed.get("query"), "api_key": "sk-should-redact"}),
            status="success",
            metadata={
                "provider": "openai",
                "model": "gpt-4o-mini",
                "prompt_tokens": 42,
                "completion_tokens": 18,
            },
        )


@pytest.fixture
def captured_records():
    records: list[TelemetryRecord] = []

    def _sink(rec: TelemetryRecord) -> None:
        records.append(rec)

    register_sink(_sink)
    try:
        yield records
    finally:
        unregister_sink(_sink)


def test_sanitize_payload_redacts_secrets_and_truncates():
    raw = {
        "query": "hello",
        "api_key": "sk-secret-123",
        "nested": {
            "Authorization": "Bearer super-secret",
            "db_password": "pw",
            "safe": "ok",
        },
        "json_str": json.dumps({"client_secret": "shh", "keep": 1}),
    }
    cleaned = sanitize_payload(raw)
    assert cleaned["query"] == "hello"
    assert cleaned["api_key"] == REDACTED
    assert cleaned["nested"]["Authorization"] == REDACTED
    assert cleaned["nested"]["db_password"] == REDACTED
    assert cleaned["nested"]["safe"] == "ok"
    assert cleaned["json_str"]["client_secret"] == REDACTED
    assert cleaned["json_str"]["keep"] == 1

    huge = "x" * 5000
    truncated = sanitize_payload(huge, max_bytes=1024)
    assert isinstance(truncated, str)
    assert truncated.endswith("...[truncated]")


@pytest.mark.asyncio
async def test_nested_agent_llm_tool_node_span_hierarchy(captured_records):
    node = _EchoTestNode()

    async with telemetry_span(
        "agent.invoke:billing_helper",
        span_type="agent",
        session_id="sess_test_1",
        customer_id="cust_1",
        user_id="user_1",
        entity_type="agent",
        entity_id="agent_1",
        entity_slug="billing_helper",
        source="studio_test",
        input_payload={"message": "check invoice", "api_key": "leaked"},
    ) as agent_sp:
        async with telemetry_span(
            "gen_ai.chat:gpt-4o-mini",
            span_type="llm_call",
            customer_id="cust_1",
            entity_type="llm",
            entity_slug="gpt-4o-mini",
            source="agent",
            input_payload={"messages": [{"role": "user", "content": "check invoice"}]},
        ) as llm_sp:
            llm_sp.set_llm_usage(
                provider="openai",
                model="gpt-4o-mini",
                prompt_tokens=100,
                completion_tokens=25,
            )
            llm_sp.set_output({"content": "", "tool_calls": [{"name": "echo_tool"}]})

        async with telemetry_span(
            "tool.execute:echo_tool",
            span_type="tool",
            customer_id="cust_1",
            user_id="user_1",
            entity_type="tool",
            entity_id="tool_1",
            entity_slug="echo_tool",
            entity_version=2,
            base_node_name="echo_test_node",
            source="agent",
            input_payload={"query": "inv-42"},
        ) as tool_sp:
            out = await node.run(
                NodeInput(
                    trace_id=tool_sp.trace_id,
                    data=json.dumps({"query": "inv-42"}),
                    config={"secret_token": "should-never-appear"},
                    context={
                        "customer_id": "cust_1",
                        "user_id": "user_1",
                        "source": "agent",
                        "tool_id": "tool_1",
                        "tool_slug": "echo_tool",
                        "tool_version": 2,
                    },
                )
            )
            assert out.status == "success"
            tool_sp.set_output(out.response)

        emit_instant_event(
            "hitl.paused",
            span_type="hitl",
            customer_id="cust_1",
            entity_slug="echo_tool",
            pending_action_id="pa_123",
            status="paused_hitl",
        )
        agent_sp.set_output({"final_answer": "Done"})

    # 5 records emitted in completion order: llm_call, node, tool, hitl, agent
    assert len(captured_records) == 5
    by_type = {r.span_type: r for r in captured_records}

    agent_rec = by_type["agent"]
    llm_rec = by_type["llm_call"]
    tool_rec = by_type["tool"]
    node_rec = by_type["node"]
    hitl_rec = by_type["hitl"]

    # Unified trace_id across the entire call tree
    assert {r.trace_id for r in captured_records} == {agent_rec.trace_id}
    assert agent_rec.parent_span_id is None
    assert llm_rec.parent_span_id == agent_rec.span_id
    assert tool_rec.parent_span_id == agent_rec.span_id
    assert node_rec.parent_span_id == tool_rec.span_id
    assert hitl_rec.parent_span_id == agent_rec.span_id

    # Redaction, timing, and token usage checks
    assert agent_rec.input_payload["api_key"] == REDACTED
    assert node_rec.output_payload["api_key"] == REDACTED
    assert "secret_token" in node_rec.metadata["config_keys"]
    assert llm_rec.total_tokens == 125
    assert node_rec.total_tokens == 60
    assert agent_rec.latency_ms >= 0
    assert agent_rec.started_at_iso.endswith("Z") or "+" in agent_rec.started_at_iso


@pytest.mark.asyncio
async def test_node_exception_captured_without_breaking_sink_isolation(captured_records):
    def _bad_sink(_rec: TelemetryRecord) -> None:
        raise ValueError("sink exploded")

    register_sink(_bad_sink)
    try:
        node = _EchoTestNode()
        out = await node.run(
            NodeInput(
                trace_id="",
                data=json.dumps({"boom": True, "password": "topsecret"}),
                context={"customer_id": "cust_err", "source": "studio_v2"},
            )
        )
        assert out.status == "failure"
        assert "simulated node crash" in (out.error_message or "")
    finally:
        unregister_sink(_bad_sink)

    assert len(captured_records) == 1
    rec = captured_records[0]
    assert rec.status == "failed"
    assert rec.error_type == "RuntimeError"
    assert "simulated node crash" in (rec.error_message or "")
    assert rec.input_payload["password"] == REDACTED
