import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.set_variable import SetVariableNode
from app.nodes.built_in.webhook.base.scheduler_agent.scheduler_node import (
    SchedulerAgent,
    compute_next_run_at,
    parse_cron_field,
)
from app.nodes.properties import property_entries_to_dict
from app.nodes.registry import NodesRegistry
from app.utils.state import WorkflowState
from app.workflows.service import build_workflow_graph, compile_workflow_graph


def _make_scheduler() -> SchedulerAgent:
    node = SchedulerAgent(name="scheduler_agent", description="Scheduler Trigger", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


def test_parse_cron_field_and_next_run_timezone():
    assert parse_cron_field("*/15", 0, 59) == {0, 15, 30, 45}
    assert parse_cron_field("1-5", 0, 6) == {1, 2, 3, 4, 5}

    # 2026-12-21 is Monday. 08:00 Asia/Kolkata (UTC+5:30) == 02:30 UTC.
    now_utc = datetime(2026, 12, 21, 2, 0, 0, tzinfo=timezone.utc)
    nxt = compute_next_run_at(
        {"schedule_mode": "cron", "cron_expression": "0 8 * * 1-5", "timezone": "Asia/Kolkata"},
        now_utc=now_utc,
    )
    assert nxt == datetime(2026, 12, 21, 2, 30, 0, tzinfo=timezone.utc)


def test_interval_and_once_misfire_policies():
    now_utc = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    nxt_int = compute_next_run_at(
        {"schedule_mode": "interval", "interval_value": 15, "interval_unit": "minutes"},
        now_utc=now_utc,
    )
    assert nxt_int == datetime(2026, 12, 21, 10, 15, 0, tzinfo=timezone.utc)

    # Past one-time run: skip -> None, run_once -> now_utc
    past = "2020-01-01T00:00:00Z"
    assert compute_next_run_at({"schedule_mode": "once", "run_at_iso": past, "misfire_policy": "skip"}, now_utc=now_utc) is None
    assert compute_next_run_at({"schedule_mode": "once", "run_at_iso": past, "misfire_policy": "run_once"}, now_utc=now_utc) == now_utc


@pytest.mark.asyncio
async def test_negative_invalid_scheduler_configs():
    node = _make_scheduler()
    bad_configs = [
        {"schedule_mode": "cron", "cron_expression": "bad cron"},
        {"schedule_mode": "interval", "interval_value": 0, "interval_unit": "minutes"},
        {"schedule_mode": "interval", "interval_value": 5, "interval_unit": "fortnights"},
        {"schedule_mode": "once", "run_at_iso": ""},
        {"schedule_mode": "interval", "timezone": "Mars/Olympus"},
        {"schedule_mode": "interval", "payload_template": "not-json"},
    ]
    for cfg in bad_configs:
        out = await node.validate_input(NodeInput(trace_id="t", data="{}", config=cfg, context={}, metadata={}))
        assert out is not None and out.status == "failure" and out.error_code == 400


@pytest.mark.asyncio
async def test_execute_in_workflow_graph_triggers_set_variable_escalation():
    sched_node = _make_scheduler()
    set_var = SetVariableNode(name="set_variable", description="Assign vars", properties={})
    set_var.user_properties = property_entries_to_dict(set_var.user_properties)
    set_var.system_properties = property_entries_to_dict(set_var.system_properties)
    NodesRegistry._nodes["scheduler_agent"] = sched_node
    NodesRegistry._nodes["set_variable"] = set_var

    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "nodes": {"scheduler_agent": fake_entry, "set_variable": fake_entry},
        "customer_nodes": {"scheduler_agent": fake_entry, "set_variable": fake_entry},
        "workflow_properties": {},
    }

    agent_config = {
        "id": "wf-sched-playground-test",
        "version": "1.0.0",
        "customer_id": "test-tenant",
        "nodes_structure": [
            {
                "id": "trigger_scheduler",
                "type": "TRIGGER",
                "data": {
                    "name": "scheduler_agent",
                    "label": "Weekday 8am Scheduler",
                    "properties": {
                        "enabled": True,
                        "schedule_mode": "cron",
                        "cron_expression": "0 8 * * 1-5",
                        "timezone": "Asia/Kolkata",
                        "payload_template": {"sku": "sku-sched-1", "unit_price": 75, "qty": 20},
                    },
                },
            },
            {
                "id": "set_order_vars",
                "type": "NODE",
                "data": {
                    "name": "set_variable",
                    "properties": {
                        "variables": [
                            {"name": "sku", "type": "string", "source_mode": "expression", "value": "upper(input_data.sku)", "scope": "output"},
                            {"name": "subtotal", "type": "number", "source_mode": "expression", "value": "input_data.unit_price * input_data.qty", "scope": "output"},
                            {"name": "requires_approval", "type": "boolean", "source_mode": "expression", "value": "vars.subtotal >= 1000", "scope": "context"},
                        ]
                    },
                },
            },
        ],
        "edges": [
            {"source": "trigger_scheduler", "target": "set_order_vars", "condition": "success"},
        ],
    }

    with patch("app.workflows.service.get_or_populate_cache", new=AsyncMock(return_value=fake_cache)):
        app = compile_workflow_graph(build_workflow_graph(agent_config))
        result = await app.ainvoke(
            WorkflowState(trace_id="trace-sched-1", content="{}", masked_content="{}", context={}, metadata={})
        )

    assert [r["node_id"] for r in result["agents_executed"]] == ["trigger_scheduler", "set_order_vars"]
    sched_out = result["agents_executed"][0]["output"]
    assert sched_out["sku"] == "sku-sched-1"
    assert sched_out["trigger_meta"]["trigger_type"] == "schedule"
    assert "Cami" not in json.dumps(sched_out)

    vars_out = result["agents_executed"][1]["output"]
    assert vars_out == {"sku": "SKU-SCHED-1", "subtotal": 1500, "requires_approval": True}
    assert result["context"]["state"]["requires_approval"] is True


@pytest.mark.asyncio
async def test_activate_disabled_skips_task():
    node = _make_scheduler()
    await node.init()
    await node.activate(
        "sched-disabled",
        {
            "nodes_structure": [
                {"id": "sched-disabled", "data": {"properties": {"enabled": False, "schedule_mode": "interval", "interval_value": 10}}}
            ]
        },
    )
    assert "sched-disabled" not in node._tasks
