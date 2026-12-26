"""
Standalone unit tests for `stream_consumer_trigger` (#66 / EPIC-SHOWCASE-001).
"""

from __future__ import annotations

import json
import types
from collections import namedtuple
from pathlib import Path
from typing import Any, Dict

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.stream_consumer_trigger.stream_consumer_trigger import (
    StreamConsumerTrigger,
    tenant_scoped_group_id,
)


def _inp(
    data: Dict[str, Any],
    config: Dict[str, Any],
    customer_id: str = "tenant-a",
) -> NodeInput:
    return NodeInput(
        trace_id="trace-66",
        data=json.dumps(data),
        config=config,
        context={"customer_id": customer_id} if customer_id else {},
        metadata={"customer_id": customer_id} if customer_id else {},
    )


def _body(out) -> Dict[str, Any]:
    return out.response if isinstance(out.response, dict) else json.loads(out.data)


@pytest.mark.asyncio
async def test_simulator_inline_and_dead_letter_partitioning():
    trigger = StreamConsumerTrigger()
    out = await trigger.execute(
        _inp(
            data={
                "events": [
                    {"service": "api", "message": "ok"},
                    "{bad-json",
                    {"service": "api"},  # missing message
                    {"service": "db", "message": "pool exhausted"},
                ]
            },
            config={"mode": "simulator", "group_id": "alerts", "required_fields": "service,message"},
        )
    )
    assert out.status == "success"
    b = _body(out)
    assert b["schema_version"] == "1.0"
    assert b["source"] == "simulator"
    assert b["group_id"] == "tenant_tenant-a_alerts"
    assert b["event_count"] == 2
    assert b["dead_letter_count"] == 2
    assert any("invalid_json" in d["error"] for d in b["dead_letter"])
    assert any("missing_required_fields" in d["error"] for d in b["dead_letter"])


@pytest.mark.asyncio
async def test_simulator_reads_jsonl_file(tmp_path: Path):
    fixture = tmp_path / "events.jsonl"
    fixture.write_text(
        '\n'.join([
            json.dumps({"service": "web", "message": "up"}),
            "",
            json.dumps({"service": "web", "message": "timeout"}),
        ]) + "\n",
        encoding="utf-8",
    )
    trigger = StreamConsumerTrigger()
    out = await trigger.execute(
        _inp(data={}, config={"mode": "simulator", "simulator_file_path": str(fixture)})
    )
    assert out.status == "success"
    b = _body(out)
    assert b["event_count"] == 2
    assert b["dead_letter_count"] == 0


@pytest.mark.asyncio
async def test_missing_tenant_and_invalid_mode_fail_cleanly():
    trigger = StreamConsumerTrigger()
    bad_mode = await trigger.execute(_inp(data={}, config={"mode": "rabbitmq"}))
    assert bad_mode.status == "failure"
    assert bad_mode.error_code == 400

    no_tenant = await trigger.execute(_inp(data={}, config={"mode": "simulator"}, customer_id=""))
    assert no_tenant.status == "failure"
    assert no_tenant.error_code == 400
    assert "missing_tenant_id" in no_tenant.violations


@pytest.mark.asyncio
async def test_kafka_allowlist_retry_explicit_commit_and_unavailable():
    state = {"attempts": 0, "committed": False, "stopped": False}
    TP = namedtuple("TP", ["partition"])

    class _FakeConsumer:
        def __init__(self, topic, **kwargs):
            self.topic = topic
            self.kwargs = kwargs

        async def start(self):
            state["attempts"] += 1
            if state["attempts"] < 2:
                raise ConnectionError("transient error")

        async def getmany(self, timeout_ms=1000, max_records=10):
            rec = types.SimpleNamespace(
                partition=0,
                offset=9,
                value=b'{"service":"checkout","message":"timeout"}',
            )
            return {TP(partition=0): [rec]}

        async def commit(self):
            state["committed"] = True

        async def stop(self):
            state["stopped"] = True

    trigger = StreamConsumerTrigger()
    assert tenant_scoped_group_id("acme", "ops") == "tenant_acme_ops"

    denied = await trigger.execute(
        _inp(
            data={},
            config={
                "mode": "kafka",
                "topic": "other.events",
                "allowed_topics": "acme.events",
                "bootstrap_servers": "localhost:9092",
                "_consumer_factory": _FakeConsumer,
            },
            customer_id="acme",
        )
    )
    assert denied.status == "failure"
    assert denied.error_code == 403

    ok = await trigger.execute(
        _inp(
            data={},
            config={
                "mode": "kafka",
                "topic": "acme.events",
                "allowed_topics": "acme.events",
                "bootstrap_servers": "localhost:9092",
                "max_retries": 2,
                "initial_retry_delay_seconds": 0.01,
                "_consumer_factory": _FakeConsumer,
            },
            customer_id="acme",
        )
    )
    assert ok.status == "success"
    assert state["attempts"] == 2
    assert state["committed"] is False
    assert _body(ok)["offset"] == 9
    assert await trigger.commit_offsets() is True
    assert state["committed"] is True
    assert state["stopped"] is True

    class _DownConsumer(_FakeConsumer):
        async def start(self):
            raise ConnectionError("down")

    down = await trigger.execute(
        _inp(
            data={},
            config={
                "mode": "kafka",
                "topic": "acme.events",
                "bootstrap_servers": "localhost:9092",
                "max_retries": 1,
                "initial_retry_delay_seconds": 0.01,
                "_consumer_factory": _DownConsumer,
            },
            customer_id="acme",
        )
    )
    assert down.status == "failure"
    assert down.error_code == 503
    assert _body(down)["error_code"] == "BROKER_UNAVAILABLE"
