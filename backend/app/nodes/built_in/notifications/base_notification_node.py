import abc
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

MAX_RECIPIENTS = 25
MAX_SUBJECT_LEN = 300
MAX_BODY_LEN = 64 * 1024  # 64 KB cap
HTTP_TIMEOUT_SECONDS = 10.0


def parse_csv_or_list(value: Any) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(value).strip()]


def has_crlf(text: str) -> bool:
    return "\r" in text or "\n" in text


class BaseNotificationNode(BaseNode, abc.ABC):
    """Shared base for single-purpose outbound notification channel nodes.

    Owns payload string coercion, header-injection/size/recipient guards,
    dry-run handling, and the uniform ``NodeOutput`` envelope. Subclasses define
    ``channel`` and implement ``deliver(...)`` (plus optional config validation).
    """

    channel: str = ""

    async def init(self) -> None:
        await super().init()

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        return None

    async def validate_input_contract(self, inp: NodeInput) -> Optional[NodeOutput]:
        """Coerce payload values to strings before contract validation.

        Notification channels expect string payloads; upstream nodes may pass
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

    async def execute(self, inp: NodeInput) -> NodeOutput:
        cfg = inp.config or {}
        payload = self._parse_payload(inp.data)

        dry_run = bool(cfg.get("dry_run", False))
        subject = str(payload.get("subject") or cfg.get("subject") or "Gateway Notification").strip()
        if has_crlf(subject):
            return self._fail(inp, "Subject must not contain CR/LF characters.", 400, "header_injection")
        if len(subject) > MAX_SUBJECT_LEN:
            return self._fail(inp, f"Subject exceeds {MAX_SUBJECT_LEN} characters.", 400, "subject_too_long")

        # Derive body from explicit body/body_text/message/body_html or pretty JSON fallback for workflow chaining.
        raw_body = (
            payload.get("body")
            if payload.get("body") is not None
            else payload.get("body_text")
            if payload.get("body_text") is not None
            else payload.get("message")
            if payload.get("message") is not None
            else payload.get("body_html")
        )
        if raw_body is None:
            raw_body = json.dumps(payload, indent=2) if payload else ""
        body = str(raw_body)
        if not body.strip():
            return self._fail(inp, "Notification body cannot be empty.", 400, "missing_body")
        if len(body.encode("utf-8")) > MAX_BODY_LEN:
            return self._fail(inp, f"Notification body exceeds {MAX_BODY_LEN} bytes.", 400, "body_too_large")

        recipients = parse_csv_or_list(payload.get("to") if payload.get("to") is not None else cfg.get("to"))
        if len(recipients) > MAX_RECIPIENTS:
            return self._fail(
                inp,
                f"Too many recipients ({len(recipients)}); max is {MAX_RECIPIENTS}.",
                400,
                "recipient_limit_exceeded",
            )
        if any(has_crlf(r) for r in recipients):
            return self._fail(inp, "Recipients must not contain CR/LF characters.", 400, "header_injection")

        priority = str(payload.get("priority") or cfg.get("priority") or "normal").strip().lower()
        message_id = str(uuid.uuid4())
        sent_at = datetime.now(timezone.utc).isoformat()

        self.logger.debug(
            "notification_dispatch",
            channel=self.channel,
            message_id=message_id,
            dry_run=dry_run,
            recipient_count=len(recipients),
            priority=priority,
            subject_len=len(subject),
            body_len=len(body),
            trace_id=inp.trace_id,
        )

        return await self.deliver(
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

    @abc.abstractmethod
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
        """Execute channel-specific validation and delivery."""

    @staticmethod
    def _coerce_payload_to_strings(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Convert non-null values to strings while keeping ``to`` as a list of strings.

        Drops ``None`` values so configured defaults apply instead of ``"None"``.
        """
        normalized: Dict[str, Any] = {}
        for key, value in payload.items():
            if value is None:
                continue
            if key in {"to", "cc", "bcc"} and isinstance(value, list):
                normalized[key] = [str(v) for v in value if v is not None]
            elif key == "attachments" and isinstance(value, list):
                normalized[key] = value
            elif isinstance(value, str):
                normalized[key] = value
            elif isinstance(value, (dict, list)):
                normalized[key] = json.dumps(value)
            else:
                normalized[key] = str(value)
        return normalized

    @staticmethod
    def _parse_payload(raw_data: Any) -> Dict[str, Any]:
        if not raw_data:
            return {}
        if isinstance(raw_data, dict):
            return raw_data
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

    def _fail(self, inp: NodeInput, message: str, code: int, violation: str) -> NodeOutput:
        self.logger.debug(
            "notification_failed",
            channel=self.channel,
            error_code=code,
            violation=violation,
            error_message=message,
            trace_id=inp.trace_id,
        )
        return NodeOutput(
            trace_id=inp.trace_id,
            data=inp.data,
            status="failure",
            error_message=message,
            error_code=code,
            violations=[violation],
        )
