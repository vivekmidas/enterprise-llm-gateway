"""
End-to-end tests for #57 ITSM Stream-to-Incident AIOps Pipeline:
  stream_consumer_trigger -> stream_gate -> Investigator Agent handover
  -> approval_gate (HITL pause) -> Notification (dry_run).
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.approval_gate.approval_gate_node import ApprovalGateNode
from app.nodes.built_in.streams.base_stream_listener import tenant_scoped_group_id
from app.nodes.built_in.streams.kafka_stream_listener.kafka_stream_listener import (
    KafkaStreamListener,
)
from app.nodes.built_in.stream_gate.stream_gate_node import (
    _LOCAL_TTL_STORE,
    StreamGateNode,
)

REPO_BACKEND = Path(__file__).resolve().parents[1]
SEED_EVENTS_PATH = REPO_BACKEND / "data" / "showcase" / "itsm" / "stream_events.jsonl"
RUNBOOKS_DIR = REPO_BACKEND / "data" / "showcase" / "itsm" / "ops_runbooks"


@pytest.fixture(autouse=True)
def _clear_local_ttl_store():
    _LOCAL_TTL_STORE.clear()
    yield
    _LOCAL_TTL_STORE.clear()


def _make_input(
    data: Dict[str, Any],
    config: Dict[str, Any],
    customer_id: str = "tenant-a",
    workflow_id: str = "wf-itsm-57",
    trace_id: str = "trace-57-001",
) -> NodeInput:
    return NodeInput(
        trace_id=trace_id,
        data=json.dumps(data),
        config=config,
        context={"customer_id": customer_id, "workflow_id": workflow_id},
        metadata={"customer_id": customer_id, "workflow_id": workflow_id},
    )


def _payload(out) -> Dict[str, Any]:
    return out.response if isinstance(out.response, dict) else json.loads(out.data)


def _match_runbook_citations(incident: Dict[str, Any]) -> List[Dict[str, str]]:
    """Lightweight deterministic runbook matcher standing in for Qdrant RAG in CI."""
    error_code = str(incident.get("error_code") or "")
    citations: List[Dict[str, str]] = []
    for path in sorted(RUNBOOKS_DIR.glob("*.md")):
        content = path.read_text(encoding="utf-8")
        if error_code and error_code in content:
            citations.append({"source": path.name, "excerpt": content.splitlines()[0]})
    return citations


@pytest.mark.asyncio
async def test_stream_consumer_simulator_reads_seed_and_routes_dead_letters():
    trigger = KafkaStreamListener()
    out = await trigger.execute(
        _make_input(
            data={},
            config={
                "mode": "simulator",
                "topic": "ops.telemetry.events",
                "group_id": "itsm-triage",
                "simulator_file_path": str(SEED_EVENTS_PATH),
                "max_batch_size": 200,
                "required_fields": "service,message",
            },
            customer_id="tenant-a",
        )
    )
    assert out.status == "success"
    body = _payload(out)
    assert body["schema_version"] == "1.0"
    assert body["source"] == "simulator"
    assert body["group_id"] == "tenant_tenant-a_itsm-triage"
    assert body["event_count"] == 138
    assert body["dead_letter_count"] == 2
    assert any("invalid_json" in d["error"] for d in body["dead_letter"])
    assert any("missing_required_fields" in d["error"] for d in body["dead_letter"])


@pytest.mark.asyncio
async def test_stream_gate_collapses_alert_storm_and_isolates_tenants():
    trigger = KafkaStreamListener()
    gate = StreamGateNode()

    batch = await trigger.execute(
        _make_input(
            data={},
            config={"mode": "simulator", "simulator_file_path": str(SEED_EVENTS_PATH)},
            customer_id="tenant-a",
        )
    )
    gate_cfg = {
        "group_by_fields": "service,error_code",
        "drop_rules_json": '[{"field": "level", "op": "in", "value": ["DEBUG", "INFO"]}]',
        "min_repeat_count": 3,
        "severity_bypass_values": "critical,sev1,fatal",
        "cooldown_ttl_seconds": 300,
        "max_incidents_per_batch": 10,
        "_ttl_store": _LOCAL_TTL_STORE,
    }

    events = _payload(batch)["events"]
    first = await gate.execute(_make_input(data={"events": events}, config=gate_cfg, customer_id="tenant-a"))
    assert first.status == "success"
    fbody = _payload(first)
    assert fbody["passed"] is True
    assert fbody["input_event_count"] == 138
    assert fbody["filtered_noise_count"] == 20
    assert fbody["below_threshold_count"] == 1
    assert fbody["incident_count"] == 2
    assert fbody["dedup_ratio"] > 0.98

    # Critical DB pool outage is prioritized ahead of payment timeout storm
    top = fbody["incidents"][0]
    second = fbody["incidents"][1]
    assert top["error_code"] == "DB_POOL_EXHAUSTED"
    assert top["count"] == 12
    assert top["severity"] == "critical"
    assert second["error_code"] == "PAYMENT_TIMEOUT"
    assert second["count"] == 105

    # Re-run for SAME tenant -> suppressed by cooldown TTL (0 LLM calls)
    replay = await gate.execute(_make_input(data={"events": events}, config=gate_cfg, customer_id="tenant-a"))
    rbody = _payload(replay)
    assert rbody["passed"] is False
    assert rbody["incident_count"] == 0
    assert rbody["cooldown_suppressed_count"] == 117

    # Re-run for DIFFERENT tenant -> strictly isolated, NOT suppressed
    other = await gate.execute(_make_input(data={"events": events}, config=gate_cfg, customer_id="tenant-b"))
    obody = _payload(other)
    assert obody["passed"] is True
    assert obody["incident_count"] == 2


@pytest.mark.asyncio
async def test_stream_gate_degrades_gracefully_on_redis_failure():
    class _BrokenRedis:
        async def set(self, *args, **kwargs):
            raise ConnectionError("redis down")

    gate = StreamGateNode()
    events = [
        {"service": "checkout-api", "error_code": "DB_POOL_EXHAUSTED", "severity": "critical", "level": "FATAL", "message": "boom"}
    ]
    out = await gate.execute(
        _make_input(
            data={"events": events},
            config={"_redis_client": _BrokenRedis(), "cooldown_ttl_seconds": 60},
        )
    )
    assert out.status == "success"
    body = _payload(out)
    assert body["passed"] is True
    assert body["degraded_state"] is True
    assert body["incident_count"] == 1


@pytest.mark.asyncio
async def test_stream_consumer_kafka_contract_retries_allowlist_and_offset_commit():
    state = {"connect_attempts": 0, "committed": False, "stopped": False}

    class _FakeConsumer:
        def __init__(self, topic, **kwargs):
            self.topic = topic
            self.kwargs = kwargs

        async def start(self):
            state["connect_attempts"] += 1
            if state["connect_attempts"] < 2:
                raise ConnectionError("transient broker hiccup")

        async def getmany(self, timeout_ms=1000, max_records=10):
            from collections import namedtuple
            TP = namedtuple("TP", ["partition"])
            tp = TP(partition=1)
            rec = types.SimpleNamespace(
                partition=1,
                offset=42,
                value=b'{"service":"checkout-api","level":"FATAL","severity":"critical","error_code":"DB_POOL_EXHAUSTED","message":"pool full"}',
            )
            return {tp: [rec]}

        async def commit(self):
            state["committed"] = True

        async def stop(self):
            state["stopped"] = True

    trigger = KafkaStreamListener()
    assert tenant_scoped_group_id("acme", "sre") == "tenant_acme_sre"

    # Topic outside tenant allowlist rejected with 403
    denied = await trigger.execute(
        _make_input(
            data={},
            config={
                "mode": "kafka",
                "topic": "other-tenant.events",
                "allowed_topics": "acme.ops.events",
                "bootstrap_servers": "localhost:9092",
                "_consumer_factory": _FakeConsumer,
            },
            customer_id="acme",
        )
    )
    assert denied.status == "failure"
    assert denied.error_code == 403

    # Allowed topic retries once, returns batch, does NOT auto-commit
    ok = await trigger.execute(
        _make_input(
            data={},
            config={
                "mode": "kafka",
                "topic": "acme.ops.events",
                "allowed_topics": "acme.ops.events",
                "bootstrap_servers": "localhost:9092",
                "max_retries": 2,
                "initial_retry_delay_seconds": 0.01,
                "_consumer_factory": _FakeConsumer,
            },
            customer_id="acme",
        )
    )
    assert ok.status == "success"
    ok_body = _payload(ok)
    assert state["connect_attempts"] == 2
    assert state["committed"] is False
    assert ok_body["event_count"] == 1
    assert ok_body["offset"] == 42
    assert await trigger.commit_offsets() is True
    assert state["committed"] is True
    assert state["stopped"] is True

    # Permanently down broker surfaces BROKER_UNAVAILABLE
    class _DownConsumer(_FakeConsumer):
        async def start(self):
            raise ConnectionError("broker unreachable")

    down = await trigger.execute(
        _make_input(
            data={},
            config={
                "mode": "kafka",
                "topic": "acme.ops.events",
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
    assert _payload(down)["error_code"] == "BROKER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_end_to_end_pipeline_handover_to_agent_and_hitl_gate():
    """
    Full dry-run flow:
      stream_consumer_trigger -> stream_gate -> Investigator Agent (mocked handover)
      -> approval_gate (Sev-1 remediation pauses safely for human approval).
    """
    trigger = KafkaStreamListener()
    gate = StreamGateNode()
    approval = ApprovalGateNode()

    # 1. Ingest mocked stream batch
    stream_out = await trigger.execute(
        _make_input(
            data={},
            config={"mode": "simulator", "simulator_file_path": str(SEED_EVENTS_PATH)},
        )
    )
    assert stream_out.status == "success"

    # 2. Triage noise & collapse alert storms deterministically (before LLM)
    gate_out = await gate.execute(
        _make_input(
            data={"events": _payload(stream_out)["events"]},
            config={
                "group_by_fields": "service,error_code",
                "drop_rules_json": '[{"field": "level", "op": "in", "value": ["DEBUG", "INFO"]}]',
                "min_repeat_count": 3,
                "severity_bypass_values": "critical,sev1,fatal",
                "_ttl_store": _LOCAL_TTL_STORE,
            },
        )
    )
    gate_body = _payload(gate_out)
    assert gate_body["passed"] is True
    top_incident = gate_body["incidents"][0]

    # 3. Handover ONLY the collapsed critical incident to Investigator Agent + runbook lookup
    citations = _match_runbook_citations(top_incident)
    assert len(citations) == 1
    assert citations[0]["source"] == "db-connection-pool-exhaustion.md"

    agent_rca = {
        "severity": "sev1",
        "service": top_incident["service"],
        "error_code": top_incident["error_code"],
        "root_cause": "Connection pool exhausted on postgres-primary (50/50 active).",
        "recommended_action": "restart_checkout_api_and_raise_pool_max",
        "requires_remediation": True,
        "citations": citations,
    }

    # 4. High-severity remediation pauses safely at approval_gate
    hitl_out = await approval.execute(
        _make_input(
            data=agent_rca,
            config={
                "action_title": f"Remediate {agent_rca['error_code']} on {agent_rca['service']}",
                "approval_rules": [
                    {
                        "name": "Sev-1 requires SRE lead approval",
                        "condition": "severity == 'sev1'",
                        "action": "require_approval",
                        "approver_role": "sre_lead",
                        "sla_seconds": 1800,
                    }
                ],
            },
        )
    )
    assert hitl_out.status == "success"
    hitl_body = _payload(hitl_out)
    assert hitl_body.get("paused_hitl") is True or hitl_out.metadata.get("paused_hitl") is True
