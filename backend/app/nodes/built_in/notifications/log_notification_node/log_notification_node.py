from typing import Any, Dict, List

from app.core.types.common import NodeInput, NodeOutput

from ..base_notification_node import BaseNotificationNode


class LogNotificationNode(BaseNotificationNode):
    """Single-purpose sandbox-safe structured log notification node."""

    channel = "log"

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
        self.logger.debug(
            "notification_log_delivering",
            message_id=message_id,
            recipient_count=len(recipients),
            body_len=len(body),
            trace_id=inp.trace_id,
        )
        self.logger.info(
            "notification_logged",
            message_id=message_id,
            subject=subject,
            recipients=recipients,
            priority=priority,
            trace_id=inp.trace_id,
        )
        return self._ok(inp, message_id, sent_at, self.channel, recipients, subject, priority, sent=True, mode="log")
