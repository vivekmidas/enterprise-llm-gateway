"""
Kafka Stream Listener Node (`kafka_stream_listener`) — EPIC-SHOWCASE-001 / #66.

Extends `BaseStreamListenerNode`, owning strictly Kafka-specific logic:
- Topic allowlist enforcement (`PermissionError` -> HTTP 403)
- Required `bootstrap_servers` check (`ValueError` -> HTTP 400)
- Lazy `aiokafka` import so simulator/CI run with zero Kafka dependency
- Exponential backoff reconnect (`ConnectionError` -> 503 `BROKER_UNAVAILABLE`)
- Explicit at-least-once offset commit callback (`commit_offsets()`)
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple

import structlog

from app.nodes.built_in.streams.base_stream_listener import (
    BaseStreamListenerNode,
    parse_csv,
)

logger = structlog.get_logger(__name__)


class KafkaStreamListener(BaseStreamListenerNode):
    """Concrete Apache Kafka listener extending `BaseStreamListenerNode`."""

    broker_name: str = "kafka"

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
        allowed_topics = parse_csv(config.get("allowed_topics"))
        if allowed_topics and topic not in allowed_topics:
            raise PermissionError(f"Topic {topic!r} is not in tenant allowed_topics.")

        bootstrap_servers = str(config.get("bootstrap_servers") or "").strip()
        if not bootstrap_servers:
            raise ValueError("bootstrap_servers is required when mode='kafka'.")

        consumer_factory = config.get("_consumer_factory")
        if consumer_factory is None:
            try:
                from aiokafka import AIOKafkaConsumer  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "Kafka mode requires optional dependency 'aiokafka'. "
                    "Use mode='simulator' or install aiokafka."
                ) from exc
            consumer_factory = AIOKafkaConsumer

        max_retries = max(0, int(config.get("max_retries", 5)))
        delay = max(0.01, float(config.get("initial_retry_delay_seconds", 1.0)))
        max_delay = max(delay, float(config.get("max_retry_delay_seconds", 30.0)))

        last_exc: Exception | None = None
        consumer = None

        security_protocol = str(config.get("security_protocol") or "PLAINTEXT").strip().upper()
        consumer_kwargs: Dict[str, Any] = {
            "bootstrap_servers": bootstrap_servers,
            "group_id": scoped_group_id,
            "enable_auto_commit": False,
            "auto_offset_reset": "earliest",
        }
        if security_protocol and security_protocol != "PLAINTEXT":
            consumer_kwargs["security_protocol"] = security_protocol
            if security_protocol.startswith("SASL"):
                sasl_mechanism = str(config.get("sasl_mechanism") or "").strip().upper()
                sasl_username = str(config.get("sasl_username") or "")
                sasl_password = str(config.get("sasl_password") or "")
                if sasl_mechanism:
                    consumer_kwargs["sasl_mechanism"] = sasl_mechanism
                if sasl_username:
                    consumer_kwargs["sasl_plain_username"] = sasl_username
                if sasl_password:
                    consumer_kwargs["sasl_plain_password"] = sasl_password

        for attempt in range(max_retries + 1):
            try:
                consumer = consumer_factory(topic, **consumer_kwargs)
                await consumer.start()
                break
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "kafka_connect_retry",
                    customer_id=customer_id,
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
                await asyncio.sleep(min(delay, max_delay))
                delay = min(delay * 2.0, max_delay)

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
