"""Unit tests for notification channel nodes: email, webhook, and log.

One test function per test case (positive and negative). All actions are logged
at DEBUG level for easy troubleshooting with ``pytest -o log_cli=true --log-cli-level=DEBUG``.
"""

import base64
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
# Email Notification Node - Extended Generic SMTP Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_email_positive_full_smtp_multipart_attachments_and_headers():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()
    pdf_bytes = b"%PDF-1.4 sample"
    b64_pdf = base64.b64encode(pdf_bytes).decode("ascii")

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ) as smtp_cls:
        out = await node.execute(
            _inp(
                {
                    "to": ["ops@gateway.com"],
                    "cc": ["lead@acme.com"],
                    "bcc": ["audit@gateway.com"],
                    "reply_to": "support@gateway.com",
                    "subject": "Monthly Report",
                    "body": "<h1>Monthly Report</h1><p>HTML summary.</p>",
                    "is_html": True,
                    "priority": "high",
                    "attachments": [
                        {"filename": "report.pdf", "content_base64": b64_pdf, "content_type": "application/pdf"},
                        {"filename": "notes.txt", "content": "Attached notes."},
                    ],
                },
                {**EMAIL_SMTP_CFG, "from_name": "Acme Bot", "smtp_timeout_seconds": 25},
            )
        )

    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["sent"] is True
    assert parsed["cc"] == ["lead@acme.com"]
    assert parsed["bcc"] == ["audit@gateway.com"]
    assert parsed["has_html"] is True
    assert parsed["attachment_count"] == 2
    assert parsed["tls_mode"] == "starttls"

    smtp_cls.assert_called_once_with("smtp.gateway.local", 587, timeout=25.0)
    smtp_server.starttls.assert_called_once()
    call_args = smtp_server.send_message.call_args
    sent_msg = call_args.args[0]
    assert call_args.kwargs["to_addrs"] == ["ops@gateway.com", "lead@acme.com", "audit@gateway.com"]
    assert sent_msg["From"] == "Acme Bot <noreply@gateway.com>"
    assert sent_msg["Cc"] == "lead@acme.com"
    assert sent_msg["Bcc"] is None
    assert sent_msg["Reply-To"] == "support@gateway.com"
    assert sent_msg["X-Priority"] == "2"
    assert sent_msg["Importance"] == "High"
    assert sent_msg["X-MSMail-Priority"] == "High"

    assert sent_msg.is_multipart()
    attachments = list(sent_msg.iter_attachments())
    assert len(attachments) == 2
    assert attachments[0].get_filename() == "report.pdf"
    assert attachments[0].get_content_type() == "application/pdf"
    assert attachments[0].get_payload(decode=True) == pdf_bytes
    assert attachments[1].get_filename() == "notes.txt"
    assert attachments[1].get_content_type() == "text/plain"
    assert attachments[1].get_payload(decode=True) == b"Attached notes."

    html_part = sent_msg.get_body(preferencelist=("html",))
    assert html_part is not None
    assert "<h1>Monthly Report</h1>" in html_part.get_content()


@pytest.mark.asyncio
async def test_email_positive_ssl_mode_and_html_only():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()
    cfg = {**EMAIL_SMTP_CFG, "smtp_port": 465, "smtp_tls_mode": "ssl"}

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP_SSL",
        return_value=smtp_cm,
    ) as ssl_cls:
        out = await node.execute(
            _inp(
                {
                    "to": ["ops@gateway.com"],
                    "subject": "HTML Only",
                    "body": "<p>Hello HTML</p>",
                    "is_html": True,
                    "priority": "critical",
                },
                cfg,
            )
        )

    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["tls_mode"] == "ssl"
    assert parsed["has_html"] is True
    ssl_cls.assert_called_once_with("smtp.gateway.local", 465, timeout=10.0)
    smtp_server.starttls.assert_not_called()
    sent_msg = smtp_server.send_message.call_args.args[0]
    assert sent_msg.get_content_type() == "text/html"
    assert sent_msg["X-Priority"] == "1"


@pytest.mark.asyncio
async def test_email_positive_plain_mode_no_tls():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()
    cfg = {**EMAIL_SMTP_CFG, "smtp_port": 25, "smtp_tls_mode": "none", "smtp_username": ""}

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ) as smtp_cls:
        out = await node.execute(
            _inp({"to": ["ops@gateway.com"], "subject": "Plain", "body": "Hi", "priority": "low"}, cfg)
        )

    assert out.status == "success"
    smtp_cls.assert_called_once_with("smtp.gateway.local", 25, timeout=10.0)
    smtp_server.starttls.assert_not_called()
    smtp_server.login.assert_not_called()
    assert smtp_server.send_message.call_args.args[0]["X-Priority"] == "5"


@pytest.mark.asyncio
async def test_email_negative_invalid_tls_mode():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(
        _inp(
            {"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"},
            {**EMAIL_SMTP_CFG, "smtp_tls_mode": "bogus"},
        )
    )
    assert out.status == "failure"
    assert out.error_code == 400
    assert "invalid_tls_mode" in out.violations


@pytest.mark.asyncio
async def test_email_negative_bcc_domain_blocked():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(
        _inp(
            {"to": ["ops@gateway.com"], "bcc": ["leak@evil.org"], "subject": "Hi", "body": "Test"},
            EMAIL_SMTP_CFG,
        )
    )
    assert out.status == "failure"
    assert out.error_code == 403
    assert "recipient_domain_blocked" in out.violations


@pytest.mark.asyncio
async def test_email_negative_total_recipient_limit_across_to_cc_bcc():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out = await node.execute(
        _inp(
            {
                "to": [f"t{i}@gateway.com" for i in range(15)],
                "cc": [f"c{i}@gateway.com" for i in range(11)],
                "subject": "Blast",
                "body": "Too many",
            },
            EMAIL_SMTP_CFG,
        )
    )
    assert out.status == "failure"
    assert out.error_code == 400
    assert "recipient_limit_exceeded" in out.violations


@pytest.mark.asyncio
async def test_email_negative_from_name_and_reply_to_crlf():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out_from = await node.execute(
        _inp(
            {"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"},
            {**EMAIL_SMTP_CFG, "from_name": "Bad\r\nName"},
        )
    )
    assert out_from.status == "failure"
    assert "header_injection" in out_from.violations

    out_reply = await node.execute(
        _inp(
            {"to": ["ops@gateway.com"], "reply_to": "a@gateway.com\nBcc: e@x.com", "subject": "Hi", "body": "Test"},
            EMAIL_SMTP_CFG,
        )
    )
    assert out_reply.status == "failure"
    assert "header_injection" in out_reply.violations


@pytest.mark.asyncio
async def test_email_negative_invalid_attachments():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    out_bad_b64 = await node.execute(
        _inp(
            {
                "to": ["ops@gateway.com"],
                "subject": "Hi",
                "body": "Test",
                "attachments": [{"filename": "a.bin", "content_base64": "!!!not-base64!!!"}],
            },
            EMAIL_SMTP_CFG,
        )
    )
    assert out_bad_b64.status == "failure"
    assert "invalid_attachment" in out_bad_b64.violations

    out_missing_content = await node.execute(
        _inp(
            {
                "to": ["ops@gateway.com"],
                "subject": "Hi",
                "body": "Test",
                "attachments": [{"filename": "a.txt"}],
            },
            EMAIL_SMTP_CFG,
        )
    )
    assert out_missing_content.status == "failure"
    assert "invalid_attachment" in out_missing_content.violations


@pytest.mark.asyncio
async def test_email_positive_starttls_ehlo_and_strips_credentials():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()
    cfg = {
        **EMAIL_SMTP_CFG,
        "smtp_username": "  notifier@gateway.com  ",
        "smtp_password": "  app-secret-pass  ",
    }

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp({"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"}, cfg)
        )

    assert out.status == "success"
    assert smtp_server.ehlo.call_count == 2
    smtp_server.starttls.assert_called_once()
    assert "context" in smtp_server.starttls.call_args.kwargs
    smtp_server.login.assert_called_once_with("notifier@gateway.com", "app-secret-pass")


@pytest.mark.asyncio
async def test_email_negative_smtp_stage_reported_on_disconnect():
    import smtplib

    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")
    smtp_cm, smtp_server = _mock_smtp()
    smtp_server.starttls.side_effect = smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp({"to": ["ops@gateway.com"], "subject": "Hi", "body": "Test"}, EMAIL_SMTP_CFG)
        )

    assert out.status == "failure"
    assert out.error_code == 502
    assert "smtp_error" in out.violations
    assert "during starttls:" in (out.error_message or "")
    assert "Connection unexpectedly closed" in (out.error_message or "")


@pytest.mark.asyncio
async def test_email_is_html_switches_mime_type():
    node = _init_node(EmailNotificationNode, "email_notification", "SMTP email")

    # Default (is_html omitted / false) sends text/plain
    smtp_cm, smtp_server = _mock_smtp()
    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp(
                {"to": ["ops@gateway.com"], "subject": "Text", "body": "Plain text"},
                EMAIL_SMTP_CFG,
            )
        )
    assert out.status == "success"
    msg = smtp_server.send_message.call_args.args[0]
    assert msg.get_content_type() == "text/plain"
    assert json.loads(out.data)["has_html"] is False

    # is_html=True (or string "true") sends text/html
    smtp_cm, smtp_server = _mock_smtp()
    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp(
                {"to": ["ops@gateway.com"], "subject": "HTML", "body": "<p>Hi</p>", "is_html": "true"},
                EMAIL_SMTP_CFG,
            )
        )
    assert out.status == "success"
    msg = smtp_server.send_message.call_args.args[0]
    assert msg.get_content_type() == "text/html"
    assert "<p>Hi</p>" in msg.get_content()
    assert json.loads(out.data)["has_html"] is True

    # Config default is_html=True applies when runtime input omits it
    smtp_cm, smtp_server = _mock_smtp()
    with patch(
        "app.nodes.built_in.notifications.email_notification_node.email_notification_node.smtplib.SMTP",
        return_value=smtp_cm,
    ):
        out = await node.execute(
            _inp(
                {"to": ["ops@gateway.com"], "subject": "HTML", "body": "<b>Cfg HTML</b>"},
                {**EMAIL_SMTP_CFG, "is_html": True},
            )
        )
    assert out.status == "success"
    msg = smtp_server.send_message.call_args.args[0]
    assert msg.get_content_type() == "text/html"
    assert json.loads(out.data)["has_html"] is True

    out_too_many = await node.execute(
        _inp(
            {
                "to": ["ops@gateway.com"],
                "subject": "Hi",
                "body": "Test",
                "attachments": [{"filename": f"f{i}.txt", "content": "x"} for i in range(11)],
            },
            EMAIL_SMTP_CFG,
        )
    )
    assert out_too_many.status == "failure"
    assert "attachment_limit_exceeded" in out_too_many.violations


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
