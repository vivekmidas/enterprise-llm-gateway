import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.notification_tool import NotificationTool
from app.nodes.built_in.set_variable import SetVariableNode
from app.nodes.properties import property_entries_to_dict
from app.nodes.registry import NodesRegistry
from app.utils.state import WorkflowState
from app.workflows.service import build_workflow_graph, compile_workflow_graph


def _make_notification_tool() -> NotificationTool:
    node = NotificationTool(name="notification_tool", description="Outbound notifications", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


def _inp(data: dict | str, config: dict) -> NodeInput:
    return NodeInput(
        trace_id="trace-notif",
        data=json.dumps(data) if isinstance(data, dict) else data,
        config=config,
        context={},
        metadata={},
    )


@pytest.mark.asyncio
async def test_positive_email_and_webhook_dry_run_and_log():
    tool = _make_notification_tool()

    email_out = await tool.execute(
        _inp(
            {"to": ["ops@gateway.com"], "subject": "Reorder Alert", "body": "SKU-900 low stock"},
            {"channel": "email", "dry_run": True, "allowed_recipient_domains": "gateway.com"},
        )
    )
    assert email_out.status == "success"
    parsed_email = json.loads(email_out.data)
    assert parsed_email["sent"] is False
    assert parsed_email["mode"] == "dry_run"
    assert parsed_email["recipients"] == ["ops@gateway.com"]

    wh_out = await tool.execute(
        _inp(
            {"subject": "Alert", "body": "Check Jira SLA"},
            {"channel": "webhook", "dry_run": True, "webhook_url": "https://hooks.slack.com/services/T0/B0/X", "allowed_webhook_hosts": "hooks.slack.com"},
        )
    )
    assert wh_out.status == "success"
    assert json.loads(wh_out.data)["mode"] == "dry_run"

    log_out = await tool.execute(
        _inp({"subject": "Log Test", "body": "Hello ops"}, {"channel": "log"})
    )
    assert log_out.status == "success"
    assert json.loads(log_out.data)["sent"] is True


@pytest.mark.asyncio
async def test_positive_webhook_live_post_mocked():
    tool = _make_notification_tool()
    mock_resp = MagicMock(status_code=200)
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client

    with patch("app.nodes.built_in.notification_tool.notification_tool.httpx.AsyncClient", return_value=mock_cm):
        out = await tool.execute(
            _inp(
                {"subject": "P1 Incident", "body": "API latency spike"},
                {"channel": "webhook", "webhook_url": "https://hooks.slack.com/services/A/B/C", "allowed_webhook_hosts": "hooks.slack.com"},
            )
        )
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is True
    assert parsed["status_code"] == 200
    mock_client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_negative_security_and_validation_guards():
    tool = _make_notification_tool()

    # Recipient domain outside allowlist -> 403
    dom_res = await tool.execute(
        _inp({"to": ["evil@external.org"], "body": "leak"}, {"channel": "email", "dry_run": True, "allowed_recipient_domains": "gateway.com"})
    )
    assert dom_res.status == "failure" and dom_res.error_code == 403

    # Webhook host outside allowlist (SSRF guard) -> 403
    host_res = await tool.execute(
        _inp({"body": "hi"}, {"channel": "webhook", "webhook_url": "http://169.254.169.254/latest", "allowed_webhook_hosts": "hooks.slack.com"})
    )
    assert host_res.status == "failure" and host_res.error_code == 403

    # Header injection via CRLF in subject -> 400
    crlf_res = await tool.execute(
        _inp({"subject": "Bad\r\nBcc: evil@x.com", "body": "hi"}, {"channel": "log"})
    )
    assert crlf_res.status == "failure" and crlf_res.error_code == 400

    # Missing SMTP host when dry_run=False -> 400
    smtp_res = await tool.execute(
        _inp({"to": ["ops@gateway.com"], "body": "hi"}, {"channel": "email", "dry_run": False})
    )
    assert smtp_res.status == "failure" and smtp_res.error_code == 400

    # Empty body -> 400
    empty_res = await tool.execute(_inp("", {"channel": "log"}))
    assert empty_res.status == "failure" and empty_res.error_code == 400


@pytest.mark.asyncio
async def test_validate_input_contract_coerces_values_to_strings():
    tool = _make_notification_tool()
    tool.input_contract = {
        "version": "1.0",
        "rules": [
            {"field_name": "channel", "field_type": "string", "required": False, "allowed_values": ["webhook", "email", "log"]},
            {"field_name": "to", "field_type": "array", "required": False},
            {"field_name": "subject", "field_type": "string", "required": False},
            {"field_name": "body", "field_type": "string", "required": False},
            {"field_name": "priority", "field_type": "string", "required": False, "allowed_values": ["low", "normal", "high", "critical"]},
        ],
        "additional_fields": True,
    }

    inp = _inp({"body": 500, "subject": None, "to": ["ops@gateway.com", 123], "meta": {"code": 500}}, {"channel": "log"})
    contract_err = await tool.validate_input_contract(inp)
    assert contract_err is None

    coerced = json.loads(inp.data)
    assert coerced["body"] == "500"
    assert "subject" not in coerced
    assert coerced["to"] == ["ops@gateway.com", "123"]
    assert coerced["meta"] == '{"code": 500}'

    out = await tool.execute(inp)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["subject"] == "Gateway Notification"
    assert parsed["recipients"] == ["ops@gateway.com", "123"]


@pytest.mark.asyncio
async def test_workflow_chaining_set_variable_to_notification_tool():
    notif = _make_notification_tool()
    set_var = SetVariableNode(name="set_variable", description="Assign vars", properties={})
    set_var.user_properties = property_entries_to_dict(set_var.user_properties)
    set_var.system_properties = property_entries_to_dict(set_var.system_properties)
    NodesRegistry._nodes["notification_tool"] = notif
    NodesRegistry._nodes["set_variable"] = set_var

    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "nodes": {"notification_tool": fake_entry, "set_variable": fake_entry},
        "customer_nodes": {"notification_tool": fake_entry, "set_variable": fake_entry},
        "workflow_properties": {},
    }

    agent_config = {
        "id": "wf-notif-chain-test",
        "version": "1.0.0",
        "customer_id": "test-tenant",
        "nodes_structure": [
            {
                "id": "set_order_vars",
                "type": "NODE",
                "data": {
                    "name": "set_variable",
                    "properties": {
                        "variables": [
                            {"name": "subject", "type": "string", "source_mode": "static", "value": "Low Stock Alert"},
                            {"name": "body", "type": "string", "source_mode": "expression", "value": "'Reorder SKU ' + upper(input_data.sku)"},
                        ]
                    },
                },
            },
            {
                "id": "notify_ops",
                "type": "TOOL",
                "data": {
                    "name": "notification_tool",
                    "properties": {"channel": "log", "to": "ops@gateway.com"},
                },
            },
        ],
        "edges": [{"source": "set_order_vars", "target": "notify_ops", "condition": "success"}],
    }

    with patch("app.workflows.service.get_or_populate_cache", new=AsyncMock(return_value=fake_cache)):
        app = compile_workflow_graph(build_workflow_graph(agent_config))
        res = await app.ainvoke(
            WorkflowState(trace_id="trace-wf-notif", content='{"sku":"sku-42"}', masked_content='{"sku":"sku-42"}', context={}, metadata={})
        )

    assert [r["node_id"] for r in res["agents_executed"]] == ["set_order_vars", "notify_ops"]
    notif_out = res["agents_executed"][1]["output"]
    assert notif_out["sent"] is True
    assert notif_out["subject"] == "Low Stock Alert"
    assert notif_out["recipients"] == ["ops@gateway.com"]
