"""
Secret-Scrubbed Tenant Bundle Exporter (#67 / EPIC-SHOWCASE-001).

Exports a tenant's `node_configs[]`, `tools[]` (with latest version), `agents[]`
(with `bound_tool_slugs[]`), optional `workflows[]`, and a `required_secrets[]`
checklist in the exact `sample_agents_and_workflows.json` v1.0 schema.

Security invariants:
- RBAC: strictly `tenant_admin` or `system_admin` (`403` for `tenant_user`).
- Tenant isolation: `tenant_admin` cannot export another tenant's `customer_id` (`403`).
- Zero raw secrets: password/secret/token/api_key/client_secret/private_key values
  are replaced with `${ENV_VAR}` placeholders and listed in `required_secrets[]`.
- OAuth2 configs emit only `{ provider, auth_type: "oauth2", scopes, reconnect_required: true }`.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.resources_service import _is_sys_admin, _is_tenant_admin
from app.core.types.users import User
from app.models.db_models import (
    AgentToolBindingDB,
    TenantNodeConfigDB,
    TenantToolDB,
    ToolVersionDB,
    WorkflowDB,
)

SECRET_KEY_TOKENS = (
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "client_secret",
    "refresh_token",
    "access_token",
)


def _is_secret_key(key: str) -> bool:
    low = key.lower()
    return any(tok in low for tok in SECRET_KEY_TOKENS)


def _env_placeholder_name(prefix: str, key: str) -> str:
    raw = re.sub(r"[^A-Za-z0-9]+", "_", f"{prefix}_{key}").strip("_").upper()
    return raw or "SECRET_VALUE"


def scrub_secrets(
    obj: Any,
    prefix: str,
    required_secrets: List[Dict[str, Any]],
) -> Any:
    """
    Recursively scrub secret values into `${ENV_VAR}` placeholders and record them
    in `required_secrets[]`. Detects OAuth2 dicts and emits reconnect-only metadata.
    """
    if isinstance(obj, dict):
        auth_type = str(obj.get("auth_type") or "").lower()
        is_oauth = auth_type == "oauth2" or any(
            k in obj for k in ("oauth_provider", "refresh_token", "access_token")
        )
        if is_oauth and ("provider" in obj or "oauth_provider" in obj or "scopes" in obj):
            provider = str(obj.get("provider") or obj.get("oauth_provider") or "oauth2")
            required_secrets.append({
                "path": prefix,
                "type": "oauth2",
                "provider": provider,
                "scopes": list(obj.get("scopes") or []),
                "reconnect_required": True,
            })
            return {
                "auth_type": "oauth2",
                "provider": provider,
                "scopes": list(obj.get("scopes") or []),
                "reconnect_required": True,
            }

        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            if _is_secret_key(k):
                if v in (None, ""):
                    cleaned[k] = ""
                else:
                    env_name = _env_placeholder_name(prefix, k)
                    cleaned[k] = f"${{{env_name}}}"
                    required_secrets.append({
                        "path": f"{prefix}.{k}",
                        "type": "secret",
                        "env_var": env_name,
                    })
            else:
                cleaned[k] = scrub_secrets(v, f"{prefix}.{k}", required_secrets)
        return cleaned

    if isinstance(obj, list):
        return [scrub_secrets(item, f"{prefix}[{i}]", required_secrets) for i, item in enumerate(obj)]

    return obj


def resolve_export_tenant_id(current_user: User, requested_customer_id: Optional[str]) -> str:
    """Enforce admin-only RBAC and strict tenant scoping for bundle export."""
    is_sys = _is_sys_admin(current_user)
    is_ta = _is_tenant_admin(current_user)
    if not (is_sys or is_ta):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only tenant_admin or system_admin may export tenant bundles.",
        )

    user_tid = str(getattr(current_user, "customer_id", "") or "").strip()
    req_tid = str(requested_customer_id or "").strip()

    if is_sys:
        target = req_tid or user_tid
        if not target:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="customer_id is required for system_admin bundle export.",
            )
        return target

    if req_tid and req_tid != user_tid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-tenant bundle export is forbidden.",
        )
    if not user_tid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Caller has no assigned tenant customer_id.",
        )
    return user_tid


def build_bundle_dict(
    *,
    customer_id: str,
    node_configs: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    agents: List[Dict[str, Any]],
    workflows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Pure serializer converting DB rows/dicts into a scrubbed v1.0 portable bundle."""
    required_secrets: List[Dict[str, Any]] = []

    out_configs: List[Dict[str, Any]] = []
    for c in node_configs:
        slug = str(c.get("slug") or c.get("name") or "config")
        out_configs.append({
            "slug": slug,
            "name": c.get("name") or slug,
            "base_node_name": c.get("base_node_name") or "",
            "category_id": c.get("category_id") or "default",
            "resource_mode": c.get("resource_mode") or "BASE_ONLY",
            "description": c.get("description") or "",
            "system_properties": scrub_secrets(c.get("system_properties") or {}, slug, required_secrets),
            "default_properties": scrub_secrets(c.get("default_properties") or {}, f"{slug}.defaults", required_secrets),
        })

    out_tools: List[Dict[str, Any]] = []
    for t in tools:
        tslug = str(t.get("slug") or t.get("name") or "tool")
        out_tools.append({
            "slug": tslug,
            "name": t.get("name") or tslug,
            "description": t.get("description") or "",
            "base_node_name": t.get("base_node_name") or "",
            "node_config_slug": t.get("node_config_slug"),
            "is_mcp_exposed": bool(t.get("is_mcp_exposed", False)),
            "action_type": t.get("action_type"),
            "hitl_policy": t.get("hitl_policy"),
            "locked_inputs": scrub_secrets(t.get("locked_inputs") or {}, f"tool.{tslug}.locked", required_secrets),
            "exposed_schema": t.get("exposed_schema") or {},
        })

    out_agents: List[Dict[str, Any]] = []
    for a in agents:
        aname = str(a.get("name") or "agent")
        out_agents.append({
            "id": a.get("id"),
            "name": aname,
            "description": a.get("description") or "",
            "category": a.get("category"),
            "agent_config": scrub_secrets(a.get("agent_config") or {}, f"agent.{aname}", required_secrets),
            "bound_tool_slugs": list(a.get("bound_tool_slugs") or []),
        })

    out_workflows: List[Dict[str, Any]] = []
    for w in workflows:
        wname = str(w.get("name") or "workflow")
        out_workflows.append({
            "id": w.get("id"),
            "name": wname,
            "description": w.get("description") or "",
            "category": w.get("category") or "default",
            "definition": scrub_secrets(w.get("definition") or {}, f"workflow.{wname}", required_secrets),
        })

    return {
        "schema_version": "1.0",
        "export_type": "tenant_agents_bundle",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_customer_id": customer_id,
        "node_configs": out_configs,
        "tools": out_tools,
        "agents": out_agents,
        "workflows": out_workflows,
        "required_secrets": required_secrets,
    }


async def export_tenant_bundle(
    db: AsyncSession,
    current_user: User,
    requested_customer_id: Optional[str] = None,
    include_workflows: bool = True,
) -> Dict[str, Any]:
    """Load tenant records from DB and return secret-scrubbed portable JSON bundle."""
    tid = resolve_export_tenant_id(current_user, requested_customer_id)

    cfg_rows = (
        await db.execute(select(TenantNodeConfigDB).where(TenantNodeConfigDB.customer_id == tid))
    ).scalars().all()
    cfg_slug_by_id = {str(c.id): c.slug for c in cfg_rows}

    tool_rows = (
        await db.execute(select(TenantToolDB).where(TenantToolDB.customer_id == tid))
    ).scalars().all()
    tool_slug_by_id = {str(t.id): t.slug for t in tool_rows}

    latest_ver_by_tool: Dict[str, ToolVersionDB] = {}
    if tool_rows:
        t_ids = [t.id for t in tool_rows]
        ver_rows = (
            await db.execute(select(ToolVersionDB).where(ToolVersionDB.tool_id.in_(t_ids)))
        ).scalars().all()
        for v in ver_rows:
            key = str(v.tool_id)
            prev = latest_ver_by_tool.get(key)
            if prev is None or int(getattr(v, "version", 0) or 0) >= int(getattr(prev, "version", 0) or 0):
                latest_ver_by_tool[key] = v

    binding_rows = (
        await db.execute(select(AgentToolBindingDB).where(AgentToolBindingDB.customer_id == tid))
    ).scalars().all()
    bound_slugs_by_agent: Dict[str, List[str]] = {}
    for b in binding_rows:
        tslug = tool_slug_by_id.get(str(getattr(b, "tool_id", "")))
        if tslug and getattr(b, "is_enabled", True):
            bound_slugs_by_agent.setdefault(str(b.target_id), []).append(tslug)

    wf_rows = (
        await db.execute(select(WorkflowDB).where(WorkflowDB.customer_id == tid))
    ).scalars().all()

    agents_data: List[Dict[str, Any]] = []
    workflows_data: List[Dict[str, Any]] = []
    for row in wf_rows:
        defn = row.definition if isinstance(row.definition, dict) else {}
        if defn.get("mode") == "standalone_agent":
            agents_data.append({
                "id": str(row.id),
                "name": row.name or "",
                "description": row.description or "",
                "category": row.category,
                "agent_config": defn.get("agent_config") or {},
                "bound_tool_slugs": sorted(set(bound_slugs_by_agent.get(str(row.id), []))),
            })
        elif include_workflows:
            workflows_data.append({
                "id": str(row.id),
                "name": row.name or "",
                "description": row.description or "",
                "category": row.category or "default",
                "definition": defn,
            })

    configs_data = [
        {
            "slug": c.slug,
            "name": c.name,
            "base_node_name": c.base_node_name,
            "category_id": c.category_id,
            "resource_mode": c.resource_mode,
            "description": c.description,
            "system_properties": c.system_properties or {},
            "default_properties": c.default_properties or {},
        }
        for c in cfg_rows
    ]

    tools_data: List[Dict[str, Any]] = []
    for t in tool_rows:
        lv = latest_ver_by_tool.get(str(t.id))
        tools_data.append({
            "slug": t.slug,
            "name": t.name,
            "description": t.description,
            "base_node_name": getattr(t, "base_node_name", ""),
            "node_config_slug": cfg_slug_by_id.get(str(getattr(t, "tenant_node_config_id", ""))),
            "is_mcp_exposed": getattr(t, "is_mcp_exposed", False),
            "action_type": getattr(t, "action_type", None),
            "hitl_policy": getattr(t, "hitl_policy", None),
            "locked_inputs": getattr(lv, "locked_inputs", {}) if lv else {},
            "exposed_schema": getattr(lv, "exposed_schema", {}) if lv else {},
        })

    return build_bundle_dict(
        customer_id=tid,
        node_configs=configs_data,
        tools=tools_data,
        agents=agents_data,
        workflows=workflows_data,
    )


def next_unique_slug(base_slug: str, existing: set[str]) -> str:
    """Return `base_slug` if free, else `<base_slug>_2`, `<base_slug>_3`, ..."""
    clean = re.sub(r"[^a-z0-9_]+", "_", (base_slug or "item").lower()).strip("_") or "item"
    if clean not in existing:
        existing.add(clean)
        return clean
    counter = 2
    while f"{clean}_{counter}" in existing:
        counter += 1
    candidate = f"{clean}_{counter}"
    existing.add(candidate)
    return candidate


def next_unique_name(base_name: str, existing_lower: set[str]) -> str:
    """Return `base_name` if free, else `<base_name> (Copy)`, `<base_name> (Copy 2)`, ..."""
    clean = (base_name or "Item").strip() or "Item"
    if clean.lower() not in existing_lower:
        existing_lower.add(clean.lower())
        return clean
    candidate = f"{clean} (Copy)"
    counter = 2
    while candidate.lower() in existing_lower:
        candidate = f"{clean} (Copy {counter})"
        counter += 1
    existing_lower.add(candidate.lower())
    return candidate


async def import_tenant_bundle(
    db: AsyncSession,
    current_user: User,
    payload: Dict[str, Any],
    requested_customer_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Import a `tenant_agents_bundle` JSON safely in copy mode (never overwrites or deletes).
    Strictly enforces `tenant_admin` / `system_admin` RBAC and tenant scoping.
    """
    import uuid

    tid = resolve_export_tenant_id(current_user, requested_customer_id)
    uid = str(getattr(current_user, "id", "") or "") or None
    now = datetime.now(timezone.utc).isoformat()

    raw_configs = list(payload.get("node_configs") or [])
    raw_tools = list(payload.get("tools") or [])
    raw_agents = list(payload.get("agents") or [])
    raw_workflows = list(payload.get("workflows") or [])

    if not (raw_configs or raw_tools or raw_agents or raw_workflows):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bundle payload: no node_configs, tools, agents, or workflows found.",
        )

    existing_cfg_rows = (
        await db.execute(select(TenantNodeConfigDB).where(TenantNodeConfigDB.customer_id == tid))
    ).scalars().all()
    existing_cfg_slugs = {str(c.slug).lower() for c in existing_cfg_rows if c.slug}
    cfg_id_by_orig_slug: Dict[str, str] = {}
    imported_configs: List[Dict[str, str]] = []

    for c in raw_configs:
        orig_slug = str(c.get("slug") or c.get("name") or "config")
        new_slug = next_unique_slug(orig_slug, existing_cfg_slugs)
        row_id = str(uuid.uuid4())
        db.add(
            TenantNodeConfigDB(
                id=row_id,
                customer_id=tid,
                base_node_name=str(c.get("base_node_name") or ""),
                category_id=str(c.get("category_id") or "default"),
                slug=new_slug,
                name=str(c.get("name") or new_slug),
                description=c.get("description"),
                resource_mode=str(c.get("resource_mode") or "BASE_ONLY"),
                system_properties=dict(c.get("system_properties") or {}),
                default_properties=dict(c.get("default_properties") or {}),
                is_enabled=True,
                created_by=uid,
                created_at=now,
                updated_at=now,
            )
        )
        cfg_id_by_orig_slug[orig_slug] = row_id
        imported_configs.append({"slug": new_slug, "id": row_id})

    existing_tool_rows = (
        await db.execute(select(TenantToolDB).where(TenantToolDB.customer_id == tid))
    ).scalars().all()
    existing_tool_slugs = {str(t.slug).lower() for t in existing_tool_rows if t.slug}
    tool_id_by_orig_slug: Dict[str, str] = {}
    imported_tools: List[Dict[str, str]] = []

    for t in raw_tools:
        orig_slug = str(t.get("slug") or t.get("name") or "tool")
        new_slug = next_unique_slug(orig_slug, existing_tool_slugs)
        row_id = str(uuid.uuid4())
        linked_cfg_id = cfg_id_by_orig_slug.get(str(t.get("node_config_slug") or ""))
        db.add(
            TenantToolDB(
                id=row_id,
                customer_id=tid,
                tenant_node_config_id=linked_cfg_id,
                base_node_name=str(t.get("base_node_name") or ""),
                slug=new_slug,
                name=str(t.get("name") or new_slug),
                description=t.get("description"),
                is_mcp_exposed=bool(t.get("is_mcp_exposed", False)),
                status="DRAFT",
                created_by=uid,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            ToolVersionDB(
                id=str(uuid.uuid4()),
                tool_id=row_id,
                version=1,
                locked_inputs=dict(t.get("locked_inputs") or {}),
                exposed_schema=dict(t.get("exposed_schema") or {}),
                created_by=uid,
                created_at=now,
            )
        )
        tool_id_by_orig_slug[orig_slug] = row_id
        imported_tools.append({"slug": new_slug, "id": row_id})

    existing_wf_rows = (
        await db.execute(select(WorkflowDB).where(WorkflowDB.customer_id == tid))
    ).scalars().all()
    existing_names = {str(w.name or "").strip().lower() for w in existing_wf_rows if w.name}

    imported_agents: List[Dict[str, str]] = []
    for a in raw_agents:
        new_name = next_unique_name(str(a.get("name") or "Imported Agent"), existing_names)
        row_id = str(uuid.uuid4())
        agent_cfg = dict(a.get("agent_config") or {})
        db.add(
            WorkflowDB(
                id=row_id,
                customer_id=tid,
                created_by=uid,
                name=new_name,
                description=str(a.get("description") or ""),
                category=a.get("category"),
                version=1,
                is_enabled=True,
                definition={"mode": "standalone_agent", "agent_config": agent_cfg},
                created_at=now,
                updated_at=now,
            )
        )
        for tslug in a.get("bound_tool_slugs") or []:
            tid_ref = tool_id_by_orig_slug.get(str(tslug))
            if tid_ref:
                db.add(
                    AgentToolBindingDB(
                        id=str(uuid.uuid4()),
                        customer_id=tid,
                        target_id=row_id,
                        tool_id=tid_ref,
                        is_enabled=True,
                    )
                )
        imported_agents.append({"name": new_name, "id": row_id})

    imported_workflows: List[Dict[str, str]] = []
    for w in raw_workflows:
        new_name = next_unique_name(str(w.get("name") or "Imported Workflow"), existing_names)
        row_id = str(uuid.uuid4())
        defn = dict(w.get("definition") or {})
        db.add(
            WorkflowDB(
                id=row_id,
                customer_id=tid,
                created_by=uid,
                name=new_name,
                description=str(w.get("description") or ""),
                category=str(w.get("category") or "default"),
                version=1,
                is_enabled=True,
                definition=defn,
                created_at=now,
                updated_at=now,
            )
        )
        imported_workflows.append({"name": new_name, "id": row_id})

    await db.commit()
    total = len(imported_configs) + len(imported_tools) + len(imported_agents) + len(imported_workflows)
    return {
        "imported_count": total,
        "node_configs": imported_configs,
        "tools": imported_tools,
        "agents": imported_agents,
        "workflows": imported_workflows,
        "required_secrets_reminder": list(payload.get("required_secrets") or []),
    }
