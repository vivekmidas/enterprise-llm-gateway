import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.api.studio.service import _trace_to_run_summary
from app.nodes.built_in.webhook.base.scheduler_agent.scheduler_node import SchedulerAgent
from app.nodes.properties import property_entries_to_dict
from app.nodes.registry import NodesRegistry
from app.workflows.executor import WorkflowExecutor
from app.workflows.service import (
    build_workflow_graph,
    clear_execution_cache,
    compile_workflow_graph,
    create_conditional_router,
    get_routing_decisions,
)
from app.utils.state import WorkflowState


def _make_scheduler() -> SchedulerAgent:
    node = SchedulerAgent(name="scheduler_agent", description="Scheduler Trigger", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


@pytest.mark.asyncio
async def test_trigger_execute_dynamic_agent_injects_tenant_context():
    sched = _make_scheduler()
    await sched.init()
    sched._workflows["sched-node-1"] = {
        "id": "wf-sched-1",
        "name": "Morning Digest",
        "customer_id": "tenant-abc",
        "user_id": "user-owner-1",
        "nodes_structure": [],
        "edges": [],
    }

    captured = {}

    async def fake_execute_async(self, content, trace_id, context=None):
        captured["content"] = content
        captured["trace_id"] = trace_id
        captured["context"] = context
        return {"status": "completed", "trace_id": trace_id}

    with patch.object(WorkflowExecutor, "execute_async", new=fake_execute_async):
        res = await sched.execute_dynamic_agent(
            agent_node_id="sched-node-1",
            payload={"job": "digest"},
            trace_id="run-123",
            context={"metadata": {"source": "scheduler_agent", "trigger_type": "schedule"}},
        )

    assert res == {"status": "completed", "trace_id": "run-123"}
    assert captured["trace_id"] == "run-123"
    assert json.loads(captured["content"]) == {"job": "digest"}
    user_data = captured["context"]["user_data"]
    assert user_data["customer_id"] == "tenant-abc"
    assert user_data["user_id"] == "user-owner-1"
    assert user_data["status"] is True
    assert user_data["is_trigger"] is True
    assert captured["context"]["metadata"]["source"] == "scheduler_agent"
    assert captured["context"]["metadata"]["trigger_type"] == "schedule"


@pytest.mark.asyncio
async def test_trigger_execute_dynamic_agent_persists_trace_when_workflow_missing():
    sched = _make_scheduler()
    await sched.init()
    save_mock = AsyncMock()

    with patch("app.core.cache.trace_store.save_trace", new=save_mock):
        res = await sched.execute_dynamic_agent(
            agent_node_id="missing-node",
            payload={"job": "digest"},
            trace_id="missing-run-1",
        )

    assert res is None
    save_mock.assert_awaited_once()
    saved_tid, saved_doc = save_mock.call_args.args
    assert saved_tid == "missing-run-1"
    assert saved_doc["status"] == "failure"
    assert "missing-node" in saved_doc["error_message"]
    assert saved_doc["source"] == "scheduler_agent"


@pytest.mark.asyncio
async def test_conditional_router_records_branch_decisions_in_trace():
    trace_id = "trace-cond-decision-1"
    clear_execution_cache(trace_id)
    try:
        router = create_conditional_router(
            {
                "high_value": {"expression": "amount > 100", "targets": ["approve_node"]},
                "low_value": {"expression": "amount <= 100", "targets": ["auto_node"]},
            },
            source_node_id="check_node",
        )
        state = WorkflowState(
            trace_id=trace_id,
            content=json.dumps({"amount": 250}),
            masked_content=json.dumps({"amount": 250}),
            context={},
            metadata={},
        )
        target = await router(state)
        assert target == "approve_node"

        decisions = get_routing_decisions(trace_id)
        assert len(decisions) == 1
        d = decisions[0]
        assert d["source_node_id"] == "check_node"
        assert d["mode"] == "expression"
        assert d["matched_conditions"] == ["high_value"]
        assert d["selected_targets"] == ["approve_node"]
        eval_map = {e["condition"]: e["matched"] for e in d["evaluated"]}
        assert eval_map == {"high_value": True, "low_value": False}
    finally:
        clear_execution_cache(trace_id)


@pytest.mark.asyncio
async def test_executor_attaches_routing_decisions_to_trace_and_source_node():
    sched = _make_scheduler()
    NodesRegistry._nodes["scheduler_agent"] = sched
    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "customer_nodes": {"scheduler_agent": fake_entry},
        "workflow_properties": {},
    }

    wf_config = {
        "id": "wf-cond-trace",
        "name": "Cond Trace WF",
        "version": "1",
        "customer_id": "tenant-1",
        "user_id": "user-1",
        "nodes_structure": [
            {"id": "start", "type": "TRIGGER", "data": {"name": "scheduler_agent", "properties": {"schedule_mode": "interval", "interval_value": 10}}},
            {"id": "branch_yes", "type": "TRIGGER", "data": {"name": "scheduler_agent", "properties": {"schedule_mode": "interval", "interval_value": 10}}},
            {"id": "branch_no", "type": "TRIGGER", "data": {"name": "scheduler_agent", "properties": {"schedule_mode": "interval", "interval_value": 10}}},
        ],
        "edges": [
            {"source": "start", "target": "branch_yes", "condition": "is_urgent", "expression": "urgent == True"},
            {"source": "start", "target": "branch_no", "condition": "not_urgent", "expression": "urgent == False"},
        ],
    }

    saved = {}

    async def fake_save_trace(tid, data):
        saved["tid"] = tid
        saved["data"] = data

    with (
        patch("app.workflows.service.get_or_populate_cache", new=AsyncMock(return_value=fake_cache)),
        patch("app.core.cache.trace_store.save_trace", new=fake_save_trace),
    ):
        compiled = compile_workflow_graph(build_workflow_graph(wf_config))
        executor = WorkflowExecutor(agent_config=wf_config, compiled_graph=compiled)
        result = await executor.execute_async(
            json.dumps({"urgent": True}),
            "trace-wf-cond-1",
            context={
                "user_data": {"user_id": "user-1", "customer_id": "tenant-1", "role": "admin", "status": True},
                "metadata": {"source": "scheduler_agent"},
            },
        )

    assert result["status"] == "completed"
    assert result["source"] == "scheduler_agent"
    assert [n["node_id"] for n in result["agents_executed"]] == ["start", "branch_yes"]
    assert len(result["routing_decisions"]) == 1
    assert result["routing_decisions"][0]["selected_targets"] == ["branch_yes"]
    assert result["agents_executed"][0]["metadata"]["routing"][0]["matched_conditions"] == ["is_urgent"]
    assert saved["data"]["routing_decisions"][0]["selected_targets"] == ["branch_yes"]


def test_studio_run_summary_reads_error_message_and_source():
    summary = _trace_to_run_summary(
        {
            "trace_id": "t-fail-1",
            "workflow_id": "wf-1",
            "workflow_name": "Nightly Sync",
            "status": "failure",
            "error_message": "Workflow execution halted: User is invalid or not in context.",
            "source": "scheduler_agent",
            "latency_ms": 12.5,
            "agents_executed": [],
            "timestamp": 1700000000.0,
        },
        {},
    )
    assert summary.status == "failed"
    assert summary.source == "scheduler_agent"
    assert summary.error == "Workflow execution halted: User is invalid or not in context."
