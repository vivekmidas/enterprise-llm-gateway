"""
Stream Consumer Trigger Node (#57 / EPIC-SHOWCASE-001).

Supports two source modes using the same output envelope:
- `simulator` (default): stdlib-only JSONL file or inline event batch reader so
  demos and CI run end-to-end with zero Kafka infrastructure.
- `kafka`: lazy-imports `aiokafka`, enforces tenant-prefixed consumer groups and
  topic allowlists, retries broker connections with exponential backoff, routes
  malformed payloads to `dead_letter[]`, and commits offsets only after caller
  handoff (`commit_offsets()`).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import TriggerNode

logger = structlog.get_logger(__name__)

VALID_MODES = {"simulator", "kafka"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_csv(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not raw:
        return []
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def _resolve_customer_id(inp: NodeInput, config: Dict[str, Any]) -> str:
    """Resolve non-empty tenant ID strictly from execution context/metadata."""
    ctx = inp.context or {}
    meta = inp.metadata or {}
    cid = (
        ctx.get("customer_id")
        or ctx.get("tenant_id")
        or meta.get("customer_id")
        or config.get("customer_id")
        or ""
    )
    return str(cid).strip()


def tenant_scoped_group_id(customer_id: str, group_id: str) -> str:
    """Always scope Kafka consumer groups per tenant to prevent offset hijacking."""
    clean_gid = (group_id or "default").strip()
    if clean_gid.startswith(f"tenant_{customer_id}_"):
        return clean_gid
    return f"tenant_{customer_id}_{clean_gid}"


def _validate_and_partition_events(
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

        # Unwrap Kafka-style record tuple/dict envelopes if supplied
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


def _read_jsonl_file(path_str: str, max_batch_size: int) -> List[Any]:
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


class StreamConsumerTrigger(TriggerNode):
    """Trigger node consuming telemetry/event batches from Kafka or a local simulator."""

    async def init(self) -> None:
        await super().init()
        self._pending_commit: Optional[Callable[[], Any]] = None

    async def commit_offsets(self) -> bool:
        """
        Explicit at-least-once offset commit hook.
        Callers invoke this ONLY after downstream `stream_gate` / DLQ handoff succeeds.
        """
        cb = getattr(self, "_pending_commit", None)
        if cb is None:
            return False
        result = cb()
        if asyncio.iscoroutine(result):
            await result
        self._pending_commit = None
        return True

    async def _poll_kafka_with_backoff(
        self,
        bootstrap_servers: str,
        topic: str,
        scoped_group_id: str,
        max_batch_size: int,
        poll_window_ms: int,
        max_retries: int,
        initial_delay: float,
        max_delay: float,
        consumer_factory: Optional[Callable[..., Any]] = None,
    ) -> Tuple[List[Dict[str, Any]], int, int]:
        """
        Lazy-import `aiokafka` (unless a test injects `consumer_factory`),
        connect with exponential backoff, poll one batch, and hold off
        committing offsets until caller calls `commit_offsets()`.
        """
        if consumer_factory is None:
            try:
                from aiokafka import AIOKafkaConsumer  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "Kafka mode requires optional dependency 'aiokafka'. "
                    "Use mode='simulator' or install aiokafka."
                ) from exc
            consumer_factory = AIOKafkaConsumer

        delay = max(0.01, float(initial_delay))
        last_exc: Optional[Exception] = None
        consumer = None

        for attempt in range(max_retries + 1):
            try:
                consumer = consumer_factory(
                    topic,
                    bootstrap_servers=bootstrap_servers,
                    group_id=scoped_group_id,
                    enable_auto_commit=False,
                    auto_offset_reset="earliest",
                )
                await consumer.start()
                break
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "kafka_connect_retry",
                    topic=topic,
                    group_id=scoped_group_id,
                    attempt=attempt + 1,
                    max_retries=max_retries,
                    error=str(exc),
                )
                if attempt >= max_retries:
                    raise ConnectionError(
                        f"BROKER_UNAVAILABLE: failed to connect to Kafka after {max_retries + 1} attempts: {last_exc}"
                    ) from last_exc
                await asyncio.sleep(min(delay, float(max_delay)))
                delay = min(delay * 2.0, float(max_delay))

        assert consumer is not None
        raw_records: List[Dict[str, Any]] = []
        last_partition = 0
        last_offset = 0

        try:
            batches = await consumer.getmany(timeout_ms=poll_window_ms, max_records=max_batch_size)
            for tp, records in (batches or {}).items():
                for rec in records:
                    last_partition = getattr(tp, "partition", getattr(rec, "partition", 0))
                    last_offset = getattr(rec, "offset", 0)
                    raw_records.append({
                        "raw_payload": getattr(rec, "value", None),
                        "partition": last_partition,
                        "offset": last_offset,
                    })

            # Hold consumer commit callback until caller explicitly commits
            async def _commit_and_stop() -> None:
                try:
                    await consumer.commit()
                finally:
                    await consumer.stop()

            self._pending_commit = _commit_and_stop
        except Exception:
            try:
                await consumer.stop()
            except Exception:
                pass
            raise

        return raw_records, last_partition, last_offset

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        config = inp.config or {}
        mode = str(config.get("mode") or "simulator").strip().lower()
        if mode not in VALID_MODES:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps({}),
                response={},
                status="failure",
                error_code=400,
                error_message=f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}.",
                violations=["invalid_stream_mode"],
            )
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        config = inp.config or {}
        try:
            data = json.loads(inp.data) if isinstance(inp.data, str) and inp.data.strip() else (inp.data if isinstance(inp.data, dict) else {})
        except json.JSONDecodeError:
            data = {}
        if not isinstance(data, dict):
            data = {}

        def _fail(code: int, message: str, violation: str, payload: Optional[Dict[str, Any]] = None) -> NodeOutput:
            body = payload or {}
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps(body),
                response=body,
                status="failure",
                error_code=code,
                error_message=message,
                violations=[violation],
            )

        mode = str(config.get("mode") or "simulator").strip().lower()
        if mode not in VALID_MODES:
            return _fail(400, f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}.", "invalid_stream_mode")

        customer_id = _resolve_customer_id(inp, config)
        if not customer_id:
            return _fail(400, "Missing tenant customer_id in execution context.", "missing_tenant_id")

        topic = str(config.get("topic") or "ops.telemetry.events").strip()
        group_id = tenant_scoped_group_id(customer_id, str(config.get("group_id") or "itsm-triage"))
        max_batch_size = max(1, int(config.get("max_batch_size") or 200))
        poll_window_ms = max(50, int(config.get("poll_window_ms") or 1000))
        required_fields = _parse_csv(config.get("required_fields", "service,message"))
        batch_id = f"batch-{uuid.uuid4().hex[:12]}"
        received_at = _now_iso()

        partition = 0
        offset = 0

        if mode == "simulator":
            inline_events = data.get("events")
            sim_path = str(data.get("simulator_file_path") or config.get("simulator_file_path") or "").strip()
            if isinstance(inline_events, list):
                raw_items = inline_events[:max_batch_size]
            elif sim_path:
                try:
                    raw_items = _read_jsonl_file(sim_path, max_batch_size)
                except FileNotFoundError as exc:
                    return _fail(404, str(exc), "simulator_file_not_found")
            else:
                raw_items = []
            offset = len(raw_items)
        else:
            allowed_topics = _parse_csv(config.get("allowed_topics"))
            if allowed_topics and topic not in allowed_topics:
                return _fail(403, f"Topic {topic!r} is not in tenant allowed_topics.", "topic_not_allowed")
            bootstrap_servers = str(config.get("bootstrap_servers") or "").strip()
            if not bootstrap_servers:
                return _fail(400, "bootstrap_servers is required when mode='kafka'.", "missing_bootstrap_servers")
            try:
                raw_items, partition, offset = await self._poll_kafka_with_backoff(
                    bootstrap_servers=bootstrap_servers,
                    topic=topic,
                    scoped_group_id=group_id,
                    max_batch_size=max_batch_size,
                    poll_window_ms=poll_window_ms,
                    max_retries=max(0, int(config.get("max_retries", 5))),
                    initial_delay=float(config.get("initial_retry_delay_seconds", 1.0)),
                    max_delay=float(config.get("max_retry_delay_seconds", 30.0)),
                    consumer_factory=config.get("_consumer_factory"),
                )
            except ConnectionError as exc:
                return _fail(503, str(exc), "BROKER_UNAVAILABLE", {"error_code": "BROKER_UNAVAILABLE", "topic": topic, "group_id": group_id})
            except RuntimeError as exc:
                return _fail(500, str(exc), "kafka_dependency_missing", {"error_code": "KAFKA_DEPENDENCY_MISSING", "topic": topic})

        valid_events, dead_letter = _validate_and_partition_events(raw_items, required_fields, topic)

        result = {
            "schema_version": "1.0",
            "source": mode,
            "topic": topic,
            "group_id": group_id,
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
