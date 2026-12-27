"""
Abstract Base Stream Listener Node (`BaseStreamListenerNode`) — EPIC-SHOWCASE-001 / #66.

Follows the same inheritance pattern as `BaseWebhookAgent` and `AbstractMailNode`.
Subclasses (e.g. `KafkaStreamListener`, future `RedisStreamsListener`, `SQSListener`)
implement only broker-specific polling in `_poll_stream(...)`, while the base owns:
- Tenant resolution & tenant-scoped consumer group IDs
- Built-in `mode="simulator"` (stdlib JSONL / inline reader for CI & demos)
- Per-event schema validation & `dead_letter[]` partitioning
- Explicit at-least-once `commit_offsets()` hook
- Standardized `schema_version: "1.0"` NodeOutput envelope (JSON `data` + dict `response`)
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import TriggerNode

VALID_BASE_MODES = {"simulator", "live"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_csv(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not raw:
        return []
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def tenant_scoped_group_id(customer_id: str, group_id: str) -> str:
    """Always prefix stream consumer groups per tenant to prevent offset hijacking."""
    clean_gid = (group_id or "default").strip()
    if clean_gid.startswith(f"tenant_{customer_id}_"):
        return clean_gid
    return f"tenant_{customer_id}_{clean_gid}"


def validate_and_partition_events(
    raw_items: List[Any],
    required_fields: List[str],
    default_topic: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Validate each event individually.
    Malformed/poison payloads route to `dead_letter[]` without failing valid siblings.
    """
    valid: List[Dict[str, Any]] = []
    dead_letter: List[Dict[str, Any]] = []

    for idx, item in enumerate(raw_items):
        offset = idx
        partition = 0
        raw_payload = item

        if isinstance(item, dict) and "raw_payload" in item and "offset" in item:
            offset = item.get("offset", idx)
            partition = item.get("partition", 0)
            raw_payload = item.get("raw_payload")

        parsed: Any = raw_payload
        if isinstance(raw_payload, (bytes, bytearray)):
            try:
                raw_payload = raw_payload.decode("utf-8")
            except UnicodeDecodeError as exc:
                dead_letter.append({
                    "raw_payload": repr(raw_payload[:200]),
                    "error": f"invalid_utf8: {exc}",
                    "offset": offset,
                    "partition": partition,
                })
                continue

        if isinstance(raw_payload, str):
            try:
                parsed = json.loads(raw_payload)
            except json.JSONDecodeError as exc:
                dead_letter.append({
                    "raw_payload": raw_payload[:500],
                    "error": f"invalid_json: {exc.msg}",
                    "offset": offset,
                    "partition": partition,
                })
                continue

        if not isinstance(parsed, dict):
            dead_letter.append({
                "raw_payload": str(raw_payload)[:500],
                "error": "event_must_be_json_object",
                "offset": offset,
                "partition": partition,
            })
            continue

        missing = [f for f in required_fields if parsed.get(f) in (None, "")]
        if missing:
            dead_letter.append({
                "raw_payload": parsed,
                "error": f"missing_required_fields: {','.join(missing)}",
                "offset": offset,
                "partition": partition,
            })
            continue

        event = dict(parsed)
        event.setdefault("topic", default_topic)
        event.setdefault("offset", offset)
        event.setdefault("partition", partition)
        valid.append(event)

    return valid, dead_letter


def read_jsonl_file(path_str: str, max_batch_size: int) -> List[Any]:
    path = Path(path_str).expanduser()
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Simulator JSONL file not found: {path}")
    items: List[Any] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            items.append(stripped)
            if len(items) >= max_batch_size:
                break
    return items


class BaseStreamListenerNode(TriggerNode):
    """
    Reusable base class for all stream listener trigger nodes.
    Concrete subclasses set `broker_name` and override `_poll_stream(...)`.
    """

    broker_name: str = "generic"

    async def init(self) -> None:
        await super().init()
        self._pending_commit: Optional[Callable[[], Any]] = None

    def _resolve_customer_id(self, inp: NodeInput, config: Dict[str, Any]) -> str:
        ctx = inp.context or {}
        meta = inp.metadata or {}
        return str(
            ctx.get("customer_id")
            or ctx.get("tenant_id")
            or meta.get("customer_id")
            or config.get("customer_id")
            or ""
        ).strip()

    def _parse_input_data(self, inp: NodeInput) -> Dict[str, Any]:
        if isinstance(inp.data, dict):
            return inp.data
        if isinstance(inp.data, str) and inp.data.strip():
            try:
                parsed = json.loads(inp.data)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
        return {}

    def _fail(
        self,
        trace_id: str,
        code: int,
        message: str,
        violation: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> NodeOutput:
        body = payload or {}
        return NodeOutput(
            trace_id=trace_id,
            data=json.dumps(body),
            response=body,
            status="failure",
            error_code=code,
            error_message=message,
            violations=[violation],
        )

    def _allowed_modes(self) -> set[str]:
        return {"simulator", self.broker_name}

    async def commit_offsets(self) -> bool:
        """Explicit at-least-once offset commit hook (call after downstream handoff)."""
        cb = getattr(self, "_pending_commit", None)
        if cb is None:
            return False
        res = cb()
        if asyncio.iscoroutine(res):
            await res
        self._pending_commit = None
        return True

    async def _poll_stream(
        self,
        *,
        customer_id: str,
        topic: str,
        scoped_group_id: str,
        max_batch_size: int,
        poll_window_ms: int,
        config: Dict[str, Any],
    ) -> Tuple[List[Dict[str, Any]], int, int]:
        """Override in subclasses (e.g. `KafkaStreamListener`) for live broker polling."""
        raise NotImplementedError(f"{self.__class__.__name__} must implement _poll_stream()")

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        config = inp.config or {}
        mode = str(config.get("mode") or "simulator").strip().lower()
        allowed = self._allowed_modes()
        if mode not in allowed:
            return self._fail(
                inp.trace_id,
                400,
                f"Invalid mode {mode!r}; expected one of {sorted(allowed)}.",
                "invalid_stream_mode",
            )
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        config = inp.config or {}
        data = self._parse_input_data(inp)
        mode = str(config.get("mode") or "simulator").strip().lower()
        allowed = self._allowed_modes()
        if mode not in allowed:
            return self._fail(
                inp.trace_id,
                400,
                f"Invalid mode {mode!r}; expected one of {sorted(allowed)}.",
                "invalid_stream_mode",
            )

        customer_id = self._resolve_customer_id(inp, config)
        if not customer_id:
            return self._fail(
                inp.trace_id,
                400,
                "Missing tenant customer_id in execution context.",
                "missing_tenant_id",
            )

        topic = str(config.get("topic") or "ops.telemetry.events").strip()
        scoped_gid = tenant_scoped_group_id(customer_id, str(config.get("group_id") or "default-stream"))
        max_batch_size = max(1, int(config.get("max_batch_size") or 200))
        poll_window_ms = max(50, int(config.get("poll_window_ms") or 1000))
        required_fields = parse_csv(config.get("required_fields", "service,message"))
        batch_id = f"batch-{uuid.uuid4().hex[:12]}"
        received_at = now_iso()

        partition = 0
        offset = 0

        if mode == "simulator":
            inline_events = data.get("events")
            sim_path = str(data.get("simulator_file_path") or config.get("simulator_file_path") or "").strip()
            if isinstance(inline_events, list):
                raw_items = inline_events[:max_batch_size]
            elif sim_path:
                try:
                    raw_items = read_jsonl_file(sim_path, max_batch_size)
                except FileNotFoundError as exc:
                    return self._fail(inp.trace_id, 404, str(exc), "simulator_file_not_found")
            else:
                raw_items = []
            offset = len(raw_items)
        else:
            try:
                raw_items, partition, offset = await self._poll_stream(
                    customer_id=customer_id,
                    topic=topic,
                    scoped_group_id=scoped_gid,
                    max_batch_size=max_batch_size,
                    poll_window_ms=poll_window_ms,
                    config=config,
                )
            except PermissionError as exc:
                return self._fail(inp.trace_id, 403, str(exc), "topic_not_allowed")
            except ValueError as exc:
                return self._fail(inp.trace_id, 400, str(exc), "invalid_stream_config")
            except ConnectionError as exc:
                return self._fail(
                    inp.trace_id,
                    503,
                    str(exc),
                    "BROKER_UNAVAILABLE",
                    {"error_code": "BROKER_UNAVAILABLE", "broker": self.broker_name, "topic": topic, "group_id": scoped_gid},
                )
            except RuntimeError as exc:
                return self._fail(
                    inp.trace_id,
                    500,
                    str(exc),
                    "stream_dependency_missing",
                    {"error_code": "STREAM_DEPENDENCY_MISSING", "broker": self.broker_name, "topic": topic},
                )

        valid_events, dead_letter = validate_and_partition_events(raw_items, required_fields, topic)
        source_system = str(config.get("source_system") or f"{self.broker_name}:{topic}").strip()
        environment = str(config.get("environment") or "prod").strip().lower()

        result = {
            "schema_version": "1.0",
            "broker": self.broker_name,
            "source_system": source_system,
            "environment": environment,
            "source": mode,
            "topic": topic,
            "group_id": scoped_gid,
            "partition": partition,
            "offset": offset,
            "batch_id": batch_id,
            "events": valid_events,
            "dead_letter": dead_letter,
            "event_count": len(valid_events),
            "dead_letter_count": len(dead_letter),
            "received_at": received_at,
        }
        return NodeOutput(
            trace_id=inp.trace_id,
            status="success",
            data=json.dumps(result),
            response=result,
        )
