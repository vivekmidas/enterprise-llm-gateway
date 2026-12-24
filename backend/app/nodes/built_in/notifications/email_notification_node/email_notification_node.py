import asyncio
import base64
import binascii
import json
import mimetypes
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Dict, List, Optional, Tuple

from app.core.types.common import NodeInput, NodeOutput

from ..base_notification_node import (
    HTTP_TIMEOUT_SECONDS,
    MAX_BODY_LEN,
    MAX_RECIPIENTS,
    BaseNotificationNode,
    has_crlf,
    parse_csv_or_list,
)

MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB per attachment
MAX_TOTAL_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MB total across attachments
MIN_SMTP_TIMEOUT = 1.0
MAX_SMTP_TIMEOUT = 60.0
VALID_TLS_MODES = {"starttls", "ssl", "none"}

# Standard RFC/MUA priority header mapping
_PRIORITY_HEADERS: Dict[str, Tuple[str, str, str]] = {
    "critical": ("1", "High", "High"),
    "high": ("2", "High", "High"),
    "normal": ("3", "Normal", "Normal"),
    "low": ("5", "Low", "Low"),
}

test="""{
  "to": [
    "vivek.jain@midasminds.in"
  ],
  "body": "body",
  "subject": "subject",
  "priority": "normal"
}"""

def _resolve_tls_mode(cfg: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    raw_mode = str(cfg.get("smtp_tls_mode") or "").strip().lower()
    if raw_mode:
        if raw_mode not in VALID_TLS_MODES:
            return None, f"Invalid smtp_tls_mode {raw_mode!r}; expected one of: starttls, ssl, none."
        return raw_mode, None
    return ("starttls" if bool(cfg.get("smtp_use_tls", True)) else "none"), None


def _resolve_timeout(cfg: Dict[str, Any]) -> float:
    raw = cfg.get("smtp_timeout_seconds")
    if raw is None or raw == "":
        return HTTP_TIMEOUT_SECONDS
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return HTTP_TIMEOUT_SECONDS
    return max(MIN_SMTP_TIMEOUT, min(MAX_SMTP_TIMEOUT, val))


def _parse_attachments(raw_attachments: Any) -> Tuple[List[Dict[str, Any]], Optional[Tuple[str, str]]]:
    """Validate and decode inline/base64 attachments. Returns (decoded_list, error_tuple)."""
    if raw_attachments is None or raw_attachments == "":
        return [], None
    if isinstance(raw_attachments, str):
        try:
            raw_attachments = json.loads(raw_attachments)
        except (json.JSONDecodeError, TypeError):
            return [], ("attachments must be a list of attachment objects.", "invalid_attachment")
    if not isinstance(raw_attachments, list):
        return [], ("attachments must be a list of attachment objects.", "invalid_attachment")
    if len(raw_attachments) > MAX_ATTACHMENTS:
        return [], (
            f"Too many attachments ({len(raw_attachments)}); max is {MAX_ATTACHMENTS}.",
            "attachment_limit_exceeded",
        )

    decoded: List[Dict[str, Any]] = []
    total_bytes = 0
    for idx, item in enumerate(raw_attachments):
        if not isinstance(item, dict):
            return [], (f"Attachment at index {idx} must be an object.", "invalid_attachment")

        raw_name = str(item.get("filename") or "").strip()
        if not raw_name or has_crlf(raw_name):
            return [], (f"Attachment at index {idx} requires a valid filename without CR/LF.", "invalid_attachment")
        safe_name = os.path.basename(raw_name.replace("\\", "/"))
        if not safe_name:
            return [], (f"Attachment at index {idx} has an invalid filename.", "invalid_attachment")

        if item.get("content_base64") is not None:
            b64_val = str(item["content_base64"]).strip()
            try:
                content_bytes = base64.b64decode(b64_val, validate=True)
            except (binascii.Error, ValueError):
                return [], (f"Attachment {safe_name!r} has invalid base64 content.", "invalid_attachment")
        elif item.get("content") is not None:
            content_bytes = str(item["content"]).encode("utf-8")
        else:
            return [], (
                f"Attachment {safe_name!r} must provide either 'content_base64' or 'content'.",
                "invalid_attachment",
            )

        if len(content_bytes) > MAX_ATTACHMENT_BYTES:
            return [], (
                f"Attachment {safe_name!r} exceeds {MAX_ATTACHMENT_BYTES} bytes.",
                "attachment_too_large",
            )
        total_bytes += len(content_bytes)
        if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
            return [], (
                f"Total attachment size exceeds {MAX_TOTAL_ATTACHMENT_BYTES} bytes.",
                "attachment_too_large",
            )

        raw_ct = str(item.get("content_type") or "").strip()
        if raw_ct and has_crlf(raw_ct):
            return [], (f"Attachment {safe_name!r} content_type must not contain CR/LF.", "header_injection")
        if not raw_ct:
            guessed, _ = mimetypes.guess_type(safe_name)
            raw_ct = guessed or "application/octet-stream"
        if "/" not in raw_ct:
            return [], (f"Attachment {safe_name!r} has invalid content_type {raw_ct!r}.", "invalid_attachment")
        maintype, subtype = raw_ct.split("/", 1)
        if not maintype or not subtype:
            return [], (f"Attachment {safe_name!r} has invalid content_type {raw_ct!r}.", "invalid_attachment")

        decoded.append(
            {
                "filename": safe_name,
                "content_bytes": content_bytes,
                "maintype": maintype.strip(),
                "subtype": subtype.strip(),
            }
        )

    return decoded, None


class _SmtpStageError(Exception):
    """Wraps an SMTP exception with the failing protocol stage for diagnostics."""

    def __init__(self, stage: str, cause: Exception) -> None:
        super().__init__(str(cause))
        self.stage = stage
        self.cause = cause


def _send_smtp_email(
    *,
    host: str,
    port: int,
    tls_mode: str,
    timeout: float,
    username: str,
    password: str,
    from_address: str,
    from_name: str,
    recipients: List[str],
    cc: List[str],
    bcc: List[str],
    reply_to: str,
    subject: str,
    body_text: str,
    body_html: str,
    priority: str,
    attachments: List[Dict[str, Any]],
) -> None:
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_address)) if from_name else from_address
    msg["To"] = ", ".join(recipients)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject

    x_priority, importance, ms_priority = _PRIORITY_HEADERS.get(priority, _PRIORITY_HEADERS["normal"])
    msg["X-Priority"] = x_priority
    msg["Importance"] = importance
    msg["X-MSMail-Priority"] = ms_priority

    if body_text and body_html:
        msg.set_content(body_text)
        msg.add_alternative(body_html, subtype="html")
    elif body_html:
        msg.set_content(body_html, subtype="html")
    else:
        msg.set_content(body_text)

    for att in attachments:
        msg.add_attachment(
            att["content_bytes"],
            maintype=att["maintype"],
            subtype=att["subtype"],
            filename=att["filename"],
        )

    # Keep BCC out of message headers while delivering to all envelope recipients.
    all_recipients = recipients + cc + bcc
    smtp_cls = smtplib.SMTP_SSL if tls_mode == "ssl" else smtplib.SMTP
    stage = "connect"
    try:
        with smtp_cls(host, port, timeout=timeout) as server:
            if tls_mode == "starttls":
                # Explicit EHLO before and after STARTTLS matches RFC 3207 and avoids servers dropping stale capabilities.
                stage = "ehlo"
                server.ehlo()
                stage = "starttls"
                server.starttls(context=ssl.create_default_context())
                stage = "ehlo_post_tls"
                server.ehlo()
            if username:
                stage = "login"
                server.login(username, password)
            stage = "send_message"
            if cc or bcc:
                server.send_message(msg, to_addrs=all_recipients)
            else:
                server.send_message(msg)
    except Exception as exc:
        raise _SmtpStageError(stage, exc) from exc


class EmailNotificationNode(BaseNotificationNode):
    """Generic SMTP email notification node with TLS/SSL, HTML, attachments, and domain allowlist."""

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

        cc = parse_csv_or_list(payload.get("cc") if payload.get("cc") is not None else cfg.get("cc"))
        bcc = parse_csv_or_list(payload.get("bcc") if payload.get("bcc") is not None else cfg.get("bcc"))

        if len(recipients) + len(cc) + len(bcc) > MAX_RECIPIENTS:
            return self._fail(
                inp,
                f"Too many recipients across to/cc/bcc ({len(recipients) + len(cc) + len(bcc)}); max is {MAX_RECIPIENTS}.",
                400,
                "recipient_limit_exceeded",
            )
        if any(has_crlf(r) for r in cc + bcc):
            return self._fail(inp, "CC/BCC recipients must not contain CR/LF characters.", 400, "header_injection")

        allowed_domains = {d.lower() for d in parse_csv_or_list(cfg.get("allowed_recipient_domains"))}
        if allowed_domains:
            for addr in recipients + cc + bcc:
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

        from_name = str(payload.get("from_name") if payload.get("from_name") is not None else cfg.get("from_name") or "").strip()
        if from_name and has_crlf(from_name):
            return self._fail(inp, "from_name must not contain CR/LF characters.", 400, "header_injection")

        reply_to = str(payload.get("reply_to") if payload.get("reply_to") is not None else cfg.get("reply_to") or "").strip()
        if reply_to and has_crlf(reply_to):
            return self._fail(inp, "reply_to must not contain CR/LF characters.", 400, "header_injection")

        has_explicit_text = payload.get("body_text") is not None or payload.get("body") is not None or payload.get("message") is not None
        body_html = str(payload.get("body_html")) if payload.get("body_html") is not None else ""
        if body_html and len(body_html.encode("utf-8")) > MAX_BODY_LEN:
            return self._fail(inp, f"HTML body exceeds {MAX_BODY_LEN} bytes.", 400, "body_too_large")

        if payload.get("body_text") is not None:
            body_text = str(payload.get("body_text"))
        elif has_explicit_text:
            body_text = body
        elif body_html:
            body_text = ""
        else:
            body_text = body

        attachments, att_err = _parse_attachments(payload.get("attachments"))
        if att_err is not None:
            msg, violation = att_err
            return self._fail(inp, msg, 400, violation)

        tls_mode, tls_err = _resolve_tls_mode(cfg)
        if tls_err is not None or tls_mode is None:
            return self._fail(inp, tls_err or "Invalid smtp_tls_mode.", 400, "invalid_tls_mode")

        timeout_seconds = _resolve_timeout(cfg)

        def _build_output(*, sent: bool, mode: str) -> NodeOutput:
            data: Dict[str, Any] = {
                "sent": sent,
                "mode": mode,
                "channel": self.channel,
                "recipients": recipients,
                "cc": cc,
                "bcc": bcc,
                "subject": subject,
                "priority": priority,
                "has_html": bool(body_html),
                "attachment_count": len(attachments),
                "tls_mode": tls_mode,
                "message_id": message_id,
                "sent_at": sent_at,
            }
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps(data),
                status="success",
                metadata={"channel": self.channel, "mode": mode, "sent": sent, "message_id": message_id},
            )

        if dry_run:
            self.logger.debug(
                "notification_email_dry_run",
                message_id=message_id,
                recipients=recipients,
                cc=cc,
                bcc_count=len(bcc),
                has_html=bool(body_html),
                attachment_count=len(attachments),
                tls_mode=tls_mode,
                subject=subject,
                trace_id=inp.trace_id,
            )
            return _build_output(sent=False, mode="dry_run")

        smtp_host = str(cfg.get("smtp_host") or "").strip()
        if not smtp_host or not from_address:
            return self._fail(inp, "Email delivery requires 'smtp_host' and 'from_address'.", 400, "missing_smtp_config")

        smtp_port = cfg.get("smtp_port") or (465 if tls_mode == "ssl" else 587)
        self.logger.debug(
            "notification_email_sending",
            message_id=message_id,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            tls_mode=tls_mode,
            recipients=recipients,
            cc=cc,
            bcc_count=len(bcc),
            has_html=bool(body_html),
            attachment_count=len(attachments),
            trace_id=inp.trace_id,
        )
        try:
            await asyncio.to_thread(
                _send_smtp_email,
                host=smtp_host,
                port=int(smtp_port),
                tls_mode=tls_mode,
                timeout=timeout_seconds,
                username=str(cfg.get("smtp_username") or "").strip(),
                password=str(cfg.get("smtp_password") or "").strip(),
                from_address=from_address,
                from_name=from_name,
                recipients=recipients,
                cc=cc,
                bcc=bcc,
                reply_to=reply_to,
                subject=subject,
                body_text=body_text,
                body_html=body_html,
                priority=priority,
                attachments=attachments,
            )
        except _SmtpStageError as exc:
            self.logger.error(
                "notification_email_failed",
                stage=exc.stage,
                error=str(exc.cause),
                smtp_host=smtp_host,
                smtp_port=smtp_port,
                tls_mode=tls_mode,
                trace_id=inp.trace_id,
            )
            return self._fail(
                inp,
                f"SMTP delivery failed during {exc.stage}: {exc.cause}",
                502,
                "smtp_error",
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
        return _build_output(sent=True, mode="smtp")
