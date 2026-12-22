import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.notification_tool import NotificationTool
from app.nodes.built_in.notifications import (
    EmailNotificationNode,
    LogNotificationNode,
    WebhookNotificationNode,
)
from app.nodes.built_in.set_variable import SetVariableNode
from app.nodes.properties import property_entries_to_dict
from app.nodes.registry import NodesRegistry
from app.utils.state import WorkflowState
from app.workflows.service import build_workflow_graph, compile_workflow_graph


def _init_node(cls, name: str, description: str):
    node = cls(name=name, description=description, properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


def _make_notification_tool() -> NotificationTool:
    return _init_node(NotificationTool, "notification_tool", "Deprecated outbound notifications")


def _inp(data: dict | str, config: dict) -> NodeInput:
    return NodeInput(
        trace_id="trace-notif",
        data=json.dumps(data) if isinstance(data, dict) else data,
        config=config,
        context={},
        metadata={},
    )


@pytest.mark.asyncio
async def test_dedicated_channel_nodes_positive():
    email_node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    email_out = await email_node.execute(
        _inp(
            {"to": ["ops@gateway.com"], "subject": "Reorder Alert", "body": "SKU-900 low stock"},
            {"dry_run": True, "allowed_recipient_domains": "gateway.com"},
        )
    )
    assert email_out.status == "success"
    parsed_email = json.loads(email_out.data)
    assert parsed_email["sent"] is False
    assert parsed_email["mode"] == "dry_run"
    assert parsed_email["channel"] == "email"
    assert parsed_email["recipients"] == ["ops@gateway.com"]

    wh_node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    wh_out = await wh_node.execute(
        _inp(
            {"subject": "Alert", "body": "Check Jira SLA"},
            {"dry_run": True, "webhook_url": "https://hooks.slack.com/services/T0/B0/X", "allowed_webhook_hosts": "hooks.slack.com"},
        )
    )
    assert wh_out.status == "success"
    parsed_wh = json.loads(wh_out.data)
    assert parsed_wh["mode"] == "dry_run"
    assert parsed_wh["channel"] == "webhook"

    log_node = _init_node(LogNotificationNode, "log_notification", "Log notification")
    log_out = await log_node.execute(
        _inp({"subject": "Log Test", "body": "Hello ops"}, {})
    )
    assert log_out.status == "success"
    parsed_log = json.loads(log_out.data)
    assert parsed_log["sent"] is True
    assert parsed_log["channel"] == "log"


@pytest.mark.asyncio
async def test_webhook_api_key_header_and_crlf_guard():
    wh_node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    mock_resp = MagicMock(status_code=200)
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client

    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=mock_cm,
    ):
        out = await wh_node.execute(
            _inp(
                {"subject": "OTP Alert", "body": "Sent"},
                {
                    "webhook_url": "https://2factor.in/API/V1/notify",
                    "allowed_webhook_hosts": "2factor.in",
                    "webhook_api_key": "secret-2f-key",
                    "webhook_api_key_header": "x-api-key",
                },
            )
        )
    assert out.status == "success"
    assert mock_client.post.await_args.kwargs["headers"] == {"x-api-key": "secret-2f-key"}

    bad_hdr = await wh_node.execute(
        _inp(
            {"body": "hi"},
            {
                "webhook_url": "https://2factor.in/API/V1/notify",
                "webhook_api_key": "bad\r\nkey",
            },
        )
    )
    assert bad_hdr.status == "failure" and bad_hdr.error_code == 400


@pytest.mark.asyncio
async def test_deprecated_notification_tool_delegates():
    tool = _make_notification_tool()
    mock_resp = MagicMock(status_code=200)
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client

    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=mock_cm,
    ):
        out = await tool.execute(
            _inp(
                {"subject": "P1 Incident", "body": "API latency spike"},
                {
                    "channel": "webhook",
                    "webhook_url": "https://hooks.slack.com/services/A/B/C",
                    "allowed_webhook_hosts": "hooks.slack.com",
                },
            )
        )
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is True
    assert parsed["status_code"] == 200
    mock_client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_validate_input_contract_coerces_values_to_strings():
    log_node = _init_node(LogNotificationNode, "log_notification", "Log notification")
    log_node.input_contract = {
        "version": "1.0",
        "rules": [
            {"field_name": "to", "field_type": "array", "required": False},
            {"field_name": "subject", "field_type": "string", "required": False},
            {"field_name": "body", "field_type": "string", "required": False},
            {"field_name": "priority", "field_type": "string", "required": False, "allowed_values": ["low", "normal", "high", "critical"]},
        ],
        "additional_fields": True,
    }

    inp = _inp({"body": 500, "subject": None, "to": ["ops@gateway.com", 123], "meta": {"code": 500}}, {})
    contract_err = await log_node.validate_input_contract(inp)
    assert contract_err is None

    coerced = json.loads(inp.data)
    assert coerced["body"] == "500"
    assert "subject" not in coerced
    assert coerced["to"] == ["ops@gateway.com", "123"]
    assert coerced["meta"] == '{"code": 500}'

    out = await log_node.execute(inp)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["subject"] == "Gateway Notification"
    assert parsed["recipients"] == ["ops@gateway.com", "123"]


@pytest.mark.asyncio
async def test_negative_security_and_validation_guards():
    email_node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    wh_node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    log_node = _init_node(LogNotificationNode, "log_notification", "Log notification")

    # Recipient domain outside allowlist -> 403
    dom_res = await email_node.execute(
        _inp({"to": ["evil@external.org"], "body": "leak"}, {"dry_run": True, "allowed_recipient_domains": "gateway.com"})
    )
    assert dom_res.status == "failure" and dom_res.error_code == 403

    # Webhook host outside allowlist (SSRF guard) -> 403
    host_res = await wh_node.execute(
        _inp({"body": "hi"}, {"webhook_url": "http://169.254.169.254/latest", "allowed_webhook_hosts": "hooks.slack.com"})
    )
    assert host_res.status == "failure" and host_res.error_code == 403

    # Header injection via CRLF in subject -> 400
    crlf_res = await log_node.execute(
        _inp({"subject": "Bad\r\nBcc: evil@x.com", "body": "hi"}, {})
    )
    assert crlf_res.status == "failure" and crlf_res.error_code == 400

    # Missing SMTP host when dry_run=False -> 400
    smtp_res = await email_node.execute(
        _inp({"to": ["ops@gateway.com"], "body": "hi"}, {"dry_run": False})
    )
    assert smtp_res.status == "failure" and smtp_res.error_code == 400

    # Empty body -> 400
    empty_res = await log_node.execute(_inp("", {}))
    assert empty_res.status == "failure" and empty_res.error_code == 400


@pytest.mark.asyncio
async def test_workflow_chaining_set_variable_to_log_notification():
    log_node = _init_node(LogNotificationNode, "log_notification", "Log notification")
    set_var = _init_node(SetVariableNode, "set_variable", "Assign vars")
    NodesRegistry._nodes["log_notification"] = log_node
    NodesRegistry._nodes["set_variable"] = set_var

    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "nodes": {"log_notification": fake_entry, "set_variable": fake_entry},
        "customer_nodes": {"log_notification": fake_entry, "set_variable": fake_entry},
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
                    "name": "log_notification",
                    "properties": {"to": "ops@gateway.com"},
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
    assert notif_out["channel"] == "log"
    assert notif_out["subject"] == "Low Stock Alert"
    assert notif_out["recipients"] == ["ops@gateway.com"]
