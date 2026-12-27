"""
Idempotent Seed Script: `Kafka-Test-Workflow` (#66 / EPIC-SHOWCASE-001)

Seeds:
  1. Sample JSONL fixture (`backend/data/kafka_test_events.jsonl`) with 5 messages
     (INFO, WARN, ERROR, CRITICAL + 1 malformed line for dead_letter[]).
  2. Ensures `kafka_stream_listener` exists in `NodeDB` and is entitled to the target tenant.
  3. Creates/updates `Kafka-Test-Workflow` in `WorkflowDB` with a 4-node DAG:
       kafka-trigger  (kafka_stream_listener, mode='simulator')
         ├─ success -> analyze-events (transformer_node)
         │                └─ success -> store-eventdb (generic_mysql_query_executor -> eventdb.kafka_events)
         │                                └─ success -> log-result (log_notification)
         └─ failure -> log-result (log_notification)

Note on MySQL `eventdb`:
  Update `store-eventdb` system properties (host/port/username/password) in the
  Studio UI or Tenant Node Config before running live inserts.

Recommended DDL for `eventdb.kafka_events`:
  CREATE DATABASE IF NOT EXISTS eventdb;
  CREATE TABLE IF NOT EXISTS eventdb.kafka_events (
      id BIGINT AUTO_INCREMENT PRIMARY KEY,
      customer_id VARCHAR(64) NOT NULL,
      broker VARCHAR(32) NOT NULL,
      source_system VARCHAR(128) NOT NULL,
      source_mode VARCHAR(32) NOT NULL,
      environment VARCHAR(32) NOT NULL DEFAULT 'prod',
      batch_id VARCHAR(64) NOT NULL,
      topic VARCHAR(255) NOT NULL,
      group_id VARCHAR(255) NOT NULL,
      event_count INT NOT NULL DEFAULT 0,
      dead_letter_count INT NOT NULL DEFAULT 0,
      payload_json JSON NOT NULL,
      received_at VARCHAR(64) NOT NULL,
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      INDEX idx_customer_source_received (customer_id, broker, source_system, received_at)
  );

Usage:
  cd backend
  .venv/bin/python scripts/seed_kafka_test_workflow.py [--tenant-id <uuid>]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.db_models import CustomerDB, CustomerNodeDB, NodeDB, UserDB, WorkflowDB  # noqa: E402

WORKFLOW_NAME = "Kafka-Test-Workflow"
FIXTURE_PATH = BACKEND_ROOT / "data" / "kafka_test_events.jsonl"
KAFKA_MANIFEST_PATH = (
    BACKEND_ROOT / "app" / "nodes" / "built_in" / "streams" / "kafka_stream_listener" / "manifest.json"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_sample_jsonl(path: Path = FIXTURE_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"event_id": "evt-001", "service": "api-gateway", "level": "INFO", "severity": "info", "message": "health check ok"}),
        json.dumps({"event_id": "evt-002", "service": "inventory-service", "level": "WARN", "severity": "warning", "message": "SKU-42 stock below reorder threshold"}),
        json.dumps({"event_id": "evt-003", "service": "payment-service", "level": "ERROR", "severity": "high", "error_code": "PAYMENT_TIMEOUT", "message": "upstream gateway timed out after 5000ms"}),
        json.dumps({"event_id": "evt-004", "service": "checkout-api", "level": "FATAL", "severity": "critical", "error_code": "DB_POOL_EXHAUSTED", "message": "connection pool exhausted (50/50 active)"}),
        "{malformed-json-for-dlq-test",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def build_workflow_structure(fixture_path: Path) -> Dict[str, Any]:
    nodes = [
        {
            "id": "kafka-trigger",
            "type": "custom",
            "name": "kafka_stream_listener",
            "label": "Kafka Stream Listener",
            "position": {"x": 80, "y": 220},
            "data": {
                "name": "kafka_stream_listener",
                "label": "Kafka Stream Listener",
                "node_type": "TRIGGER",
                "user_properties": {
                    "mode": "simulator",
                    "topic": "ops.telemetry.events",
                    "group_id": "kafka-test-wf",
                    "source_system": "ops-kafka-sim",
                    "environment": "sandbox",
                    "simulator_file_path": str(fixture_path),
                    "max_batch_size": 200,
                    "required_fields": "service,message",
                    "poll_window_ms": 1000,
                },
            },
        },
        {
            "id": "store-eventdb",
            "type": "custom",
            "name": "generic_mysql_query_executor",
            "label": "Store in MySQL (eventdb)",
            "position": {"x": 420, "y": 80},
            "data": {
                "name": "generic_mysql_query_executor",
                "label": "Store in MySQL (eventdb)",
                "node_type": "TOOL",
                "user_properties": {
                    "allow_node_testing": True,
                },
                "system_properties": {
                    "host": "localhost",
                    "port": 3306,
                    "database": "eventdb",
                },
                "input_mapping": {
                    "query_type": "insert",
                    "table_name": "kafka_events",
                    "values": {
                        "customer_id": "{{ context.customer_id }}",
                        "broker": "{{ kafka-trigger.broker }}",
                        "source_system": "{{ kafka-trigger.source_system }}",
                        "source_mode": "{{ kafka-trigger.source }}",
                        "environment": "{{ kafka-trigger.environment }}",
                        "batch_id": "{{ kafka-trigger.batch_id }}",
                        "topic": "{{ kafka-trigger.topic }}",
                        "group_id": "{{ kafka-trigger.group_id }}",
                        "event_count": "{{ kafka-trigger.event_count }}",
                        "dead_letter_count": "{{ kafka-trigger.dead_letter_count }}",
                        "payload_json": "{{ kafka-trigger.events }}",
                        "received_at": "{{ kafka-trigger.received_at }}",
                    },
                },
            },
        },
        {
            "id": "triage-events",
            "type": "custom",
            "name": "transformer_node",
            "label": "Triage & Classify (Critical vs Plain)",
            "position": {"x": 420, "y": 300},
            "data": {
                "name": "transformer_node",
                "label": "Triage & Classify (Critical vs Plain)",
                "node_type": "NODE",
                "user_properties": {
                    "description": "Classify incoming events into critical (ERROR/FATAL/critical) vs plain (INFO/WARN).",
                },
            },
        },
        {
            "id": "notify-critical",
            "type": "custom",
            "name": "email_notification",
            "label": "Email Alert (Critical Logs)",
            "position": {"x": 760, "y": 220},
            "data": {
                "name": "email_notification",
                "label": "Email Alert (Critical Logs)",
                "node_type": "TOOL",
                "user_properties": {
                    "dry_run": True,
                    "subject": "[CRITICAL] Kafka Alert on {{ kafka-trigger.topic }}",
                    "to": "oncall@example.com",
                },
            },
        },
        {
            "id": "log-plain",
            "type": "custom",
            "name": "log_notification",
            "label": "Log Notification (Plain / Errors)",
            "position": {"x": 760, "y": 400},
            "data": {
                "name": "log_notification",
                "label": "Log Notification (Plain / Errors)",
                "node_type": "TOOL",
                "user_properties": {
                    "dry_run": True,
                },
            },
        },
    ]
    edges = [
        # Parallel fan-out from Kafka trigger: persist raw batch AND triage simultaneously
        {"id": "e-kafka-db", "source": "kafka-trigger", "target": "store-eventdb", "condition": "success"},
        {"id": "e-kafka-triage", "source": "kafka-trigger", "target": "triage-events", "condition": "success"},
        # Triage routing: critical -> email, plain -> log notification
        {"id": "e-triage-critical", "source": "triage-events", "target": "notify-critical", "condition": "success"},
        {"id": "e-triage-plain", "source": "triage-events", "target": "log-plain", "condition": "success"},
        # Fail-safe trigger errors go to log notification
        {"id": "e-kafka-err-log", "source": "kafka-trigger", "target": "log-plain", "condition": "failure"},
    ]
    return {"nodes_structure": nodes, "edges": edges}


async def seed(tenant_id: Optional[str] = None) -> Dict[str, Any]:
    fixture = write_sample_jsonl()
    manifest = json.loads(KAFKA_MANIFEST_PATH.read_text(encoding="utf-8"))
    structure = build_workflow_structure(fixture)

    async with AsyncSessionLocal() as db:
        if tenant_id:
            cust = (await db.execute(select(CustomerDB).where(CustomerDB.id == tenant_id))).scalar_one_or_none()
        else:
            cust = (
                await db.execute(select(CustomerDB).where(CustomerDB.status == "active").order_by(CustomerDB.created_at.asc()))
            ).scalars().first()
        if not cust:
            raise RuntimeError("No active CustomerDB tenant found. Pass --tenant-id.")

        tid = str(cust.id)
        creator = (
            await db.execute(select(UserDB).where(UserDB.customer_id == tid).order_by(UserDB.created_at.asc()))
        ).scalars().first()
        uid = str(creator.id) if creator else None

        # Ensure kafka_stream_listener exists in NodeDB
        kafka_node = (
            await db.execute(select(NodeDB).where(NodeDB.name == "kafka_stream_listener"))
        ).scalar_one_or_none()
        if kafka_node is None:
            kafka_node = NodeDB(
                id=str(uuid.uuid4()),
                name=manifest["name"],
                label=manifest["label"],
                node_type=manifest["node_type"],
                description=manifest["description"],
                version=manifest["version"],
                category=manifest["category"],
                icon=manifest["icon"],
                color=manifest["color"],
                sub_label=manifest.get("sub_label"),
                file_name=manifest["file_name"],
                class_name=manifest["class_name"],
                user_properties=manifest["user_properties"],
                system_properties=manifest["system_properties"],
                input_contract=manifest["input_contract"],
                output_contract=manifest["output_contract"],
                is_active=True,
                is_built_in=True,
            )
            db.add(kafka_node)
            await db.flush()

        # Entitle required nodes to target tenant if present in NodeDB
        for node_name in (
            "kafka_stream_listener",
            "transformer_node",
            "generic_mysql_query_executor",
            "email_notification",
            "log_notification",
        ):
            n_row = (await db.execute(select(NodeDB).where(NodeDB.name == node_name))).scalar_one_or_none()
            if not n_row:
                continue
            ent = (
                await db.execute(
                    select(CustomerNodeDB).where(
                        CustomerNodeDB.customer_id == tid,
                        CustomerNodeDB.node_name == node_name,
                    )
                )
            ).scalar_one_or_none()
            if ent is None:
                db.add(
                    CustomerNodeDB(
                        id=str(uuid.uuid4()),
                        customer_id=tid,
                        node_name=node_name,
                        is_enabled=True,
                    )
                )

        # Upsert Kafka-Test-Workflow
        existing = (
            await db.execute(
                select(WorkflowDB).where(
                    WorkflowDB.customer_id == tid,
                    WorkflowDB.name == WORKFLOW_NAME,
                )
            )
        ).scalar_one_or_none()

        # Build full React Flow `definition` so Workflow Builder renders all nodes & edges
        manifest_map: Dict[str, Dict[str, Any]] = {}
        for mpath in (
            BACKEND_ROOT / "app" / "nodes" / "built_in" / "streams" / "kafka_stream_listener" / "manifest.json",
            BACKEND_ROOT / "app" / "nodes" / "built_in" / "databases" / "mysql" / "manifest.json",
            BACKEND_ROOT / "app" / "nodes" / "built_in" / "transformer_node" / "manifest.json",
            BACKEND_ROOT / "app" / "nodes" / "built_in" / "notifications" / "email_notification_node" / "manifest.json",
            BACKEND_ROOT / "app" / "nodes" / "built_in" / "notifications" / "log_notification_node" / "manifest.json",
        ):
            if mpath.exists():
                mdata = json.loads(mpath.read_text(encoding="utf-8"))
                manifest_map[mdata["name"]] = mdata

        def _schema_list(m: Dict[str, Any], user_vals: Dict[str, Any]) -> list[Dict[str, Any]]:
            out = []
            for p in m.get("user_properties") or []:
                item = dict(p)
                item["category"] = "user"
                if item.get("key") in user_vals:
                    item["value"] = user_vals[item["key"]]
                out.append(item)
            return out

        rf_nodes = []
        for n in structure["nodes_structure"]:
            nname = n["name"]
            m = manifest_map.get(nname, {})
            d = n.get("data") or {}
            uprops = dict(d.get("user_properties") or {})
            sprops = dict(d.get("system_properties") or {})
            schema = _schema_list(m, uprops)
            rf_nodes.append({
                "id": n["id"],
                "type": "custom",
                "name": nname,
                "position": n["position"],
                "measured": {"width": 220, "height": 165},
                "selected": False,
                "dragging": False,
                "next": [],
                "config": {},
                "data": {
                    "name": nname,
                    "label": n.get("label") or m.get("label") or nname,
                    "node_type": d.get("node_type") or m.get("node_type") or "NODE",
                    "description": m.get("description") or "",
                    "version": m.get("version") or "1.0.0",
                    "category": m.get("category") or "custom",
                    "category_id": m.get("category") or "custom",
                    "group": m.get("group") or "Custom",
                    "icon": m.get("icon") or "bot",
                    "subIcon": m.get("icon") or "bot",
                    "color": m.get("color") or "#5E0CEC",
                    "badge": m.get("badge") or "Node",
                    "sub_label": m.get("sub_label"),
                    "is_enabled": True,
                    "show_in_palette": True,
                    "user_properties": uprops,
                    "system_properties": sprops,
                    "properties": uprops,
                    "propertySchema": schema,
                    "property_schema": schema,
                    "input_contract": m.get("input_contract") or {},
                    "output_contract": m.get("output_contract") or {},
                    "input_mapping": d.get("input_mapping") or {},
                },
            })

        rf_edges = []
        for e in structure["edges"]:
            cond = e.get("condition") or "default"
            rf_edges.append({
                "id": e["id"],
                "source": e["source"],
                "target": e["target"],
                "sourceHandle": "source-right",
                "targetHandle": "target-left",
                "condition": cond,
                "EdgeText": cond,
                "data": {"condition": cond},
                "style": {"stroke": "#ef4444" if cond == "failure" else "#94a3b8", "strokeWidth": 2},
                "markerEnd": {"type": "arrowclosed", "color": "#ef4444" if cond == "failure" else "#3208a6b2", "width": 16, "height": 16},
            })

        definition = {
            "entry_point": "kafka-trigger",
            "nodes": rf_nodes,
            "edges": rf_edges,
        }

        nodes_json = json.dumps(rf_nodes)
        edges_json = json.dumps(rf_edges)

        if existing is None:
            existing = WorkflowDB(
                id=str(uuid.uuid4()),
                customer_id=tid,
                created_by=uid,
                name=WORKFLOW_NAME,
                description="Kafka Stream Listener -> Parallel MySQL (eventdb.kafka_events) + Triage (critical vs plain) -> Email / Log Notification",
                version=1,
                is_enabled=True,
                nodes_structure=nodes_json,
                edges=edges_json,
                definition=definition,
                created_at=_now_iso(),
                updated_at=_now_iso(),
            )
            db.add(existing)
            action = "created"
        else:
            existing.nodes_structure = nodes_json
            existing.edges = edges_json
            existing.definition = definition
            existing.is_enabled = True
            existing.updated_at = _now_iso()
            action = "updated"

        await db.commit()
        return {
            "action": action,
            "workflow_id": str(existing.id),
            "workflow_name": WORKFLOW_NAME,
            "customer_id": tid,
            "fixture_path": str(fixture),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed Kafka-Test-Workflow")
    parser.add_argument("--tenant-id", default=None, help="Target CustomerDB tenant ID")
    args = parser.parse_args()
    result = asyncio.run(seed(tenant_id=args.tenant_id))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
