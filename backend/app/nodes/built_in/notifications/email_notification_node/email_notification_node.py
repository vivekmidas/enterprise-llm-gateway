import asyncio
import smtplib
from email.message import EmailMessage
from typing import Any, Dict, List

from app.core.types.common import NodeInput, NodeOutput

from ..base_notification_node import (
    HTTP_TIMEOUT_SECONDS,
    BaseNotificationNode,
    has_crlf,
    parse_csv_or_list,
)


def _send_smtp_email(
    *,
    host: str,
    port: int,
    use_tls: bool,
    username: str,
    password: str,
    from_address: str,
    recipients: List[str],
    subject: str,
    body: str,
) -> None:
    msg = EmailMessage()
    msg["From"] = from_address
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(host, port, timeout=HTTP_TIMEOUT_SECONDS) as server:
        if use_tls:
            server.starttls()
        if username:
            server.login(username, password)
        server.send_message(msg)


class EmailNotificationNode(BaseNotificationNode):
    """Single-purpose SMTP email notification node with recipient domain allowlist."""

    channel = "email"

    async def deliver(
        self,
        *,
        inp: NodeInput,
        cfg: Dict[str, Any],
        payload: Dict[str, Any],
        dry_run: bool,
        message_id: str,
        sent_at: str,
        recipients: List[str],
        subject: str,
        body: str,
        priority: str,
    ) -> NodeOutput:
        if not recipients:
            return self._fail(inp, "Email channel requires at least one recipient ('to').", 400, "missing_recipients")
        allowed_domains = {d.lower() for d in parse_csv_or_list(cfg.get("allowed_recipient_domains"))}
        if allowed_domains:
            for addr in recipients:
                if "@" not in addr or addr.rsplit("@", 1)[1].lower() not in allowed_domains:
                    return self._fail(
                        inp,
                        f"Recipient {addr!r} is outside allowed_recipient_domains.",
                        403,
                        "recipient_domain_blocked",
                    )

        from_address = str(cfg.get("from_address") or "").strip()
        if from_address and has_crlf(from_address):
            return self._fail(inp, "from_address must not contain CR/LF characters.", 400, "header_injection")

        if dry_run:
            self.logger.debug(
                "notification_email_dry_run",
                message_id=message_id,
                recipients=recipients,
                subject=subject,
                trace_id=inp.trace_id,
            )
            return self._ok(inp, message_id, sent_at, self.channel, recipients, subject, priority, sent=False, mode="dry_run")

        smtp_host = str(cfg.get("smtp_host") or "").strip()
        if not smtp_host or not from_address:
            return self._fail(inp, "Email delivery requires 'smtp_host' and 'from_address'.", 400, "missing_smtp_config")

        smtp_port = cfg.get("smtp_port") or 587
        smtp_use_tls = bool(cfg.get("smtp_use_tls", True))
        self.logger.debug(
            "notification_email_sending",
            message_id=message_id,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_use_tls=smtp_use_tls,
            recipients=recipients,
            trace_id=inp.trace_id,
        )
        try:
            await asyncio.to_thread(
                _send_smtp_email,
                host=smtp_host,
                port=int(smtp_port),
                use_tls=smtp_use_tls,
                username=str(cfg.get("smtp_username") or ""),
                password=str(cfg.get("smtp_password") or ""),
                from_address=from_address,
                recipients=recipients,
                subject=subject,
                body=body,
            )
        except Exception as exc:
            self.logger.error("notification_email_failed", error=str(exc), trace_id=inp.trace_id)
            return self._fail(inp, f"SMTP delivery failed: {exc}", 502, "smtp_error")

        self.logger.debug(
            "notification_email_sent",
            message_id=message_id,
            recipients=recipients,
            trace_id=inp.trace_id,
        )
        return self._ok(inp, message_id, sent_at, self.channel, recipients, subject, priority, sent=True, mode="smtp")
