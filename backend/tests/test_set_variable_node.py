import json
import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.set_variable import SetVariableNode


def _make_node() -> SetVariableNode:
    return SetVariableNode(
        name="set_variable",
        description="Assign typed variables",
        properties={},
    )


def _make_input(config: dict, data: str = "{}", context: dict | None = None) -> NodeInput:
    return NodeInput(
        trace_id="test-trace-1",
        data=data,
        config=config,
        context=context or {},
        metadata={},
    )


@pytest.mark.asyncio
async def test_static_types_and_context_scope():
    node = _make_node()
    inp = _make_input(
        config={
            "variables": [
                {"name": "priority", "type": "string", "source_mode": "static", "value": "HIGH", "scope": "context"},
                {"name": "qty", "type": "number", "source_mode": "static", "value": "12", "scope": "output"},
                {"name": "approved", "type": "boolean", "source_mode": "static", "value": "yes", "scope": "context"},
                {"name": "tags", "type": "list", "source_mode": "static", "value": "a, b, c", "scope": "output"},
                {"name": "meta", "type": "object", "source_mode": "static", "value": '{"currency":"USD"}', "scope": "output"},
                {"name": "due", "type": "date", "source_mode": "static", "value": "2026-12-22T09:00:00Z", "scope": "output"},
                {"name": "cleared", "type": "null", "source_mode": "static", "value": "ignored", "scope": "output"},
            ]
        }
    )
    assert await node.validate_input(inp) is None
    out = await node.execute(inp)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed == {
        "priority": "HIGH",
        "qty": 12,
        "approved": True,
        "tags": ["a", "b", "c"],
        "meta": {"currency": "USD"},
        "due": "2026-12-22T09:00:00+00:00",
        "cleared": None,
    }
    assert out.metadata["state_published"] == {"priority": "HIGH", "approved": True}


@pytest.mark.asyncio
async def test_expression_and_node_ref_chained():
    node = _make_node()
    inp = _make_input(
        data=json.dumps({"unit_price": 25, "count": 4}),
        context={"nodes": {"fetch_order": {"output": {"tier": "gold"}}}},
        config={
            "include_input_passthrough": True,
            "variables": [
                {"name": "tier", "type": "string", "source_mode": "node_ref", "value": "{{ nodes.fetch_order.output.tier }}", "scope": "output"},
                {"name": "subtotal", "type": "number", "source_mode": "expression", "value": "input_data.unit_price * input_data.count", "scope": "output"},
                {"name": "discount_total", "type": "number", "source_mode": "expression", "value": "vars.subtotal * 0.9 if vars.tier == 'gold' else vars.subtotal", "scope": "context"},
                {"name": "due_date", "type": "date", "source_mode": "expression", "value": "add_days('2026-12-01T00:00:00Z', 7)", "scope": "output"},
            ],
        },
    )
    out = await node.execute(inp)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["unit_price"] == 25
    assert parsed["tier"] == "gold"
    assert parsed["subtotal"] == 100
    assert parsed["discount_total"] == 90.0
    assert parsed["due_date"] == "2026-12-08T00:00:00+00:00"
    assert out.metadata["state_published"] == {"discount_total": 90.0}


@pytest.mark.asyncio
async def test_merge_strategy_keep_and_fail_on_overwrite():
    node = _make_node()
    base_ctx = {"state": {"priority": "LOW"}}

    keep_out = await node.execute(
        _make_input(
            context=base_ctx,
            config={
                "merge_strategy": "keep_existing",
                "variables": [{"name": "priority", "type": "string", "source_mode": "static", "value": "HIGH", "scope": "context"}],
            },
        )
    )
    assert keep_out.status == "success"
    assert json.loads(keep_out.data)["priority"] == "LOW"
    assert "state_published" not in keep_out.metadata

    fail_out = await node.execute(
        _make_input(
            context=base_ctx,
            config={
                "merge_strategy": "fail_on_overwrite",
                "variables": [{"name": "priority", "type": "string", "source_mode": "static", "value": "HIGH", "scope": "context"}],
            },
        )
    )
    assert fail_out.status == "failure"
    assert fail_out.error_code == 409


@pytest.mark.asyncio
async def test_cast_error_modes_and_security_guardrails():
    node = _make_node()

    # use_default fallback
    default_out = await node.execute(
        _make_input(
            config={
                "on_cast_error": "use_default",
                "variables": [{"name": "retry_count", "type": "number", "source_mode": "static", "value": "not-a-num", "default_value": 3}],
            }
        )
    )
    assert default_out.status == "success"
    assert json.loads(default_out.data) == {"retry_count": 3}

    # reserved key blocked
    reserved_out = await node.execute(
        _make_input(
            config={"variables": [{"name": "nodes", "type": "string", "source_mode": "static", "value": "bad"}]}
        )
    )
    assert reserved_out.status == "failure"
    assert "reserved_variable_name" in reserved_out.violations

    # disallowed call in expression blocked
    unsafe_expr_out = await node.execute(
        _make_input(
            config={"variables": [{"name": "x", "type": "string", "source_mode": "expression", "value": "__import__('os').system('id')"}]}
        )
    )
    assert unsafe_expr_out.status == "failure"
    assert "resolution_error" in unsafe_expr_out.violations

    # missing variables fails validate_input
    val_err = await node.validate_input(_make_input(config={}))
    assert val_err is not None and val_err.status == "failure"
