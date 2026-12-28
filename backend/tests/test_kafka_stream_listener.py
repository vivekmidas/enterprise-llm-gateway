"""
Standalone unit + real DAG tests for `BaseStreamListenerNode` and
`kafka_stream_listener` (#66 / EPIC-SHOWCASE-001).
"""

from __future__ import annotations

import json
import types
import uuid
from collections import namedtuple
from pathlib import Path
from typing import Any, Dict

import pytest

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode
from app.nodes.built_in.streams.base_stream_listener import (
    BaseStreamListenerNode,
    tenant_scoped_group_id,
)
from app.nodes.built_in.streams.kafka_stream_listener.kafka_stream_listener import (
    KafkaStreamListener,
)
from app.nodes.registry import NodesRegistry
from app.workflows.executor import WorkflowExecutor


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
async def test_kafka_listener_extends_base_stream_listener():
    listener = KafkaStreamListener()
    assert isinstance(listener, BaseStreamListenerNode)
    assert listener.broker_name == "kafka"


@pytest.mark.asyncio
async def test_simulator_inline_and_dead_letter_partitioning():
    listener = KafkaStreamListener()
    out = await listener.execute(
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
    assert b["broker"] == "kafka"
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
        "\n".join([
            json.dumps({"service": "web", "message": "up"}),
            "",
            json.dumps({"service": "web", "message": "timeout"}),
        ]) + "\n",
        encoding="utf-8",
    )
    listener = KafkaStreamListener()
    out = await listener.execute(
        _inp(data={}, config={"mode": "simulator", "simulator_file_path": str(fixture)})
    )
    assert out.status == "success"
    b = _body(out)
    assert b["event_count"] == 2
    assert b["dead_letter_count"] == 0


@pytest.mark.asyncio
async def test_missing_tenant_and_invalid_mode_fail_cleanly():
    listener = KafkaStreamListener()
    bad_mode = await listener.execute(_inp(data={}, config={"mode": "rabbitmq"}))
    assert bad_mode.status == "failure"
    assert bad_mode.error_code == 400

    no_tenant = await listener.execute(_inp(data={}, config={"mode": "simulator"}, customer_id=""))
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

    listener = KafkaStreamListener()
    assert tenant_scoped_group_id("acme", "ops") == "tenant_acme_ops"

    denied = await listener.execute(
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

    ok = await listener.execute(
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
    assert await listener.commit_offsets() is True
    assert state["committed"] is True
    assert state["stopped"] is True

    class _DownConsumer(_FakeConsumer):
        async def start(self):
            raise ConnectionError("down")

    down = await listener.execute(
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

    # Optional SASL_SSL auth kwargs pass through cleanly when configured
    captured_kwargs: Dict[str, Any] = {}

    class _AuthCaptureConsumer(_FakeConsumer):
        def __init__(self, topic, **kwargs):
            super().__init__(topic, **kwargs)
            captured_kwargs.update(kwargs)

        async def start(self):
            return None

    auth_ok = await listener.execute(
        _inp(
            data={},
            config={
                "mode": "kafka",
                "topic": "acme.events",
                "bootstrap_servers": "pkc-demo.confluent.cloud:9092",
                "security_protocol": "SASL_SSL",
                "sasl_mechanism": "SCRAM-SHA-256",
                "sasl_username": "demo-key",
                "sasl_password": "demo-secret",
                "_consumer_factory": _AuthCaptureConsumer,
            },
            customer_id="acme",
        )
    )
    assert auth_ok.status == "success"
    assert captured_kwargs["security_protocol"] == "SASL_SSL"
    assert captured_kwargs["sasl_mechanism"] == "SCRAM-SHA-256"
    assert captured_kwargs["sasl_plain_username"] == "demo-key"
    assert captured_kwargs["sasl_plain_password"] == "demo-secret"
    assert "demo-secret" not in auth_ok.data
    await listener.commit_offsets()


@pytest.mark.asyncio
async def test_kafka_stream_listener_runs_inside_real_workflow_dag(tmp_path: Path):
    """Verify `kafka_stream_listener` executes end-to-end inside WorkflowExecutor DAG."""
    captured: Dict[str, Any] = {}

    class _CaptureNode(BaseNode):
        name: str = "dag_capture_kafka_66"

        async def init(self) -> None:
            pass

        async def validate_input(self, inp: NodeInput):
            return None

        async def execute(self, inp: NodeInput) -> NodeOutput:
            tag = str((inp.config or {}).get("tag") or "default")
            try:
                parsed = json.loads(inp.data) if isinstance(inp.data, str) and inp.data.strip() else {}
            except json.JSONDecodeError:
                parsed = {"raw": inp.data}
            captured[tag] = parsed
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps({"captured": tag, "event_count": parsed.get("event_count")}),
                response={"captured": tag, "event_count": parsed.get("event_count")},
                status="success",
            )

    listener = KafkaStreamListener()
    listener.name = "kafka_stream_listener"
    capture = _CaptureNode()
    await NodesRegistry.register(listener)
    await NodesRegistry.register(capture)

    fixture = tmp_path / "dag_stream.jsonl"
    fixture.write_text(
        "\n".join([
            json.dumps({"service": "checkout-api", "message": "db pool full"}),
            "{malformed-line",
            json.dumps({"service": "payment-service", "message": "timeout"}),
        ]) + "\n",
        encoding="utf-8",
    )

    workflow_config = {
        "id": f"wf-kafka-dag-{uuid.uuid4()}",
        "nodes_structure": [
            {
                "id": "trigger-1",
                "type": "custom",
                "name": "kafka_stream_listener",
                "config": {
                    "mode": "simulator",
                    "topic": "ops.telemetry.events",
                    "group_id": "dag-test",
                    "simulator_file_path": str(fixture),
                    "customer_id": "tenant-dag",
                },
            },
            {"id": "ok-branch", "type": "custom", "name": "dag_capture_kafka_66", "config": {"tag": "ok"}},
            {"id": "err-branch", "type": "custom", "name": "dag_capture_kafka_66", "config": {"tag": "err"}},
        ],
        "edges": [
            {"source": "trigger-1", "target": "ok-branch", "condition": "success"},
            {"source": "trigger-1", "target": "err-branch", "condition": "failure"},
        ],
    }

    dag_context = {
        "customer_id": "tenant-dag",
        "user_data": {"id": "user-dag-1", "customer_id": "tenant-dag", "status": True, "role": "system_admin"},
    }
    result = await WorkflowExecutor(workflow_config).execute_async(
        input_content=json.dumps({}),
        trace_id=f"trace-dag-{uuid.uuid4()}",
        context=dag_context,
    )

    executed_ids = [r["node_id"] for r in result.get("agents_executed", [])]
    assert "trigger-1" in executed_ids
    assert "ok-branch" in executed_ids
    assert "err-branch" not in executed_ids
    assert captured["ok"]["broker"] == "kafka"
    assert captured["ok"]["event_count"] == 2
    assert captured["ok"]["dead_letter_count"] == 1
    assert captured["ok"]["group_id"] == "tenant_tenant-dag_dag-test"
    assert captured["ok"]["schema_version"] == "1.0"

    # Negative path: disallowed Kafka topic routes to failure branch
    captured.clear()
    fail_wf = dict(workflow_config)
    fail_wf["id"] = f"wf-kafka-dag-fail-{uuid.uuid4()}"
    fail_wf["nodes_structure"] = [
        {
            "id": "trigger-1",
            "type": "custom",
            "name": "kafka_stream_listener",
            "config": {
                "mode": "kafka",
                "topic": "forbidden.topic",
                "allowed_topics": "tenant-dag.events",
                "bootstrap_servers": "localhost:9092",
                "customer_id": "tenant-dag",
            },
        },
        *workflow_config["nodes_structure"][1:],
    ]
    fail_result = await WorkflowExecutor(fail_wf).execute_async(
        input_content=json.dumps({}),
        trace_id=f"trace-dag-fail-{uuid.uuid4()}",
        context=dag_context,
    )
    fail_ids = [r["node_id"] for r in fail_result.get("agents_executed", [])]
    assert "trigger-1" in fail_ids
    assert "err-branch" in fail_ids
    assert "ok-branch" not in fail_ids


@pytest.mark.asyncio
async def test_workflow_service_propagates_customer_id_before_node_input_copy(tmp_path, monkeypatch):
    """Regression: NodeInput copies context dict; customer_id must be injected before construction."""
    from types import SimpleNamespace
    from app.nodes.registry import NodesRegistry
    from app.workflows import service as wf_service
    from app.workflows.executor import WorkflowExecutor

    fixture = tmp_path / "sched_events.jsonl"
    fixture.write_text(
        json.dumps({"service": "auth", "message": "ok", "level": "INFO"}) + "\n",
        encoding="utf-8",
    )

    captured_ctx = {}

    class _CaptureCtxNode(BaseNode):
        name = "dag_capture_ctx_sched"
        category = "custom"
        node_type = "custom"

        async def init(self):
            pass

        async def validate_input(self, inp: NodeInput):
            return None

        async def execute(self, inp: NodeInput) -> NodeOutput:
            captured_ctx.update(inp.context or {})
            payload = json.loads(inp.data) if isinstance(inp.data, str) else (inp.data or {})
            return NodeOutput(trace_id=inp.trace_id, data=json.dumps(payload), response=payload, status="success")

    listener = KafkaStreamListener()
    listener.name = "kafka_stream_listener"
    await NodesRegistry.register(listener)
    await NodesRegistry.register(_CaptureCtxNode())

    async def _fake_cache(_trace_id, _customer_id, _workflow_id):
        enabled = SimpleNamespace(is_enabled=True)
        return {
            "customer_nodes": {"kafka_stream_listener": enabled, "dag_capture_ctx_sched": enabled},
            "workflow_properties": {},
            "tenant_node_configs": {},
            "tenant_tools": {},
        }

    monkeypatch.setattr(wf_service, "get_or_populate_cache", _fake_cache)

    # Deliberately omit customer_id from node config AND execution context (mirrors scheduler_agent)
    wf_config = {
        "id": f"wf-sched-ctx-{uuid.uuid4()}",
        "name": "Scheduler-Context-Regression",
        "version": 1,
        "customer_id": "tenant-sched",
        "nodes_structure": [
            {
                "id": "trigger-1",
                "type": "custom",
                "name": "kafka_stream_listener",
                "config": {
                    "mode": "simulator",
                    "topic": "ops.telemetry.events",
                    "group_id": "sched-test",
                    "simulator_file_path": str(fixture),
                },
            },
            {"id": "capture", "type": "custom", "name": "dag_capture_ctx_sched", "config": {}},
        ],
        "edges": [{"source": "trigger-1", "target": "capture", "condition": "success"}],
    }

    result = await WorkflowExecutor(wf_config).execute_async(
        input_content=json.dumps({}),
        trace_id=f"trace-sched-ctx-{uuid.uuid4()}",
        context={
            "metadata": {"source": "scheduler_agent"},
            "user_data": {"id": "user-sched-1", "customer_id": "tenant-sched", "status": True, "role": "system_admin"},
        },
    )

    executed_ids = [r["node_id"] for r in result.get("agents_executed", [])]
    assert "trigger-1" in executed_ids
    assert "capture" in executed_ids
    assert captured_ctx.get("customer_id") == "tenant-sched"
    assert captured_ctx.get("workflow_id") == wf_config["id"]
    assert captured_ctx.get("node_id") == "capture"

