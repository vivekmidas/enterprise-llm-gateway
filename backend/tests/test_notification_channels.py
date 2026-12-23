"""Unit tests for notification channel nodes: email, webhook, and log.

One test function per test case (positive and negative). All actions are logged
at DEBUG level for easy troubleshooting with ``pytest -o log_cli=true --log-cli-level=DEBUG``.
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.notifications import (
    EmailNotificationNode,
    LogNotificationNode,
    WebhookNotificationNode,
)
from app.nodes.built_in.notifications.base_notification_node import (
    MAX_BODY_LEN,
    MAX_RECIPIENTS,
    MAX_SUBJECT_LEN,
)
from app.nodes.properties import property_entries_to_dict

logger = logging.getLogger(__name__)

EMAIL_SMTP_CFG = {
    "smtp_host": "smtp.gateway.local",
    "smtp_port": 587,
    "smtp_username": "notifier",
    "smtp_password": "secret-password",
    "smtp_use_tls": True,
    "from_address": "noreply@gateway.com",
    "allowed_recipient_domains": "gateway.com,acme.com",
    "dry_run": False,
}

WEBHOOK_CFG = {
    "webhook_url": "https://hooks.gateway.com/notify",
    "allowed_webhook_hosts": "hooks.gateway.com",
    "webhook_api_key": "wh-secret-key",
    "webhook_api_key_header": "x-api-key",
    "dry_run": False,
}

HTML_TEMPLATE_BODY = (
    "<html><body><h1>Hello {{ user.name }}</h1>"
    "<p>Order <strong>{{ order.id }}</strong> status: updated.</p></body></html>"
)


def _init_node(cls, name: str, description: str):
    node = cls(name=name, description=description, properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    logger.debug("Initialized node name=%s class=%s", name, cls.__name__)
    return node


def _inp(data: dict | str, config: dict, trace_id: str = "trace-notif-unit") -> NodeInput:
    logger.debug("Building NodeInput trace_id=%s data=%r config_keys=%s", trace_id, data, sorted(config.keys()))
    return NodeInput(
        trace_id=trace_id,
        data=json.dumps(data) if isinstance(data, dict) else data,
        config=config,
        context={},
        metadata={},
    )


def _mock_smtp():
    server = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = server
    cm.__exit__.return_value = False
    return cm, server


def _mock_httpx(status_code: int = 200, side_effect=None):
    mock_client = AsyncMock()
    if side_effect is not None:
        mock_client.post = AsyncMock(side_effect=side_effect)
    else:
        mock_client.post = AsyncMock(return_value=MagicMock(status_code=status_code))
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client
    mock_cm.__aexit__.return_value = False
    return mock_cm, mock_client


# ---------------------------------------------------------------------------
# Email Notification Node - Positive Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_email_positive_single_recipient_plain_text():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ) as smtp_cls:
        out = await node.execute(
            _inp(
                {"to": "ops@gateway.com", "subject": "Disk Alert", "body": "Usage exceeded 90%."},
                EMAIL_SMTP_CFG,
            )
        )

    logger.debug("Email single recipient output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is True
    assert parsed["mode"] == "smtp"
    assert parsed["channel"] == "email"
    assert parsed["recipients"] == ["ops@gateway.com"]
    assert parsed["subject"] == "Disk Alert"

    smtp_cls.assert_called_once_with("smtp.gateway.local", 587, timeout=10.0)
    smtp_server.starttls.assert_called_once()
    smtp_server.login.assert_called_once_with("notifier", "secret-password")
    smtp_server.send_message.assert_called_once()
    sent_msg = smtp_server.send_message.call_args.args[0]
    assert sent_msg["From"] == "noreply@gateway.com"
    assert sent_msg["To"] == "ops@gateway.com"
    assert sent_msg["Subject"] == "Disk Alert"
    assert "Usage exceeded 90%." in sent_msg.get_content()


@pytest.mark.asyncio
async def test_email_positive_multiple_recipients_list():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp(
                {
                    "to": ["ops@gateway.com", "admin@acme.com"],
                    "subject": "Incident Update",
                    "body": "Service recovered.",
                },
                EMAIL_SMTP_CFG,
            )
        )

    logger.debug("Email multi list output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is True
    assert parsed["recipients"] == ["ops@gateway.com", "admin@acme.com"]
    sent_msg = smtp_server.send_message.call_args.args[0]
    assert sent_msg["To"] == "ops@gateway.com, admin@acme.com"


@pytest.mark.asyncio
async def test_email_positive_multiple_recipients_csv():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp(
                {
                    "to": "ops@gateway.com, admin@acme.com",
                    "subject": "Weekly Digest",
                    "body": "Summary attached.",
                },
                EMAIL_SMTP_CFG,
            )
        )

    logger.debug("Email multi csv output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["recipients"] == ["ops@gateway.com", "admin@acme.com"]
    smtp_server.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_email_positive_html_template_body():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp(
                {
                    "to": ["user@gateway.com"],
                    "subject": "Order Confirmation",
                    "body": HTML_TEMPLATE_BODY,
                },
                EMAIL_SMTP_CFG,
            )
        )

    logger.debug("Email HTML body output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    sent_msg = smtp_server.send_message.call_args.args[0]
    assert "<html>" in sent_msg.get_content()
    assert "{{ user.name }}" in sent_msg.get_content()


@pytest.mark.asyncio
async def test_email_positive_dry_run():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP"
    ) as smtp_cls:
        out = await node.execute(
            _inp(
                {"to": ["ops@gateway.com"], "subject": "Dry Run", "body": "Testing config."},
                {**EMAIL_SMTP_CFG, "dry_run": True},
            )
        )

    logger.debug("Email dry run output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is False
    assert parsed["mode"] == "dry_run"
    smtp_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Email Notification Node - Negative Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_email_negative_missing_smtp_host():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    cfg = {**EMAIL_SMTP_CFG, "smtp_host": ""}
    out = await node.execute(_inp({"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"}, cfg))
    logger.debug("Email missing smtp_host output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "missing_smtp_config" in out.violations


@pytest.mark.asyncio
async def test_email_negative_missing_from_address():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    cfg = {**EMAIL_SMTP_CFG, "from_address": ""}
    out = await node.execute(_inp({"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"}, cfg))
    logger.debug("Email missing from_address output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "missing_smtp_config" in out.violations


@pytest.mark.asyncio
async def test_email_negative_invalid_smtp_port():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    cfg = {**EMAIL_SMTP_CFG, "smtp_port": "invalid-port"}
    out = await node.execute(_inp({"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"}, cfg))
    logger.debug("Email invalid smtp_port output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 502
    assert "smtp_error" in out.violations


@pytest.mark.asyncio
async def test_email_negative_missing_to():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(_inp({"subject": "Alert", "body": "No recipients set."}, EMAIL_SMTP_CFG))
    logger.debug("Email missing to output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "missing_recipients" in out.violations


@pytest.mark.asyncio
async def test_email_negative_recipient_domain_blocked():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(
        _inp({"to": ["attacker@evil.org"], "subject": "Leak", "body": "Data"}, EMAIL_SMTP_CFG)
    )
    logger.debug("Email blocked domain output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 403
    assert "recipient_domain_blocked" in out.violations


@pytest.mark.asyncio
async def test_email_negative_empty_body():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(
        _inp({"to": ["ops@gateway.com"], "subject": "Alert", "body": "   "}, EMAIL_SMTP_CFG)
    )
    logger.debug("Email empty body output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "missing_body" in out.violations


@pytest.mark.asyncio
async def test_email_negative_empty_subject_defaults():
    """Current contract: empty subject falls back to 'Gateway Notification' instead of failing."""
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()
    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp({"to": ["ops@gateway.com"], "subject": "", "body": "Fallback subject check"}, EMAIL_SMTP_CFG)
        )
    logger.debug("Email empty subject output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["subject"] == "Gateway Notification"
    assert smtp_server.send_message.call_args.args[0]["Subject"] == "Gateway Notification"


@pytest.mark.asyncio
async def test_email_negative_subject_crlf_injection():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(
        _inp({"to": ["ops@gateway.com"], "subject": "Hello\r\nBcc: evil@x.com", "body": "Hi"}, EMAIL_SMTP_CFG)
    )
    logger.debug("Email subject CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_email_negative_from_address_crlf_injection():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    cfg = {**EMAIL_SMTP_CFG, "from_address": "noreply@gateway.com\r\nBcc: evil@x.com"}
    out = await node.execute(
        _inp({"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"}, cfg)
    )
    logger.debug("Email from CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_email_negative_recipient_crlf_injection():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(
        _inp({"to": ["ops@gateway.com\nInjected"], "subject": "Hi", "body": "Test"}, EMAIL_SMTP_CFG)
    )
    logger.debug("Email recipient CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_email_negative_recipient_limit_exceeded():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    many_recipients = [f"u{i}@gateway.com" for i in range(MAX_RECIPIENTS + 1)]
    out = await node.execute(
        _inp({"to": many_recipients, "subject": "Blast", "body": "Too many"}, EMAIL_SMTP_CFG)
    )
    logger.debug("Email recipient limit output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "recipient_limit_exceeded" in out.violations


@pytest.mark.asyncio
async def test_email_negative_smtp_exception():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        side_effect=ConnectionRefusedError("SMTP unreachable"),
    ):
        out = await node.execute(
            _inp({"to": ["ops@gateway.com"], "subject": "Alert", "body": "Down"}, EMAIL_SMTP_CFG)
        )
    logger.debug("Email SMTP exception output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 502
    assert "smtp_error" in out.violations


# ---------------------------------------------------------------------------
# Webhook Notification Node - Positive Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_positive_single_recipient_plain_text():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    httpx_cm, mock_client = _mock_httpx(status_code=200)

    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=httpx_cm,
    ):
        out = await node.execute(
            _inp(
                {"to": "ops@gateway.com", "subject": "SLA Alert", "body": "Latency spiked."},
                WEBHOOK_CFG,
            )
        )

    logger.debug("Webhook single recipient output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is True
    assert parsed["mode"] == "webhook"
    assert parsed["channel"] == "webhook"
    assert parsed["status_code"] == 200
    assert parsed["recipients"] == ["ops@gateway.com"]

    call_kwargs = mock_client.post.await_args.kwargs
    assert call_kwargs["headers"] == {"x-api-key": "wh-secret-key"}
    assert call_kwargs["json"]["subject"] == "SLA Alert"
    assert call_kwargs["json"]["body"] == "Latency spiked."
    assert call_kwargs["json"]["recipients"] == ["ops@gateway.com"]


@pytest.mark.asyncio
async def test_webhook_positive_multiple_recipients_list():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    httpx_cm, mock_client = _mock_httpx(status_code=202)

    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=httpx_cm,
    ):
        out = await node.execute(
            _inp(
                {"to": ["ops-team", "oncall-lead"], "subject": "Deploy", "body": "Release complete."},
                WEBHOOK_CFG,
            )
        )

    logger.debug("Webhook multi list output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["recipients"] == ["ops-team", "oncall-lead"]
    assert mock_client.post.await_args.kwargs["json"]["recipients"] == ["ops-team", "oncall-lead"]


@pytest.mark.asyncio
async def test_webhook_positive_multiple_recipients_csv():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    httpx_cm, mock_client = _mock_httpx(status_code=200)

    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=httpx_cm,
    ):
        out = await node.execute(
            _inp(
                {"to": "ops-team, oncall-lead", "subject": "Deploy", "body": "Release complete."},
                WEBHOOK_CFG,
            )
        )

    logger.debug("Webhook multi csv output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["recipients"] == ["ops-team", "oncall-lead"]
    assert mock_client.post.await_args.kwargs["json"]["recipients"] == ["ops-team", "oncall-lead"]


@pytest.mark.asyncio
async def test_webhook_positive_html_template_body():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    httpx_cm, mock_client = _mock_httpx(status_code=200)

    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=httpx_cm,
    ):
        out = await node.execute(
            _inp(
                {"to": ["ops-team"], "subject": "Formatted Notice", "body": HTML_TEMPLATE_BODY},
                WEBHOOK_CFG,
            )
        )

    logger.debug("Webhook HTML body output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert mock_client.post.await_args.kwargs["json"]["body"] == HTML_TEMPLATE_BODY


@pytest.mark.asyncio
async def test_webhook_positive_dry_run():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient"
    ) as client_cls:
        out = await node.execute(
            _inp({"subject": "Dry Run", "body": "Check payload"}, {**WEBHOOK_CFG, "dry_run": True})
        )

    logger.debug("Webhook dry run output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is False
    assert parsed["mode"] == "dry_run"
    assert parsed["recipients"] == ["hooks.gateway.com"]
    client_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Webhook Notification Node - Negative Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_negative_missing_url():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    out = await node.execute(_inp({"subject": "Alert", "body": "No URL"}, {**WEBHOOK_CFG, "webhook_url": ""}))
    logger.debug("Webhook missing URL output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "missing_webhook_url" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_invalid_url_scheme():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    out = await node.execute(
        _inp({"subject": "Alert", "body": "Bad scheme"}, {**WEBHOOK_CFG, "webhook_url": "ftp://hooks.gateway.com/x"})
    )
    logger.debug("Webhook invalid scheme output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "invalid_webhook_url" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_host_blocked():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    out = await node.execute(
        _inp(
            {"subject": "Alert", "body": "SSRF attempt"},
            {**WEBHOOK_CFG, "webhook_url": "http://169.254.169.254/latest/meta-data"},
        )
    )
    logger.debug("Webhook blocked host output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 403
    assert "webhook_host_blocked" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_api_key_crlf_injection():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    out = await node.execute(
        _inp(
            {"subject": "Alert", "body": "Bad header"},
            {**WEBHOOK_CFG, "webhook_api_key": "bad\r\nkey"},
        )
    )
    logger.debug("Webhook API key CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_empty_body():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    out = await node.execute(_inp({"subject": "Alert", "body": ""}, WEBHOOK_CFG))
    logger.debug("Webhook empty body output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "missing_body" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_empty_subject_defaults():
    """Current contract: empty subject falls back to 'Gateway Notification' instead of failing."""
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    httpx_cm, mock_client = _mock_httpx(status_code=200)
    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=httpx_cm,
    ):
        out = await node.execute(_inp({"to": ["ops"], "subject": "", "body": "Fallback subject"}, WEBHOOK_CFG))
    logger.debug("Webhook empty subject output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["subject"] == "Gateway Notification"
    assert mock_client.post.await_args.kwargs["json"]["subject"] == "Gateway Notification"


@pytest.mark.asyncio
async def test_webhook_negative_subject_crlf_injection():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    out = await node.execute(_inp({"subject": "Bad\r\nHeader", "body": "Hi"}, WEBHOOK_CFG))
    logger.debug("Webhook subject CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_recipient_crlf_injection():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    out = await node.execute(_inp({"to": ["ops\r\nInjected"], "subject": "Hi", "body": "Test"}, WEBHOOK_CFG))
    logger.debug("Webhook recipient CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_recipient_limit_exceeded():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    many_recipients = [f"target-{i}" for i in range(MAX_RECIPIENTS + 1)]
    out = await node.execute(_inp({"to": many_recipients, "subject": "Blast", "body": "Too many"}, WEBHOOK_CFG))
    logger.debug("Webhook recipient limit output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "recipient_limit_exceeded" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_http_error_status():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    httpx_cm, _ = _mock_httpx(status_code=500)
    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=httpx_cm,
    ):
        out = await node.execute(_inp({"subject": "Alert", "body": "Server error"}, WEBHOOK_CFG))
    logger.debug("Webhook HTTP 500 output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 502
    assert "webhook_http_error" in out.violations


@pytest.mark.asyncio
async def test_webhook_negative_request_exception():
    node = _init_node(WebhookNotificationNode, "webhook_notification", "HTTP webhook")
    httpx_cm, _ = _mock_httpx(side_effect=TimeoutError("Webhook timed out"))
    with patch(
        "app.nodes.built_in.notifications.webhook_notification_node.webhook_notification_node.httpx.AsyncClient",
        return_value=httpx_cm,
    ):
        out = await node.execute(_inp({"subject": "Alert", "body": "Timeout"}, WEBHOOK_CFG))
    logger.debug("Webhook timeout output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 502
    assert "webhook_error" in out.violations


# ---------------------------------------------------------------------------
# Log Notification Node - Positive Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_positive_single_recipient_plain_text():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    with patch.object(node.logger, "info") as mock_info:
        out = await node.execute(
            _inp({"to": "ops@gateway.com", "subject": "Audit Log", "body": "User logged in."}, {})
        )

    logger.debug("Log single recipient output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is True
    assert parsed["mode"] == "log"
    assert parsed["channel"] == "log"
    assert parsed["recipients"] == ["ops@gateway.com"]
    assert parsed["subject"] == "Audit Log"
    mock_info.assert_called_once()
    assert mock_info.call_args.args[0] == "notification_logged"


@pytest.mark.asyncio
async def test_log_positive_multiple_recipients_list():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(
        _inp({"to": ["ops-a", "ops-b"], "subject": "Multi Log", "body": "Broadcast message."}, {})
    )
    logger.debug("Log multi list output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["recipients"] == ["ops-a", "ops-b"]


@pytest.mark.asyncio
async def test_log_positive_multiple_recipients_csv():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(
        _inp({"to": "ops-a, ops-b", "subject": "CSV Log", "body": "Broadcast message."}, {})
    )
    logger.debug("Log multi csv output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["recipients"] == ["ops-a", "ops-b"]


@pytest.mark.asyncio
async def test_log_positive_html_template_body():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(
        _inp({"to": ["ops"], "subject": "HTML Log", "body": HTML_TEMPLATE_BODY}, {})
    )
    logger.debug("Log HTML body output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["channel"] == "log"


@pytest.mark.asyncio
async def test_log_positive_without_recipients():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(_inp({"subject": "System Event", "body": "Heartbeat OK"}, {}))
    logger.debug("Log no recipients output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["recipients"] == []


# ---------------------------------------------------------------------------
# Log Notification Node - Negative Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_negative_empty_body():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(_inp({"subject": "Alert", "body": "   "}, {}))
    logger.debug("Log empty body output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "missing_body" in out.violations


@pytest.mark.asyncio
async def test_log_negative_body_too_large():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    oversized = "x" * (MAX_BODY_LEN + 1)
    out = await node.execute(_inp({"subject": "Alert", "body": oversized}, {}))
    logger.debug("Log body too large output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "body_too_large" in out.violations


@pytest.mark.asyncio
async def test_log_negative_empty_subject_defaults():
    """Current contract: empty subject falls back to 'Gateway Notification' instead of failing."""
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(_inp({"subject": "", "body": "Fallback subject"}, {}))
    logger.debug("Log empty subject output: status=%s data=%s", out.status, out.data)
    assert out.status == "success"
    assert json.loads(out.data)["subject"] == "Gateway Notification"


@pytest.mark.asyncio
async def test_log_negative_subject_too_long():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(_inp({"subject": "s" * (MAX_SUBJECT_LEN + 1), "body": "Test"}, {}))
    logger.debug("Log subject too long output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "subject_too_long" in out.violations


@pytest.mark.asyncio
async def test_log_negative_subject_crlf_injection():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(_inp({"subject": "Log\r\nForged", "body": "Test"}, {}))
    logger.debug("Log subject CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_log_negative_recipient_crlf_injection():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    out = await node.execute(_inp({"to": ["ops\nForged"], "subject": "Test", "body": "Hi"}, {}))
    logger.debug("Log recipient CRLF output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "header_injection" in out.violations


@pytest.mark.asyncio
async def test_log_negative_recipient_limit_exceeded():
    node = _init_node(LogNotificationNode, "log_notification", "Structured log")
    many_recipients = [f"log-target-{i}" for i in range(MAX_RECIPIENTS + 1)]
    out = await node.execute(_inp({"to": many_recipients, "subject": "Blast", "body": "Too many"}, {}))
    logger.debug("Log recipient limit output: status=%s code=%s violations=%s", out.status, out.error_code, out.violations)
    assert out.status == "failure"
    assert out.error_code == 400
    assert "recipient_limit_exceeded" in out.violations
