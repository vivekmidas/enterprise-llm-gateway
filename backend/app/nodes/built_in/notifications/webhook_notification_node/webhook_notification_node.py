from typing import Any, Dict, List
from urllib.parse import urlparse

import httpx

from app.core.types.common import NodeInput, NodeOutput

from ..base_notification_node import (
    HTTP_TIMEOUT_SECONDS,
    BaseNotificationNode,
    has_crlf,
    parse_csv_or_list,
)


class WebhookNotificationNode(BaseNotificationNode):
    """Single-purpose outbound HTTP webhook notification node with host allowlist and API key auth."""

    channel = "webhook"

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
        webhook_url = str(payload.get("webhook_url") or cfg.get("webhook_url") or "").strip()
        if not webhook_url:
            return self._fail(inp, "Webhook channel requires 'webhook_url'.", 400, "missing_webhook_url")
        parsed_url = urlparse(webhook_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
            return self._fail(inp, f"Invalid webhook_url: {webhook_url!r}.", 400, "invalid_webhook_url")

        allowed_hosts = {h.lower() for h in parse_csv_or_list(cfg.get("allowed_webhook_hosts"))}
        if allowed_hosts and parsed_url.hostname.lower() not in allowed_hosts:
            return self._fail(
                inp,
                f"Webhook host {parsed_url.hostname!r} is not in allowed_webhook_hosts.",
                403,
                "webhook_host_blocked",
            )

        webhook_api_key = str(cfg.get("webhook_api_key") or "").strip()
        webhook_api_key_header = str(cfg.get("webhook_api_key_header") or "x-api-key").strip() or "x-api-key"
        headers: Dict[str, str] = {}
        if webhook_api_key:
            if has_crlf(webhook_api_key_header) or has_crlf(webhook_api_key):
                return self._fail(
                    inp,
                    "Webhook API key and header name must not contain CR/LF characters.",
                    400,
                    "header_injection",
                )
            headers[webhook_api_key_header] = webhook_api_key

        if dry_run:
            self.logger.debug(
                "notification_webhook_dry_run",
                message_id=message_id,
                webhook_host=parsed_url.hostname,
                recipients=recipients,
                trace_id=inp.trace_id,
            )
            return self._ok(
                inp,
                message_id,
                sent_at,
                self.channel,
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
        self.logger.debug(
            "notification_webhook_sending",
            message_id=message_id,
            webhook_host=parsed_url.hostname,
            has_api_key=bool(webhook_api_key),
            trace_id=inp.trace_id,
        )
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                resp = await client.post(webhook_url, json=outbound_body, headers=headers or None)
            if resp.status_code >= 400:
                self.logger.debug(
                    "notification_webhook_http_error",
                    message_id=message_id,
                    status_code=resp.status_code,
                    trace_id=inp.trace_id,
                )
                return self._fail(inp, f"Webhook returned HTTP {resp.status_code}.", 502, "webhook_http_error")
        except Exception as exc:
            self.logger.error("notification_webhook_failed", error=str(exc), trace_id=inp.trace_id)
            return self._fail(inp, f"Webhook delivery failed: {exc}", 502, "webhook_error")

        self.logger.debug(
            "notification_webhook_sent",
            message_id=message_id,
            status_code=resp.status_code,
            trace_id=inp.trace_id,
        )
        return self._ok(
            inp,
            message_id,
            sent_at,
            self.channel,
            recipients or [parsed_url.hostname],
            subject,
            priority,
            sent=True,
            mode="webhook",
            status_code=resp.status_code,
        )
