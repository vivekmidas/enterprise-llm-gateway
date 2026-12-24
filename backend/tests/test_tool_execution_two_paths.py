import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.studio.resources_service import (
    _resolve_manifest_inputs_from_context,
    execute_v2_tool,
    execute_v2_tool_direct,
    extract_template_params,
)
from app.nodes.built_in.notifications.email_notification_node import EmailNotificationNode


def _mock_smtp():
    server = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = server
    cm.__exit__.return_value = False
    return cm, server


def _email_ctx(locked_cfg, exposed_required=None):
    return {
        "tenant_id": "tenant-1",
        "tool": {
            "id": "tool-email-1",
            "slug": "send_email",
            "name": "Send Email",
            "parent_resource_id": "res-email-1",
            "active_version_number": 1,
            "hitl_policy": "AUTO_APPROVE",
            "default_sla_seconds": 60,
            "is_enabled": True,
        },
        "parent": {
            "id": "res-email-1",
            "base_node_name": "email_notification",
            "is_enabled": True,
            "default_properties": {},
            "system_properties": {
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 587,
                "smtp_tls_mode": "starttls",
                "smtp_username": "sender@midasminds.in",
                "smtp_password": "abcd efgh ijkl mnop",
                "from_address": "sender@midasminds.in",
            },
        },
        "ver": {
            "version_number": 1,
            "locked_functional_config": locked_cfg,
            "exposed_input_schema": {
                "type": "object",
                "properties": {},
                "required": exposed_required or [],
            },
        },
        "manifest_fields": {"to", "cc", "bcc", "subject", "body", "body_text", "body_html", "priority"},
    }


def _fake_user():
    return SimpleNamespace(id="user-1", customer_id="tenant-1", api_key_id=None)


class _NoopSpan:
    trace_id = "trace-test-1"
    error_type = None

    def __getattr__(self, _name):
        return lambda *_a, **_kw: None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


def test_extract_template_params_recursive_and_ignores_literals():
    locked_cfg = {
        "to": [":to_values"],
        "body": ":body",
        "subject": ":subject",
        "priority": "normal",
        "note": "See https://example.com or mailto:ops@example.com or urn:foo or error:timeout or col::text",
        "nested": {"greeting": "Hi {{name}}"},
    }
    assert extract_template_params(locked_cfg) == {"to_values", "body", "subject", "name"}


def test_resolve_manifest_inputs_replaces_params_and_defaults_missing_to_empty():
    templated_cfg = {
        "to": [":to_values"],
        "body": ":body",
        "subject": ":subject",
        "priority": "normal",
    }
    ctx = _email_ctx(templated_cfg)

    # All params provided as strings
    resolved_all = _resolve_manifest_inputs_from_context(
        ctx,
        {"to_values": "vivek.jain@midasminds.in", "body": "Hello", "subject": "Status"},
    )
    assert resolved_all == {
        "to": ["vivek.jain@midasminds.in"],
        "body": "Hello",
        "subject": "Status",
        "priority": "normal",
    }

    # List value for :to_values flattens cleanly
    resolved_list = _resolve_manifest_inputs_from_context(
        ctx,
        {"to_values": ["a@midasminds.in", "b@midasminds.in"], "body": "Team msg", "subject": "Update"},
    )
    assert resolved_list["to"] == ["a@midasminds.in", "b@midasminds.in"]

    # Missing / None params resolve to "" (never raw ":body" / ":subject" / ":to_values")
    resolved_missing = _resolve_manifest_inputs_from_context(
        ctx,
        {"to_values": "vivek.jain@midasminds.in", "subject": None},
    )
    assert resolved_missing == {
        "to": ["vivek.jain@midasminds.in"],
        "body": "",
        "subject": "",
        "priority": "normal",
    }

    resolved_empty = _resolve_manifest_inputs_from_context(ctx, {})
    assert resolved_empty == {
        "to": [""],
        "body": "",
        "subject": "",
        "priority": "normal",
    }


@pytest.mark.asyncio
async def test_execute_v2_tool_direct_uses_exact_test_window_values():
    templated_cfg = {
        "to": [":to_values"],
        "body": ":body",
        "subject": ":subject",
        "priority": "normal",
    }
    ctx = _email_ctx(templated_cfg)
    node = EmailNotificationNode(name="email_notification", description="SMTP email")
    await node.init()

    smtp_cm, smtp_server = _mock_smtp()
    direct_payload = {
        "to": ["vivek.jain@midasminds.in"],
        "body": "body",
        "subject": "subject",
        "priority": "normal",
    }

    with (
        patch("app.api.studio.resources_service._resolve_executable_base_node", return_value=node),
        patch("app.core.telemetry.telemetry_span", return_value=_NoopSpan()),
        patch(
            "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
            return_value=smtp_cm,
        ),
    ):
        res = await execute_v2_tool_direct(
            db=AsyncMock(),
            current_user=_fake_user(),
            tool_id="tool-email-1",
            manifest_inputs=direct_payload,
            source="studio_api",
            ctx=ctx,
        )

    assert res.status == "completed"
    sent_msg = smtp_server.send_message.call_args.args[0]
    assert sent_msg["To"] == "vivek.jain@midasminds.in"
    assert sent_msg["Subject"] == "subject"
    assert "body" in sent_msg.get_content()


@pytest.mark.asyncio
async def test_execute_v2_tool_agent_resolves_manifest_templates_and_delegates():
    templated_cfg = {
        "to": [":to_values"],
        "body": ":body",
        "subject": ":subject",
        "priority": "normal",
    }
    ctx = _email_ctx(templated_cfg)
    node = EmailNotificationNode(name="email_notification", description="SMTP email")
    await node.init()

    smtp_cm, smtp_server = _mock_smtp()

    with (
        patch("app.api.studio.resources_service._load_tool_execution_context", new=AsyncMock(return_value=ctx)),
        patch("app.api.studio.resources_service._resolve_executable_base_node", return_value=node),
        patch("app.core.telemetry.telemetry_span", return_value=_NoopSpan()),
        patch(
            "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
            return_value=smtp_cm,
        ),
    ):
        res = await execute_v2_tool(
            db=AsyncMock(),
            current_user=_fake_user(),
            tool_id="tool-email-1",
            runtime_inputs={
                "to_values": ["vivek.jain@midasminds.in"],
                "body": "Agent alert body",
                "subject": "Agent alert subject",
            },
            source="agent",
            bypass_hitl=True,
        )

    assert res.status == "completed"
    sent_msg = smtp_server.send_message.call_args.args[0]
    assert sent_msg["To"] == "vivek.jain@midasminds.in"
    assert sent_msg["Subject"] == "Agent alert subject"
    assert "Agent alert body" in sent_msg.get_content()
    assert res.output == json.loads(json.dumps(res.output))
