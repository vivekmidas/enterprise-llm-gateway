"""
Generic Sample Workflow Loader & Smoke Runner (`load_workflows.py`).

Single reusable CLI replacing per-workflow seed/run Python scripts.
Reads declarative definitions from `backend/scripts/sample_workflows.json`:
- Auto-discovers built-in node `manifest.json` files (no hardcoded node imports).
- Hydrates full React Flow `definition` (`propertySchema`, handles, icons, colors, `config`).
- Creates starter JSONL/JSON fixture files only if missing (preserves tester edits).
- Supports dry-run smoke testing via `WorkflowExecutor` with non-zero exit on failure.

Usage:
  cd backend
  .venv/bin/python scripts/load_workflows.py --list
  .venv/bin/python scripts/load_workflows.py --load --name Kafka-Test-Workflow
  .venv/bin/python scripts/load_workflows.py --dry-run --name Kafka-Test-Workflow [--input-file ...]
  .venv/bin/python scripts/load_workflows.py --load --dry-run --all [--tenant-id <uuid>]
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.db_models import (  # noqa: E402
    AgentToolBindingDB,
    CustomerDB,
    CustomerNodeDB,
    NodeDB,
    TenantNodeConfigDB,
    TenantToolDB,
    UserDB,
    WorkflowDB,
)
from app.nodes.registry import NodesRegistry  # noqa: E402
from app.workflows.executor import WorkflowExecutor  # noqa: E402

CATALOG_PATH = Path(__file__).resolve().parent / "sample_agents_and_workflows.json"
BUILT_IN_NODES_DIR = BACKEND_ROOT / "app" / "nodes" / "built_in"
_ENV_RE = re.compile(r"^\$\{([A-Z0-9_]+)\}$")


def _resolve_env_placeholders(obj: Any) -> Any:
    """Resolve `${ENV_VAR}` placeholders strictly from environment (empty string if unset)."""
    if isinstance(obj, dict):
        return {k: _resolve_env_placeholders(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env_placeholders(x) for x in obj]
    if isinstance(obj, str):
        m = _ENV_RE.match(obj.strip())
        if m:
            return os.environ.get(m.group(1), "")
    return obj


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def discover_manifests() -> Dict[str, Dict[str, Any]]:
    """Index all built-in node manifests by `name` with their directory path."""
    found: Dict[str, Dict[str, Any]] = {}
    for mpath in sorted(BUILT_IN_NODES_DIR.rglob("manifest.json")):
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        name = data.get("name")
        if name:
            found[name] = {"manifest": data, "dir": mpath.parent}
    return found


def load_catalog(path: Path = CATALOG_PATH) -> Dict[str, List[Dict[str, Any]]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {
        "node_configs": list(raw.get("node_configs") or []),
        "tools": list(raw.get("tools") or []),
        "agents": list(raw.get("agents") or []),
        "workflows": list(raw.get("workflows") or []),
    }


def ensure_starter_fixture(wf_def: Dict[str, Any]) -> Optional[Path]:
    """Create starter input file only if missing (never overwrite tester edits)."""
    rel = wf_def.get("default_input_file")
    if not rel:
        return None
    fpath = Path(rel) if Path(rel).is_absolute() else (BACKEND_ROOT / rel)
    if fpath.exists():
        return fpath
    starter = wf_def.get("starter_events")
    if not starter:
        return fpath
    fpath.parent.mkdir(parents=True, exist_ok=True)
    if fpath.suffix.lower() == ".jsonl":
        lines = [item if isinstance(item, str) else json.dumps(item) for item in starter]
        fpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        fpath.write_text(json.dumps(starter, indent=2) + "\n", encoding="utf-8")
    return fpath


def _normalize_user_props(raw_props: Dict[str, Any], fixture_path: Optional[Path]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in (raw_props or {}).items():
        if k == "mapping_template" and isinstance(v, (dict, list)):
            out[k] = json.dumps(v)
        elif k == "simulator_file_path" and fixture_path is not None and not Path(str(v)).is_absolute():
            out[k] = str(fixture_path)
        else:
            out[k] = v
    return out


def _build_schema_list(manifest: Dict[str, Any], user_vals: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = manifest.get("user_properties")
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    for p in raw:
        item = dict(p)
        item["category"] = "user"
        if item.get("key") in user_vals:
            item["value"] = user_vals[item["key"]]
        out.append(item)
    return out


def build_reactflow_definition(
    wf_def: Dict[str, Any],
    manifests: Dict[str, Dict[str, Any]],
    fixture_path: Optional[Path],
) -> Dict[str, Any]:
    rf_nodes: List[Dict[str, Any]] = []
    for n in wf_def.get("nodes") or []:
        nname = n["name"]
        m = (manifests.get(nname) or {}).get("manifest") or {}
        uprops = _normalize_user_props(n.get("user_properties") or {}, fixture_path)
        sprops = dict(n.get("system_properties") or {})
        schema = _build_schema_list(m, uprops)
        rf_nodes.append({
            "id": n["id"],
            "type": "custom",
            "name": nname,
            "position": n.get("position") or {"x": 100, "y": 100},
            "measured": {"width": 220, "height": 165},
            "selected": False,
            "dragging": False,
            "next": [],
            "config": {**sprops, **uprops},
            "data": {
                "name": nname,
                "label": n.get("label") or m.get("label") or nname,
                "node_type": m.get("node_type") or "NODE",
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
            },
        })

    rf_edges: List[Dict[str, Any]] = []
    for e in wf_def.get("edges") or []:
        cond = e.get("condition") or "default"
        color = "#ef4444" if cond == "failure" else "#3208a6b2"
        rf_edges.append({
            "id": e.get("id") or f"e-{e['source']}-{e['target']}-{cond}",
            "source": e["source"],
            "target": e["target"],
            "sourceHandle": "source-right",
            "targetHandle": "target-left",
            "condition": cond,
            "EdgeText": cond,
            "data": {"condition": cond},
            "style": {"stroke": "#ef4444" if cond == "failure" else "#94a3b8", "strokeWidth": 2},
            "markerEnd": {"type": "arrowclosed", "color": color, "width": 16, "height": 16},
        })

    return {
        "entry_point": wf_def.get("entry_point") or (rf_nodes[0]["id"] if rf_nodes else ""),
        "nodes": rf_nodes,
        "edges": rf_edges,
    }


async def _resolve_tenant(db, tenant_id: Optional[str]) -> tuple[str, Optional[str]]:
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
    return tid, (str(creator.id) if creator else None)


async def load_workflow_to_db(
    wf_def: Dict[str, Any],
    manifests: Dict[str, Dict[str, Any]],
    tenant_id: Optional[str],
) -> Dict[str, Any]:
    fixture_path = ensure_starter_fixture(wf_def)
    definition = build_reactflow_definition(wf_def, manifests, fixture_path)
    wf_name = wf_def["name"]

    async with AsyncSessionLocal() as db:
        tid, uid = await _resolve_tenant(db, tenant_id)

        # Ensure required nodes exist in NodeDB and are entitled to the tenant
        for node_name in wf_def.get("entitled_nodes") or []:
            info = manifests.get(node_name)
            n_row = (await db.execute(select(NodeDB).where(NodeDB.name == node_name))).scalar_one_or_none()
            if n_row is None and info is not None:
                m = info["manifest"]
                n_row = NodeDB(
                    id=str(uuid.uuid4()),
                    name=m["name"],
                    label=m.get("label") or m["name"],
                    node_type=m.get("node_type") or "NODE",
                    description=m.get("description") or "",
                    version=m.get("version") or "1.0.0",
                    category=m.get("category") or "custom",
                    icon=m.get("icon") or "bot",
                    color=m.get("color") or "#5E0CEC",
                    sub_label=m.get("sub_label"),
                    file_name=m.get("file_name") or "",
                    class_name=m.get("class_name") or "",
                    user_properties=m.get("user_properties") or [],
                    system_properties=m.get("system_properties") or [],
                    input_contract=m.get("input_contract") or {},
                    output_contract=m.get("output_contract") or {},
                    is_active=True,
                    is_built_in=True,
                )
                db.add(n_row)
                await db.flush()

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

        existing = (
            await db.execute(
                select(WorkflowDB).where(WorkflowDB.customer_id == tid, WorkflowDB.name == wf_name)
            )
        ).scalar_one_or_none()

        nodes_json = json.dumps(definition["nodes"])
        edges_json = json.dumps(definition["edges"])

        if existing is None:
            existing = WorkflowDB(
                id=str(uuid.uuid4()),
                customer_id=tid,
                created_by=uid,
                name=wf_name,
                description=wf_def.get("description") or "",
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
            existing.description = wf_def.get("description") or existing.description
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
            "name": wf_name,
            "customer_id": tid,
            "nodes": len(definition["nodes"]),
            "edges": len(definition["edges"]),
            "fixture": str(fixture_path) if fixture_path else None,
        }


async def _register_node_from_manifest(node_name: str, manifests: Dict[str, Dict[str, Any]]) -> None:
    info = manifests.get(node_name)
    if not info:
        return
    m = info["manifest"]
    file_name = m.get("file_name")
    class_name = m.get("class_name")
    if not file_name or not class_name:
        return
    py_path = info["dir"] / file_name
    if not py_path.exists():
        return
    rel = py_path.relative_to(BACKEND_ROOT).with_suffix("")
    mod_name = ".".join(rel.parts)
    mod = importlib.import_module(mod_name)
    cls = getattr(mod, class_name)
    instance = cls()
    instance.name = node_name
    await NodesRegistry.register(instance)


def _load_input_payload(input_file: Optional[Path]) -> str:
    if not input_file or not input_file.exists():
        return json.dumps({})
    if input_file.suffix.lower() == ".jsonl":
        lines = [ln.strip() for ln in input_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return json.dumps({"events": lines})
    return input_file.read_text(encoding="utf-8")


async def dry_run_workflow(
    wf_def: Dict[str, Any],
    manifests: Dict[str, Dict[str, Any]],
    tenant_id: Optional[str],
    input_file_override: Optional[Path],
) -> Dict[str, Any]:
    for node_name in wf_def.get("entitled_nodes") or []:
        await _register_node_from_manifest(node_name, manifests)

    fixture_path = input_file_override or ensure_starter_fixture(wf_def)
    definition = build_reactflow_definition(wf_def, manifests, fixture_path)
    tid = tenant_id or "smoke-tenant"

    wf_config = {
        "id": f"smoke-{wf_def['name']}",
        "name": wf_def["name"],
        "nodes_structure": [
            {
                "id": n["id"],
                "type": n["type"],
                "name": n["data"]["name"],
                "config": {**n.get("config", {}), "customer_id": tid},
            }
            for n in definition["nodes"]
        ],
        "edges": [
            {"source": e["source"], "target": e["target"], "condition": e["condition"]}
            for e in definition["edges"]
        ],
    }

    trace_id = f"smoke-{uuid.uuid4().hex[:8]}"
    ctx = {
        "customer_id": tid,
        "user_data": {"id": "smoke-runner", "customer_id": tid, "status": True, "role": "system_admin"},
    }
    res = await WorkflowExecutor(wf_config).execute_async(
        input_content=_load_input_payload(fixture_path),
        trace_id=trace_id,
        context=ctx,
    )
    return {
        "name": wf_def["name"],
        "trace_id": trace_id,
        "status": res.get("status"),
        "violations": res.get("violations") or [],
        "steps": [
            {"node_id": s.get("node_id"), "status": s.get("status"), "error": s.get("error") or s.get("error_message")}
            for s in res.get("agents_executed", [])
        ],
    }


async def load_node_configs_to_db(configs: List[Dict[str, Any]], tenant_id: Optional[str]) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    if not configs:
        return results
    async with AsyncSessionLocal() as db:
        tid, uid = await _resolve_tenant(db, tenant_id)
        for cfg in configs:
            slug = cfg["slug"]
            existing = (
                await db.execute(
                    select(TenantNodeConfigDB).where(
                        TenantNodeConfigDB.customer_id == tid,
                        TenantNodeConfigDB.slug == slug,
                    )
                )
            ).scalar_one_or_none()
            sys_props = _resolve_env_placeholders(cfg.get("system_properties") or {})
            def_props = _resolve_env_placeholders(cfg.get("default_properties") or {})
            if existing is None:
                existing = TenantNodeConfigDB(
                    id=str(uuid.uuid4()),
                    customer_id=tid,
                    base_node_name=cfg["base_node_name"],
                    category_id=cfg.get("category_id") or "default",
                    slug=slug,
                    name=cfg.get("name") or slug,
                    description=cfg.get("description"),
                    resource_mode=cfg.get("resource_mode") or "BASE_ONLY",
                    system_properties=sys_props,
                    default_properties=def_props,
                    is_enabled=True,
                    created_by=uid,
                    created_at=_now_iso(),
                    updated_at=_now_iso(),
                )
                db.add(existing)
                action = "created"
            else:
                # Preserve existing secret values if env var placeholder resolved to empty string
                merged_sys = dict(existing.system_properties or {})
                for k, v in sys_props.items():
                    if v != "" or k not in merged_sys:
                        merged_sys[k] = v
                existing.system_properties = merged_sys
                existing.default_properties = def_props or existing.default_properties
                existing.name = cfg.get("name") or existing.name
                existing.updated_at = _now_iso()
                action = "updated"
            results.append({"action": action, "slug": slug, "id": str(existing.id)})
        await db.commit()
    return results


async def load_agents_to_db(agents: List[Dict[str, Any]], tenant_id: Optional[str]) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    if not agents:
        return results
    async with AsyncSessionLocal() as db:
        tid, uid = await _resolve_tenant(db, tenant_id)
        for ag in agents:
            name = ag["name"]
            existing = (
                await db.execute(
                    select(WorkflowDB).where(
                        WorkflowDB.customer_id == tid,
                        WorkflowDB.name == name,
                    )
                )
            ).scalar_one_or_none()
            if existing is None and ag.get("id"):
                existing = (
                    await db.execute(
                        select(WorkflowDB).where(
                            WorkflowDB.customer_id == tid,
                            WorkflowDB.id == ag["id"],
                        )
                    )
                ).scalar_one_or_none()

            agent_cfg = dict(ag.get("agent_config") or {})
            if existing is not None and isinstance(existing.definition, dict):
                prev_cfg = existing.definition.get("agent_config") or {}
                if not agent_cfg.get("model_profile_id") and prev_cfg.get("model_profile_id"):
                    agent_cfg["model_profile_id"] = prev_cfg["model_profile_id"]

            definition = {"mode": "standalone_agent", "agent_config": agent_cfg}
            if existing is None:
                existing = WorkflowDB(
                    id=ag.get("id") or str(uuid.uuid4()),
                    customer_id=tid,
                    created_by=uid,
                    name=name,
                    description=ag.get("description") or "",
                    category=ag.get("category"),
                    version=1,
                    is_enabled=True,
                    definition=definition,
                    created_at=_now_iso(),
                    updated_at=_now_iso(),
                )
                db.add(existing)
                await db.flush()
                action = "created"
            else:
                existing.name = name
                existing.description = ag.get("description") or existing.description
                existing.definition = definition
                existing.is_enabled = True
                existing.updated_at = _now_iso()
                action = "updated"

            # Optional tool bindings by slug
            for tool_slug in ag.get("bound_tool_slugs") or []:
                tool = (
                    await db.execute(
                        select(TenantToolDB).where(
                            TenantToolDB.customer_id == tid,
                            TenantToolDB.slug == tool_slug,
                        )
                    )
                ).scalar_one_or_none()
                if not tool:
                    continue
                b_exist = (
                    await db.execute(
                        select(AgentToolBindingDB).where(
                            AgentToolBindingDB.target_id == existing.id,
                            AgentToolBindingDB.tool_id == tool.id,
                        )
                    )
                ).scalar_one_or_none()
                if b_exist is None:
                    db.add(
                        AgentToolBindingDB(
                            id=str(uuid.uuid4()),
                            customer_id=tid,
                            target_id=existing.id,
                            tool_id=tool.id,
                            is_enabled=True,
                        )
                    )

            results.append({"action": action, "name": name, "id": str(existing.id)})
        await db.commit()
    return results


async def async_main(args: argparse.Namespace) -> int:
    catalog = load_catalog(args.catalog)
    if args.list:
        print("Node Configs:")
        for c in catalog["node_configs"]:
            print(f"  - {c['slug']} ({c['base_node_name']})")
        print("Agents:")
        for a in catalog["agents"]:
            print(f"  - {a['name']}: {a.get('description', '')}")
        print("Workflows:")
        for w in catalog["workflows"]:
            print(f"  - {w['name']}: {w.get('description', '')}")
        return 0

    if args.all:
        selected_wf = catalog["workflows"]
        selected_agents = catalog["agents"]
        selected_cfgs = catalog["node_configs"]
    elif args.name:
        selected_wf = [w for w in catalog["workflows"] if w["name"] == args.name]
        selected_agents = [a for a in catalog["agents"] if a["name"] == args.name]
        selected_cfgs = [c for c in catalog["node_configs"] if c["slug"] == args.name]
        if not (selected_wf or selected_agents or selected_cfgs):
            print(f"ERROR: {args.name!r} not found in {args.catalog}", file=sys.stderr)
            return 2
    else:
        print("Specify --list, --name <entry>, or --all.", file=sys.stderr)
        return 2

    manifests = discover_manifests()
    exit_code = 0

    if args.load:
        for info in await load_node_configs_to_db(selected_cfgs, args.tenant_id):
            print(f"[CONFIG:{info['action']}] {info['slug']} id={info['id']}")
        for info in await load_agents_to_db(selected_agents, args.tenant_id):
            print(f"[AGENT:{info['action']}] {info['name']} id={info['id']}")

    for wf_def in selected_wf:
        if args.load:
            info = await load_workflow_to_db(wf_def, manifests, args.tenant_id)
            print(f"[WORKFLOW:{info['action']}] {info['name']} id={info['workflow_id']} nodes={info['nodes']} edges={info['edges']}")
        if args.dry_run:
            report = await dry_run_workflow(wf_def, manifests, args.tenant_id, args.input_file)
            print(f"[DRY-RUN:{report['status']}] {report['name']} trace={report['trace_id']} violations={report['violations']}")
            for step in report["steps"]:
                err = f" | {step['error']}" if step.get("error") else ""
                print(f"    [{step['status']}] {step['node_id']}{err}")
            if report["status"] != "success":
                exit_code = 1

    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description="Load and/or dry-run sample workflows from sample_workflows.json")
    parser.add_argument("--catalog", type=Path, default=CATALOG_PATH)
    parser.add_argument("--list", action="store_true", help="List available sample workflows")
    parser.add_argument("--load", action="store_true", help="Upsert selected workflow(s) into DB")
    parser.add_argument("--dry-run", action="store_true", help="Run smoke execution via WorkflowExecutor")
    parser.add_argument("--name", default=None, help="Workflow name from sample_workflows.json")
    parser.add_argument("--all", action="store_true", help="Target all workflows in catalog")
    parser.add_argument("--tenant-id", default=None, help="Optional target CustomerDB tenant ID")
    parser.add_argument("--input-file", type=Path, default=None, help="Optional JSON/JSONL override input file")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(async_main(args)))


if __name__ == "__main__":
    main()
