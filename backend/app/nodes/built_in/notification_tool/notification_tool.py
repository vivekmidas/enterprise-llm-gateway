from typing import Any, Dict, List, Optional

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.built_in.notifications.base_notification_node import (
    BaseNotificationNode,
    has_crlf as _has_crlf,
    parse_csv_or_list as _parse_csv_or_list,
)
from app.nodes.built_in.notifications.email_notification_node import (
    EmailNotificationNode,
)
from app.nodes.built_in.notifications.log_notification_node import LogNotificationNode
from app.nodes.built_in.notifications.webhook_notification_node import (
    WebhookNotificationNode,
)

VALID_CHANNELS = {"webhook", "email", "log"}

_CHANNEL_NODES = {
    "email": EmailNotificationNode,
    "webhook": WebhookNotificationNode,
    "log": LogNotificationNode,
}


class NotificationTool(BaseNotificationNode):
    """DEPRECATED: Use ``email_notification``, ``webhook_notification``, or ``log_notification``.

    Retained as a thin delegating wrapper for backwards compatibility with
    existing workflows until they migrate to the single-purpose channel nodes.
    """

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        cfg = inp.config or {}
        channel = str(cfg.get("channel") or "log").strip().lower()
        if channel not in VALID_CHANNELS:
            return self._fail(inp, f"Invalid notification channel: {channel!r}.", 400, "invalid_channel")
        return None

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
        channel = str(payload.get("channel") or cfg.get("channel") or "log").strip().lower()
        if channel not in VALID_CHANNELS:
            return self._fail(inp, f"Invalid notification channel: {channel!r}.", 400, "invalid_channel")

        self.logger.warning(
            "notification_tool_deprecated",
            channel=channel,
            replacement=f"{channel}_notification",
            trace_id=inp.trace_id,
        )

        delegate = _CHANNEL_NODES[channel](
            name=f"{channel}_notification",
            description=f"Delegated {channel} notification",
            properties={},
        )
        return await delegate.deliver(
            inp=inp,
            cfg=cfg,
            payload=payload,
            dry_run=dry_run,
            message_id=message_id,
            sent_at=sent_at,
            recipients=recipients,
            subject=subject,
            body=body,
            priority=priority,
        )
