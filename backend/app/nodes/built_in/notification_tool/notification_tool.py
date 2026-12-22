import asyncio
import json
import smtplib
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

VALID_CHANNELS = {"webhook", "email", "log"}
MAX_RECIPIENTS = 25
MAX_SUBJECT_LEN = 300
MAX_BODY_LEN = 64 * 1024  # 64 KB cap
HTTP_TIMEOUT_SECONDS = 10.0


def _parse_csv_or_list(value: Any) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(value).strip()]


def _has_crlf(text: str) -> bool:
    return "\r" in text or "\n" in text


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


class NotificationTool(BaseNode):
    """Outbound notification tool for Email (SMTP), Webhook (Slack/Teams/HTTP), and Log/dry-run."""

    async def init(self) -> None:
        await super().init()

    async def validate_input_contract(self, inp: NodeInput) -> Optional[NodeOutput]:
        """Coerce payload values to strings before contract validation.

        Notification channels expect string payloads; downstream nodes may pass
        ints, floats, booleans, dicts, or nulls (e.g. ``{"body": 500, "subject": null}``).
        """
        raw_data = inp.data
        if isinstance(raw_data, str) and raw_data.strip():
            try:
                parsed = json.loads(raw_data)
            except (json.JSONDecodeError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                inp.data = json.dumps(self._coerce_payload_to_strings(parsed))
        elif isinstance(raw_data, dict):
            inp.data = json.dumps(self._coerce_payload_to_strings(raw_data))
        return await super().validate_input_contract(inp)

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        cfg = inp.config or {}
        channel = str(cfg.get("channel") or "log").strip().lower()
        if channel not in VALID_CHANNELS:
            return self._fail(inp, f"Invalid notification channel: {channel!r}.", 400, "invalid_channel")
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        cfg = inp.config or {}
        payload = self._parse_payload(inp.data)

        channel = str(payload.get("channel") or cfg.get("channel") or "log").strip().lower()
        if channel not in VALID_CHANNELS:
            return self._fail(inp, f"Invalid notification channel: {channel!r}.", 400, "invalid_channel")

        dry_run = bool(cfg.get("dry_run", False))
        subject = str(payload.get("subject") or cfg.get("subject") or "Gateway Notification").strip()
        if _has_crlf(subject):
            return self._fail(inp, "Subject must not contain CR/LF characters.", 400, "header_injection")
        if len(subject) > MAX_SUBJECT_LEN:
            return self._fail(inp, f"Subject exceeds {MAX_SUBJECT_LEN} characters.", 400, "subject_too_long")

        # Derive body from explicit body/message or pretty JSON fallback for workflow chaining.
        raw_body = payload.get("body") if payload.get("body") is not None else payload.get("message")
        if raw_body is None:
            raw_body = json.dumps(payload, indent=2) if payload else ""
        body = str(raw_body)
        if not body.strip():
            return self._fail(inp, "Notification body cannot be empty.", 400, "missing_body")
        if len(body.encode("utf-8")) > MAX_BODY_LEN:
            return self._fail(inp, f"Notification body exceeds {MAX_BODY_LEN} bytes.", 400, "body_too_large")

        recipients = _parse_csv_or_list(payload.get("to") if payload.get("to") is not None else cfg.get("to"))
        if len(recipients) > MAX_RECIPIENTS:
            return self._fail(inp, f"Too many recipients ({len(recipients)}); max is {MAX_RECIPIENTS}.", 400, "recipient_limit_exceeded")
        if any(_has_crlf(r) for r in recipients):
            return self._fail(inp, "Recipients must not contain CR/LF characters.", 400, "header_injection")

        priority = str(payload.get("priority") or cfg.get("priority") or "normal").strip().lower()
        message_id = str(uuid.uuid4())
        sent_at = datetime.now(timezone.utc).isoformat()

        if channel == "email":
            if not recipients:
                return self._fail(inp, "Email channel requires at least one recipient ('to').", 400, "missing_recipients")
            allowed_domains = {d.lower() for d in _parse_csv_or_list(cfg.get("allowed_recipient_domains"))}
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
            if from_address and _has_crlf(from_address):
                return self._fail(inp, "from_address must not contain CR/LF characters.", 400, "header_injection")

            if dry_run:
                return self._ok(inp, message_id, sent_at, channel, recipients, subject, priority, sent=False, mode="dry_run")

            smtp_host = str(cfg.get("smtp_host") or "").strip()
            if not smtp_host or not from_address:
                return self._fail(inp, "Email delivery requires 'smtp_host' and 'from_address'.", 400, "missing_smtp_config")

            try:
                await asyncio.to_thread(
                    _send_smtp_email,
                    host=smtp_host,
                    port=int(cfg.get("smtp_port") or 587),
                    use_tls=bool(cfg.get("smtp_use_tls", True)),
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

            return self._ok(inp, message_id, sent_at, channel, recipients, subject, priority, sent=True, mode="smtp")

        if channel == "webhook":
            webhook_url = str(payload.get("webhook_url") or cfg.get("webhook_url") or "").strip()
            if not webhook_url:
                return self._fail(inp, "Webhook channel requires 'webhook_url'.", 400, "missing_webhook_url")
            parsed_url = urlparse(webhook_url)
            if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
                return self._fail(inp, f"Invalid webhook_url: {webhook_url!r}.", 400, "invalid_webhook_url")

            allowed_hosts = {h.lower() for h in _parse_csv_or_list(cfg.get("allowed_webhook_hosts"))}
            if allowed_hosts and parsed_url.hostname.lower() not in allowed_hosts:
                return self._fail(
                    inp,
                    f"Webhook host {parsed_url.hostname!r} is not in allowed_webhook_hosts.",
                    403,
                    "webhook_host_blocked",
                )

            if dry_run:
                return self._ok(
                    inp,
                    message_id,
                    sent_at,
                    channel,
                    recipients or [parsed_url.hostname],
                    subject,
                    priority,
                    sent=False,
                    mode="dry_run",
                )

            outbound_body = {
                "message_id": message_id,
                "subject": subject,
                "body": body,
                "priority": priority,
                "recipients": recipients,
                "sent_at": sent_at,
            }
            try:
                async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    resp = await client.post(webhook_url, json=outbound_body)
                if resp.status_code >= 400:
                    return self._fail(inp, f"Webhook returned HTTP {resp.status_code}.", 502, "webhook_http_error")
            except Exception as exc:
                self.logger.error("notification_webhook_failed", error=str(exc), trace_id=inp.trace_id)
                return self._fail(inp, f"Webhook delivery failed: {exc}", 502, "webhook_error")

            return self._ok(
                inp,
                message_id,
                sent_at,
                channel,
                recipients or [parsed_url.hostname],
                subject,
                priority,
                sent=True,
                mode="webhook",
                status_code=resp.status_code,
            )

        # channel == "log" (sandbox-safe structured emission)
        self.logger.info(
            "notification_logged",
            message_id=message_id,
            subject=subject,
            recipients=recipients,
            priority=priority,
            trace_id=inp.trace_id,
        )
        return self._ok(inp, message_id, sent_at, channel, recipients, subject, priority, sent=True, mode="log")

    @staticmethod
    def _coerce_payload_to_strings(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Convert all non-null values to strings while keeping ``to`` as a list of strings.

        Drops ``None`` values so defaults apply instead of serializing to ``"None"``.
        """
        normalized: Dict[str, Any] = {}
        for key, value in payload.items():
            if value is None:
                continue
            if key == "to" and isinstance(value, list):
                normalized[key] = [str(v) for v in value if v is not None]
            elif isinstance(value, str):
                normalized[key] = value
            elif isinstance(value, (dict, list)):
                normalized[key] = json.dumps(value)
            else:
                normalized[key] = str(value)
        return normalized

    @staticmethod
    def _parse_payload(raw_data: str) -> Dict[str, Any]:
        if not raw_data:
            return {}
        try:
            parsed = json.loads(raw_data)
            return parsed if isinstance(parsed, dict) else {"body": str(parsed)}
        except (json.JSONDecodeError, TypeError):
            return {"body": str(raw_data)}

    @staticmethod
    def _ok(
        inp: NodeInput,
        message_id: str,
        sent_at: str,
        channel: str,
        recipients: List[str],
        subject: str,
        priority: str,
        *,
        sent: bool,
        mode: str,
        status_code: Optional[int] = None,
    ) -> NodeOutput:
        data: Dict[str, Any] = {
            "sent": sent,
            "mode": mode,
            "channel": channel,
            "recipients": recipients,
            "subject": subject,
            "priority": priority,
            "message_id": message_id,
            "sent_at": sent_at,
        }
        if status_code is not None:
            data["status_code"] = status_code
        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(data),
            status="success",
            metadata={"channel": channel, "mode": mode, "sent": sent, "message_id": message_id},
        )

    @staticmethod
    def _fail(inp: NodeInput, message: str, code: int, violation: str) -> NodeOutput:
        return NodeOutput(
            trace_id=inp.trace_id,
            data=inp.data,
            status="failure",
            error_message=message,
            error_code=code,
            violations=[violation],
        )
