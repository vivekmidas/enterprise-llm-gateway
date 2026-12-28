"""
Generic Recursive DB Loader & Live HTTP Smoke Tester (`load_workflows.py`).

Single reusable CLI with zero hardcoded workflow, node, or UI config data:
1. `--load <file_or_dir>`:
   - Accepts a single `.json` file or directory (recursively loads all `*.json`).
   - Top-level keys MUST be exact SQLAlchemy table names from `Base.metadata.tables`
     (plus optional metadata keys `schema_version` and `comment`).
   - Upserts rows in `Base.metadata.sorted_tables` FK order using primary key or
     unique constraints; preserves existing non-empty secrets when `${ENV_VAR}` is unset.
   - Never creates hidden tenants; if a row omits `customer_id`, uses `--tenant-id`
     or the sole active tenant (fails loudly if 0 or >1 active tenants exist).

2. `--test` / explicit smoke flags against `--base-url` (default `http://localhost:8000`):
   - Auth via `--api-key`, `--token`, or `--login-email` + `--login-password`.
   - Default `--test` runs safe read-only checks (health, `GET /api/mcp/details`,
     `POST /api/mcp` `tools/list` + `resources/list`, list agents, list workflows).
   - Explicit execution flags: `--call-tool`, `--run-workflow`, `--webhook-path`, `--run-agent`.
   - Missing workflow fails with exit 1 and:
     "workflow does not exist, load or create new workflow"

Usage:
  cd backend
  .venv/bin/python scripts/load_workflows.py --load path/to/seed.json [--tenant-id system-test]
  .venv/bin/python scripts/load_workflows.py --load path/to/seeds_dir/ --tenant-id system-test
  .venv/bin/python scripts/load_workflows.py --test --base-url http://localhost:8000 --api-key gw_live_...
  .venv/bin/python scripts/load_workflows.py --run-workflow "My Workflow" --payload '{"x":1}' --token <jwt>
  .venv/bin/python scripts/load_workflows.py --call-tool read_ticket --args '{"ticket_code":"TKT-1001"}' --api-key gw_live_...
  .venv/bin/python scripts/load_workflows.py --run-agent "My Agent" --message "hi" --token <jwt>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import UniqueConstraint, and_, select  # noqa: E402
from sqlalchemy.orm import DeclarativeBase  # noqa: E402

from app.core.database import AsyncSessionLocal, Base  # noqa: E402
import app.models.db_models  # noqa: F401, E402  # ensure all tables are registered on Base.metadata

MISSING_WORKFLOW_MSG = "workflow does not exist, load or create new workflow"
_META_KEYS = {"schema_version", "comment"}
_ENV_RE = re.compile(r"^\$\{([A-Z0-9_]+)\}$")


def _resolve_env(obj: Any, *, track_empty_keys: Optional[set[str]] = None, _key: Optional[str] = None) -> Any:
    """Resolve `${ENV_VAR}` placeholders strictly from os.environ (empty string if unset)."""
    if isinstance(obj, dict):
        return {k: _resolve_env(v, track_empty_keys=track_empty_keys, _key=k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env(x, track_empty_keys=track_empty_keys) for x in obj]
    if isinstance(obj, str):
        m = _ENV_RE.match(obj.strip())
        if m:
            val = os.environ.get(m.group(1), "")
            if val == "" and track_empty_keys is not None and _key:
                track_empty_keys.add(_key)
            return val
    return obj


def _merge_preserving_secrets(existing_val: Any, new_val: Any) -> Any:
    """For JSON/dict columns, keep existing non-empty secret values when new placeholder is empty."""
    if isinstance(existing_val, dict) and isinstance(new_val, dict):
        merged = dict(existing_val)
        for k, v in new_val.items():
            if v != "" or k not in merged:
                merged[k] = v
        return merged
    return new_val


def _discover_json_files(target: Path) -> List[Path]:
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {target}")
    if target.is_file():
        if target.suffix.lower() != ".json":
            raise ValueError(f"Expected a .json file or directory, got: {target}")
        return [target]
    files = sorted(p for p in target.rglob("*.json") if p.is_file())
    if not files:
        raise FileNotFoundError(f"No .json files found under: {target}")
    return files


def _build_table_model_map(base: type[DeclarativeBase]) -> Dict[str, Any]:
    """Map exact SQLAlchemy table name -> ORM model class."""
    mapping: Dict[str, Any] = {}
    for mapper in base.registry.mappers:
        cls = mapper.class_
        tbl = getattr(cls, "__table__", None)
        if tbl is not None:
            mapping[tbl.name] = cls
    return mapping


def _collect_table_rows(files: List[Path], valid_tables: set[str]) -> Dict[str, List[Dict[str, Any]]]:
    """Read all JSON files and validate top-level keys are exact SQLAlchemy table names."""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for fpath in files:
        raw = json.loads(fpath.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"{fpath}: top-level JSON must be an object mapping table names to row lists.")
        for key, value in raw.items():
            if key in _META_KEYS:
                continue
            if key not in valid_tables:
                raise ValueError(
                    f"{fpath}: unknown table key {key!r}. "
                    "Top-level keys must be exact SQLAlchemy table names."
                )
            if not isinstance(value, list):
                raise ValueError(f"{fpath}: value for table {key!r} must be a JSON array of row objects.")
            for idx, row in enumerate(value):
                if not isinstance(row, dict):
                    raise ValueError(f"{fpath}: {key}[{idx}] must be a JSON object.")
                buckets.setdefault(key, []).append(row)
    return buckets


async def _resolve_default_tenant_id(db, explicit_tenant_id: Optional[str]) -> Optional[str]:
    if explicit_tenant_id:
        return explicit_tenant_id.strip()
    customer_tbl = Base.metadata.tables.get("customers")
    if customer_tbl is None:
        return None
    stmt = select(customer_tbl.c.id)
    if "status" in customer_tbl.c:
        stmt = stmt.where(customer_tbl.c.status == "active")
    rows = (await db.execute(stmt)).scalars().all()
    if len(rows) == 1:
        return str(rows[0])
    return None  # Caller errors loudly only if a row actually omits customer_id


def _find_existing_filter(table, row: Dict[str, Any]):
    """Build SQLAlchemy WHERE clause to upsert by PK, else declared UniqueConstraint, else natural key."""
    pk_cols = [c.name for c in table.primary_key.columns]
    if pk_cols and all(c in row and row[c] is not None for c in pk_cols):
        return and_(*(table.c[c] == row[c] for c in pk_cols))

    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint):
            ucols = [c.name for c in constraint.columns]
            if ucols and all(c in row and row[c] is not None for c in ucols):
                return and_(*(table.c[c] == row[c] for c in ucols))

    for nat_cols in (
        ("customer_id", "slug"),
        ("customer_id", "name"),
        ("customer_id", "node_name"),
        ("slug",),
        ("name",),
    ):
        if all(c in table.c and c in row and row[c] is not None for c in nat_cols):
            return and_(*(table.c[c] == row[c] for c in nat_cols))
    return None


async def load_path_to_db(target: Path, tenant_id: Optional[str] = None) -> Dict[str, Tuple[int, int]]:
    """Load JSON file or recursive directory directly into SQLAlchemy tables in FK order."""
    files = _discover_json_files(target)
    model_map = _build_table_model_map(Base)
    buckets = _collect_table_rows(files, set(model_map.keys()))
    counts: Dict[str, Tuple[int, int]] = {}

    async with AsyncSessionLocal() as db:
        default_tid = await _resolve_default_tenant_id(db, tenant_id)
        # Keep track of active customer count for clear error message if tenant_id is missing.
        has_customers_in_batch = bool(buckets.get("customers"))

        for table in Base.metadata.sorted_tables:
            rows = buckets.get(table.name)
            if not rows:
                continue
            model_cls = model_map[table.name]
            valid_cols = {c.name for c in table.columns}
            pk_cols = {c.name for c in table.primary_key.columns}
            created = 0
            updated = 0

            for raw_row in rows:
                unknown_cols = set(raw_row.keys()) - valid_cols
                if unknown_cols:
                    raise ValueError(
                        f"Table {table.name!r}: unknown column(s) {sorted(unknown_cols)}. "
                        f"Valid columns: {sorted(valid_cols)}"
                    )

                empty_env_keys: set[str] = set()
                row = _resolve_env(raw_row, track_empty_keys=empty_env_keys)

                if "customer_id" in valid_cols and "customer_id" not in row and table.name != "customers":
                    if default_tid is None:
                        raise ValueError(
                            f"Table {table.name!r}: row omits 'customer_id' and cannot be inferred "
                            "(requires exactly 1 active tenant). Pass --tenant-id or include 'customer_id' "
                            "(use explicit null for global rows)."
                        )
                    row["customer_id"] = default_tid

                now_iso = datetime.now(timezone.utc).isoformat()
                for ts_col in ("created_at", "updated_at"):
                    if ts_col in valid_cols and not row.get(ts_col) and table.c[ts_col].type.python_type is str:
                        row[ts_col] = now_iso

                existing = None
                where_clause = _find_existing_filter(table, row)
                if where_clause is not None:
                    existing = (await db.execute(select(model_cls).where(where_clause))).scalars().first()

                if existing is None:
                    obj = model_cls(**row)
                    db.add(obj)
                    created += 1
                else:
                    if "customer_id" in valid_cols and "customer_id" in row and table.name != "customers":
                        existing_cid = getattr(existing, "customer_id", None)
                        incoming_cid = row["customer_id"]
                        if existing_cid is not None and incoming_cid is not None and str(existing_cid) != str(incoming_cid):
                            raise ValueError(
                                f"Cross-tenant upsert refused on table {table.name!r}: "
                                f"existing row belongs to {existing_cid!r}, incoming row specifies {incoming_cid!r}."
                            )
                    for col_name, new_val in row.items():
                        if col_name in pk_cols:
                            continue
                        cur_val = getattr(existing, col_name, None)
                        if col_name in empty_env_keys and cur_val not in (None, ""):
                            continue
                        if isinstance(cur_val, dict) and isinstance(new_val, dict):
                            new_val = _merge_preserving_secrets(cur_val, new_val)
                        setattr(existing, col_name, new_val)
                    updated += 1

            await db.flush()
            if table.name == "customers" and default_tid is None:
                default_tid = await _resolve_default_tenant_id(db, tenant_id)
            counts[table.name] = (created, updated)

        await db.commit()
    return counts


# ---------------------------------------------------------------------------
# Live HTTP Smoke Tests
# ---------------------------------------------------------------------------

def _body_status_ok(resp: httpx.Response) -> bool:
    """True only when HTTP is 2xx AND JSON status (if present) indicates non-failure."""
    if not resp.is_success:
        return False
    if not resp.headers.get("content-type", "").startswith("application/json"):
        return True
    try:
        body = resp.json()
    except Exception:
        return True
    status_val = str(body.get("status") or "").strip().lower()
    if status_val in {"failure", "failed", "error"}:
        return False
    return True


def _record(results: List[Dict[str, Any]], label: str, status: str, http_code: Optional[int], latency_ms: float, detail: str = "") -> None:
    results.append({"label": label, "status": status, "http": http_code, "ms": round(latency_ms, 1), "detail": detail})
    code_str = f"HTTP {http_code}" if http_code is not None else "—"
    suffix = f" | {detail}" if detail else ""
    print(f"[{status}] {label} ({code_str}, {latency_ms:.1f}ms){suffix}")


async def _resolve_auth_headers(client: httpx.AsyncClient, args: argparse.Namespace) -> Dict[str, str]:
    if args.token:
        return {"Authorization": f"Bearer {args.token.strip()}"}
    if args.api_key:
        return {"Authorization": f"Bearer {args.api_key.strip()}"}
    if args.login_email and args.login_password:
        res = await client.post(
            "/auth/login",
            json={"email": args.login_email, "password": args.login_password},
        )
        if not res.is_success:
            raise RuntimeError(f"Login failed: HTTP {res.status_code} {res.text[:200]}")
        token = res.json().get("token")
        if not token:
            raise RuntimeError("Login response did not include 'token'.")
        return {"Authorization": f"Bearer {token}"}
    return {}


async def run_http_tests(args: argparse.Namespace) -> int:
    results: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(base_url=args.base_url.rstrip("/"), timeout=30.0) as client:
        try:
            headers = await _resolve_auth_headers(client, args)
        except Exception as exc:
            _record(results, "auth/login", "FAIL", None, 0.0, str(exc))
            return 1

        if args.test:
            # 1. Health / root reachability
            t0 = time.perf_counter()
            try:
                r = await client.get("/health")
                if r.status_code == 404:
                    r = await client.get("/")
                ms = (time.perf_counter() - t0) * 1000
                _record(results, "health", "PASS" if r.is_success else "FAIL", r.status_code, ms)
            except httpx.HTTPError as exc:
                ms = (time.perf_counter() - t0) * 1000
                _record(results, "health", "FAIL", None, ms, f"{type(exc).__name__}: {exc}")
                print("\nSUMMARY: 0 passed, 1 failed, 0 skipped")
                return 1

            # 2. GET /api/mcp/details (SKIP gracefully if branch not mounted yet)
            t0 = time.perf_counter()
            r = await client.get("/api/mcp/details", headers=headers)
            ms = (time.perf_counter() - t0) * 1000
            if r.status_code == 404:
                _record(results, "GET /api/mcp/details", "SKIP", 404, ms, "endpoint not deployed on target server")
            elif r.is_success:
                body = r.json()
                _record(results, "GET /api/mcp/details", "PASS", r.status_code, ms, f"tools={body.get('tools_count')} resources={body.get('resources_count')}")
            else:
                _record(results, "GET /api/mcp/details", "FAIL", r.status_code, ms, r.text[:160])

            # 3. POST /api/mcp tools/list
            t0 = time.perf_counter()
            r = await client.post("/api/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            ms = (time.perf_counter() - t0) * 1000
            if r.is_success and "result" in r.json():
                tools = r.json()["result"].get("tools") or []
                names = [t.get("name") for t in tools[:10]]
                _record(results, "POST /api/mcp tools/list", "PASS", r.status_code, ms, f"count={len(tools)} sample={names}")
            else:
                _record(results, "POST /api/mcp tools/list", "FAIL", r.status_code, ms, r.text[:160])

            # 4. POST /api/mcp resources/list
            t0 = time.perf_counter()
            r = await client.post("/api/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}})
            ms = (time.perf_counter() - t0) * 1000
            if r.is_success and "result" in r.json():
                resources = r.json()["result"].get("resources") or []
                _record(results, "POST /api/mcp resources/list", "PASS", r.status_code, ms, f"count={len(resources)}")
            else:
                _record(results, "POST /api/mcp resources/list", "FAIL", r.status_code, ms, r.text[:160])

            # 5. List /home agents
            t0 = time.perf_counter()
            r = await client.get("/api/studio/me/agents", headers=headers)
            ms = (time.perf_counter() - t0) * 1000
            if r.is_success:
                items = r.json().get("items") or []
                _record(results, "GET /api/studio/me/agents", "PASS", r.status_code, ms, f"count={len(items)} names={[a.get('name') for a in items[:5]]}")
            else:
                _record(results, "GET /api/studio/me/agents", "FAIL", r.status_code, ms, r.text[:160])

            # 6. List workflows
            t0 = time.perf_counter()
            r = await client.get("/workflows", headers=headers)
            ms = (time.perf_counter() - t0) * 1000
            if r.is_success:
                wfs = r.json() if isinstance(r.json(), list) else r.json().get("items") or []
                _record(results, "GET /workflows", "PASS", r.status_code, ms, f"count={len(wfs)} names={[w.get('name') for w in wfs[:5]]}")
            else:
                _record(results, "GET /workflows", "FAIL", r.status_code, ms, r.text[:160])

        # Explicit MCP tool call (covers Tier-2 DB tools)
        if args.call_tool:
            tool_args = json.loads(args.args) if args.args else {}
            t0 = time.perf_counter()
            r = await client.post(
                "/api/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": args.call_tool, "arguments": tool_args}},
            )
            ms = (time.perf_counter() - t0) * 1000
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            ok = r.is_success and "result" in body and not body["result"].get("isError", False)
            _record(results, f"tools/call {args.call_tool}", "PASS" if ok else "FAIL", r.status_code, ms, r.text[:200])

        # Explicit workflow run by name or id
        if args.run_workflow:
            payload = json.loads(args.payload) if args.payload else {}
            t0 = time.perf_counter()
            list_res = await client.get("/workflows", headers=headers)
            wf_id = None
            if list_res.is_success:
                wfs = list_res.json() if isinstance(list_res.json(), list) else list_res.json().get("items") or []
                match = next((w for w in wfs if w.get("id") == args.run_workflow or w.get("name") == args.run_workflow), None)
                if match:
                    wf_id = match["id"]
            if not wf_id:
                ms = (time.perf_counter() - t0) * 1000
                _record(results, f"run-workflow {args.run_workflow}", "FAIL", 404, ms, MISSING_WORKFLOW_MSG)
            else:
                r = await client.post(f"/workflows/{wf_id}/execute", headers=headers, json={"input_data": payload})
                ms = (time.perf_counter() - t0) * 1000
                _record(results, f"run-workflow {args.run_workflow}", "PASS" if _body_status_ok(r) else "FAIL", r.status_code, ms, r.text[:200])

        # Explicit webhook trigger
        if args.webhook_path:
            payload = json.loads(args.payload) if args.payload else {}
            path = args.webhook_path.lstrip("/")
            t0 = time.perf_counter()
            r = await client.post(f"/webhooks/run/{path}", headers=headers, json=payload)
            ms = (time.perf_counter() - t0) * 1000
            if r.status_code == 404:
                _record(results, f"webhook {path}", "FAIL", 404, ms, MISSING_WORKFLOW_MSG)
            else:
                _record(results, f"webhook {path}", "PASS" if _body_status_ok(r) else "FAIL", r.status_code, ms, r.text[:200])

        # Explicit /home agent run
        if args.run_agent:
            t0 = time.perf_counter()
            list_res = await client.get("/api/studio/me/agents", headers=headers)
            agent_id = None
            if list_res.is_success:
                items = list_res.json().get("items") or []
                match = next((a for a in items if a.get("id") == args.run_agent or a.get("name") == args.run_agent), None)
                if match:
                    agent_id = match["id"]
            if not agent_id:
                agent_id = args.run_agent
            r = await client.post(
                f"/api/studio/me/agents/{agent_id}/invoke",
                headers=headers,
                json={"message": args.message or "ping"},
            )
            ms = (time.perf_counter() - t0) * 1000
            _record(results, f"run-agent {args.run_agent}", "PASS" if _body_status_ok(r) else "FAIL", r.status_code, ms, r.text[:200])

    failed = sum(1 for x in results if x["status"] == "FAIL")
    skipped = sum(1 for x in results if x["status"] == "SKIP")
    passed = sum(1 for x in results if x["status"] == "PASS")
    print(f"\nSUMMARY: {passed} passed, {failed} failed, {skipped} skipped")
    return 1 if failed else 0


async def async_main(args: argparse.Namespace) -> int:
    has_http_action = any([args.test, args.call_tool, args.run_workflow, args.webhook_path, args.run_agent])
    if not args.load and not has_http_action:
        print("Specify --load <file_or_dir> and/or --test / --call-tool / --run-workflow / --webhook-path / --run-agent.", file=sys.stderr)
        return 2

    exit_code = 0
    if args.load:
        counts = await load_path_to_db(args.load, args.tenant_id)
        for tbl, (c, u) in counts.items():
            print(f"[DB:{tbl}] created={c} updated={u}")

    if has_http_action:
        test_rc = await run_http_tests(args)
        if test_rc != 0:
            exit_code = test_rc

    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description="Recursive exact-table JSON loader & live HTTP smoke tester")
    parser.add_argument("--load", type=Path, default=None, help="JSON file or directory (recursively loads all *.json)")
    parser.add_argument("--tenant-id", default=None, help="Fallback customer_id for rows that omit it")

    parser.add_argument("--base-url", default="http://localhost:8000", help="Backend API base URL")
    parser.add_argument("--api-key", default=None, help="gw_live_ API key (sent as Authorization: Bearer)")
    parser.add_argument("--token", default=None, help="JWT bearer token")
    parser.add_argument("--login-email", default=None, help="Email for POST /auth/login")
    parser.add_argument("--login-password", default=None, help="Password for POST /auth/login")

    parser.add_argument("--test", action="store_true", help="Run default safe HTTP smoke checks")
    parser.add_argument("--call-tool", default=None, help="MCP tools/call slug (e.g. read_ticket)")
    parser.add_argument("--args", default=None, help="JSON arguments for --call-tool")
    parser.add_argument("--run-workflow", default=None, help="Workflow name or ID to execute")
    parser.add_argument("--webhook-path", default=None, help="Webhook base_path for POST /webhooks/run/{path}")
    parser.add_argument("--payload", default=None, help="JSON payload for --run-workflow / --webhook-path")
    parser.add_argument("--run-agent", default=None, help="Agent name or ID for POST /api/studio/me/agents/{id}/invoke")
    parser.add_argument("--message", default="ping", help="Prompt message for --run-agent")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(async_main(args)))


if __name__ == "__main__":
    main()
