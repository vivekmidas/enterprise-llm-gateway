"""
Service layer for Unified Tier-1 Tenant Resources & Tier-2 Versioned Tools
(EPIC-RESOURCE-001 Phase A).

Engineering invariants:
- Explicit SQLAlchemy column projections (zero `SELECT *`).
- Strict tenant isolation & IDOR prevention on every read/write/delete.
- System Admin sets zero tenant properties; Tenant Admin owns Tier-1 `system_properties`.
- Live parent-child inheritance (no credential copying/forking).
- One-way narrowing: Tier-2 tools cannot override or view parent `system_properties`.
- Parameter-to-Manifest Runtime Bridge with strict No-Orphan-Parameters validation.
- Kill-switch cascade: Entitlement -> Tier-1 Resource -> Tier-2 Tool.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import structlog
from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.resource_schemas import (
    CreateTenantResourceRequest,
    CreateV2ToolRequest,
    DeleteTenantResourceResponse,
    DeleteV2ToolResponse,
    ExecuteV2ToolResponse,
    ExposedParamSpec,
    ResolveToolRuntimeResponse,
    TenantResourceDetailResponse,
    TenantResourceListResponse,
    TenantResourceSummary,
    TenantToolDetailResponse,
    TenantToolListResponse,
    TenantToolSummary,
    ToolVersionSummary,
    UpdateTenantResourceRequest,
    UpdateV2ToolRequest,
)
from app.core.types.common import NodeInput
from app.core.types.users import User
from app.nodes.registry import NodesRegistry
from app.models.db_models import (
    CategoryDB,
    CustomerNodeDB,
    NodeDB,
    TenantNodeConfigDB,
    TenantToolDB,
    ToolVersionDB,
    UserDB,
)

logger = structlog.get_logger(__name__)

MASKED_SECRET = "••••••••"
SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,127}$")
# Match `{{param}}` anywhere, and `:param` only at start-of-string or after SQL/expression delimiters
# so literals like `mailto:ops`, `urn:foo`, `key:val`, or Postgres casts `col::text` are ignored.
PLACEHOLDER_PATTERN = re.compile(
    r"(?<![^\s=(,<>\[\]{}!]):([a-zA-Z_][a-zA-Z0-9_]*)(?![a-zA-Z0-9_:])|\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}"
)
SECRET_KEY_FRAGMENTS = ("password", "secret", "token", "api_key", "apikey", "private_key", "credential")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_sys_admin(user: User) -> bool:
    return (
        ((user.role or "").lower() == "system_admin" or (getattr(user, "role_type", None) or "").lower() == "system_admin")
        and not getattr(user, "api_key_id", None)
    )


def _is_tenant_admin(user: User) -> bool:
    return (
        (user.role or "").lower() in ("tenant_admin", "admin")
        or (getattr(user, "role_type", None) or "").lower() == "tenant_admin"
    )


def _resolve_tenant_id(current_user: User, requested_customer_id: Optional[str] = None) -> str:
    """Derives tenant scope strictly from caller identity (or requested_customer_id for system_admin)."""
    if _is_sys_admin(current_user):
        cid = (requested_customer_id or "").strip() or (str(current_user.customer_id) if current_user.customer_id else "")
        if not cid:
            raise HTTPException(status_code=400, detail="customer_id is required for system_admin")
        return cid
    if not current_user.customer_id:
        raise HTTPException(status_code=403, detail="Tenant context required")
    return str(current_user.customer_id)


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(frag in lowered for frag in SECRET_KEY_FRAGMENTS)


def _mask_properties_for_caller(props: Optional[Dict[str, Any]], can_view_secrets: bool) -> Tuple[Dict[str, Any], bool]:
    """Masks secret-like keys for non-admin callers (Designers)."""
    if not isinstance(props, dict):
        return {}, False
    if can_view_secrets:
        return dict(props), False
    masked: Dict[str, Any] = {}
    any_masked = False
    for k, v in props.items():
        if _is_secret_key(k) and v not in (None, ""):
            masked[k] = MASKED_SECRET
            any_masked = True
        else:
            masked[k] = v
    return masked, any_masked


def _merge_preserving_masked_secrets(
    existing: Optional[Dict[str, Any]], incoming: Dict[str, Any]
) -> Dict[str, Any]:
    """Preserves stored secret values when an update sends back the mask placeholder."""
    base = dict(existing) if isinstance(existing, dict) else {}
    result: Dict[str, Any] = {}
    for k, v in incoming.items():
        if _is_secret_key(k) and v == MASKED_SECRET and k in base:
            result[k] = base[k]
        else:
            result[k] = v
    return result


# ==============================================================================
# Parameter-to-Manifest Runtime Bridge Helpers
# ==============================================================================

def _collect_template_params(val: Any, found: Set[str]) -> None:
    if isinstance(val, str):
        for match in PLACEHOLDER_PATTERN.finditer(val):
            name = match.group(1) or match.group(2)
            if name:
                found.add(name)
    elif isinstance(val, list):
        for item in val:
            _collect_template_params(item, found)
    elif isinstance(val, dict):
        for v in val.values():
            _collect_template_params(v, found)


def extract_template_params(locked_config: Dict[str, Any]) -> Set[str]:
    """Extracts `:param` and `{{param}}` placeholders recursively from locked_functional_config."""
    found: Set[str] = set()
    _collect_template_params(locked_config or {}, found)
    return found


def _manifest_input_field_names(input_contract: Optional[Dict[str, Any]]) -> Set[str]:
    if not isinstance(input_contract, dict):
        return set()
    names: Set[str] = set()
    props = input_contract.get("properties")
    if isinstance(props, dict):
        names.update(props.keys())
    rules = input_contract.get("rules")
    if isinstance(rules, list):
        for rule in rules:
            if isinstance(rule, dict) and isinstance(rule.get("field_name"), str):
                names.add(rule["field_name"])
    return names


def _manifest_required_input_fields(input_contract: Optional[Dict[str, Any]]) -> Set[str]:
    """Return field names marked required in Base Node manifest `input_contract` (JSON Schema or rules)."""
    if not isinstance(input_contract, dict):
        return set()
    required: Set[str] = set()
    req_list = input_contract.get("required")
    if isinstance(req_list, list):
        for name in req_list:
            if isinstance(name, str) and name:
                required.add(name)
    rules = input_contract.get("rules")
    if isinstance(rules, list):
        for rule in rules:
            if (
                isinstance(rule, dict)
                and rule.get("required") is True
                and isinstance(rule.get("field_name"), str)
                and rule["field_name"]
            ):
                required.add(rule["field_name"])
    return required


def build_and_validate_exposed_schema(
    manifest_input_contract: Optional[Dict[str, Any]],
    parent_locked_keys: Set[str],
    locked_functional_config: Dict[str, Any],
    exposed_params: List[ExposedParamSpec],
) -> Dict[str, Any]:
    """
    Validates one-way narrowing + No-Orphan-Parameters invariant, and builds
    the JSON Schema (`exposed_input_schema`) for Agents & DAGs.
    """
    # 1. One-way narrowing: Tier-2 cannot override Tier-1 locked system_properties
    forbidden_overrides = set(locked_functional_config.keys()) & parent_locked_keys
    if forbidden_overrides:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot override locked parent resource properties: {sorted(forbidden_overrides)}",
        )

    manifest_fields = _manifest_input_field_names(manifest_input_contract)
    locked_keys = set(locked_functional_config.keys())
    unbound_manifest_fields = manifest_fields - locked_keys - parent_locked_keys
    template_placeholders = extract_template_params(locked_functional_config)

    # Allowed exposed parameter names = unbound manifest inputs OR detected template placeholders
    allowed_exposed = unbound_manifest_fields | template_placeholders

    properties_schema: Dict[str, Any] = {}
    required_list: List[str] = []
    seen_names: Set[str] = set()

    for spec in exposed_params:
        if spec.name in seen_names:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Duplicate exposed parameter '{spec.name}'",
            )
        if allowed_exposed and spec.name not in allowed_exposed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Orphan parameter '{spec.name}' is neither an unbound manifest input "
                    f"({sorted(unbound_manifest_fields)}) nor a template placeholder "
                    f"({sorted(template_placeholders)})"
                ),
            )
        seen_names.add(spec.name)
        entry: Dict[str, Any] = {
            "type": spec.type,
            "description": spec.description or f"Runtime input '{spec.name}'",
        }
        if spec.default is not None:
            entry["default"] = spec.default
        properties_schema[spec.name] = entry
        if spec.required:
            required_list.append(spec.name)

    # Auto-include any detected template placeholders that the creator did not explicitly list
    for placeholder in sorted(template_placeholders):
        if placeholder not in seen_names:
            properties_schema[placeholder] = {
                "type": "string",
                "description": f"Template parameter '{placeholder}'",
            }
            required_list.append(placeholder)

    # Required manifest input_contract fields cannot be dropped from both locked config and exposed params
    required_manifest_fields = _manifest_required_input_fields(manifest_input_contract) - parent_locked_keys
    missing_required = required_manifest_fields - locked_keys - seen_names
    if missing_required:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Missing required manifest input_contract field(s): {sorted(missing_required)}. "
                "Pin them in locked_functional_config or expose them as runtime parameters."
            ),
        )

    return {
        "type": "object",
        "properties": properties_schema,
        "required": required_list,
    }


def _detect_breaking_change(
    prev_schema: Optional[Dict[str, Any]], new_schema: Dict[str, Any]
) -> bool:
    """True if a new required input was added or an existing input parameter was removed."""
    if not isinstance(prev_schema, dict):
        return False
    prev_props = set((prev_schema.get("properties") or {}).keys())
    new_props = set((new_schema.get("properties") or {}).keys())
    prev_req = set(prev_schema.get("required") or [])
    new_req = set(new_schema.get("required") or [])

    removed_inputs = prev_props - new_props
    added_required = new_req - prev_req
    return bool(removed_inputs or added_required)


def _render_template_string(template: str, runtime_inputs: Dict[str, Any]) -> str:
    def _replace(match: re.Match) -> str:
        key = match.group(1) or match.group(2)
        if key in runtime_inputs and runtime_inputs[key] is not None:
            return str(runtime_inputs[key])
        # Unprovided placeholder resolves to empty string instead of leaking raw `:param`.
        return ""

    return PLACEHOLDER_PATTERN.sub(_replace, template)


def _render_template_value(value: Any, runtime_inputs: Dict[str, Any]) -> Any:
    if isinstance(value, str):
        return _render_template_string(value, runtime_inputs)
    if isinstance(value, list):
        rendered_items: List[Any] = []
        for item in value:
            if isinstance(item, str):
                match = PLACEHOLDER_PATTERN.fullmatch(item.strip())
                if match:
                    key = match.group(1) or match.group(2)
                    raw = runtime_inputs.get(key)
                    if isinstance(raw, list):
                        rendered_items.extend(raw)
                        continue
            rendered_items.append(_render_template_value(item, runtime_inputs))
        return rendered_items
    if isinstance(value, dict):
        return {k: _render_template_value(v, runtime_inputs) for k, v in value.items()}
    return value


def _build_mcp_tool_spec(
    slug: str, description: Optional[str], exposed_input_schema: Dict[str, Any]
) -> Dict[str, Any]:
    return {
        "name": slug,
        "description": description or f"Execute {slug}",
        "inputSchema": exposed_input_schema or {"type": "object", "properties": {}, "required": []},
    }


# ==============================================================================
# Tier-1 Tenant Resource CRUD
# ==============================================================================

async def list_tenant_resources(
    db: AsyncSession,
    current_user: User,
    requested_customer_id: Optional[str] = None,
    resource_mode: Optional[str] = None,
    category_id: Optional[str] = None,
    base_node_name: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> TenantResourceListResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)

    stmt = (
        select(
            TenantNodeConfigDB.id,
            TenantNodeConfigDB.customer_id,
            TenantNodeConfigDB.base_node_name,
            TenantNodeConfigDB.category_id,
            TenantNodeConfigDB.slug,
            TenantNodeConfigDB.name,
            TenantNodeConfigDB.description,
            TenantNodeConfigDB.resource_mode,
            TenantNodeConfigDB.is_enabled,
            TenantNodeConfigDB.created_by,
            TenantNodeConfigDB.created_at,
            TenantNodeConfigDB.updated_at,
        )
        .where(TenantNodeConfigDB.customer_id == tenant_id)
    )
    if resource_mode in ("BASE_ONLY", "RUNNABLE"):
        stmt = stmt.where(TenantNodeConfigDB.resource_mode == resource_mode)
    if category_id:
        stmt = stmt.where(TenantNodeConfigDB.category_id == category_id)
    if base_node_name:
        stmt = stmt.where(TenantNodeConfigDB.base_node_name == base_node_name)
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            func.lower(TenantNodeConfigDB.name).like(like)
            | func.lower(TenantNodeConfigDB.slug).like(like)
        )

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = int((await db.execute(count_stmt)).scalar() or 0)

    rows = (
        await db.execute(stmt.order_by(TenantNodeConfigDB.name.asc()).limit(limit).offset(offset))
    ).mappings().all()

    resource_ids = [r["id"] for r in rows]
    base_names = list({r["base_node_name"] for r in rows})
    cat_ids = list({r["category_id"] for r in rows if r["category_id"]})

    # Batch lookups (no N+1)
    child_counts: Dict[str, int] = {}
    if resource_ids:
        cnt_rows = (
            await db.execute(
                select(TenantToolDB.parent_resource_id, func.count(TenantToolDB.id))
                .where(
                    TenantToolDB.customer_id == tenant_id,
                    TenantToolDB.parent_resource_id.in_(resource_ids),
                )
                .group_by(TenantToolDB.parent_resource_id)
            )
        ).all()
        child_counts = {pid: int(cnt) for pid, cnt in cnt_rows}

    base_labels: Dict[str, str] = {}
    if base_names:
        bn_rows = (
            await db.execute(
                select(NodeDB.name, NodeDB.label).where(NodeDB.name.in_(base_names))
            )
        ).all()
        base_labels = {n: (lbl or n) for n, lbl in bn_rows}

    cat_labels: Dict[str, str] = {}
    if cat_ids:
        c_rows = (
            await db.execute(
                select(CategoryDB.id, CategoryDB.label, CategoryDB.group).where(CategoryDB.id.in_(cat_ids))
            )
        ).all()
        cat_labels = {cid: (lbl or grp) for cid, lbl, grp in c_rows}

    items = [
        TenantResourceSummary(
            id=r["id"],
            customer_id=r["customer_id"],
            base_node_name=r["base_node_name"],
            base_node_label=base_labels.get(r["base_node_name"], r["base_node_name"]),
            category_id=r["category_id"],
            category_label=cat_labels.get(r["category_id"]) if r["category_id"] else None,
            slug=r["slug"],
            name=r["name"],
            description=r["description"],
            resource_mode=r["resource_mode"],
            is_enabled=bool(r["is_enabled"]),
            child_tool_count=child_counts.get(r["id"], 0),
            created_by=r["created_by"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )
        for r in rows
    ]
    return TenantResourceListResponse(items=items, total=total)


async def create_tenant_resource(
    db: AsyncSession,
    current_user: User,
    payload: CreateTenantResourceRequest,
) -> TenantResourceDetailResponse:
    if not (_is_tenant_admin(current_user) or _is_sys_admin(current_user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins can create Tier-1 Tenant Resources",
        )

    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)
    slug = payload.slug.strip().lower()
    if not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=400, detail="slug must be lowercase alphanumeric + underscores")

    # Verify Base Node exists
    node_row = (
        await db.execute(
            select(NodeDB.name, NodeDB.label, NodeDB.input_contract, NodeDB.output_contract)
            .where(NodeDB.name == payload.base_node_name, NodeDB.is_configured_tool == False)  # noqa: E712
        )
    ).mappings().first()
    if not node_row:
        raise HTTPException(status_code=404, detail=f"Base Node '{payload.base_node_name}' not found")

    # Verify tenant entitlement (unless system_admin)
    if not _is_sys_admin(current_user):
        ent = (
            await db.execute(
                select(CustomerNodeDB.is_enabled).where(
                    CustomerNodeDB.customer_id == tenant_id,
                    CustomerNodeDB.node_name == payload.base_node_name,
                )
            )
        ).scalar_one_or_none()
        if ent is False:
            raise HTTPException(
                status_code=403,
                detail=f"Base Node '{payload.base_node_name}' is disabled for this tenant",
            )

    # Check slug uniqueness within tenant
    dup = (
        await db.execute(
            select(TenantNodeConfigDB.id).where(
                TenantNodeConfigDB.customer_id == tenant_id,
                TenantNodeConfigDB.slug == slug,
            )
        )
    ).scalar_one_or_none()
    if dup:
        raise HTTPException(status_code=409, detail=f"Resource slug '{slug}' already exists for this tenant")

    now = _now_iso()
    rec = TenantNodeConfigDB(
        customer_id=tenant_id,
        base_node_name=payload.base_node_name,
        category_id=payload.category_id,
        slug=slug,
        name=payload.name.strip(),
        description=payload.description,
        resource_mode=payload.resource_mode,
        system_properties=dict(payload.system_properties or {}),
        default_properties=dict(payload.default_properties or {}),
        is_enabled=True,
        created_by=str(current_user.id),
        created_at=now,
        updated_at=now,
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)

    return TenantResourceDetailResponse(
        id=rec.id,
        customer_id=rec.customer_id,
        base_node_name=rec.base_node_name,
        base_node_label=node_row["label"] or node_row["name"],
        category_id=rec.category_id,
        slug=rec.slug,
        name=rec.name,
        description=rec.description,
        resource_mode=rec.resource_mode,
        is_enabled=bool(rec.is_enabled),
        child_tool_count=0,
        created_by=rec.created_by,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
        system_properties=rec.system_properties or {},
        default_properties=rec.default_properties or {},
        secrets_masked=False,
        manifest_input_contract=node_row["input_contract"],
        manifest_output_contract=node_row["output_contract"],
    )


async def get_tenant_resource(
    db: AsyncSession,
    current_user: User,
    resource_id: str,
    requested_customer_id: Optional[str] = None,
) -> TenantResourceDetailResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    row = (
        await db.execute(
            select(
                TenantNodeConfigDB.id,
                TenantNodeConfigDB.customer_id,
                TenantNodeConfigDB.base_node_name,
                TenantNodeConfigDB.category_id,
                TenantNodeConfigDB.slug,
                TenantNodeConfigDB.name,
                TenantNodeConfigDB.description,
                TenantNodeConfigDB.resource_mode,
                TenantNodeConfigDB.system_properties,
                TenantNodeConfigDB.default_properties,
                TenantNodeConfigDB.is_enabled,
                TenantNodeConfigDB.created_by,
                TenantNodeConfigDB.created_at,
                TenantNodeConfigDB.updated_at,
            ).where(
                TenantNodeConfigDB.id == resource_id,
                TenantNodeConfigDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Tenant Resource not found")

    node_row = (
        await db.execute(
            select(NodeDB.label, NodeDB.input_contract, NodeDB.output_contract).where(
                NodeDB.name == row["base_node_name"]
            )
        )
    ).mappings().first()

    child_cnt = int(
        (
            await db.execute(
                select(func.count(TenantToolDB.id)).where(
                    TenantToolDB.customer_id == tenant_id,
                    TenantToolDB.parent_resource_id == resource_id,
                )
            )
        ).scalar()
        or 0
    )

    can_view_secrets = _is_tenant_admin(current_user) or _is_sys_admin(current_user)
    safe_sys_props, secrets_masked = _mask_properties_for_caller(
        row["system_properties"], can_view_secrets
    )

    return TenantResourceDetailResponse(
        id=row["id"],
        customer_id=row["customer_id"],
        base_node_name=row["base_node_name"],
        base_node_label=(node_row["label"] if node_row else row["base_node_name"]),
        category_id=row["category_id"],
        slug=row["slug"],
        name=row["name"],
        description=row["description"],
        resource_mode=row["resource_mode"],
        is_enabled=bool(row["is_enabled"]),
        child_tool_count=child_cnt,
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        system_properties=safe_sys_props,
        default_properties=row["default_properties"] or {},
        secrets_masked=secrets_masked,
        manifest_input_contract=node_row["input_contract"] if node_row else None,
        manifest_output_contract=node_row["output_contract"] if node_row else None,
    )


async def update_tenant_resource(
    db: AsyncSession,
    current_user: User,
    resource_id: str,
    payload: UpdateTenantResourceRequest,
    requested_customer_id: Optional[str] = None,
) -> TenantResourceDetailResponse:
    if not (_is_tenant_admin(current_user) or _is_sys_admin(current_user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins can update Tier-1 Tenant Resources",
        )
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    rec = (
        await db.execute(
            select(TenantNodeConfigDB).where(
                TenantNodeConfigDB.id == resource_id,
                TenantNodeConfigDB.customer_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="Tenant Resource not found")

    if payload.name is not None:
        rec.name = payload.name.strip()
    if payload.description is not None:
        rec.description = payload.description
    if payload.category_id is not None:
        rec.category_id = payload.category_id
    if payload.resource_mode is not None:
        rec.resource_mode = payload.resource_mode
    if payload.system_properties is not None:
        rec.system_properties = _merge_preserving_masked_secrets(
            rec.system_properties, payload.system_properties
        )
    if payload.default_properties is not None:
        rec.default_properties = dict(payload.default_properties)
    if payload.is_enabled is not None:
        rec.is_enabled = payload.is_enabled
    rec.updated_at = _now_iso()

    await db.commit()
    return await get_tenant_resource(db, current_user, resource_id, tenant_id)


async def delete_tenant_resource(
    db: AsyncSession,
    current_user: User,
    resource_id: str,
    force: bool = False,
    requested_customer_id: Optional[str] = None,
) -> DeleteTenantResourceResponse:
    if not (_is_tenant_admin(current_user) or _is_sys_admin(current_user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins can delete Tier-1 Tenant Resources",
        )
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    exists_id = (
        await db.execute(
            select(TenantNodeConfigDB.id).where(
                TenantNodeConfigDB.id == resource_id,
                TenantNodeConfigDB.customer_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not exists_id:
        raise HTTPException(status_code=404, detail="Tenant Resource not found")

    child_cnt = int(
        (
            await db.execute(
                select(func.count(TenantToolDB.id)).where(
                    TenantToolDB.customer_id == tenant_id,
                    TenantToolDB.parent_resource_id == resource_id,
                )
            )
        ).scalar()
        or 0
    )
    if child_cnt > 0 and not force:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete resource while {child_cnt} child tool(s) inherit from it (pass force=true to cascade)",
        )

    await db.execute(
        delete(TenantNodeConfigDB).where(
            TenantNodeConfigDB.id == resource_id,
            TenantNodeConfigDB.customer_id == tenant_id,
        )
    )
    await db.commit()
    return DeleteTenantResourceResponse(id=resource_id, deleted=True)


# ==============================================================================
# Tier-2 Versioned Functional Tools CRUD & Runtime Resolution
# ==============================================================================

async def list_v2_tools(
    db: AsyncSession,
    current_user: User,
    requested_customer_id: Optional[str] = None,
    parent_resource_id: Optional[str] = None,
    category_id: Optional[str] = None,
    base_node_name: Optional[str] = None,
    lifecycle_status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> TenantToolListResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)

    stmt = (
        select(
            TenantToolDB.id,
            TenantToolDB.customer_id,
            TenantToolDB.parent_resource_id,
            TenantToolDB.category_id,
            TenantToolDB.slug,
            TenantToolDB.name,
            TenantToolDB.description,
            TenantToolDB.author_id,
            TenantToolDB.visibility,
            TenantToolDB.lifecycle_status,
            TenantToolDB.active_version_number,
            TenantToolDB.risk_level,
            TenantToolDB.hitl_policy,
            TenantToolDB.default_sla_seconds,
            TenantToolDB.is_mcp_exposed,
            TenantToolDB.is_enabled,
            TenantToolDB.created_at,
            TenantToolDB.updated_at,
        )
        .where(TenantToolDB.customer_id == tenant_id)
    )
    if parent_resource_id:
        stmt = stmt.where(TenantToolDB.parent_resource_id == parent_resource_id)
    if category_id:
        stmt = stmt.join(
            TenantNodeConfigDB,
            TenantToolDB.parent_resource_id == TenantNodeConfigDB.id,
        ).where(
            func.coalesce(TenantToolDB.category_id, TenantNodeConfigDB.category_id) == category_id
        )
    if base_node_name:
        stmt = stmt.where(
            TenantToolDB.parent_resource_id.in_(
                select(TenantNodeConfigDB.id).where(
                    TenantNodeConfigDB.customer_id == tenant_id,
                    TenantNodeConfigDB.base_node_name == base_node_name,
                )
            )
        )
    if lifecycle_status:
        stmt = stmt.where(TenantToolDB.lifecycle_status == lifecycle_status)
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            func.lower(TenantToolDB.name).like(like)
            | func.lower(TenantToolDB.slug).like(like)
        )

    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0)
    rows = (
        await db.execute(stmt.order_by(TenantToolDB.name.asc()).limit(limit).offset(offset))
    ).mappings().all()

    res_ids = list({r["parent_resource_id"] for r in rows})
    author_ids = list({r["author_id"] for r in rows if r["author_id"]})
    tool_ids = [r["id"] for r in rows]

    res_map: Dict[str, Dict[str, Any]] = {}
    if res_ids:
        r_rows = (
            await db.execute(
                select(
                    TenantNodeConfigDB.id,
                    TenantNodeConfigDB.slug,
                    TenantNodeConfigDB.name,
                    TenantNodeConfigDB.base_node_name,
                    TenantNodeConfigDB.category_id,
                ).where(TenantNodeConfigDB.id.in_(res_ids))
            )
        ).mappings().all()
        res_map = {r["id"]: dict(r) for r in r_rows}

    cat_ids = list(
        {
            r["category_id"] or res_map.get(r["parent_resource_id"], {}).get("category_id")
            for r in rows
        }
        - {None}
    )

    cat_map: Dict[str, str] = {}
    if cat_ids:
        c_rows = (
            await db.execute(
                select(CategoryDB.id, CategoryDB.label, CategoryDB.group).where(CategoryDB.id.in_(cat_ids))
            )
        ).all()
        cat_map = {cid: (lbl or grp) for cid, lbl, grp in c_rows}

    author_map: Dict[str, str] = {}
    if author_ids:
        u_rows = (
            await db.execute(select(UserDB.id, UserDB.name, UserDB.email_id).where(UserDB.id.in_(author_ids)))
        ).all()
        author_map = {str(uid): (name or email) for uid, name, email in u_rows}

    exposed_map: Dict[Tuple[str, int], List[str]] = {}
    hosted_bindings_map: Dict[str, List[Dict[str, Any]]] = {}
    if tool_ids:
        v_rows = (
            await db.execute(
                select(
                    ToolVersionDB.tool_id,
                    ToolVersionDB.version_number,
                    ToolVersionDB.exposed_input_schema,
                ).where(ToolVersionDB.tool_id.in_(tool_ids))
            )
        ).all()
        for tid, vnum, schema in v_rows:
            props = (schema or {}).get("properties") if isinstance(schema, dict) else {}
            exposed_map[(tid, int(vnum))] = list(props.keys()) if isinstance(props, dict) else []

        # Single batched lookup for hosted MCP servers & per-binding auth/scopes
        from app.models.db_models import McpServerDB, McpServerToolBindingDB
        b_rows = (
            await db.execute(
                select(
                    McpServerToolBindingDB.target_id,
                    McpServerToolBindingDB.required_scopes,
                    McpServerToolBindingDB.is_enabled,
                    McpServerDB.id,
                    McpServerDB.name,
                    McpServerDB.slug,
                    McpServerDB.endpoint_url,
                    McpServerDB.auth_type,
                )
                .join(McpServerDB, McpServerDB.id == McpServerToolBindingDB.server_id)
                .where(
                    McpServerToolBindingDB.target_type == "TIER2_TOOL",
                    McpServerToolBindingDB.target_id.in_(tool_ids),
                    McpServerDB.server_kind == "hosted",
                )
                .order_by(McpServerDB.name.asc())
            )
        ).all()
        for tid, req_scopes, b_enabled, sid, sname, sslug, surl, satype in b_rows:
            hosted_bindings_map.setdefault(str(tid), []).append(
                {
                    "server_id": str(sid),
                    "server_name": sname,
                    "server_slug": sslug,
                    "endpoint_url": surl,
                    "auth_type": satype or "bearer",
                    "auth_required": (satype or "bearer") != "none",
                    "required_scopes": list(req_scopes or []),
                    "is_enabled": bool(b_enabled),
                }
            )

    items = []
    for r in rows:
        parent = res_map.get(r["parent_resource_id"], {})
        own_cat_id = r["category_id"]
        parent_cat_id = parent.get("category_id")
        effective_cat_id = own_cat_id or parent_cat_id
        items.append(
            TenantToolSummary(
                id=r["id"],
                customer_id=r["customer_id"],
                parent_resource_id=r["parent_resource_id"],
                parent_resource_slug=parent.get("slug"),
                parent_resource_name=parent.get("name"),
                base_node_name=parent.get("base_node_name"),
                category_id=effective_cat_id,
                category_label=cat_map.get(effective_cat_id) if effective_cat_id else None,
                category_inherited=(own_cat_id is None and bool(parent_cat_id)),
                slug=r["slug"],
                name=r["name"],
                description=r["description"],
                author_id=r["author_id"],
                author_name=author_map.get(str(r["author_id"])) if r["author_id"] else None,
                visibility=r["visibility"],
                lifecycle_status=r["lifecycle_status"],
                active_version_number=int(r["active_version_number"]),
                risk_level=r["risk_level"],
                hitl_policy=r["hitl_policy"],
                default_sla_seconds=r["default_sla_seconds"],
                is_mcp_exposed=bool(r["is_mcp_exposed"]),
                is_enabled=bool(r["is_enabled"]),
                exposed_param_names=exposed_map.get((r["id"], int(r["active_version_number"])), []),
                hosted_mcp_bindings=hosted_bindings_map.get(str(r["id"]), []),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
        )
    return TenantToolListResponse(items=items, total=total)


async def create_v2_tool(
    db: AsyncSession,
    current_user: User,
    payload: CreateV2ToolRequest,
    requested_customer_id: Optional[str] = None,
) -> TenantToolDetailResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    slug = payload.slug.strip().lower()
    if not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=400, detail="slug must be lowercase alphanumeric + underscores")

    is_admin = _is_tenant_admin(current_user) or _is_sys_admin(current_user)
    if payload.hitl_policy == "ADMIN_REQUIRED" and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins can lock hitl_policy to ADMIN_REQUIRED",
        )
    if payload.is_mcp_exposed and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins can expose tools to MCP",
        )

    # Fetch parent Tier-1 resource (strictly within caller's tenant)
    parent = (
        await db.execute(
            select(
                TenantNodeConfigDB.id,
                TenantNodeConfigDB.base_node_name,
                TenantNodeConfigDB.system_properties,
                TenantNodeConfigDB.category_id,
                TenantNodeConfigDB.is_enabled,
            ).where(
                TenantNodeConfigDB.id == payload.parent_resource_id,
                TenantNodeConfigDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not parent:
        raise HTTPException(status_code=404, detail="Parent Tenant Resource not found")

    node_row = (
        await db.execute(
            select(NodeDB.input_contract, NodeDB.output_contract).where(
                NodeDB.name == parent["base_node_name"]
            )
        )
    ).mappings().first()

    # Check slug uniqueness within tenant
    dup = (
        await db.execute(
            select(TenantToolDB.id).where(
                TenantToolDB.customer_id == tenant_id,
                TenantToolDB.slug == slug,
            )
        )
    ).scalar_one_or_none()
    if dup:
        raise HTTPException(status_code=409, detail=f"Tool slug '{slug}' already exists for this tenant")

    parent_locked_keys = set((parent["system_properties"] or {}).keys())
    exposed_schema = build_and_validate_exposed_schema(
        manifest_input_contract=node_row["input_contract"] if node_row else None,
        parent_locked_keys=parent_locked_keys,
        locked_functional_config=payload.locked_functional_config,
        exposed_params=payload.exposed_params,
    )

    now = _now_iso()
    tool = TenantToolDB(
        customer_id=tenant_id,
        parent_resource_id=parent["id"],
        # Keep NULL when unset so tools live-inherit category changes from parent Tier-1 Resource.
        category_id=payload.category_id or None,
        slug=slug,
        name=payload.name.strip(),
        description=payload.description,
        author_id=str(current_user.id),
        visibility=payload.visibility,
        lifecycle_status=payload.lifecycle_status,
        active_version_number=1,
        risk_level=payload.risk_level,
        hitl_policy=payload.hitl_policy,
        default_sla_seconds=payload.default_sla_seconds,
        is_mcp_exposed=payload.is_mcp_exposed,
        is_enabled=True,
        created_at=now,
        updated_at=now,
    )
    db.add(tool)
    await db.flush()

    v1 = ToolVersionDB(
        tool_id=tool.id,
        version_number=1,
        locked_functional_config=dict(payload.locked_functional_config or {}),
        exposed_input_schema=exposed_schema,
        output_schema=node_row["output_contract"] if node_row else None,
        is_breaking_change=False,
        changelog=payload.changelog or "Initial version",
        published_by=str(current_user.id),
        published_at=now,
    )
    db.add(v1)
    await db.commit()

    return await get_v2_tool(db, current_user, tool.id, tenant_id)


async def get_v2_tool(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    requested_customer_id: Optional[str] = None,
) -> TenantToolDetailResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    row = (
        await db.execute(
            select(
                TenantToolDB.id,
                TenantToolDB.customer_id,
                TenantToolDB.parent_resource_id,
                TenantToolDB.category_id,
                TenantToolDB.slug,
                TenantToolDB.name,
                TenantToolDB.description,
                TenantToolDB.author_id,
                TenantToolDB.visibility,
                TenantToolDB.lifecycle_status,
                TenantToolDB.active_version_number,
                TenantToolDB.risk_level,
                TenantToolDB.hitl_policy,
                TenantToolDB.default_sla_seconds,
                TenantToolDB.is_mcp_exposed,
                TenantToolDB.is_enabled,
                TenantToolDB.created_at,
                TenantToolDB.updated_at,
            ).where(
                TenantToolDB.id == tool_id,
                TenantToolDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Tool not found")

    parent = (
        await db.execute(
            select(
                TenantNodeConfigDB.slug,
                TenantNodeConfigDB.name,
                TenantNodeConfigDB.base_node_name,
                TenantNodeConfigDB.category_id,
            ).where(TenantNodeConfigDB.id == row["parent_resource_id"])
        )
    ).mappings().first()

    own_cat_id = row["category_id"]
    parent_cat_id = parent["category_id"] if parent else None
    effective_cat_id = own_cat_id or parent_cat_id
    cat_label = None
    if effective_cat_id:
        cat_row = (
            await db.execute(
                select(CategoryDB.label, CategoryDB.group).where(CategoryDB.id == effective_cat_id)
            )
        ).first()
        if cat_row:
            cat_label = cat_row[0] or cat_row[1]

    author_name = None
    if row["author_id"]:
        u_row = (
            await db.execute(
                select(UserDB.name, UserDB.email_id).where(UserDB.id == row["author_id"])
            )
        ).first()
        if u_row:
            author_name = u_row[0] or u_row[1]

    v_rows = (
        await db.execute(
            select(
                ToolVersionDB.id,
                ToolVersionDB.version_number,
                ToolVersionDB.locked_functional_config,
                ToolVersionDB.exposed_input_schema,
                ToolVersionDB.output_schema,
                ToolVersionDB.is_breaking_change,
                ToolVersionDB.changelog,
                ToolVersionDB.published_by,
                ToolVersionDB.published_at,
            )
            .where(ToolVersionDB.tool_id == tool_id)
            .order_by(ToolVersionDB.version_number.desc())
        )
    ).mappings().all()

    versions = [
        ToolVersionSummary(
            id=v["id"],
            version_number=int(v["version_number"]),
            locked_functional_config=v["locked_functional_config"] or {},
            exposed_input_schema=v["exposed_input_schema"] or {},
            output_schema=v["output_schema"],
            is_breaking_change=bool(v["is_breaking_change"]),
            changelog=v["changelog"],
            published_by=v["published_by"],
            published_at=v["published_at"],
        )
        for v in v_rows
    ]
    active_ver = next(
        (v for v in versions if v.version_number == int(row["active_version_number"])),
        versions[0] if versions else None,
    )
    exposed_schema = active_ver.exposed_input_schema if active_ver else {}
    exposed_names = list((exposed_schema.get("properties") or {}).keys())

    return TenantToolDetailResponse(
        id=row["id"],
        customer_id=row["customer_id"],
        parent_resource_id=row["parent_resource_id"],
        parent_resource_slug=parent["slug"] if parent else None,
        parent_resource_name=parent["name"] if parent else None,
        base_node_name=parent["base_node_name"] if parent else None,
        category_id=effective_cat_id,
        category_label=cat_label,
        category_inherited=(own_cat_id is None and bool(parent_cat_id)),
        slug=row["slug"],
        name=row["name"],
        description=row["description"],
        author_id=row["author_id"],
        author_name=author_name,
        visibility=row["visibility"],
        lifecycle_status=row["lifecycle_status"],
        active_version_number=int(row["active_version_number"]),
        risk_level=row["risk_level"],
        hitl_policy=row["hitl_policy"],
        default_sla_seconds=row["default_sla_seconds"],
        is_mcp_exposed=bool(row["is_mcp_exposed"]),
        is_enabled=bool(row["is_enabled"]),
        exposed_param_names=exposed_names,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        active_version=active_ver,
        versions=versions,
        mcp_tool_spec=_build_mcp_tool_spec(row["slug"], row["description"], exposed_schema),
    )


async def update_v2_tool(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    payload: UpdateV2ToolRequest,
    requested_customer_id: Optional[str] = None,
) -> TenantToolDetailResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    tool = (
        await db.execute(
            select(TenantToolDB).where(
                TenantToolDB.id == tool_id,
                TenantToolDB.customer_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")

    is_admin = _is_tenant_admin(current_user) or _is_sys_admin(current_user)
    if not is_admin and str(tool.author_id) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Only the creator or Tenant Admin can edit this tool")

    if payload.hitl_policy is not None and payload.hitl_policy != tool.hitl_policy and not is_admin:
        raise HTTPException(status_code=403, detail="Only Tenant Admins can change hitl_policy")
    if payload.is_mcp_exposed is not None and payload.is_mcp_exposed != tool.is_mcp_exposed and not is_admin:
        raise HTTPException(status_code=403, detail="Only Tenant Admins can toggle MCP exposure")

    if payload.name is not None:
        tool.name = payload.name.strip()
    if payload.description is not None:
        tool.description = payload.description
    if "category_id" in payload.model_fields_set:
        tool.category_id = payload.category_id or None
    if payload.visibility is not None:
        tool.visibility = payload.visibility
    if payload.lifecycle_status is not None:
        tool.lifecycle_status = payload.lifecycle_status
    if payload.risk_level is not None:
        tool.risk_level = payload.risk_level
    if payload.hitl_policy is not None:
        tool.hitl_policy = payload.hitl_policy
    if payload.default_sla_seconds is not None:
        tool.default_sla_seconds = payload.default_sla_seconds
    if payload.is_mcp_exposed is not None:
        tool.is_mcp_exposed = payload.is_mcp_exposed
    if payload.is_enabled is not None:
        tool.is_enabled = payload.is_enabled

    now = _now_iso()
    # Create new immutable version when functional config or exposed params change
    if payload.locked_functional_config is not None or payload.exposed_params is not None:
        parent = (
            await db.execute(
                select(TenantNodeConfigDB.base_node_name, TenantNodeConfigDB.system_properties).where(
                    TenantNodeConfigDB.id == tool.parent_resource_id
                )
            )
        ).mappings().first()
        node_row = (
            await db.execute(
                select(NodeDB.input_contract, NodeDB.output_contract).where(
                    NodeDB.name == parent["base_node_name"]
                )
            )
        ).mappings().first()

        prev_ver = (
            await db.execute(
                select(ToolVersionDB).where(
                    ToolVersionDB.tool_id == tool.id,
                    ToolVersionDB.version_number == tool.active_version_number,
                )
            )
        ).scalar_one_or_none()

        new_locked = (
            dict(payload.locked_functional_config)
            if payload.locked_functional_config is not None
            else dict((prev_ver.locked_functional_config if prev_ver else {}) or {})
        )
        new_exposed_specs = payload.exposed_params if payload.exposed_params is not None else []
        new_schema = build_and_validate_exposed_schema(
            manifest_input_contract=node_row["input_contract"] if node_row else None,
            parent_locked_keys=set((parent["system_properties"] or {}).keys()),
            locked_functional_config=new_locked,
            exposed_params=new_exposed_specs,
        )
        is_breaking = _detect_breaking_change(
            prev_ver.exposed_input_schema if prev_ver else None,
            new_schema,
        )
        next_version_num = int(tool.active_version_number) + 1
        db.add(
            ToolVersionDB(
                tool_id=tool.id,
                version_number=next_version_num,
                locked_functional_config=new_locked,
                exposed_input_schema=new_schema,
                output_schema=node_row["output_contract"] if node_row else None,
                is_breaking_change=is_breaking,
                changelog=payload.changelog or f"Published v{next_version_num}",
                published_by=str(current_user.id),
                published_at=now,
            )
        )
        tool.active_version_number = next_version_num

    tool.updated_at = now
    await db.commit()
    return await get_v2_tool(db, current_user, tool.id, tenant_id)


async def delete_v2_tool(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    requested_customer_id: Optional[str] = None,
) -> DeleteV2ToolResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    tool_row = (
        await db.execute(
            select(TenantToolDB.id, TenantToolDB.author_id).where(
                TenantToolDB.id == tool_id,
                TenantToolDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not tool_row:
        raise HTTPException(status_code=404, detail="Tool not found")

    is_admin = _is_tenant_admin(current_user) or _is_sys_admin(current_user)
    if not is_admin and str(tool_row["author_id"]) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Only the creator or Tenant Admin can delete this tool")

    await db.execute(
        delete(TenantToolDB).where(
            TenantToolDB.id == tool_id,
            TenantToolDB.customer_id == tenant_id,
        )
    )
    await db.commit()
    return DeleteV2ToolResponse(id=tool_id, deleted=True)


async def _load_tool_execution_context(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    version_number: Optional[int] = None,
    requested_customer_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Load tool, live parent resource, entitlement kill-switch, tool version, and manifest fields once."""
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    tool = (
        await db.execute(
            select(
                TenantToolDB.id,
                TenantToolDB.slug,
                TenantToolDB.name,
                TenantToolDB.parent_resource_id,
                TenantToolDB.active_version_number,
                TenantToolDB.hitl_policy,
                TenantToolDB.default_sla_seconds,
                TenantToolDB.is_enabled,
            ).where(
                TenantToolDB.id == tool_id,
                TenantToolDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")
    if not tool["is_enabled"]:
        raise HTTPException(status_code=403, detail="Tool is disabled")

    parent = (
        await db.execute(
            select(
                TenantNodeConfigDB.id,
                TenantNodeConfigDB.base_node_name,
                TenantNodeConfigDB.is_enabled,
                TenantNodeConfigDB.default_properties,
                TenantNodeConfigDB.system_properties,
            ).where(
                TenantNodeConfigDB.id == tool["parent_resource_id"],
                TenantNodeConfigDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not parent or not parent["is_enabled"]:
        raise HTTPException(status_code=403, detail="Parent Tenant Resource is disabled")

    # Kill-switch cascade: check tenant entitlement on Base Node
    ent = (
        await db.execute(
            select(CustomerNodeDB.is_enabled).where(
                CustomerNodeDB.customer_id == tenant_id,
                CustomerNodeDB.node_name == parent["base_node_name"],
            )
        )
    ).scalar_one_or_none()
    if ent is False:
        raise HTTPException(status_code=403, detail="Base Node entitlement is disabled for this tenant")

    target_version = version_number or int(tool["active_version_number"])
    ver = (
        await db.execute(
            select(
                ToolVersionDB.version_number,
                ToolVersionDB.locked_functional_config,
                ToolVersionDB.exposed_input_schema,
            ).where(
                ToolVersionDB.tool_id == tool_id,
                ToolVersionDB.version_number == target_version,
            )
        )
    ).mappings().first()
    if not ver:
        raise HTTPException(status_code=404, detail=f"Tool version v{target_version} not found")

    node_row = (
        await db.execute(
            select(NodeDB.input_contract).where(NodeDB.name == parent["base_node_name"])
        )
    ).mappings().first()
    manifest_fields = _manifest_input_field_names(node_row["input_contract"] if node_row else None)

    return {
        "tenant_id": tenant_id,
        "tool": tool,
        "parent": parent,
        "ver": ver,
        "manifest_fields": manifest_fields,
    }


def _resolve_manifest_inputs_from_context(
    ctx: Dict[str, Any],
    runtime_inputs: Dict[str, Any],
) -> Dict[str, Any]:
    """Resolve `locked_functional_config` templates and unbound inputs into concrete manifest fields."""
    ver = ctx["ver"]
    manifest_fields: Set[str] = ctx["manifest_fields"]
    locked_cfg: Dict[str, Any] = dict(ver["locked_functional_config"] or {})
    exposed_schema: Dict[str, Any] = dict(ver["exposed_input_schema"] or {})
    required_params = exposed_schema.get("required") or []

    # Validate required runtime inputs ("" is a valid value; only absent keys or None are missing)
    missing = [p for p in required_params if p not in runtime_inputs or runtime_inputs[p] is None]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing required tool input(s): {missing}")

    resolved: Dict[str, Any] = {}
    template_params = extract_template_params(locked_cfg)
    has_manifest_params_obj = "params" in manifest_fields

    # 1. Apply locked functional fields (render templates recursively if Base Node does NOT have a `params` dict)
    for k, v in locked_cfg.items():
        if not has_manifest_params_obj:
            resolved[k] = _render_template_value(v, runtime_inputs)
        else:
            resolved[k] = v

    # 2. If Base Node has a `params` dict (e.g., MySQL), pack template placeholders into `params`
    if has_manifest_params_obj and template_params:
        packed_params = dict(resolved.get("params") or {}) if isinstance(resolved.get("params"), dict) else {}
        for p in template_params:
            if p in runtime_inputs:
                packed_params[p] = runtime_inputs[p]
        resolved["params"] = packed_params

    # 3. Direct manifest field exposure: copy unbound manifest inputs 1-to-1.
    #    Empty/null entries in locked_cfg (e.g. blank auto-populated form fields) do not lock the key;
    #    non-empty pinned values remain strictly un-overridable.
    for k, v in runtime_inputs.items():
        if k in manifest_fields and (k not in locked_cfg or locked_cfg.get(k) in (None, "")):
            resolved[k] = v

    return resolved


async def resolve_tool_runtime_payload(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    runtime_inputs: Dict[str, Any],
    version_number: Optional[int] = None,
    requested_customer_id: Optional[str] = None,
) -> ResolveToolRuntimeResponse:
    """
    Parameter-to-Manifest Runtime Bridge + Kill-Switch Cascade.
    Resolves live parent resource + tool version + runtime inputs into the Base Node's
    sacrosanct manifest `input_contract` payload (without leaking parent secrets).
    """
    ctx = await _load_tool_execution_context(
        db=db,
        current_user=current_user,
        tool_id=tool_id,
        version_number=version_number,
        requested_customer_id=requested_customer_id,
    )
    resolved = _resolve_manifest_inputs_from_context(ctx, runtime_inputs)
    tool = ctx["tool"]
    parent = ctx["parent"]
    ver = ctx["ver"]
    return ResolveToolRuntimeResponse(
        tool_id=tool_id,
        version_number=int(ver["version_number"]),
        base_node_name=parent["base_node_name"],
        resolved_manifest_inputs=resolved,
        effective_hitl_required=(tool["hitl_policy"] == "ADMIN_REQUIRED"),
        effective_sla_seconds=tool["default_sla_seconds"],
    )


def _resolve_executable_base_node(base_node_name: str):
    """Look up a Base Node in NodesRegistry, with safe lazy fallback for built-in SQLite in tests."""
    node = NodesRegistry.get_node(base_node_name)
    if node is not None:
        return node
    if base_node_name == "sqlite_query_executor":
        from app.nodes.built_in.databases.sqlite.sqlite_node import SQLiteDBExecutor

        return SQLiteDBExecutor(name="sqlite_query_executor")
    return None


async def execute_v2_tool_direct(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    manifest_inputs: Dict[str, Any],
    version_number: Optional[int] = None,
    requested_customer_id: Optional[str] = None,
    source: str = "studio_api",
    bypass_hitl: bool = False,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    raw_input_payload: Optional[Dict[str, Any]] = None,
) -> ExecuteV2ToolResponse:
    """
    Method 1 (direct execution): executes a Tier-2 Versioned Tool with concrete manifest input
    values. Performs NO `:param` / `{{param}}` template substitution or `params` packing.
    Called directly by the Studio Test Window and delegated to by `execute_v2_tool`.
    Never leaks parent `system_properties` to the caller.
    """
    if ctx is None:
        ctx = await _load_tool_execution_context(
            db=db,
            current_user=current_user,
            tool_id=tool_id,
            version_number=version_number,
            requested_customer_id=requested_customer_id,
        )

    tenant_id: str = ctx["tenant_id"]
    tool = ctx["tool"]
    parent = ctx["parent"]
    ver = ctx["ver"]
    ver_number = int(ver["version_number"])
    base_node_name: str = parent["base_node_name"]
    effective_hitl_required = tool["hitl_policy"] == "ADMIN_REQUIRED"
    effective_sla_seconds = tool["default_sla_seconds"]
    logged_input = manifest_inputs if raw_input_payload is None else raw_input_payload

    from app.core.telemetry import telemetry_span

    auth_method = "api_key" if getattr(current_user, "api_key_id", None) else "jwt"
    async with telemetry_span(
        f"tool.execute:{tool['slug']}",
        span_type="tool",
        customer_id=tenant_id,
        user_id=current_user.id,
        auth_method=auth_method,
        entity_type="tool",
        entity_id=tool_id,
        entity_slug=tool["slug"],
        entity_name=tool["name"],
        entity_version=ver_number,
        base_node_name=base_node_name,
        source=source,
        input_payload=logged_input or {},
        metadata={
            "parent_resource_id": tool["parent_resource_id"],
            "resolved_manifest_inputs": manifest_inputs,
            "bypass_hitl": bypass_hitl,
        },
    ) as tool_sp:
        if effective_hitl_required and not bypass_hitl:
            from app.api.studio.approvals_schemas import CreatePendingActionRequest
            from app.api.studio.approvals_service import create_pending_action

            sla_seconds = effective_sla_seconds or 1800
            created_pa = await create_pending_action(
                db,
                current_user,
                CreatePendingActionRequest(
                    action_type="RUNTIME_EXECUTION",
                    workflow_id=None,
                    workflow_name=f"Direct ({source})",
                    run_id=tool_sp.trace_id,
                    tool_id=tool_id,
                    tool_slug=tool["slug"],
                    tool_version_number=ver_number,
                    summary=f"{tool['name']} ({tool['slug']}) invoked via {source} requires Human Approval",
                    proposed_payload=dict(logged_input or {}),
                    sla_seconds=sla_seconds,
                    customer_id=tenant_id,
                ),
            )
            hitl_out = {
                "status": "PAUSED_HITL",
                "message": f"Action '{tool['name']}' requires human approval before execution.",
                "pending_action_id": created_pa.id,
                "short_code": created_pa.short_code,
                "sla_seconds": sla_seconds,
            }
            tool_sp.set_status("paused_hitl")
            tool_sp.set_hitl(created_pa.id)
            tool_sp.set_output(hitl_out)
            return ExecuteV2ToolResponse(
                tool_id=tool_id,
                tool_slug=tool["slug"],
                version_number=ver_number,
                base_node_name=base_node_name,
                status="paused_hitl",
                output=hitl_out,
                pending_action_id=created_pa.id,
                pending_action_short_code=created_pa.short_code,
                sla_seconds=sla_seconds,
            )

        # Merge parent defaults < locked system_properties (one-way narrowing; never returned)
        node_config: Dict[str, Any] = {}
        if isinstance(parent["default_properties"], dict):
            node_config.update(parent["default_properties"])
        if isinstance(parent["system_properties"], dict):
            node_config.update(parent["system_properties"])

        base_node = _resolve_executable_base_node(base_node_name)
        if base_node is None:
            raise HTTPException(
                status_code=404,
                detail=f"Executable Base Node '{base_node_name}' is not loaded in NodesRegistry",
            )

        node_inp = NodeInput(
            trace_id=tool_sp.trace_id,
            data=json.dumps(manifest_inputs, default=str),
            config=node_config,
            context={
                "customer_id": tenant_id,
                "user_id": str(current_user.id),
                "source": source,
                "tool_id": tool_id,
                "tool_slug": tool["slug"],
                "tool_version": ver_number,
            },
        )

        t0 = time.perf_counter()
        try:
            res = await base_node.run(node_inp)
        except Exception as exc:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            tool_sp.set_error(str(exc), error_type=type(exc).__name__)
            logger.error("v2_tool_execution_exception", tool_slug=tool["slug"], error=str(exc))
            return ExecuteV2ToolResponse(
                tool_id=tool_id,
                tool_slug=tool["slug"],
                version_number=ver_number,
                base_node_name=base_node_name,
                status="failed",
                error=str(exc),
                latency_ms=elapsed,
            )
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)

        out_val: Any = res.response
        if out_val is None and res.data:
            try:
                out_val = json.loads(res.data) if isinstance(res.data, str) else res.data
            except Exception:
                out_val = res.data

        ok = res.status == "success" and not res.error_message and not res.violations
        err_msg = res.error_message or ("; ".join(str(v) for v in (res.violations or [])) or None)
        tool_sp.set_output(out_val)
        if res.violations:
            tool_sp.set_violations(res.violations)
        if not ok:
            tool_sp.set_error(err_msg or "Tool execution failed", error_type="ToolExecutionError")
        else:
            tool_sp.set_status("completed")

        return ExecuteV2ToolResponse(
            tool_id=tool_id,
            tool_slug=tool["slug"],
            version_number=ver_number,
            base_node_name=base_node_name,
            status="completed" if ok else "failed",
            output=out_val,
            error=err_msg,
            latency_ms=elapsed,
        )


async def execute_v2_tool(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    runtime_inputs: Dict[str, Any],
    version_number: Optional[int] = None,
    requested_customer_id: Optional[str] = None,
    source: str = "studio_v2",
    bypass_hitl: bool = False,
) -> ExecuteV2ToolResponse:
    """
    Method 2 (manifest-resolved execution): resolves `:param` / `{{param}}` templates and
    `exposed_input_schema` bindings against `locked_functional_config`, then delegates to
    `execute_v2_tool_direct` (Method 1). Used by agent, MCP, and HITL-approved runs.
    """
    ctx = await _load_tool_execution_context(
        db=db,
        current_user=current_user,
        tool_id=tool_id,
        version_number=version_number,
        requested_customer_id=requested_customer_id,
    )
    resolved_inputs = _resolve_manifest_inputs_from_context(ctx, runtime_inputs)
    return await execute_v2_tool_direct(
        db=db,
        current_user=current_user,
        tool_id=tool_id,
        manifest_inputs=resolved_inputs,
        version_number=version_number,
        requested_customer_id=requested_customer_id,
        source=source,
        bypass_hitl=bypass_hitl,
        ctx=ctx,
        raw_input_payload=runtime_inputs,
    )


async def execute_runnable_resource(
    db: AsyncSession,
    current_user: User,
    resource_id: str,
    runtime_inputs: Dict[str, Any],
    requested_customer_id: Optional[str] = None,
    source: str = "agent",
) -> ExecuteV2ToolResponse:
    """
    Executes a `RUNNABLE` Tier-1 TenantResource directly against its Base Node
    with kill-switch cascade and secret-safe property inheritance.
    """
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    res_row = (
        await db.execute(
            select(
                TenantNodeConfigDB.id,
                TenantNodeConfigDB.slug,
                TenantNodeConfigDB.name,
                TenantNodeConfigDB.base_node_name,
                TenantNodeConfigDB.resource_mode,
                TenantNodeConfigDB.is_enabled,
                TenantNodeConfigDB.default_properties,
                TenantNodeConfigDB.system_properties,
            ).where(
                TenantNodeConfigDB.id == resource_id,
                TenantNodeConfigDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not res_row:
        raise HTTPException(status_code=404, detail="Resource not found")
    if not res_row["is_enabled"]:
        raise HTTPException(status_code=403, detail="Tenant Resource is disabled")
    if res_row["resource_mode"] != "RUNNABLE":
        raise HTTPException(status_code=400, detail="Only RUNNABLE resources can be executed directly")

    ent = (
        await db.execute(
            select(CustomerNodeDB.is_enabled).where(
                CustomerNodeDB.customer_id == tenant_id,
                CustomerNodeDB.node_name == res_row["base_node_name"],
            )
        )
    ).scalar_one_or_none()
    if ent is False:
        raise HTTPException(status_code=403, detail="Base Node entitlement is disabled for this tenant")

    node_config: Dict[str, Any] = {}
    if isinstance(res_row["default_properties"], dict):
        node_config.update(res_row["default_properties"])
    if isinstance(res_row["system_properties"], dict):
        node_config.update(res_row["system_properties"])

    base_node = _resolve_executable_base_node(res_row["base_node_name"])
    if base_node is None:
        raise HTTPException(
            status_code=404,
            detail=f"Executable Base Node '{res_row['base_node_name']}' is not loaded in NodesRegistry",
        )

    from app.core.telemetry import telemetry_span

    auth_method = "api_key" if getattr(current_user, "api_key_id", None) else "jwt"
    async with telemetry_span(
        f"resource.execute:{res_row['slug']}",
        span_type="resource",
        customer_id=tenant_id,
        user_id=current_user.id,
        auth_method=auth_method,
        entity_type="resource",
        entity_id=resource_id,
        entity_slug=res_row["slug"],
        entity_name=res_row["name"],
        entity_version=1,
        base_node_name=res_row["base_node_name"],
        source=source,
        input_payload=runtime_inputs or {},
        metadata={"config_keys": sorted(node_config.keys())},
    ) as res_sp:
        node_inp = NodeInput(
            trace_id=res_sp.trace_id,
            data=json.dumps(runtime_inputs or {}, default=str),
            config=node_config,
            context={
                "customer_id": tenant_id,
                "user_id": str(current_user.id),
                "source": source,
                "resource_id": resource_id,
                "resource_slug": res_row["slug"],
            },
        )

        t0 = time.perf_counter()
        try:
            res = await base_node.run(node_inp)
        except Exception as exc:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            res_sp.set_error(str(exc), error_type=type(exc).__name__)
            logger.error("runnable_resource_execution_exception", resource_slug=res_row["slug"], error=str(exc))
            return ExecuteV2ToolResponse(
                tool_id=resource_id,
                tool_slug=res_row["slug"],
                version_number=1,
                base_node_name=res_row["base_node_name"],
                status="failed",
                error=str(exc),
                latency_ms=elapsed,
            )
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)

        out_val: Any = res.response
        if out_val is None and res.data:
            try:
                out_val = json.loads(res.data) if isinstance(res.data, str) else res.data
            except Exception:
                out_val = res.data

        ok = res.status == "success" and not res.error_message and not res.violations
        err_msg = res.error_message or ("; ".join(str(v) for v in (res.violations or [])) or None)
        res_sp.set_output(out_val)
        if res.violations:
            res_sp.set_violations(res.violations)
        if not ok:
            res_sp.set_error(err_msg or "Resource execution failed", error_type="ResourceExecutionError")
        else:
            res_sp.set_status("completed")

        return ExecuteV2ToolResponse(
            tool_id=resource_id,
            tool_slug=res_row["slug"],
            version_number=1,
            base_node_name=res_row["base_node_name"],
            status="completed" if ok else "failed",
            output=out_val,
            error=err_msg,
            latency_ms=elapsed,
        )


async def list_mcp_v2_tools(
    db: AsyncSession,
    current_user: User,
    requested_customer_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Returns Anthropic MCP tool specs for all enabled, published, `is_mcp_exposed=True`
    Tier-2 `tenant_tools` whose parent Tier-1 Resource and Base Node entitlement are enabled.
    """
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    rows = (
        await db.execute(
            select(
                TenantToolDB.id,
                TenantToolDB.slug,
                TenantToolDB.name,
                TenantToolDB.description,
                TenantToolDB.active_version_number,
                TenantNodeConfigDB.base_node_name,
            )
            .join(TenantNodeConfigDB, TenantNodeConfigDB.id == TenantToolDB.parent_resource_id)
            .where(
                TenantToolDB.customer_id == tenant_id,
                TenantToolDB.is_enabled.is_(True),
                TenantToolDB.is_mcp_exposed.is_(True),
                TenantToolDB.lifecycle_status == "PUBLISHED",
                TenantNodeConfigDB.is_enabled.is_(True),
            )
            .order_by(TenantToolDB.slug.asc())
        )
    ).mappings().all()

    if not rows:
        return []

    # Check Base Node entitlements in one batched query
    base_names = list({r["base_node_name"] for r in rows})
    ent_rows = (
        await db.execute(
            select(CustomerNodeDB.node_name, CustomerNodeDB.is_enabled).where(
                CustomerNodeDB.customer_id == tenant_id,
                CustomerNodeDB.node_name.in_(base_names),
            )
        )
    ).all()
    disabled_bases = {name for name, enabled in ent_rows if enabled is False}

    tool_ids = [r["id"] for r in rows]
    ver_rows = (
        await db.execute(
            select(
                ToolVersionDB.tool_id,
                ToolVersionDB.version_number,
                ToolVersionDB.exposed_input_schema,
            ).where(ToolVersionDB.tool_id.in_(tool_ids))
        )
    ).mappings().all()
    ver_map = {(v["tool_id"], int(v["version_number"])): v["exposed_input_schema"] for v in ver_rows}

    specs: List[Dict[str, Any]] = []
    for r in rows:
        if r["base_node_name"] in disabled_bases:
            continue
        exposed = ver_map.get((r["id"], int(r["active_version_number"]))) or {}
        specs.append(
            _build_mcp_tool_spec(
                slug=r["slug"],
                description=r["description"] or r["name"],
                exposed_input_schema=exposed,
            )
        )
    return specs


async def execute_mcp_v2_tool(
    db: AsyncSession,
    current_user: User,
    tool_slug: str,
    arguments: Dict[str, Any],
    requested_customer_id: Optional[str] = None,
) -> Optional[ExecuteV2ToolResponse]:
    """
    Looks up an `is_mcp_exposed=True` PUBLISHED Tier-2 tool by slug for the caller's tenant
    and executes it (or pauses for HITL if `hitl_policy == 'ADMIN_REQUIRED'`).
    Returns None if no matching Tier-2 tool exists so caller can fall back to legacy tools.
    """
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    row = (
        await db.execute(
            select(TenantToolDB.id, TenantToolDB.is_enabled, TenantToolDB.lifecycle_status, TenantToolDB.is_mcp_exposed)
            .where(
                TenantToolDB.customer_id == tenant_id,
                TenantToolDB.slug == tool_slug,
            )
        )
    ).mappings().first()
    if not row:
        return None
    if not row["is_enabled"] or not row["is_mcp_exposed"] or row["lifecycle_status"] != "PUBLISHED":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Tool '{tool_slug}' is not exposed or is disabled")

    return await execute_v2_tool(
        db=db,
        current_user=current_user,
        tool_id=row["id"],
        runtime_inputs=dict(arguments or {}),
        requested_customer_id=tenant_id,
        source="mcp",
        bypass_hitl=False,
    )
