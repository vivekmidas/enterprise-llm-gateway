"""
End-to-end sample workflow tests for `set_variable` using the real LangGraph
builder (`build_workflow_graph` + `compile_workflow_graph`).

Sample Journey: Inventory Reorder Decision Flow
  start -> compute_order (set_variable)
             |-- [requires_approval == True]  --> escalate_vars (set_variable)
             |-- [requires_approval == False] --> auto_vars     (set_variable)
"""
import json
import pytest

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.nodes.built_in.set_variable import SetVariableNode
from app.nodes.registry import NodesRegistry
from app.utils.state import WorkflowState
from app.workflows.service import build_workflow_graph, compile_workflow_graph


@pytest.fixture(autouse=True)
def _register_set_variable_node():
    """Ensure `set_variable` is registered and authorized for test-tenant."""
    if not NodesRegistry.get_node("set_variable"):
        from app.nodes.properties import property_entries_to_dict
        node = SetVariableNode(
            name="set_variable",
            description="Assign typed workflow variables",
            properties={},
        )
        # Mirror BaseNode DB-load normalization (list schema -> dict values).
        node.user_properties = property_entries_to_dict(node.user_properties)
        node.system_properties = property_entries_to_dict(node.system_properties)
        NodesRegistry._nodes["set_variable"] = node
    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "nodes": {"set_variable": fake_entry},
        "customer_nodes": {"set_variable": fake_entry},
        "workflow_properties": {},
    }
    with patch("app.workflows.service.get_or_populate_cache", new=AsyncMock(return_value=fake_cache)):
        yield


def _build_inventory_workflow(
    *,
    compute_config: dict | None = None,
    escalate_config: dict | None = None,
    workflow_id: str = "wf-inventory-set-var",
):
    default_compute = {
        "include_input_passthrough": False,
        "variables": [
            {"name": "sku", "type": "string", "source_mode": "expression", "value": "upper(input_data.sku)", "scope": "output"},
            {"name": "subtotal", "type": "number", "source_mode": "expression", "value": "input_data.unit_price * input_data.qty", "scope": "output"},
            {"name": "requires_approval", "type": "boolean", "source_mode": "expression", "value": "vars.subtotal >= 1000", "scope": "context"},
            {"name": "priority", "type": "string", "source_mode": "expression", "value": "'HIGH' if vars.requires_approval else 'NORMAL'", "scope": "context"},
            {"name": "tags", "type": "list", "source_mode": "static", "value": "inventory, reorder", "scope": "output"},
            {"name": "due_date", "type": "date", "source_mode": "expression", "value": "add_days('2026-12-22T00:00:00Z', 3)", "scope": "output"},
        ],
    }
    default_escalate = {
        "variables": [
            {"name": "approval_level", "type": "string", "source_mode": "static", "value": "ADMIN_REQUIRED", "scope": "context"},
            {"name": "parent_subtotal", "type": "number", "source_mode": "node_ref", "value": "{{ nodes.compute_order.output.subtotal }}", "scope": "output"},
            {"name": "parent_priority", "type": "string", "source_mode": "expression", "value": "state.priority", "scope": "output"},
        ]
    }
    auto_config = {
        "variables": [
            {"name": "approval_level", "type": "string", "source_mode": "static", "value": "AUTO_APPROVED", "scope": "context"},
        ]
    }

    agent_config = {
        "id": workflow_id,
        "version": "1.0.0",
        "customer_id": "test-tenant",
        "nodes_structure": [
            {"id": "compute_order", "type": "NODE", "data": {"name": "set_variable", "label": "Compute Order Vars", "properties": default_compute if compute_config is None else compute_config}},
            {"id": "escalate_vars", "type": "NODE", "data": {"name": "set_variable", "label": "Escalation Vars", "properties": default_escalate if escalate_config is None else escalate_config}},
            {"id": "auto_vars", "type": "NODE", "data": {"name": "set_variable", "label": "Auto-Approve Vars", "properties": auto_config}},
        ],
        "edges": [
            {
                "source": "compute_order",
                "target": "escalate_vars",
                "condition": "requires_approval",
                "expression": "state['requires_approval'] == True",
            },
            {
                "source": "compute_order",
                "target": "auto_vars",
                "condition": "auto_approve",
                "expression": "state['requires_approval'] == False",
            },
        ],
    }
    graph = build_workflow_graph(agent_config)
    return compile_workflow_graph(graph)


def _initial_state(payload: dict, context: dict | None = None, trace_id: str = "trace-setvar") -> WorkflowState:
    return WorkflowState(
        trace_id=trace_id,
        content=json.dumps(payload),
        masked_content=json.dumps(payload),
        context=context or {},
        metadata={},
    )


@pytest.mark.asyncio
async def test_positive_high_value_order_escalates_and_shares_state():
    app = _build_inventory_workflow()
    result = await app.ainvoke(
        _initial_state({"sku": "sku-900", "unit_price": 50, "qty": 30}, trace_id="trace-pos-high")
    )

    executed_ids = [rec["node_id"] for rec in result["agents_executed"]]
    assert executed_ids == ["compute_order", "escalate_vars"]
    assert result["status"] != "failure"

    # state.context["state"] holds variables published with scope="context"
    ctx_state = result["context"]["state"]
    assert ctx_state["requires_approval"] is True
    assert ctx_state["priority"] == "HIGH"
    assert ctx_state["approval_level"] == "ADMIN_REQUIRED"

    # Verify downstream node read parent output via node_ref and context.state via expression
    escalate_output = json.loads(result["content"])
    assert escalate_output == {
        "approval_level": "ADMIN_REQUIRED",
        "parent_subtotal": 1500,
        "parent_priority": "HIGH",
    }

    compute_output = result["agents_executed"][0]["output"]
    assert compute_output["sku"] == "SKU-900"
    assert compute_output["tags"] == ["inventory", "reorder"]
    assert compute_output["due_date"] == "2026-12-25T00:00:00+00:00"


@pytest.mark.asyncio
async def test_positive_low_value_order_auto_approves():
    app = _build_inventory_workflow()
    result = await app.ainvoke(
        _initial_state({"sku": "sku-101", "unit_price": 10, "qty": 5}, trace_id="trace-pos-low")
    )

    executed_ids = [rec["node_id"] for rec in result["agents_executed"]]
    assert executed_ids == ["compute_order", "auto_vars"]
    assert result["context"]["state"]["requires_approval"] is False
    assert result["context"]["state"]["priority"] == "NORMAL"
    assert result["context"]["state"]["approval_level"] == "AUTO_APPROVED"


@pytest.mark.asyncio
async def test_negative_cast_error_stops_workflow():
    app = _build_inventory_workflow(
        compute_config={
            "on_cast_error": "fail",
            "variables": [
                {"name": "qty", "type": "number", "source_mode": "expression", "value": "input_data.qty", "scope": "output"},
            ],
        }
    )
    result = await app.ainvoke(_initial_state({"qty": "not-a-number"}, trace_id="trace-neg-cast"))

    assert result["status"] == "failure"
    assert result["error_code"] == 400
    assert any("cast_error" in v for v in result["violations"])


@pytest.mark.asyncio
async def test_negative_fail_on_overwrite_existing_context_state():
    app = _build_inventory_workflow(
        compute_config={
            "merge_strategy": "fail_on_overwrite",
            "variables": [
                {"name": "priority", "type": "string", "source_mode": "static", "value": "HIGH", "scope": "context"},
            ],
        }
    )
    result = await app.ainvoke(
        _initial_state({}, context={"state": {"priority": "LOCKED_LOW"}}, trace_id="trace-neg-overwrite")
    )

    assert result["status"] == "failure"
    assert result["error_code"] == 409
    assert any("variable_exists" in v for v in result["violations"])


@pytest.mark.asyncio
async def test_negative_unsafe_expression_blocked():
    app = _build_inventory_workflow(
        compute_config={
            "variables": [
                {"name": "evil", "type": "string", "source_mode": "expression", "value": "__import__('os').system('id')", "scope": "output"},
            ],
        }
    )
    result = await app.ainvoke(_initial_state({}, trace_id="trace-neg-expr"))

    assert result["status"] == "failure"
    assert result["error_code"] == 400
    assert any("resolution_error" in v for v in result["violations"])


@pytest.mark.asyncio
async def test_negative_missing_variables_config():
    app = _build_inventory_workflow(compute_config={})
    result = await app.ainvoke(_initial_state({}, trace_id="trace-neg-missing"))

    assert result["status"] == "failure"
    assert result["error_code"] == 400
    assert any("missing_configuration" in v for v in result["violations"])


@pytest.mark.asyncio
async def test_negative_string_and_bool_multiplication_blocked():
    app = _build_inventory_workflow(
        compute_config={
            "variables": [
                {"name": "total", "type": "number", "source_mode": "expression", "value": "input_data.price * input_data.qty", "scope": "output"},
            ],
        }
    )

    # Numeric string * int must fail instead of producing "50505050505050505050".
    str_res = await app.ainvoke(_initial_state({"price": "50", "qty": 10}, trace_id="trace-neg-str-mul"))
    assert str_res["status"] == "failure"
    assert str_res["error_code"] == 400
    assert any("resolution_error" in v for v in str_res["violations"])

    # Boolean * int must fail instead of producing 10.
    bool_res = await app.ainvoke(_initial_state({"price": True, "qty": 10}, trace_id="trace-neg-bool-mul"))
    assert bool_res["status"] == "failure"
    assert bool_res["error_code"] == 400
    assert any("resolution_error" in v for v in bool_res["violations"])


@pytest.mark.asyncio
async def test_positive_explicit_cast_before_multiplication():
    app = _build_inventory_workflow(
        compute_config={
            "variables": [
                {"name": "subtotal", "type": "number", "source_mode": "expression", "value": "float(input_data.price) * int(input_data.qty)", "scope": "output"},
                {"name": "requires_approval", "type": "boolean", "source_mode": "expression", "value": "vars.subtotal >= 1000", "scope": "context"},
                {"name": "priority", "type": "string", "source_mode": "static", "value": "NORMAL", "scope": "context"},
            ],
        }
    )
    result = await app.ainvoke(_initial_state({"price": "50", "qty": "10"}, trace_id="trace-pos-cast-mul"))
    assert result["status"] != "failure"
    assert result["agents_executed"][0]["output"]["subtotal"] == 500.0
