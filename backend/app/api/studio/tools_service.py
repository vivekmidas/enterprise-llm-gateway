"""
Service layer for Single-Purpose Configured Tools & Anthropic MCP Tool Specs (STORY-AGENT-002).

Engineering guarantees:
- Strict tenant isolation & IDOR prevention on all reads/writes/deletes.
- Explicit SQLAlchemy column projection (zero `SELECT *`).
- Secret protection: `workflow_designer` inherits masked parent Base Node secrets and cannot
  view or overwrite secret `user_properties`.
- Canonical `CategoryDB` validation on every create/update.
- In-memory `NodesRegistry` synchronization + Redis `studio_cache` invalidation on mutations.
"""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

import structlog
from fastapi import HTTPException, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.schemas import (
    BaseToolBlueprintResponse,
    CloneConfiguredToolRequest,
    ConfiguredToolDetailResponse,
    CreateConfiguredToolRequest,
    DeleteConfiguredToolResponse,
    StudioCategoryOption,
    StudioConfiguredToolSummary,
    TestConfiguredToolRequest,
    TestConfiguredToolResponse,
    ToggleConfiguredToolMcpRequest,
    ToolParameterBinding,
    ToolPropertyField,
    UpdateConfiguredToolRequest,
)
from app.core.cache import studio_cache
from app.core.types.common import NodeInput
from app.core.types.users import User
from app.models.db_models import (
    CategoryDB,
    CustomerNodeDB,
    NodeDB,
    WorkflowDB,
    WorkflowNodeDB,
)
from app.nodes.properties import (
    get_secret_non_admin_keys,
    normalize_choice_entry,
    property_entries_to_dict,
)
from app.nodes.registry import LazyPluginNode, NodesRegistry

logger = structlog.get_logger(__name__)

MASKED_SECRET = "••••••••"
TOOL_SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
INTERNAL_SKIP_PROP_KEYS = {"allow_node_testing", "show_in_palette", "__base_node__"}


def _is_sys_admin(user: User) -> bool:
    return (
        ((user.role or "").lower() == "system_admin" or (getattr(user, "role_type", None) or "").lower() == "system_admin")
        and not getattr(user, "api_key_id", None)
    )


def _is_ten_admin(user: User) -> bool:
    return (
        (user.role or "").lower() in ("tenant_admin", "admin")
        or (getattr(user, "role_type", None) or "").lower() == "tenant_admin"
    )


def _resolve_scope_tenant(current_user: User, requested_customer_id: Optional[str]) -> Optional[str]:
    cleaned = (
        str(requested_customer_id).strip()
        if requested_customer_id is not None
        and str(requested_customer_id).strip() not in ("", "all", "null", "undefined", "NaN")
        else None
    )
    if _is_sys_admin(current_user):
        return cleaned
    return str(current_user.customer_id) if current_user.customer_id is not None else None


def _non_empty_prop_dict(raw_props: Any) -> Dict[str, Any]:
    """Extracts non-empty property values so unset secret entries never shadow parent tenant credentials."""
    return {
        k: v
        for k, v in property_entries_to_dict(raw_props).items()
        if v not in (None, "", MASKED_SECRET)
    }


def is_sensitive_property_key(key: str, prop_type: str = "") -> bool:
    if str(prop_type or "").lower() in {"password", "secret"}:
        return True
    k = str(key or "").lower()
    return any(
        token in k
        for token in (
            "password",
            "token",
            "apikey",
            "api_key",
            "secret",
            "auth_token",
            "secret_key",
            "private_key",
            "client_secret",
        )
    )


def normalize_tool_slug(raw_slug: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", (raw_slug or "").strip()).strip("_").lower()
    if cleaned and not cleaned[0].isalpha():
        cleaned = f"t_{cleaned}"
    cleaned = cleaned[:64]
    if not TOOL_SLUG_PATTERN.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid tool_slug: must be 2–64 lowercase letters, digits, or underscores starting with a letter.",
        )
    return cleaned


def build_internal_tool_node_name(tool_slug: str, customer_id: Optional[str]) -> str:
    if not customer_id:
        return f"tool_global_{tool_slug}"
    prefix = re.sub(r"[^a-z0-9]", "", str(customer_id).lower())[:10] or "tenant"
    return f"tool_{prefix}_{tool_slug}"


async def load_categories_list(db: AsyncSession) -> Tuple[List[StudioCategoryOption], Dict[str, StudioCategoryOption]]:
    rows = (
        await db.execute(
            select(
                CategoryDB.id,
                CategoryDB.group,
                CategoryDB.label,
                CategoryDB.icon,
                CategoryDB.color,
                CategoryDB.description,
            ).order_by(CategoryDB.label.asc(), CategoryDB.id.asc())
        )
    ).mappings().all()
    items: List[StudioCategoryOption] = []
    by_id: Dict[str, StudioCategoryOption] = {}
    for r in rows:
        cid = str(r["id"])
        opt = StudioCategoryOption(
            id=cid,
            group=r["group"],
            label=str(r["label"] or r["group"] or cid),
            icon=r["icon"],
            color=r["color"],
            description=r["description"],
        )
        items.append(opt)
        by_id[cid] = opt
    return items, by_id


def _normalize_json_type(raw_type: str) -> str:
    t = str(raw_type or "string").strip().lower()
    if t in ("int", "integer"):
        return "integer"
    if t in ("float", "double", "number", "numeric"):
        return "number"
    if t in ("bool", "boolean"):
        return "boolean"
    if t in ("array", "list"):
        return "array"
    if t in ("object", "dict", "json"):
        return "object"
    return "string"


def extract_parameter_bindings(
    base_input_contract: Any,
    narrowed_input_contract: Optional[Dict[str, Any]] = None,
    locked_inputs: Optional[Dict[str, Any]] = None,
) -> List[ToolParameterBinding]:
    """
    Extracts structured parameter binding rows from a Base Node's `input_contract`
    (supporting both `{"rules": [...]}` and JSON Schema `{"properties": {...}}`),
    overlaying any saved `locked_inputs` and narrowed dynamic descriptions/defaults.
    """
    contract = base_input_contract if isinstance(base_input_contract, dict) else {}
    locked_map = locked_inputs if isinstance(locked_inputs, dict) else {}
    narrowed = narrowed_input_contract if isinstance(narrowed_input_contract, dict) else None

    narrowed_by_name: Dict[str, Dict[str, Any]] = {}
    narrowed_required: set[str] = set()
    if narrowed is not None:
        if isinstance(narrowed.get("rules"), list):
            for r in narrowed["rules"]:
                if isinstance(r, dict):
                    fn = str(r.get("field_name") or r.get("field") or r.get("name") or "")
                    if fn:
                        narrowed_by_name[fn] = r
                        if r.get("required"):
                            narrowed_required.add(fn)
        elif isinstance(narrowed.get("properties"), dict):
            req_list = narrowed.get("required") if isinstance(narrowed.get("required"), list) else []
            narrowed_required = {str(x) for x in req_list}
            for fn, fdef in narrowed["properties"].items():
                if isinstance(fdef, dict):
                    narrowed_by_name[str(fn)] = fdef

    bindings: List[ToolParameterBinding] = []

    if isinstance(contract.get("rules"), list):
        for r in contract["rules"]:
            if not isinstance(r, dict):
                continue
            fname = str(r.get("field_name") or r.get("field") or r.get("name") or "").strip()
            if not fname:
                continue
            ftype = str(r.get("field_type") or r.get("type") or "string")
            allowed = r.get("allowed_values") or r.get("enum") or []
            if not isinstance(allowed, list):
                allowed = []
            is_locked = fname in locked_map
            n_entry = narrowed_by_name.get(fname, {})
            desc = str(n_entry.get("description") or r.get("description") or "")
            req = bool(fname in narrowed_required) if narrowed is not None and not is_locked else bool(r.get("required", False))
            default_val = n_entry.get("default", r.get("default"))
            bindings.append(
                ToolParameterBinding(
                    field_name=fname,
                    field_type=ftype,
                    mode="locked" if is_locked else "dynamic",
                    locked_value=locked_map.get(fname) if is_locked else None,
                    description=desc,
                    required=False if is_locked else req,
                    default_value=None if is_locked else default_val,
                    allowed_values=allowed,
                )
            )
    elif isinstance(contract.get("properties"), dict):
        base_req = {
            str(x) for x in (contract.get("required") if isinstance(contract.get("required"), list) else [])
        }
        for fname_raw, fdef in contract["properties"].items():
            fname = str(fname_raw).strip()
            if not fname or fname == "request":
                continue
            fdict = fdef if isinstance(fdef, dict) else {"type": str(fdef or "string")}
            ftype = str(fdict.get("type") or "string")
            allowed = fdict.get("enum") or fdict.get("allowed_values") or []
            if not isinstance(allowed, list):
                allowed = []
            is_locked = fname in locked_map
            n_entry = narrowed_by_name.get(fname, {})
            desc = str(n_entry.get("description") or fdict.get("description") or "")
            req = (
                bool(fname in narrowed_required)
                if narrowed is not None and not is_locked
                else (fname in base_req)
            )
            default_val = n_entry.get("default", fdict.get("default"))
            bindings.append(
                ToolParameterBinding(
                    field_name=fname,
                    field_type=ftype,
                    mode="locked" if is_locked else "dynamic",
                    locked_value=locked_map.get(fname) if is_locked else None,
                    description=desc,
                    required=False if is_locked else req,
                    default_value=None if is_locked else default_val,
                    allowed_values=allowed,
                )
            )

    return bindings


def _coerce_typed_value(val: Any, field_type: str) -> Any:
    if val is None or val == "":
        return val
    norm_t = _normalize_json_type(field_type)
    if norm_t == "integer" and not isinstance(val, bool):
        try:
            return int(val)
        except Exception:
            return val
    if norm_t == "number" and not isinstance(val, bool):
        try:
            return float(val)
        except Exception:
            return val
    if norm_t == "boolean":
        if isinstance(val, bool):
            return val
        if str(val).strip().lower() in ("true", "1", "yes"):
            return True
        if str(val).strip().lower() in ("false", "0", "no"):
            return False
    if norm_t in ("object", "array") and isinstance(val, str):
        stripped = val.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                return json.loads(stripped)
            except Exception:
                return val
    return val


def _extract_required_input_fields(base_contract: Dict[str, Any]) -> set[str]:
    """Return field names marked required in Base Node manifest `input_contract` (rules or JSON Schema)."""
    required: set[str] = set()
    if isinstance(base_contract.get("rules"), list):
        for r in base_contract["rules"]:
            if isinstance(r, dict) and r.get("required") is True:
                fname = str(r.get("field_name") or r.get("field") or r.get("name") or "").strip()
                if fname:
                    required.add(fname)
    if isinstance(base_contract.get("required"), list):
        for fname in base_contract["required"]:
            if isinstance(fname, str) and fname.strip():
                required.add(fname.strip())
    return required


def compile_bindings_to_contract_and_locks(
    base_input_contract: Any,
    bindings: List[ToolParameterBinding],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Compiles designer parameter bindings into:
    1. `narrowed_input_contract` containing ONLY `dynamic` fields (preserving base schema format).
    2. `locked_inputs` dictionary containing fixed values for `locked` fields.
    """
    base_contract = base_input_contract if isinstance(base_input_contract, dict) else {}
    if not bindings:
        # Default: keep all base parameters dynamic when caller sends empty bindings list
        bindings = extract_parameter_bindings(base_contract)

    # Required Base Node manifest input_contract fields cannot be deleted/omitted
    required_manifest_fields = _extract_required_input_fields(base_contract)
    provided_fields = {b.field_name for b in bindings if b.field_name}
    missing_required = required_manifest_fields - provided_fields
    if missing_required:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Missing required manifest input_contract field(s): {sorted(missing_required)}. "
                "Required Base Node inputs cannot be deleted — keep them dynamic or lock a value."
            ),
        )

    locked_inputs: Dict[str, Any] = {}
    dynamic_bindings: List[ToolParameterBinding] = []

    for b in bindings:
        if b.mode == "locked":
            locked_inputs[b.field_name] = _coerce_typed_value(b.locked_value, b.field_type)
        else:
            dynamic_bindings.append(b)

    if isinstance(base_contract.get("rules"), list):
        base_rules_map = {
            str(r.get("field_name") or r.get("field") or r.get("name")): dict(r)
            for r in base_contract["rules"]
            if isinstance(r, dict) and (r.get("field_name") or r.get("field") or r.get("name"))
        }
        new_rules: List[Dict[str, Any]] = []
        for dbind in dynamic_bindings:
            rule = copy.deepcopy(base_rules_map.get(dbind.field_name, {
                "field_name": dbind.field_name,
                "field_type": dbind.field_type,
            }))
            rule["field_name"] = dbind.field_name
            rule["field_type"] = rule.get("field_type") or dbind.field_type
            # Manifest-required fields cannot be downgraded to optional
            rule["required"] = True if dbind.field_name in required_manifest_fields else bool(dbind.required)
            if dbind.description:
                rule["description"] = dbind.description
            if dbind.default_value is not None and dbind.default_value != "":
                rule["default"] = _coerce_typed_value(dbind.default_value, dbind.field_type)
            elif "default" in rule and dbind.default_value in (None, ""):
                rule.pop("default", None)
            if dbind.allowed_values:
                rule["allowed_values"] = list(dbind.allowed_values)
            new_rules.append(rule)
        narrowed = {**copy.deepcopy(base_contract), "rules": new_rules}
        return narrowed, locked_inputs

    # Standard JSON Schema object contract
    base_props = base_contract.get("properties") if isinstance(base_contract.get("properties"), dict) else {}
    new_props: Dict[str, Any] = {}
    new_req: List[str] = []
    for dbind in dynamic_bindings:
        existing_prop = base_props.get(dbind.field_name)
        prop_def = copy.deepcopy(existing_prop) if isinstance(existing_prop, dict) else {
            "type": _normalize_json_type(dbind.field_type)
        }
        prop_def.setdefault("type", _normalize_json_type(dbind.field_type))
        if dbind.description:
            prop_def["description"] = dbind.description
        if dbind.default_value is not None and dbind.default_value != "":
            prop_def["default"] = _coerce_typed_value(dbind.default_value, dbind.field_type)
        elif "default" in prop_def and dbind.default_value in (None, ""):
            prop_def.pop("default", None)
        if dbind.allowed_values:
            prop_def["enum"] = list(dbind.allowed_values)
        new_props[dbind.field_name] = prop_def
        if dbind.required or dbind.field_name in required_manifest_fields:
            new_req.append(dbind.field_name)

    narrowed_schema: Dict[str, Any] = {
        "type": "object",
        "properties": new_props,
    }
    if new_req:
        narrowed_schema["required"] = new_req
    if "additionalProperties" in base_contract:
        narrowed_schema["additionalProperties"] = base_contract["additionalProperties"]
    return narrowed_schema, locked_inputs


def contract_to_json_schema(input_contract: Any) -> Dict[str, Any]:
    """Converts any Gateway `input_contract` (`rules` or JSON Schema) into strict JSON Schema `inputSchema`."""
    contract = input_contract if isinstance(input_contract, dict) else {}
    if isinstance(contract.get("rules"), list):
        props: Dict[str, Any] = {}
        req: List[str] = []
        for r in contract["rules"]:
            if not isinstance(r, dict):
                continue
            fname = str(r.get("field_name") or r.get("field") or r.get("name") or "").strip()
            if not fname:
                continue
            json_type = _normalize_json_type(str(r.get("field_type") or r.get("type") or "string"))
            pdef: Dict[str, Any] = {"type": json_type}
            if json_type == "array":
                pdef["items"] = {"type": "string"}
            if r.get("description"):
                pdef["description"] = str(r["description"])
            if r.get("default") is not None and r.get("default") != "":
                pdef["default"] = r["default"]
            allowed = r.get("allowed_values") or r.get("enum")
            if isinstance(allowed, list) and allowed:
                pdef["enum"] = allowed
            props[fname] = pdef
            if r.get("required"):
                req.append(fname)
        schema: Dict[str, Any] = {"type": "object", "properties": props}
        if req:
            schema["required"] = req
        return schema

    props_raw = contract.get("properties") if isinstance(contract.get("properties"), dict) else {}
    clean_props: Dict[str, Any] = {}
    for fname, fdef in props_raw.items():
        if str(fname) == "request":
            continue
        if isinstance(fdef, dict):
            entry = copy.deepcopy(fdef)
            entry["type"] = _normalize_json_type(str(entry.get("type") or "string"))
            if entry["type"] == "array" and "items" not in entry:
                entry["items"] = {"type": "string"}
            clean_props[str(fname)] = entry
        else:
            clean_props[str(fname)] = {"type": _normalize_json_type(str(fdef or "string"))}

    req_raw = [str(x) for x in (contract.get("required") or []) if str(x) in clean_props]
    out_schema: Dict[str, Any] = {"type": "object", "properties": clean_props}
    if req_raw:
        out_schema["required"] = req_raw
    return out_schema


def build_anthropic_mcp_tool_spec(
    tool_slug: str,
    description: str,
    input_contract: Any,
) -> Dict[str, Any]:
    """
    Compiles canonical Anthropic Model Context Protocol (MCP) `Tool` descriptor
    (`{ name, description, inputSchema }`).
    """
    return {
        "name": tool_slug,
        "description": description or f"Execute {tool_slug}",
        "inputSchema": contract_to_json_schema(input_contract),
    }


def build_llm_function_tool_spec(
    tool_slug: str,
    description: str,
    input_contract: Any,
) -> Dict[str, Any]:
    """Compiles standard OpenAI/Gemini Function-Calling tool schema."""
    mcp_spec = build_anthropic_mcp_tool_spec(tool_slug, description, input_contract)
    return {
        "type": "function",
        "function": {
            "name": mcp_spec["name"],
            "description": mcp_spec["description"],
            "parameters": mcp_spec["inputSchema"],
        },
    }


def build_sample_dynamic_input(input_contract: Any) -> Dict[str, Any]:
    schema = contract_to_json_schema(input_contract)
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    sample: Dict[str, Any] = {}
    for fname, pdef in props.items():
        if not isinstance(pdef, dict):
            sample[fname] = ""
            continue
        if "default" in pdef and pdef["default"] is not None:
            sample[fname] = pdef["default"]
        elif isinstance(pdef.get("enum"), list) and pdef["enum"]:
            sample[fname] = pdef["enum"][0]
        else:
            t = pdef.get("type", "string")
            if t == "integer":
                sample[fname] = 1
            elif t == "number":
                sample[fname] = 1.0
            elif t == "boolean":
                sample[fname] = False
            elif t == "array":
                sample[fname] = []
            elif t == "object":
                sample[fname] = {}
            else:
                sample[fname] = f"sample_{fname}"
    return sample


def count_dynamic_inputs(input_contract: Any) -> int:
    schema = contract_to_json_schema(input_contract)
    props = schema.get("properties")
    return len(props) if isinstance(props, dict) else 0


def _parse_prop_entries(raw_props: Any) -> List[Dict[str, Any]]:
    val = raw_props
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            return []
    if not isinstance(val, list):
        return []
    entries: List[Dict[str, Any]] = []
    for item in val:
        if isinstance(item, list):
            for sub in item:
                if isinstance(sub, dict) and sub.get("key"):
                    entries.append(normalize_choice_entry(copy.deepcopy(sub)))
        elif isinstance(item, str):
            try:
                parsed = json.loads(item)
                if isinstance(parsed, dict) and parsed.get("key"):
                    entries.append(normalize_choice_entry(parsed))
            except Exception:
                continue
        elif isinstance(item, dict) and item.get("key"):
            entries.append(normalize_choice_entry(copy.deepcopy(item)))
    return entries


def _build_property_fields_for_user(
    user_properties_raw: Any,
    system_properties_raw: Any,
    tenant_overrides: Dict[str, Any],
    current_user: User,
) -> List[ToolPropertyField]:
    is_sys = _is_sys_admin(current_user)
    is_t_admin = _is_ten_admin(current_user)
    hidden_non_admin_keys = set() if is_sys else get_secret_non_admin_keys(system_properties_raw)
    sys_defaults = property_entries_to_dict(system_properties_raw)

    fields: List[ToolPropertyField] = []
    seen_keys: set[str] = set()
    # Include both system_properties (admin-owned) and user_properties (designer-owned),
    # tagged with their source scope so Tier-1 Resource drawers only claim system_properties.
    combined_entries: List[Tuple[Literal["system", "user"], Dict[str, Any]]] = [
        ("system", entry) for entry in _parse_prop_entries(system_properties_raw)
    ] + [
        ("user", entry) for entry in _parse_prop_entries(user_properties_raw)
    ]
    for scope, entry in combined_entries:
        key = str(entry.get("key") or "").strip()
        if not key or key in seen_keys or key in INTERNAL_SKIP_PROP_KEYS or key in hidden_non_admin_keys:
            continue
        seen_keys.add(key)
        ptype = str(entry.get("type") or "string")
        is_sec = is_sensitive_property_key(key, ptype)
        raw_val = (
            tenant_overrides[key]
            if key in tenant_overrides and tenant_overrides[key] not in (None, "")
            else (
                entry.get("value")
                if entry.get("value") not in (None, "")
                else (entry.get("default") if entry.get("default") not in (None, "") else sys_defaults.get(key, ""))
            )
        )
        # Workflow Designers cannot view or edit secret properties; Tenant/System Admins can edit
        can_edit_prop = True if (is_sys or is_t_admin) else (not is_sec)
        if is_sec and not is_sys:
            display_val = MASKED_SECRET if raw_val not in (None, "") else ""
            display_def = MASKED_SECRET if entry.get("default") not in (None, "") else ""
        else:
            display_val = raw_val if raw_val is not None else ""
            display_def = entry.get("default") if entry.get("default") is not None else ""

        opts = entry.get("options") if isinstance(entry.get("options"), list) else []
        fields.append(
            ToolPropertyField(
                key=key,
                label=str(entry.get("label") or key),
                type=ptype,
                description=str(entry.get("description") or ""),
                value=display_val,
                default=display_def,
                options=[str(o) for o in opts],
                multiple=bool(entry.get("multiple", False)),
                is_secret=is_sec,
                is_editable=can_edit_prop,
                scope=scope,
            )
        )
    return fields


def _can_user_edit_tool(current_user: User, tool_customer_id: Optional[str], created_by: Optional[str]) -> bool:
    if _is_sys_admin(current_user):
        return True
    if tool_customer_id is None:
        # System-wide global tools can only be edited structurally by System Admin
        return False
    if str(tool_customer_id) != str(current_user.customer_id):
        return False
    if _is_ten_admin(current_user):
        return True
    return bool(created_by and str(created_by) == str(current_user.id))


def _resolve_allow_testing(
    base_user_props: Any,
    base_sys_props: Any,
    parent_cust_props: Dict[str, Any],
) -> bool:
    if "allow_node_testing" in parent_cust_props:
        return bool(parent_cust_props.get("allow_node_testing"))
    u_dict = property_entries_to_dict(base_user_props)
    if "allow_node_testing" in u_dict:
        return bool(u_dict.get("allow_node_testing"))
    s_dict = property_entries_to_dict(base_sys_props)
    return bool(s_dict.get("allow_node_testing", False))


async def _fetch_projected_base_node(db: AsyncSession, base_node_name: str) -> Dict[str, Any]:
    row = (
        await db.execute(
            select(
                NodeDB.id,
                NodeDB.name,
                NodeDB.label,
                NodeDB.description,
                NodeDB.node_type,
                NodeDB.version,
                NodeDB.category,
                NodeDB.group,
                NodeDB.icon,
                NodeDB.color,
                NodeDB.user_properties,
                NodeDB.system_properties,
                NodeDB.input_contract,
                NodeDB.output_contract,
                NodeDB.customer_id,
                NodeDB.is_configured_tool,
                NodeDB.available_for_end_user,
            ).where(NodeDB.name == base_node_name)
        )
    ).mappings().one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Base Tool '{base_node_name}' not found")
    if row["is_configured_tool"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select a Base Tool rather than an already-configured Tool (use Clone to duplicate a Configured Tool).",
        )
    if row["available_for_end_user"] is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Base Tool '{base_node_name}' is not available for end users.",
        )
    if str(row["node_type"] or "NODE").strip().upper() == "TRIGGER":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Trigger nodes cannot be converted into callable Single-Purpose Tools.",
        )
    return dict(row)


async def _verify_parent_entitlement(
    db: AsyncSession,
    current_user: User,
    base_node: Dict[str, Any],
    target_tenant_id: Optional[str],
) -> Dict[str, Any]:
    """Verifies tenant access to the parent Base Node and returns parent `CustomerNodeDB.properties`."""
    base_cid = base_node.get("customer_id")
    if not _is_sys_admin(current_user):
        if not current_user.customer_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Caller is not associated with a tenant.")
        if base_cid is not None and str(base_cid) != str(current_user.customer_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Base Tool belongs to another tenant.")

    if target_tenant_id is None:
        return {}

    cn_row = (
        await db.execute(
            select(CustomerNodeDB.is_enabled, CustomerNodeDB.properties).where(
                CustomerNodeDB.customer_id == target_tenant_id,
                CustomerNodeDB.node_name == base_node["name"],
            )
        )
    ).one_or_none()
    if not _is_sys_admin(current_user):
        if not cn_row or not cn_row[0]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Base Tool '{base_node['name']}' is disabled or not entitled for your tenant.",
            )
    props = cn_row[1] if (cn_row and isinstance(cn_row[1], dict)) else {}
    return props


async def get_base_tool_blueprint(
    db: AsyncSession,
    current_user: User,
    base_node_name: str,
    requested_customer_id: Optional[str] = None,
) -> BaseToolBlueprintResponse:
    target_tenant_id = _resolve_scope_tenant(current_user, requested_customer_id)
    base_node = await _fetch_projected_base_node(db, base_node_name)
    parent_props = await _verify_parent_entitlement(db, current_user, base_node, target_tenant_id)
    categories, cat_map = await load_categories_list(db)

    default_cat = str(base_node.get("category") or "tools")
    if default_cat not in cat_map:
        default_cat = "tools" if "tools" in cat_map else (categories[0].id if categories else "tools")

    allow_testing = _resolve_allow_testing(
        base_node.get("user_properties"),
        base_node.get("system_properties"),
        parent_props,
    )
    can_test = _is_sys_admin(current_user) or _is_ten_admin(current_user) or allow_testing

    return BaseToolBlueprintResponse(
        base_node_name=str(base_node["name"]),
        base_node_label=str(base_node.get("label") or base_node["name"]),
        base_description=str(base_node.get("description") or ""),
        node_type=str(base_node.get("node_type") or "NODE").upper(),
        default_category=default_cat,
        icon=base_node.get("icon"),
        color=base_node.get("color"),
        allow_node_testing=allow_testing,
        can_test=can_test,
        can_publish_system=_is_sys_admin(current_user),
        properties=_build_property_fields_for_user(
            base_node.get("user_properties"),
            base_node.get("system_properties"),
            parent_props,
            current_user,
        ),
        parameter_bindings=extract_parameter_bindings(base_node.get("input_contract")),
        output_contract=base_node.get("output_contract") if isinstance(base_node.get("output_contract"), dict) else {},
        categories=categories,
    )


def _apply_configured_properties(
    base_user_props_raw: Any,
    base_sys_props_raw: Any,
    incoming_props: Dict[str, Any],
    current_user: User,
    existing_tool_user_props_raw: Any = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Builds updated `NodeDB.user_properties` schema list and tenant `CustomerNodeDB.properties`
    dict while preventing `workflow_designer` from reading or writing secret properties.
    """
    is_sys = _is_sys_admin(current_user)
    is_t_admin = _is_ten_admin(current_user)
    hidden_non_admin_keys = set() if is_sys else get_secret_non_admin_keys(base_sys_props_raw)
    existing_map = property_entries_to_dict(existing_tool_user_props_raw) if existing_tool_user_props_raw else {}

    cloned_entries = _parse_prop_entries(base_user_props_raw)
    clean_cust_overrides: Dict[str, Any] = {}

    for entry in cloned_entries:
        key = str(entry.get("key") or "").strip()
        if not key or key in INTERNAL_SKIP_PROP_KEYS or key in hidden_non_admin_keys:
            continue
        ptype = str(entry.get("type") or "string")
        is_sec = is_sensitive_property_key(key, ptype)

        if is_sec and not (is_sys or is_t_admin):
            # Designers inherit parent Base Node secrets dynamically at runtime; strip secret writes
            entry.pop("value", None)
            if is_sec:
                entry["default"] = ""
            continue

        if key in incoming_props:
            new_val = incoming_props[key]
            if new_val == MASKED_SECRET:
                # Preserve existing tool override if admin did not touch the masked secret input
                if key in existing_map and existing_map[key] not in (None, "", MASKED_SECRET):
                    entry["value"] = existing_map[key]
                    entry["default"] = existing_map[key]
                    clean_cust_overrides[key] = existing_map[key]
                continue
            entry["value"] = new_val
            entry["default"] = new_val
            clean_cust_overrides[key] = new_val
        elif key in existing_map:
            entry["value"] = existing_map[key]
            entry["default"] = existing_map[key]
            clean_cust_overrides[key] = existing_map[key]

    return cloned_entries, clean_cust_overrides


def _build_tool_system_properties(base_sys_props_raw: Any, root_base_name: str) -> List[Dict[str, Any]]:
    entries = [
        e for e in _parse_prop_entries(base_sys_props_raw)
        if str(e.get("key") or "") != "__base_node__"
    ]
    entries.append({
        "key": "__base_node__",
        "type": "string",
        "label": "Base Node",
        "value": root_base_name,
        "default": root_base_name,
        "description": "Underlying executable Base Tool class reference",
    })
    return entries


async def create_configured_tool(
    db: AsyncSession,
    current_user: User,
    body: CreateConfiguredToolRequest,
) -> ConfiguredToolDetailResponse:
    is_sys = _is_sys_admin(current_user)
    is_t_admin = _is_ten_admin(current_user)

    if body.scope == "system":
        if not is_sys:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only System Admins can publish System-Wide Global Tools.",
            )
        target_customer_id: Optional[str] = None
    else:
        target_customer_id = _resolve_scope_tenant(current_user, body.customer_id)
        if not target_customer_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Select a target tenant workspace (or choose System-Wide scope) before creating a Tool.",
            )

    if body.is_mcp_exposed and not (is_sys or is_t_admin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins or System Admins can expose a Tool to the MCP Registry.",
        )

    clean_slug = normalize_tool_slug(body.tool_slug)
    internal_node_name = build_internal_tool_node_name(clean_slug, target_customer_id)

    categories, cat_map = await load_categories_list(db)
    if body.category not in cat_map:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Category '{body.category}' does not exist in CategoryDB.",
        )

    base_node = await _fetch_projected_base_node(db, body.base_node_name.strip())
    await _verify_parent_entitlement(db, current_user, base_node, target_customer_id)

    # Check slug / internal name uniqueness
    dup_row = (
        await db.execute(
            select(NodeDB.id).where(
                or_(
                    NodeDB.name == internal_node_name,
                    (NodeDB.is_configured_tool == True)  # noqa: E712
                    & (NodeDB.tool_slug == clean_slug)
                    & (
                        NodeDB.customer_id.is_(None)
                        if target_customer_id is None
                        else NodeDB.customer_id == target_customer_id
                    ),
                )
            )
        )
    ).first()
    if dup_row:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A Configured Tool with slug '{clean_slug}' already exists in this workspace.",
        )

    narrowed_contract, locked_inputs = compile_bindings_to_contract_and_locks(
        base_node.get("input_contract"),
        body.parameter_bindings,
    )
    tool_user_props, cust_prop_overrides = _apply_configured_properties(
        base_node.get("user_properties"),
        base_node.get("system_properties"),
        body.properties,
        current_user,
    )
    tool_sys_props = _build_tool_system_properties(base_node.get("system_properties"), str(base_node["name"]))
    out_contract = copy.deepcopy(base_node.get("output_contract") or {})

    now_iso = datetime.now(timezone.utc).isoformat()
    tool_id = str(uuid.uuid4())
    cat_opt = cat_map[body.category]

    new_node = NodeDB(
        id=tool_id,
        name=internal_node_name,
        label=body.name.strip(),
        node_type="NODE",
        description=body.description.strip(),
        version=str(base_node.get("version") or "1.0.0"),
        category=body.category,
        group=cat_opt.label,
        icon=base_node.get("icon") or cat_opt.icon or "wrench",
        color=cat_opt.color or base_node.get("color") or "#10b981",
        badge="Tool",
        sub_label=str(base_node["name"]),
        user_properties=tool_user_props,
        system_properties=tool_sys_props,
        input_contract=narrowed_contract,
        output_contract=out_contract,
        customer_id=target_customer_id,
        is_configured_tool=True,
        parent_node_name=str(base_node["name"]),
        tool_slug=clean_slug,
        locked_inputs=locked_inputs,
        is_mcp_exposed=bool(body.is_mcp_exposed),
        created_by=str(current_user.id),
        created_at=now_iso,
        updated_at=now_iso,
    )
    db.add(new_node)

    if target_customer_id is not None:
        db.add(
            CustomerNodeDB(
                customer_id=target_customer_id,
                node_name=internal_node_name,
                properties=cust_prop_overrides,
                is_enabled=True,
                input_contract=narrowed_contract,
                output_contract=out_contract,
                label=body.name.strip(),
            )
        )

    await db.commit()

    await NodesRegistry.register_cloned_node(
        cloned_name=internal_node_name,
        base_node_name=str(base_node["name"]),
        label=body.name.strip(),
        description=body.description.strip(),
        user_properties=tool_user_props,
        system_properties=tool_sys_props,
        input_contract=narrowed_contract,
        output_contract=out_contract,
        customer_id=target_customer_id,
        category=body.category,
        group=cat_opt.label,
        icon=new_node.icon,
        color=new_node.color,
        badge="Tool",
        node_type="NODE",
        is_configured_tool=True,
        tool_slug=clean_slug,
        locked_inputs=locked_inputs,
    )

    await studio_cache.invalidate_tenant(target_customer_id)
    return await get_configured_tool_detail(
        db=db,
        current_user=current_user,
        tool_id=tool_id,
        requested_customer_id=target_customer_id,
    )


async def _fetch_projected_configured_tool(db: AsyncSession, tool_id_or_name: str) -> Dict[str, Any]:
    row = (
        await db.execute(
            select(
                NodeDB.id,
                NodeDB.name,
                NodeDB.label,
                NodeDB.description,
                NodeDB.node_type,
                NodeDB.version,
                NodeDB.category,
                NodeDB.group,
                NodeDB.icon,
                NodeDB.color,
                NodeDB.user_properties,
                NodeDB.system_properties,
                NodeDB.input_contract,
                NodeDB.output_contract,
                NodeDB.customer_id,
                NodeDB.is_configured_tool,
                NodeDB.parent_node_name,
                NodeDB.tool_slug,
                NodeDB.locked_inputs,
                NodeDB.is_mcp_exposed,
                NodeDB.created_by,
                NodeDB.created_at,
                NodeDB.updated_at,
            ).where(
                NodeDB.is_configured_tool == True,  # noqa: E712
                or_(NodeDB.id == tool_id_or_name, NodeDB.name == tool_id_or_name),
            )
        )
    ).mappings().one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Configured Tool not found")
    return dict(row)


async def get_configured_tool_detail(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    requested_customer_id: Optional[str] = None,
) -> ConfiguredToolDetailResponse:
    target_tenant_id = _resolve_scope_tenant(current_user, requested_customer_id)
    tool_row = await _fetch_projected_configured_tool(db, tool_id)
    tool_cid = str(tool_row["customer_id"]) if tool_row["customer_id"] is not None else None

    if not _is_sys_admin(current_user):
        if tool_cid is not None and tool_cid != str(current_user.customer_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Configured Tool not found")
        if tool_cid is None:
            # Global system tool must be assigned in customer_nodes for caller's tenant
            cn_chk = (
                await db.execute(
                    select(CustomerNodeDB.is_enabled).where(
                        CustomerNodeDB.customer_id == current_user.customer_id,
                        CustomerNodeDB.node_name == tool_row["name"],
                    )
                )
            ).scalar_one_or_none()
            if cn_chk is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Configured Tool not found")

    parent_name = str(tool_row.get("parent_node_name") or "")
    base_node = await _fetch_projected_base_node(db, parent_name)
    categories, cat_map = await load_categories_list(db)

    effective_tenant = tool_cid or target_tenant_id
    parent_cn_props: Dict[str, Any] = {}
    own_cn_props: Dict[str, Any] = {}
    is_enabled = True
    parent_enabled = True

    if effective_tenant is not None:
        cn_rows = (
            await db.execute(
                select(CustomerNodeDB.node_name, CustomerNodeDB.is_enabled, CustomerNodeDB.properties).where(
                    CustomerNodeDB.customer_id == effective_tenant,
                    CustomerNodeDB.node_name.in_([tool_row["name"], parent_name]),
                )
            )
        ).all()
        for n_name, en, props in cn_rows:
            if n_name == tool_row["name"]:
                is_enabled = bool(en)
                if isinstance(props, dict):
                    own_cn_props = props
            elif n_name == parent_name:
                parent_enabled = bool(en)
                if isinstance(props, dict):
                    parent_cn_props = props
        if tool_cid is None and not any(n_name == tool_row["name"] for n_name, _, _ in cn_rows) and not _is_sys_admin(current_user):
            is_enabled = False

    usage_stmt = (
        select(func.count(func.distinct(WorkflowNodeDB.workflow_id)))
        .join(WorkflowDB, WorkflowDB.id == WorkflowNodeDB.workflow_id)
        .where(WorkflowNodeDB.agent_name == tool_row["name"])
    )
    if effective_tenant is not None:
        usage_stmt = usage_stmt.where(WorkflowDB.customer_id == effective_tenant)
    usage_count = int((await db.execute(usage_stmt)).scalar() or 0)

    cat_id = str(tool_row.get("category") or "tools")
    cat_opt = cat_map.get(cat_id)
    slug = str(tool_row.get("tool_slug") or tool_row["name"])
    desc = str(tool_row.get("description") or "")
    in_contract = tool_row.get("input_contract") if isinstance(tool_row.get("input_contract"), dict) else {}
    out_contract = tool_row.get("output_contract") if isinstance(tool_row.get("output_contract"), dict) else {}
    locked_inputs = tool_row.get("locked_inputs") if isinstance(tool_row.get("locked_inputs"), dict) else {}

    mcp_spec = build_anthropic_mcp_tool_spec(slug, desc, in_contract)
    llm_spec = build_llm_function_tool_spec(slug, desc, in_contract)
    allow_testing = _resolve_allow_testing(
        base_node.get("user_properties"),
        base_node.get("system_properties"),
        parent_cn_props,
    )
    can_test = (_is_sys_admin(current_user) or _is_ten_admin(current_user) or allow_testing) and parent_enabled
    can_edit = _can_user_edit_tool(current_user, tool_cid, tool_row.get("created_by"))
    can_expose_mcp = _is_sys_admin(current_user) or (
        _is_ten_admin(current_user) and tool_cid is not None and tool_cid == str(current_user.customer_id)
    )

    summary = StudioConfiguredToolSummary(
        id=str(tool_row["id"]),
        node_name=str(tool_row["name"]),
        name=str(tool_row.get("label") or tool_row["name"]),
        slug=slug,
        parent_base_tool=parent_name,
        parent_base_label=str(base_node.get("label") or parent_name),
        parent_enabled=parent_enabled,
        description=desc,
        category=cat_id,
        category_label=cat_opt.label if cat_opt else cat_id,
        category_color=cat_opt.color if cat_opt else tool_row.get("color"),
        icon=tool_row.get("icon"),
        color=tool_row.get("color"),
        scope="system" if tool_cid is None else "tenant",
        customer_id=tool_cid,
        created_by=tool_row.get("created_by"),
        created_at=tool_row.get("created_at"),
        updated_at=tool_row.get("updated_at"),
        dynamic_inputs_count=count_dynamic_inputs(in_contract),
        locked_inputs_count=len(locked_inputs),
        usage_count=usage_count,
        is_enabled=is_enabled and parent_enabled,
        is_mcp_exposed=bool(tool_row.get("is_mcp_exposed", False)),
        can_edit=can_edit,
        can_test=can_test,
        can_expose_mcp=can_expose_mcp,
        mcp_tool_spec=mcp_spec,
    )

    merged_overrides = {**parent_cn_props, **_non_empty_prop_dict(tool_row.get("user_properties")), **own_cn_props}
    prop_fields = _build_property_fields_for_user(
        base_node.get("user_properties"),
        base_node.get("system_properties"),
        merged_overrides,
        current_user,
    )
    bindings = extract_parameter_bindings(
        base_node.get("input_contract"),
        narrowed_input_contract=in_contract,
        locked_inputs=locked_inputs,
    )

    return ConfiguredToolDetailResponse(
        tool=summary,
        properties=prop_fields,
        parameter_bindings=bindings,
        input_contract=in_contract,
        output_contract=out_contract,
        sample_input=build_sample_dynamic_input(in_contract),
        mcp_tool_spec=mcp_spec,
        llm_tool_spec=llm_spec,
        mcp_endpoint_path="/api/mcp",
        categories=categories,
    )


async def update_configured_tool(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    body: UpdateConfiguredToolRequest,
) -> ConfiguredToolDetailResponse:
    tool_row = await _fetch_projected_configured_tool(db, tool_id)
    tool_cid = str(tool_row["customer_id"]) if tool_row["customer_id"] is not None else None

    if not _is_sys_admin(current_user) and tool_cid is not None and tool_cid != str(current_user.customer_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Configured Tool not found")

    if not _can_user_edit_tool(current_user, tool_cid, tool_row.get("created_by")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: Only the Tool creator, Tenant Admin, or System Admin can edit this Tool.",
        )

    if body.is_mcp_exposed is not None and not (_is_sys_admin(current_user) or _is_ten_admin(current_user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins or System Admins can modify MCP Registry exposure.",
        )

    parent_name = str(tool_row.get("parent_node_name") or "")
    base_node = await _fetch_projected_base_node(db, parent_name)
    _, cat_map = await load_categories_list(db)

    next_category = body.category if body.category is not None else str(tool_row.get("category") or "tools")
    if next_category not in cat_map:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Category '{next_category}' does not exist in CategoryDB.",
        )
    cat_opt = cat_map[next_category]

    next_label = body.name.strip() if body.name is not None else str(tool_row.get("label") or tool_row["name"])
    next_desc = body.description.strip() if body.description is not None else str(tool_row.get("description") or "")

    if body.parameter_bindings is not None:
        narrowed_contract, locked_inputs = compile_bindings_to_contract_and_locks(
            base_node.get("input_contract"),
            body.parameter_bindings,
        )
    else:
        narrowed_contract = tool_row.get("input_contract") if isinstance(tool_row.get("input_contract"), dict) else {}
        locked_inputs = tool_row.get("locked_inputs") if isinstance(tool_row.get("locked_inputs"), dict) else {}

    if body.properties is not None:
        tool_user_props, cust_prop_overrides = _apply_configured_properties(
            base_node.get("user_properties"),
            base_node.get("system_properties"),
            body.properties,
            current_user,
            existing_tool_user_props_raw=tool_row.get("user_properties"),
        )
    else:
        tool_user_props = tool_row.get("user_properties") or []
        cust_prop_overrides = property_entries_to_dict(tool_user_props)

    tool_sys_props = _build_tool_system_properties(base_node.get("system_properties"), parent_name)
    now_iso = datetime.now(timezone.utc).isoformat()
    next_mcp = bool(body.is_mcp_exposed) if body.is_mcp_exposed is not None else bool(tool_row.get("is_mcp_exposed", False))

    node_obj = (await db.execute(select(NodeDB).where(NodeDB.id == tool_row["id"]))).scalar_one()
    node_obj.label = next_label
    node_obj.description = next_desc
    node_obj.category = next_category
    node_obj.group = cat_opt.label
    node_obj.color = cat_opt.color or node_obj.color
    node_obj.user_properties = tool_user_props
    node_obj.system_properties = tool_sys_props
    node_obj.input_contract = narrowed_contract
    node_obj.locked_inputs = locked_inputs
    node_obj.is_mcp_exposed = next_mcp
    node_obj.updated_at = now_iso

    effective_tenant = tool_cid or _resolve_scope_tenant(current_user, body.customer_id)
    if effective_tenant is not None:
        cn_obj = (
            await db.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == effective_tenant,
                    CustomerNodeDB.node_name == tool_row["name"],
                )
            )
        ).scalar_one_or_none()
        if cn_obj:
            if body.properties is not None:
                cn_obj.properties = cust_prop_overrides
            if body.is_enabled is not None:
                cn_obj.is_enabled = bool(body.is_enabled)
            cn_obj.input_contract = narrowed_contract
            cn_obj.label = next_label
        elif body.is_enabled is not None:
            db.add(
                CustomerNodeDB(
                    customer_id=effective_tenant,
                    node_name=tool_row["name"],
                    properties=cust_prop_overrides,
                    is_enabled=bool(body.is_enabled),
                    input_contract=narrowed_contract,
                    output_contract=node_obj.output_contract,
                    label=next_label,
                )
            )

    await db.commit()

    await NodesRegistry.register_cloned_node(
        cloned_name=str(tool_row["name"]),
        base_node_name=parent_name,
        label=next_label,
        description=next_desc,
        user_properties=tool_user_props,
        system_properties=tool_sys_props,
        input_contract=narrowed_contract,
        output_contract=node_obj.output_contract,
        customer_id=tool_cid,
        category=next_category,
        group=cat_opt.label,
        icon=node_obj.icon,
        color=node_obj.color,
        badge="Tool",
        node_type="NODE",
        is_configured_tool=True,
        tool_slug=str(tool_row.get("tool_slug") or tool_row["name"]),
        locked_inputs=locked_inputs,
    )

    await studio_cache.invalidate_tenant(effective_tenant)
    return await get_configured_tool_detail(
        db=db,
        current_user=current_user,
        tool_id=str(tool_row["id"]),
        requested_customer_id=effective_tenant,
    )


async def toggle_configured_tool_mcp(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    body: ToggleConfiguredToolMcpRequest,
) -> ConfiguredToolDetailResponse:
    if not (_is_sys_admin(current_user) or _is_ten_admin(current_user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Tenant Admins or System Admins can expose or unexpose Tools in the MCP Registry.",
        )

    tool_row = await _fetch_projected_configured_tool(db, tool_id)
    tool_cid = str(tool_row["customer_id"]) if tool_row["customer_id"] is not None else None

    if not _is_sys_admin(current_user):
        if tool_cid is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="System-Wide Global Tools can only have global MCP exposure modified by a System Admin.",
            )
        if tool_cid != str(current_user.customer_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Configured Tool not found")

    node_obj = (await db.execute(select(NodeDB).where(NodeDB.id == tool_row["id"]))).scalar_one()
    node_obj.is_mcp_exposed = bool(body.is_mcp_exposed)
    node_obj.updated_at = datetime.now(timezone.utc).isoformat()
    await db.commit()

    await studio_cache.invalidate_tenant(tool_cid or _resolve_scope_tenant(current_user, body.customer_id))
    return await get_configured_tool_detail(
        db=db,
        current_user=current_user,
        tool_id=str(tool_row["id"]),
        requested_customer_id=body.customer_id,
    )


async def clone_configured_tool(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
    body: CloneConfiguredToolRequest,
) -> ConfiguredToolDetailResponse:
    detail = await get_configured_tool_detail(
        db=db,
        current_user=current_user,
        tool_id=tool_id,
        requested_customer_id=body.customer_id,
    )
    src = detail.tool
    target_scope: str = "system" if (_is_sys_admin(current_user) and src.scope == "system" and not body.customer_id) else "tenant"
    new_name = (body.name or f"{src.name} (Copy)").strip()
    base_slug = body.tool_slug or f"{src.slug}_copy"
    clean_slug = normalize_tool_slug(base_slug)

    target_cid = None if target_scope == "system" else _resolve_scope_tenant(current_user, body.customer_id or src.customer_id)
    candidate_slug = clean_slug
    for suffix in range(1, 20):
        cand_internal = build_internal_tool_node_name(candidate_slug, target_cid)
        exists_row = (await db.execute(select(NodeDB.id).where(NodeDB.name == cand_internal))).first()
        if not exists_row:
            break
        candidate_slug = normalize_tool_slug(f"{clean_slug[:56]}_{suffix + 1}")

    non_secret_props = {
        p.key: p.value
        for p in detail.properties
        if not p.is_secret and p.value != MASKED_SECRET
    }
    create_req = CreateConfiguredToolRequest(
        base_node_name=src.parent_base_tool,
        name=new_name,
        tool_slug=candidate_slug,
        description=src.description or f"Cloned from {src.name}",
        category=src.category,
        scope=target_scope,  # type: ignore[arg-type]
        customer_id=target_cid,
        properties=non_secret_props,
        parameter_bindings=detail.parameter_bindings,
        is_mcp_exposed=False,
    )
    return await create_configured_tool(db=db, current_user=current_user, body=create_req)


async def delete_configured_tool(
    db: AsyncSession,
    current_user: User,
    tool_id: str,
) -> DeleteConfiguredToolResponse:
    tool_row = await _fetch_projected_configured_tool(db, tool_id)
    tool_cid = str(tool_row["customer_id"]) if tool_row["customer_id"] is not None else None

    if not _is_sys_admin(current_user) and tool_cid is not None and tool_cid != str(current_user.customer_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Configured Tool not found")

    if not _can_user_edit_tool(current_user, tool_cid, tool_row.get("created_by")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: Only the Tool creator, Tenant Admin, or System Admin can delete this Tool.",
        )

    node_name = str(tool_row["name"])
    usage_stmt = select(func.count(func.distinct(WorkflowNodeDB.workflow_id))).where(
        WorkflowNodeDB.agent_name == node_name
    )
    affected_workflows = int((await db.execute(usage_stmt)).scalar() or 0)

    await db.execute(delete(CustomerNodeDB).where(CustomerNodeDB.node_name == node_name))
    await db.execute(delete(NodeDB).where(NodeDB.id == tool_row["id"]))
    await db.commit()

    NodesRegistry._nodes.pop(node_name, None)

    from app.workflows.service import sync_workflows_runnability
    await sync_workflows_runnability(db)
    await studio_cache.invalidate_tenant(tool_cid)

    return DeleteConfiguredToolResponse(
        id=str(tool_row["id"]),
        deleted=True,
        affected_workflows=affected_workflows,
    )


async def test_configured_tool(
    db: AsyncSession,
    current_user: User,
    body: TestConfiguredToolRequest,
) -> TestConfiguredToolResponse:
    """
    Executes an isolated test of either a saved Configured Tool (`tool_id`) or
    an unsaved draft (`base_node_name` + `parameter_bindings` + `properties`)
    against sample dynamic `input_data`.
    """
    target_tenant_id = _resolve_scope_tenant(current_user, body.customer_id)

    if body.tool_id:
        tool_row = await _fetch_projected_configured_tool(db, body.tool_id)
        tool_cid = str(tool_row["customer_id"]) if tool_row["customer_id"] is not None else None
        if not _is_sys_admin(current_user):
            if tool_cid is not None and tool_cid != str(current_user.customer_id):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Configured Tool not found")
        parent_name = str(tool_row.get("parent_node_name") or "")
        base_node = await _fetch_projected_base_node(db, parent_name)
        parent_props = await _verify_parent_entitlement(db, current_user, base_node, tool_cid or target_tenant_id)
        tool_display_name = str(tool_row.get("label") or tool_row["name"])

        if body.parameter_bindings is not None:
            narrowed_contract, locked_inputs = compile_bindings_to_contract_and_locks(
                base_node.get("input_contract"),
                body.parameter_bindings,
            )
        else:
            narrowed_contract = tool_row.get("input_contract") if isinstance(tool_row.get("input_contract"), dict) else {}
            locked_inputs = tool_row.get("locked_inputs") if isinstance(tool_row.get("locked_inputs"), dict) else {}

        saved_tool_props = _non_empty_prop_dict(tool_row.get("user_properties"))
        own_cn_props: Dict[str, Any] = {}
        eff_tid = tool_cid or target_tenant_id
        if eff_tid is not None:
            cn_res = (
                await db.execute(
                    select(CustomerNodeDB.is_enabled, CustomerNodeDB.properties).where(
                        CustomerNodeDB.customer_id == eff_tid,
                        CustomerNodeDB.node_name == tool_row["name"],
                    )
                )
            ).one_or_none()
            if cn_res:
                if not cn_res[0] and not _is_sys_admin(current_user):
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Configured Tool is currently disabled.")
                if isinstance(cn_res[1], dict):
                    own_cn_props = cn_res[1]
    elif body.base_node_name:
        parent_name = body.base_node_name.strip()
        base_node = await _fetch_projected_base_node(db, parent_name)
        parent_props = await _verify_parent_entitlement(db, current_user, base_node, target_tenant_id)
        tool_display_name = str(base_node.get("label") or parent_name)
        narrowed_contract, locked_inputs = compile_bindings_to_contract_and_locks(
            base_node.get("input_contract"),
            body.parameter_bindings or [],
        )
        saved_tool_props = {}
        own_cn_props = {}
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either 'tool_id' or 'base_node_name' is required to test a Tool.",
        )

    allow_testing = _resolve_allow_testing(
        base_node.get("user_properties"),
        base_node.get("system_properties"),
        parent_props,
    )
    if not (_is_sys_admin(current_user) or _is_ten_admin(current_user) or allow_testing):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Isolated testing is disabled for Base Tool '{parent_name}'. Ask a Tenant Admin to enable node testing.",
        )

    base_agent = NodesRegistry.get_node(parent_name)
    if not base_agent:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Executable Base Tool '{parent_name}' is not loaded in NodesRegistry.",
        )

    # Assemble runtime config without allowing designers to override secret keys
    is_admin_caller = _is_sys_admin(current_user) or _is_ten_admin(current_user)
    safe_incoming_props: Dict[str, Any] = {}
    for k, v in (body.properties or {}).items():
        if k in INTERNAL_SKIP_PROP_KEYS or v == MASKED_SECRET:
            continue
        if not is_admin_caller and is_sensitive_property_key(k):
            continue
        safe_incoming_props[k] = v

    effective_config = {
        **property_entries_to_dict(base_node.get("system_properties")),
        **property_entries_to_dict(base_node.get("user_properties")),
        **parent_props,
        **saved_tool_props,
        **own_cn_props,
        **safe_incoming_props,
    }
    effective_config.pop("__base_node__", None)

    # Ephemeral isolated instance so concurrent executions never see mutated contracts/locks
    if isinstance(base_agent, LazyPluginNode):
        ephemeral = LazyPluginNode(
            plugin_dir=base_agent._plugin_dir,
            script_path=base_agent._script_path,
            class_name=base_agent._class_name,
            module_name=f"{base_agent._module_name}_test_{uuid.uuid4().hex[:8]}",
            name=f"test_{parent_name}",
            label=tool_display_name,
            description=base_agent.description,
            version=base_agent.version,
            category=base_agent.category,
            group=base_agent.group,
            icon=base_agent.icon,
            color=base_agent.color,
            badge="Tool",
            sub_label=parent_name,
            node_type="NODE",
            user_properties=copy.deepcopy(base_node.get("user_properties") or []),
            system_properties=copy.deepcopy(base_node.get("system_properties") or []),
            input_contract=copy.deepcopy(narrowed_contract),
            output_contract=copy.deepcopy(base_node.get("output_contract") or {}),
            customer_id=target_tenant_id,
        )
    else:
        ephemeral = base_agent.__class__()
        ephemeral.name = f"test_{parent_name}"
        ephemeral.label = tool_display_name
        ephemeral.input_contract = copy.deepcopy(narrowed_contract)
        ephemeral._definition_input_contract = copy.deepcopy(narrowed_contract)
        ephemeral.output_contract = copy.deepcopy(base_node.get("output_contract") or {})
        ephemeral._definition_output_contract = copy.deepcopy(base_node.get("output_contract") or {})

    ephemeral.is_configured_tool = True
    ephemeral.parent_node_name = parent_name
    ephemeral.locked_inputs = copy.deepcopy(locked_inputs)
    await ephemeral.init()

    clean_dynamic_in = {
        k: v for k, v in (body.input_data or {}).items() if k not in locked_inputs
    }
    node_inp = NodeInput(
        trace_id=f"tool_test_{uuid.uuid4().hex[:12]}",
        data=json.dumps(clean_dynamic_in, default=str),
        config=effective_config,
        input_schema=narrowed_contract,
        context={
            "customer_id": target_tenant_id,
            "user_id": str(current_user.id),
            "source": "studio_tool_test",
        },
    )

    t0 = time.perf_counter()
    result_out = await ephemeral.run(node_inp)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    parsed_output: Any = result_out.response
    if parsed_output is None and result_out.data:
        try:
            parsed_output = json.loads(result_out.data) if isinstance(result_out.data, str) else result_out.data
        except Exception:
            parsed_output = result_out.data

    is_ok = result_out.status == "success" and not result_out.error_message and not result_out.violations
    return TestConfiguredToolResponse(
        status="completed" if is_ok else "failed",
        latency_ms=elapsed_ms,
        tool_name=tool_display_name,
        effective_dynamic_input=clean_dynamic_in,
        output=parsed_output,
        error=result_out.error_message,
        violations=[str(v) for v in (result_out.violations or [])],
    )


async def list_configured_tool_summaries(
    db: AsyncSession,
    current_user: User,
    target_tenant_id: Optional[str],
    q: Optional[str] = None,
    cat_map: Optional[Dict[str, StudioCategoryOption]] = None,
    mcp_only: bool = False,
) -> List[StudioConfiguredToolSummary]:
    """
    Lists Configured Tools visible to caller within `target_tenant_id`:
    - Tenant-scoped tools owned by the tenant.
    - System-wide global tools explicitly assigned via `customer_nodes`.
    - System Admin with no tenant selected sees all tools.
    Parent Base Node disablement cascades to `is_enabled=False` (hidden for non-admins).
    """
    if cat_map is None:
        _, cat_map = await load_categories_list(db)

    stmt = select(
        NodeDB.id,
        NodeDB.name,
        NodeDB.label,
        NodeDB.description,
        NodeDB.category,
        NodeDB.icon,
        NodeDB.color,
        NodeDB.input_contract,
        NodeDB.customer_id,
        NodeDB.parent_node_name,
        NodeDB.tool_slug,
        NodeDB.locked_inputs,
        NodeDB.is_mcp_exposed,
        NodeDB.created_by,
        NodeDB.created_at,
        NodeDB.updated_at,
    ).where(NodeDB.is_configured_tool == True)  # noqa: E712
    if target_tenant_id is not None:
        stmt = stmt.where(or_(NodeDB.customer_id == target_tenant_id, NodeDB.customer_id.is_(None)))
    elif not _is_sys_admin(current_user):
        return []
    if mcp_only:
        stmt = stmt.where(NodeDB.is_mcp_exposed == True)  # noqa: E712
    rows = (await db.execute(stmt.order_by(NodeDB.label.asc()))).mappings().all()
    if not rows:
        return []

    parent_names = {str(r["parent_node_name"]) for r in rows if r["parent_node_name"]}
    tool_names = {str(r["name"]) for r in rows}

    parent_labels: Dict[str, str] = {}
    parent_props_raw: Dict[str, Tuple[Any, Any]] = {}
    if parent_names:
        for pn, pl, pup, psp in (
            await db.execute(
                select(NodeDB.name, NodeDB.label, NodeDB.user_properties, NodeDB.system_properties).where(
                    NodeDB.name.in_(parent_names)
                )
            )
        ).all():
            parent_labels[str(pn)] = str(pl or pn)
            parent_props_raw[str(pn)] = (pup, psp)

    cn_map: Dict[str, Tuple[bool, Dict[str, Any]]] = {}
    if target_tenant_id is not None:
        for n_name, en, props in (
            await db.execute(
                select(CustomerNodeDB.node_name, CustomerNodeDB.is_enabled, CustomerNodeDB.properties).where(
                    CustomerNodeDB.customer_id == target_tenant_id,
                    CustomerNodeDB.node_name.in_(parent_names | tool_names),
                )
            )
        ).all():
            cn_map[str(n_name)] = (bool(en), props if isinstance(props, dict) else {})

    usage_stmt = (
        select(WorkflowNodeDB.agent_name, func.count(func.distinct(WorkflowNodeDB.workflow_id)))
        .join(WorkflowDB, WorkflowDB.id == WorkflowNodeDB.workflow_id)
        .where(WorkflowNodeDB.agent_name.in_(tool_names))
        .group_by(WorkflowNodeDB.agent_name)
    )
    if target_tenant_id is not None:
        usage_stmt = usage_stmt.where(WorkflowDB.customer_id == target_tenant_id)
    usage_map = {str(n): int(c) for n, c in (await db.execute(usage_stmt)).all() if n}

    is_sys = _is_sys_admin(current_user)
    is_t_admin = _is_ten_admin(current_user)
    q_norm = (q or "").strip().lower()
    out: List[StudioConfiguredToolSummary] = []

    for r in rows:
        name = str(r["name"])
        tool_cid = str(r["customer_id"]) if r["customer_id"] is not None else None
        parent = str(r["parent_node_name"] or "")
        label = str(r["label"] or name)
        slug = str(r["tool_slug"] or name)
        desc = str(r["description"] or "")
        if q_norm and q_norm not in f"{label} {slug} {desc} {parent}".lower():
            continue

        own_cn = cn_map.get(name)
        parent_cn = cn_map.get(parent)
        if target_tenant_id is not None:
            # System-wide tools must be explicitly assigned to the tenant
            if tool_cid is None and own_cn is None and not is_sys:
                continue
            own_enabled = own_cn[0] if own_cn else (tool_cid is None and is_sys)
            parent_enabled = parent_cn[0] if parent_cn else is_sys
        else:
            own_enabled = True
            parent_enabled = True

        effective_enabled = bool(own_enabled and parent_enabled)
        if not effective_enabled and not (is_sys or is_t_admin):
            continue

        p_up, p_sp = parent_props_raw.get(parent, (None, None))
        allow_testing = _resolve_allow_testing(p_up, p_sp, parent_cn[1] if parent_cn else {})
        in_contract = r["input_contract"] if isinstance(r["input_contract"], dict) else {}
        locked = r["locked_inputs"] if isinstance(r["locked_inputs"], dict) else {}
        cat_id = str(r["category"] or "tools")
        cat_opt = cat_map.get(cat_id)

        out.append(
            StudioConfiguredToolSummary(
                id=str(r["id"]),
                node_name=name,
                name=label,
                slug=slug,
                parent_base_tool=parent,
                parent_base_label=parent_labels.get(parent, parent),
                parent_enabled=bool(parent_enabled),
                description=desc,
                category=cat_id,
                category_label=cat_opt.label if cat_opt else cat_id,
                category_color=cat_opt.color if cat_opt else r["color"],
                icon=r["icon"],
                color=r["color"],
                scope="system" if tool_cid is None else "tenant",
                customer_id=tool_cid,
                created_by=r["created_by"],
                created_at=r["created_at"],
                updated_at=r["updated_at"],
                dynamic_inputs_count=count_dynamic_inputs(in_contract),
                locked_inputs_count=len(locked),
                usage_count=usage_map.get(name, 0),
                is_enabled=effective_enabled,
                is_mcp_exposed=bool(r["is_mcp_exposed"]),
                can_edit=_can_user_edit_tool(current_user, tool_cid, r["created_by"]),
                can_test=bool((is_sys or is_t_admin or allow_testing) and parent_enabled),
                can_expose_mcp=is_sys or (is_t_admin and tool_cid is not None and tool_cid == str(current_user.customer_id)),
                mcp_tool_spec=build_anthropic_mcp_tool_spec(slug, desc, in_contract),
            )
        )
    return out


async def execute_mcp_tool_call(
    db: AsyncSession,
    current_user: User,
    tool_slug: str,
    arguments: Dict[str, Any],
) -> TestConfiguredToolResponse:
    """
    Executes an MCP `tools/call` for the caller's tenant. Only tools that are
    tenant-entitled, enabled (incl. parent), and `is_mcp_exposed=True` are callable.
    """
    target_tenant_id = str(current_user.customer_id) if current_user.customer_id is not None else None
    visible = await list_configured_tool_summaries(
        db=db,
        current_user=current_user,
        target_tenant_id=target_tenant_id,
        mcp_only=True,
    )
    # Tenant-scoped tool wins over a system-wide tool with the same slug
    matches = sorted(
        (t for t in visible if t.slug == tool_slug and t.is_enabled),
        key=lambda t: 0 if t.scope == "tenant" else 1,
    )
    if not matches:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown tool: {tool_slug}")

    tool = matches[0]
    agent = NodesRegistry.get_node(tool.node_name)
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Tool '{tool_slug}' is not loaded")

    # Runtime config: base defaults < parent tenant creds < tool props < tool tenant overrides
    tool_row = await _fetch_projected_configured_tool(db, tool.id)
    base_node = await _fetch_projected_base_node(db, tool.parent_base_tool)
    cfg: Dict[str, Any] = {
        **property_entries_to_dict(base_node.get("system_properties")),
        **property_entries_to_dict(base_node.get("user_properties")),
    }
    own_tool_cn_props: Dict[str, Any] = {}
    if target_tenant_id is not None:
        for n_name, props in (
            await db.execute(
                select(CustomerNodeDB.node_name, CustomerNodeDB.properties).where(
                    CustomerNodeDB.customer_id == target_tenant_id,
                    CustomerNodeDB.node_name.in_([tool.parent_base_tool, tool.node_name]),
                )
            )
        ).all():
            if isinstance(props, dict):
                if n_name == tool.parent_base_tool:
                    cfg.update(props)
                elif n_name == tool.node_name:
                    own_tool_cn_props = props
    cfg.update(_non_empty_prop_dict(tool_row.get("user_properties")))
    cfg.update({k: v for k, v in own_tool_cn_props.items() if v not in (None, "", MASKED_SECRET)})
    cfg.pop("__base_node__", None)

    locked = tool_row.get("locked_inputs") if isinstance(tool_row.get("locked_inputs"), dict) else {}
    clean_args = {k: v for k, v in (arguments or {}).items() if k not in locked}
    node_inp = NodeInput(
        trace_id=f"mcp_{uuid.uuid4().hex[:12]}",
        data=json.dumps(clean_args, default=str),
        config=cfg,
        context={
            "customer_id": target_tenant_id,
            "user_id": str(current_user.id),
            "source": "mcp",
        },
    )
    t0 = time.perf_counter()
    res = await agent.run(node_inp)
    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)

    out_val: Any = res.response
    if out_val is None and res.data:
        try:
            out_val = json.loads(res.data) if isinstance(res.data, str) else res.data
        except Exception:
            out_val = res.data
    ok = res.status == "success" and not res.error_message and not res.violations
    return TestConfiguredToolResponse(
        status="completed" if ok else "failed",
        latency_ms=elapsed,
        tool_name=tool.name,
        effective_dynamic_input=clean_args,
        output=out_val,
        error=res.error_message,
        violations=[str(v) for v in (res.violations or [])],
    )
