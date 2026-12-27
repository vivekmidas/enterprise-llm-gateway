from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import String, cast, or_, select, delete
import structlog
import json
import uuid
from datetime import datetime

from app.core.database import get_db
from app.models.db_models import CategoryDB, NodeDB, CustomerNodeDB
from app.nodes.properties import (
    property_entries_to_dict,
    get_secret_non_admin_keys,
    get_tenant_editable_system_keys,
    get_required_property_entries,
)
from app.workflows.store import propagate_node_defaults_to_workflows
from app.api.auth.dependencies import get_current_user, require_system_admin, dynamic_api_guard
from app.core.types.users import User
from app.utils.json_sample_generator import generate_sample_json
from app.utils.request_utils import extract_request_info

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/nodes", tags=["nodes"], dependencies=[Depends(dynamic_api_guard)])


def _defaults_from_payload(node_data: dict) -> dict:
    return property_entries_to_dict(node_data.get("user_properties"))

def _nodes_with_categories_query():
    node_columns = [
        column
        for column in NodeDB.__table__.columns
        if column.name not in {"category_id", "category_color"}
    ]

    return (
        select(
            *node_columns,
            CategoryDB.id.label("category_id"),
            CategoryDB.color.label("category_color"),
        )
        .select_from(NodeDB)
        .outerjoin(CategoryDB, cast(CategoryDB.id, String) == NodeDB.category)
    )

async def _fetch_nodes(db: AsyncSession, statement):
    result = await db.execute(statement)
    rows = []
    for row in result.mappings().all():
        d = dict(row)
        raw_nt = str(d.get("node_type") or "NODE").strip().upper()
        d["node_type"] = "NODE" if raw_nt == "DEFAULT" or not raw_nt else raw_nt
        rows.append(d)
    return rows

async def _fetch_node(db: AsyncSession, statement):
    result = await db.execute(statement)
    row = result.mappings().one_or_none()
    if not row:
        return None
    d = dict(row)
    raw_nt = str(d.get("node_type") or "NODE").strip().upper()
    d["node_type"] = "NODE" if raw_nt == "DEFAULT" or not raw_nt else raw_nt
    return d


def _is_sensitive_property(key: str, prop_type: str = "") -> bool:
    """
    ===========================================================================
    BLOCK COMMENT: PROTECTED / PASSWORD PROPERTY DETECTION
    Reference: EPIC-PROPS-CONTRACT-001 / STORY-PROPS-001
    ===========================================================================
    """
    if str(prop_type or "").lower() in {"password", "secret"}:
        return True
    k = str(key or "").lower()
    return any(
        s in k
        for s in [
            "password",
            "token",
            "apikey",
            "api_key",
            "secret",
            "auth_token",
            "secret_key",
            "private_key",
            "client_secret",
        ]
    )


def _merge_customer_config_into_node(
    node: dict,
    overrides: dict,
    mask_sensitive: bool = False,
    hide_admin_secrets: bool = False,
) -> dict:
    def merge_list(properties_val, overrides_dict):
        if not properties_val:
            return []
        if isinstance(properties_val, str):
            try:
                properties_val = json.loads(properties_val)
            except Exception:
                return []
        if not isinstance(properties_val, list):
            return properties_val

        # Flatten accidental nested single-item lists (e.g. [[{"key": "host"}]])
        flat_items = []
        for raw_item in properties_val:
            if isinstance(raw_item, list):
                flat_items.extend(raw_item)
            else:
                flat_items.append(raw_item)
            
        merged = []
        for item in flat_items:
            entry = item
            if isinstance(item, str):
                try:
                    entry = json.loads(item)
                except Exception:
                    continue
            if isinstance(entry, dict):
                # EPIC-NODE-PROPS-UI-001 / STORY-CHOICE-TEXTAREA-VALUES-001:
                # lift legacy comma-separated choice options into `options` before overrides
                from app.nodes.properties import normalize_choice_entry
                entry = normalize_choice_entry(dict(entry))
                key = entry.get("key")
                prop_type = entry.get("type", "")
                is_sens = _is_sensitive_property(key, prop_type)
                if key:
                    if key in overrides_dict:
                        val = overrides_dict[key]
                        if mask_sensitive and is_sens:
                            entry["default"] = "••••••••" if val else ""
                            entry["value"] = "••••••••" if val else ""
                        else:
                            entry["default"] = val
                            entry["value"] = val
                    elif mask_sensitive and is_sens:
                        if entry.get("default"):
                            entry["default"] = "••••••••"
                        if entry.get("value"):
                            entry["value"] = "••••••••"
                    
                    source_key = f"{key}_source"
                    if source_key in overrides_dict:
                        entry["source"] = overrides_dict[source_key]
                merged.append(entry)
        return merged

    node = dict(node)
    # EPIC-PROPS-CONTRACT-001 / STORY-PROPS-001:
    # Build baseline from system_properties defaults first so user_properties inherits
    # system defaults when user_properties default/value is empty, then apply tenant overrides.
    sys_defaults = property_entries_to_dict(node.get("system_properties"))
    effective_overrides = {**sys_defaults, **(overrides or {})}
    user_props = merge_list(node.get("user_properties"), overrides or {})
    for u_entry in user_props:
        if isinstance(u_entry, dict):
            uk = u_entry.get("key")
            is_sens = _is_sensitive_property(uk, u_entry.get("type", ""))
            if uk and (u_entry.get("value") in (None, "") and u_entry.get("default") in (None, "")):
                if uk in effective_overrides and effective_overrides[uk] not in (None, ""):
                    fallback_val = effective_overrides[uk]
                    if mask_sensitive and is_sens:
                        u_entry["value"] = "••••••••"
                        u_entry["default"] = "••••••••"
                    else:
                        u_entry["value"] = fallback_val
                        u_entry["default"] = fallback_val
    system_props = merge_list(node.get("system_properties"), overrides or {})
    # EPIC-LLM-001: Completely hide `secret_to_non_admin` system properties (e.g. system_prompt)
    # from non-system-admin roles so workflow users and tenant admins cannot inspect them.
    if hide_admin_secrets:
        hidden_keys = get_secret_non_admin_keys(node.get("system_properties"))
        if hidden_keys:
            system_props = [
                p for p in system_props
                if not (isinstance(p, dict) and p.get("key") in hidden_keys)
            ]

    node["user_properties"] = user_props
    node["system_properties"] = system_props
    default_allow_testing = bool(sys_defaults.get("allow_node_testing", False)) if "allow_node_testing" in sys_defaults else False
    node["allow_node_testing"] = bool((overrides or {}).get("allow_node_testing", default_allow_testing))
    default_show_in_palette = bool(sys_defaults.get("show_in_palette", True)) if "show_in_palette" in sys_defaults else True
    node["show_in_palette"] = bool((overrides or {}).get("show_in_palette", default_show_in_palette))
    default_is_enabled = bool(sys_defaults.get("is_enabled", True)) if "is_enabled" in sys_defaults else True
    node["is_enabled"] = default_is_enabled
    # STORY-NODE-VISIBILITY-001: Preserve global NodeDB visibility & deletion protection flags
    node["available_for_end_user"] = node.get("available_for_end_user") is not False
    node["is_protected"] = bool(node.get("is_protected", False) or node.get("name") == "base_node")
    node["requires_tenant_config"] = bool(node.get("requires_tenant_config", True))
    return node


from typing import Optional


def _is_tenant_admin_user(user: User) -> bool:
    """Checks if the user is a tenant admin or holds admin:nodes:manage."""
    return (
        user.role == "tenant_admin"
        or getattr(user, "role_type", None) == "tenant_admin"
        or user.has_permission("admin:nodes:manage")
    )


# ==============================================================================
# BLOCK COMMENT: DISABLED CLONE PERMISSION HELPER (MANIFEST SOT ENFORCEMENT)
# Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
# Description:
#     Node cloning/copying from Admin Panel is parked/disabled in favor of
#     shared plugin directories with co-located manifest.json definitions.
# ==============================================================================
# def _can_clone_node(user: User) -> bool:
#     """Checks if the user has permission to clone a node (`system_admin`, `tenant_admin`, or `admin:nodes:clone`)."""
#     return (
#         user.role in ("system_admin", "tenant_admin")
#         or getattr(user, "role_type", None) in ("system_admin", "tenant_admin")
#         or user.has_permission("admin:nodes:clone")
#         or user.has_permission("admin:nodes:manage")
#     )


@router.get("/customer/config")
async def get_customer_node_configs(
    customer_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Retrieves all custom configurations and status of nodes for the active customer."""
    if current_user.role != "system_admin" and not _is_tenant_admin_user(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")
    
    target_customer_id = customer_id
    if current_user.role != "system_admin":
        target_customer_id = current_user.customer_id
    elif current_user.role == "system_admin":
        if target_customer_id is None:
            raise HTTPException(status_code=400, detail="customer_id is required for system admin")
            
    if target_customer_id is None:
        raise HTTPException(status_code=400, detail="customer_id is required")

    stmt = select(CustomerNodeDB).where(CustomerNodeDB.customer_id == target_customer_id)
    result = await db.execute(stmt)
    configs = result.scalars().all()
    
    resolved_configs = []
    for c in configs:
        # Load global node definition
        node_res = await db.execute(select(NodeDB).where(NodeDB.name == c.node_name))
        node = node_res.scalar_one_or_none()
        
        global_defaults = {}
        if node:
            global_defaults = {
                **property_entries_to_dict(node.system_properties),
                **property_entries_to_dict(node.user_properties)
            }
        
        merged_properties = {**global_defaults, **(c.properties or {})}
        if current_user.role != "system_admin" and node:
            for hidden_key in get_secret_non_admin_keys(node.system_properties):
                merged_properties.pop(hidden_key, None)
        resolved_configs.append({
            "node_name": c.node_name,
            "properties": merged_properties,
            "is_enabled": c.is_enabled,
            "label": c.label,
            "updated_at": c.updated_at
        })
        
    return {"configs": resolved_configs}


@router.put("/customer/config/{node_name}")
async def configure_customer_node(
    node_name: str,
    config_data: dict,
    customer_id: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    if current_user.role != "system_admin" and not _is_tenant_admin_user(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")
        
    is_customer_config = (current_user.role != "system_admin") or (current_user.role == "system_admin" and customer_id is not None)
    base_node = None
    
    if is_customer_config:
        # update specific customer node definitions
        target_customer_id = current_user.customer_id if current_user.role != "system_admin" else customer_id
        stmt = select(CustomerNodeDB).where(
            CustomerNodeDB.customer_id == target_customer_id,
            CustomerNodeDB.node_name == node_name
        )
        result = await db.execute(stmt)
        customer_node = result.scalars().first()
        
        # Check if base node exists first
        node_exists_stmt = select(NodeDB).where(NodeDB.name == node_name)
        node_exists_res = await db.execute(node_exists_stmt)
        base_node = node_exists_res.scalars().first()
        if not base_node:
            raise HTTPException(status_code=404, detail="Node not found")
            
        if not customer_node:
            customer_node = CustomerNodeDB(
                customer_id=target_customer_id,
                node_name=node_name,
                is_enabled=True,
                properties={}
            )
            db.add(customer_node)
            
        if current_user.role != "system_admin" and not customer_node.is_enabled and config_data.get("fieldname") != "is_enabled" and "is_enabled" not in config_data:
            raise HTTPException(
                status_code=403,
                detail="This node is locked and cannot be configured because it has been disabled by the system administrator."
            )
    else:
        # system_admin configuring global node properties
        if "label" in config_data and "properties" not in config_data and "fieldname" not in config_data:
            raise HTTPException(
                status_code=400,
                detail="customer_id is required to configure customer-specific fields (label)"
            )
        stmt = select(NodeDB).where(NodeDB.name == node_name)
        result = await db.execute(stmt)
        customer_node = result.scalars().first()
        if not customer_node:
            raise HTTPException(status_code=404, detail="Node not found")
        
    # Detect selective update format
    is_selective = False
    selective_updates = {}

    if ("fieldname" in config_data or "field_name" in config_data) and "value" in config_data:
        is_selective = True
        fn = config_data.get("fieldname") or config_data.get("field_name")
        selective_updates[fn] = config_data.get("value")
    elif "updates" in config_data and isinstance(config_data["updates"], list):
        is_selective = True
        for item in config_data["updates"]:
            if isinstance(item, dict) and ("fieldname" in item or "field_name" in item) and "value" in item:
                fn = item.get("fieldname") or item.get("field_name")
                selective_updates[fn] = item.get("value")
    else:
        # Check if there are dot-notation keys (e.g. properties.api_key) in the payload
        has_dot_keys = any("." in k for k in config_data.keys())
        if has_dot_keys:
            is_selective = True
            selective_updates = config_data

    # ==========================================================================
    # BLOCK COMMENT: MANIFEST SOT — VALUE-ONLY PROPERTY UPDATES (NO ADD/DELETE)
    # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
    # Description:
    #     Property schemas (`user_properties`, `system_properties`) and contracts
    #     (`input_contract`, `output_contract`) are strictly locked to manifest.json.
    #     Users/Admins can ONLY update values of existing manifest-defined keys
    #     and governance toggles (`is_enabled`, `allow_node_testing`, `show_in_palette`).
    # ==========================================================================
    governance_keys = {"is_enabled", "allow_node_testing", "show_in_palette", "available_for_end_user"}
    ref_node_for_keys = base_node if is_customer_config else customer_node
    manifest_allowed_keys = set(governance_keys)
    tenant_editable_sys_keys: set[str] = set()
    if ref_node_for_keys:
        tenant_editable_sys_keys = get_tenant_editable_system_keys(ref_node_for_keys.system_properties)
        manifest_allowed_keys.update(property_entries_to_dict(ref_node_for_keys.user_properties).keys())
        if current_user.role == "system_admin":
            manifest_allowed_keys.update(property_entries_to_dict(ref_node_for_keys.system_properties).keys())
        else:
            # EPIC-LLM-001 / PRD-EXEC-001: Non-system-admins cannot overwrite locked system_properties
            # (e.g. system_prompt, url, api_key); only explicitly `tenant_editable` keys (e.g. llm_profile_id)
            # and user_properties are permitted.
            manifest_allowed_keys.update(tenant_editable_sys_keys)
    manifest_allowed_keys.discard("__base_node__")

    # Helper function for system_admin to update an EXISTING property value selectively
    def update_system_admin_property(customer_node, prop_key, val):
        if val == "••••••••":
            return
        sys_props = customer_node.system_properties or []
        if isinstance(sys_props, dict):
            sys_props = [{"key": k, **(v if isinstance(v, dict) else {})} for k, v in sys_props.items()]
        else:
            sys_props = [dict(item) if isinstance(item, dict) else item for item in sys_props]

        user_props = customer_node.user_properties or []
        if isinstance(user_props, dict):
            user_props = [{"key": k, **(v if isinstance(v, dict) else {})} for k, v in user_props.items()]
        else:
            user_props = [dict(item) if isinstance(item, dict) else item for item in user_props]

        is_system = prop_key.startswith("system-")
        actual_key = prop_key[7:] if is_system else prop_key

        in_sys = any(isinstance(item, dict) and item.get("key") == actual_key for item in sys_props)
        in_user = any(isinstance(item, dict) and item.get("key") == actual_key for item in user_props)

        if is_system or (in_sys and not in_user):
            found = False
            for item in sys_props:
                if isinstance(item, dict) and item.get("key") == actual_key:
                    item["default"] = val
                    item["value"] = val
                    found = True
            # Disabled: Adding arbitrary new system_properties keys from panel is blocked (manifest.json is SOT)
            # Only built-in governance toggles may be persisted if absent in legacy rows.
            if not found and actual_key in governance_keys:
                sys_props.append({"key": actual_key, "default": val, "value": val})
            customer_node.system_properties = sys_props
        elif in_user:
            for item in user_props:
                if isinstance(item, dict) and item.get("key") == actual_key:
                    item["default"] = val
                    item["value"] = val
            # Disabled: Appending new user_properties keys from panel is blocked (manifest.json is SOT)
            # if not found:
            #     user_props.append({"key": actual_key, "default": val, "value": val})
            customer_node.user_properties = user_props

    # Disabled: Property schema mutation (`sync_properties_selective`) blocked — manifest.json is SOT
    # (EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)
    # def sync_properties_selective(db_list, payload_list):
    #     ...

    if is_selective:
        for k, v in selective_updates.items():
            # Disabled: Node label / schema / contract mutations from panel blocked (manifest.json is SOT)
            # if k == "label":
            #     if is_customer_config:
            #         customer_node.label = v
            if k == "is_enabled":
                if is_customer_config:
                    customer_node.is_enabled = bool(v)
                elif current_user.role == "system_admin":
                    update_system_admin_property(customer_node, "system-is_enabled", bool(v))
            elif k == "allow_node_testing":
                if is_customer_config:
                    existing = dict(customer_node.properties or {})
                    existing["allow_node_testing"] = bool(v)
                    customer_node.properties = existing
                elif current_user.role == "system_admin":
                    update_system_admin_property(customer_node, "system-allow_node_testing", bool(v))
            elif k == "show_in_palette":
                if is_customer_config:
                    existing = dict(customer_node.properties or {})
                    existing["show_in_palette"] = bool(v)
                    customer_node.properties = existing
                elif current_user.role == "system_admin":
                    update_system_admin_property(customer_node, "system-show_in_palette", bool(v))
            elif k == "available_for_end_user":
                if current_user.role != "system_admin":
                    raise HTTPException(
                        status_code=403,
                        detail="Only System Administrators can change end-user node visibility.",
                    )
                target_global_node = base_node if is_customer_config else customer_node
                if target_global_node is not None:
                    target_global_node.available_for_end_user = bool(v)
            # Disabled: NodeDB (manifest.json) is SOT for contracts and property schemas
            # (EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)
            # elif k == "input_contract":
            #     customer_node.input_contract = v
            # elif k == "output_contract":
            #     customer_node.output_contract = v
            # elif k == "user_properties" and current_user.role == "system_admin" and not is_customer_config:
            #     customer_node.user_properties = sync_properties_selective(customer_node.user_properties, v)
            # elif k == "system_properties" and current_user.role == "system_admin" and not is_customer_config:
            #     customer_node.system_properties = sync_properties_selective(customer_node.system_properties, v)
            elif k == "properties":
                if is_customer_config:
                    existing = dict(customer_node.properties or {})
                    incoming = {}
                    if isinstance(v, dict):
                        incoming = v
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, dict) and "key" in item:
                                val = item.get("value") if "value" in item else item.get("default")
                                incoming[item["key"]] = val
                    
                    normalized_incoming = {}
                    for pk, pval in incoming.items():
                        norm_key = pk[7:] if pk.startswith("system-") else pk
                        if norm_key in manifest_allowed_keys and pval != "••••••••":
                            normalized_incoming[norm_key] = pval
                    
                    existing.update(normalized_incoming)
                    customer_node.properties = dict(existing)
                elif current_user.role == "system_admin" and not is_customer_config:
                    if isinstance(v, dict):
                        for prop_key, prop_val in v.items():
                            update_system_admin_property(customer_node, prop_key, prop_val)
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, dict) and "key" in item:
                                prop_key = item["key"]
                                prop_val = item.get("value") if "value" in item else item.get("default")
                                update_system_admin_property(customer_node, prop_key, prop_val)
            elif k.startswith("properties."):
                prop_key = k.split(".", 1)[1]
                if is_customer_config:
                    existing = dict(customer_node.properties or {})
                    norm_key = prop_key[7:] if prop_key.startswith("system-") else prop_key
                    if norm_key in manifest_allowed_keys and v != "••••••••":
                        existing[norm_key] = v
                        customer_node.properties = dict(existing)
                elif current_user.role == "system_admin" and not is_customer_config:
                    update_system_admin_property(customer_node, prop_key, v)
    else:
        if "properties" in config_data or "user_properties" in config_data or "system_properties" in config_data:
            properties_data = config_data.get("properties", {})
            # Standardize updates list: list of (key, value) pairs (values ONLY; schema arrays ignored)
            updates = []
            if isinstance(properties_data, dict):
                for k, val in properties_data.items():
                    pk = k[7:] if k.startswith("system-") else k
                    if pk in manifest_allowed_keys and val != "••••••••":
                        updates.append((pk, val))
            elif isinstance(properties_data, list):
                for item in properties_data:
                    if isinstance(item, dict) and "key" in item:
                        k = item["key"]
                        pk = k[7:] if k.startswith("system-") else k
                        val = item.get("value") if "value" in item else item.get("default")
                        if pk in manifest_allowed_keys and val != "••••••••":
                            updates.append((pk, val))

            # ==================================================================
            # BLOCK COMMENT: DISABLED PROPERTY SCHEMA ADDITION / DELETION / SCOPE SWAP
            # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
            # Description:
            #     `user_properties` and `system_properties` schema arrays in payload
            #     are ignored for structural changes (no key deletion, no key addition,
            #     no user<->system scope swapping). Only values of existing manifest
            #     keys are updated.
            # ==================================================================
            # if "user_properties" in config_data or "system_properties" in config_data:
            #     def sync_properties(db_list, payload_list): ...
            #     target_node_for_props.user_properties = sync_properties(...)
            #     target_node_for_props.system_properties = sync_properties(...)

            if is_customer_config:
                existing = dict(customer_node.properties or {})
                for k, v in updates:
                    existing[k] = v
                customer_node.properties = existing
            else:
                for k, v in updates:
                    update_system_admin_property(customer_node, k, v)

        if "is_enabled" in config_data:
            if is_customer_config:
                customer_node.is_enabled = config_data["is_enabled"]
            elif current_user.role == "system_admin":
                update_system_admin_property(customer_node, "system-is_enabled", bool(config_data["is_enabled"]))
        if "allow_node_testing" in config_data:
            if is_customer_config:
                existing = dict(customer_node.properties or {})
                existing["allow_node_testing"] = bool(config_data["allow_node_testing"])
                customer_node.properties = existing
            elif current_user.role == "system_admin":
                update_system_admin_property(customer_node, "system-allow_node_testing", bool(config_data["allow_node_testing"]))
        if "show_in_palette" in config_data:
            if is_customer_config:
                existing = dict(customer_node.properties or {})
                existing["show_in_palette"] = bool(config_data["show_in_palette"])
                customer_node.properties = existing
            elif current_user.role == "system_admin":
                update_system_admin_property(customer_node, "system-show_in_palette", bool(config_data["show_in_palette"]))
        if "available_for_end_user" in config_data:
            if current_user.role != "system_admin":
                raise HTTPException(
                    status_code=403,
                    detail="Only System Administrators can change end-user node visibility.",
                )
            target_global_node = base_node if is_customer_config else customer_node
            if target_global_node is not None:
                target_global_node.available_for_end_user = bool(config_data["available_for_end_user"])

        # ======================================================================
        # BLOCK COMMENT: DISABLED CONTRACT & LABEL MUTATION FROM PANEL
        # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
        # Description:
        #     `input_contract`, `output_contract`, and `label` are locked to
        #     manifest.json (`NodeDB` is sole SOT) for all users including
        #     system_admin and tenant_admin.
        # ======================================================================
        # if "input_contract" in config_data:
        #     customer_node.input_contract = config_data["input_contract"]
        # if "output_contract" in config_data:
        #     customer_node.output_contract = config_data["output_contract"]
        # if "label" in config_data:
        #     if is_customer_config:
        #         customer_node.label = config_data["label"]

    # ==========================================================================
    # BLOCK COMMENT: COMPULSORY NODE CONFIGURATION VALIDATION (EPIC-LLM-001)
    # Blocks saving node property values if any manifest-required property
    # (e.g. system_prompt, user_prompt, llm_profile_id) would be left empty,
    # and verifies that a bound llm_profile_id resolves to a valid LLMProfileDB.
    # Pure governance toggles (is_enabled, allow_node_testing, show_in_palette)
    # bypass property completeness checks.
    # ==========================================================================
    updating_props = (
        (
            is_selective
            and any(k == "properties" or k.startswith("properties.") for k in selective_updates.keys())
        )
        or (
            not is_selective
            and any(k in config_data for k in ("properties", "user_properties", "system_properties"))
        )
    )
    if updating_props and ref_node_for_keys:
        required_entries = get_required_property_entries(
            ref_node_for_keys.system_properties,
            ref_node_for_keys.user_properties,
        )
        if required_entries:
            if is_customer_config:
                effective_after = {
                    **property_entries_to_dict(ref_node_for_keys.system_properties),
                    **property_entries_to_dict(ref_node_for_keys.user_properties),
                    **(customer_node.properties or {}),
                }
            else:
                effective_after = {
                    **property_entries_to_dict(customer_node.system_properties),
                    **property_entries_to_dict(customer_node.user_properties),
                }

            missing_messages = []
            for req_entry in required_entries:
                req_key = req_entry["key"]
                # Tenant admins cannot edit locked system_properties (like system_prompt),
                # so validate only fields editable by their role during tenant config saves.
                if current_user.role != "system_admin" and req_entry["_category"] == "system" and req_key not in tenant_editable_sys_keys:
                    continue
                val = effective_after.get(req_key)
                if val is None or (isinstance(val, str) and not val.strip()):
                    if req_key == "system_prompt":
                        missing_messages.append(
                            "System Prompt is compulsory — please define what the role of this node is."
                        )
                    elif req_key == "user_prompt":
                        missing_messages.append(
                            "User Prompt is compulsory when configuring this node."
                        )
                    elif req_key == "llm_profile_id":
                        missing_messages.append(
                            "LLM Profile (llm_profile_id) is compulsory to bind this node to an approved server and model."
                        )
                    else:
                        label = req_entry.get("label") or req_key
                        missing_messages.append(f"'{label}' ({req_key}) is compulsory and cannot be empty.")

            if missing_messages:
                raise HTTPException(status_code=400, detail=" ".join(missing_messages))

            # Verify bound LLM Profile exists and has a generation model configured
            profile_id_val = effective_after.get("llm_profile_id")
            if profile_id_val and any(e["key"] == "llm_profile_id" for e in required_entries):
                from app.models.db_models import LLMProfileDB
                from app.schemas.profile_sections import ProfileSettings

                pid_str = str(profile_id_val).strip()
                prof_stmt = select(LLMProfileDB).where(
                    or_(LLMProfileDB.id == pid_str, LLMProfileDB.name == pid_str)
                )
                if current_user.role != "system_admin" and current_user.customer_id is not None:
                    prof_stmt = prof_stmt.where(LLMProfileDB.customer_id == str(current_user.customer_id))
                prof_res = await db.execute(prof_stmt)
                prof_row = prof_res.scalar_one_or_none()
                if not prof_row:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Selected LLM Profile '{pid_str}' was not found or is not accessible.",
                    )
                parsed_prof = ProfileSettings.from_db(prof_row.settings or {})
                gen_sec = parsed_prof.generation
                if not getattr(gen_sec, "model", None) or not str(gen_sec.model).strip():
                    raise HTTPException(
                        status_code=400,
                        detail=f"Selected LLM Profile '{prof_row.name}' is missing a configured generation model.",
                    )

    if is_customer_config:
        customer_node.updated_at = datetime.utcnow().isoformat()

    db.add(customer_node)
    await db.commit()
    await db.refresh(customer_node)

    if not is_customer_config:
        # Sync updated default values into in-memory NodesRegistry instance
        from app.nodes.registry import NodesRegistry
        mem_node = NodesRegistry.get_node(node_name)
        if mem_node:
            mem_sys = property_entries_to_dict(customer_node.system_properties)
            mem_usr = property_entries_to_dict(customer_node.user_properties)
            mem_node.system_properties = mem_sys
            mem_node.user_properties = mem_usr
            mem_node.properties = {**mem_sys, **mem_usr}

    if is_customer_config:
        global_defaults = {}
        if base_node:
            global_defaults = {
                **property_entries_to_dict(base_node.system_properties),
                **property_entries_to_dict(base_node.user_properties)
            }
        merged_properties = {**global_defaults, **(customer_node.properties or {})}
        if current_user.role != "system_admin" and base_node:
            for hidden_key in get_secret_non_admin_keys(base_node.system_properties):
                merged_properties.pop(hidden_key, None)
        return {
            "node_name": customer_node.node_name,
            "properties": merged_properties,
            "is_enabled": customer_node.is_enabled,
            "label": base_node.label if base_node else customer_node.label,
            "input_contract": base_node.input_contract if base_node else {},
            "output_contract": base_node.output_contract if base_node else {}
        }
    else:
        return {
            "node_name": customer_node.name,
            "properties": {
                **property_entries_to_dict(customer_node.system_properties),
                **property_entries_to_dict(customer_node.user_properties)
            },
            "is_enabled": True,
            "input_contract": customer_node.input_contract,
            "output_contract": customer_node.output_contract
        }


# ==============================================================================
# BLOCK COMMENT: DISABLED TENANT ADMIN NODE CLONING / COPY ENDPOINT
# Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
# Description:
#     Node cloning/copying via Admin Panel is parked/disabled so manifest.json
#     remains single Source of Truth (SOT). Extending nodes is handled via
#     shared plugin directories with co-located manifest.json files.
# ==============================================================================
# @router.post("/customer/clone")
# async def clone_customer_node(
#     payload: dict,
#     customer_id: Optional[str] = None,
#     current_user: User = Depends(get_current_user),
#     db: AsyncSession = Depends(get_db),
# ):
#     ... (disabled — see EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)


# BLOCK COMMENT: Non-breaking allowed nodes governance for standard users and tenant admins
@router.get("")
async def list_nodes(
    designer_only: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Fetches registered nodes, filtered and merged by customer admin settings."""
    stmt = select(CustomerNodeDB).where(CustomerNodeDB.customer_id == current_user.customer_id)
    result = await db.execute(stmt)
    cust_nodes = {cn.node_name: cn for cn in result.scalars().all()}
    
    nodes = await _fetch_nodes(db, _nodes_with_categories_query())
    
    filtered_nodes = []
    for node in nodes:
        node_name = node.get("name")
        node_cust_id = node.get("customer_id")
        is_conf_tool = bool(node.get("is_configured_tool"))
        parent_base_name = node.get("parent_node_name")
        # STORY-NODE-VISIBILITY-001: Hide non-end-user nodes (e.g. base_node) from non-system-admins
        # and from all roles when querying for designer surfaces (`designer_only=True`).
        if node.get("available_for_end_user") is False:
            if current_user.role != "system_admin" or designer_only:
                continue
        if current_user.role != "system_admin" and node_cust_id is not None:
            if str(node_cust_id) != str(current_user.customer_id):
                continue
        cust_node = cust_nodes.get(node_name)
        parent_cust_node = cust_nodes.get(parent_base_name) if parent_base_name else None
        # STORY-AGENT-002: System-wide Configured Tools require explicit customer_nodes assignment,
        # and disabling the parent Base Node cascades to disable derived Configured Tools.
        parent_allowed = True if (parent_cust_node is None and not is_conf_tool) else (
            parent_cust_node.is_enabled if parent_cust_node is not None else True
        )
        if is_conf_tool and current_user.role != "system_admin":
            if cust_node is None or not cust_node.is_enabled or not parent_allowed:
                continue

        parent_props = (parent_cust_node.properties or {}) if (is_conf_tool and parent_cust_node and parent_cust_node.properties) else {}
        own_props = (cust_node.properties or {}) if (cust_node and cust_node.properties) else {}
        combined_overrides = {**parent_props, **own_props}
        
        if current_user.role == "system_admin" or _is_tenant_admin_user(current_user):
            overrides = combined_overrides
            is_sys_admin = current_user.role == "system_admin"
            merged = _merge_customer_config_into_node(
                node,
                overrides,
                mask_sensitive=not is_sys_admin,
                hide_admin_secrets=not is_sys_admin,
            )
            if cust_node is not None:
                merged["is_enabled"] = bool(cust_node.is_enabled and parent_allowed)
            if current_user.role != "system_admin" and merged.get("is_enabled") is False:
                continue
            if "allow_node_testing" in overrides:
                merged["allow_node_testing"] = bool(overrides.get("allow_node_testing", False))
            filtered_nodes.append(merged)
        else:
            # Standard users (Workflow Designers):
            # Both is_enabled (Visible to Tenant Admin) and show_in_palette (Visible to Users) default to True
            overrides = combined_overrides
            merged = _merge_customer_config_into_node(
                node, overrides, mask_sensitive=True, hide_admin_secrets=True
            )
            is_allowed = (cust_node.is_enabled if cust_node is not None else merged.get("is_enabled", True)) and parent_allowed
            if is_allowed and merged.get("show_in_palette", True):
                merged["is_enabled"] = True
                filtered_nodes.append(merged)
                
    return {"nodes": filtered_nodes}


@router.get("/{node_name}")
async def get_node(
    node_name: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Fetches a specific node definition by name, merged with customer overrides."""
    node = await _fetch_node(
        db,
        _nodes_with_categories_query().where(
            or_(NodeDB.name == node_name, cast(NodeDB.id, String) == node_name)
        ),
    )
    if not node:
        return {"error": "Node not found"}
        
    stmt = select(CustomerNodeDB).where(
        CustomerNodeDB.customer_id == current_user.customer_id,
        CustomerNodeDB.node_name == node["name"]
    )
    result = await db.execute(stmt)
    cust_node = result.scalar_one_or_none()
    parent_cust_node = None
    if node.get("is_configured_tool") and node.get("parent_node_name"):
        p_res = await db.execute(
            select(CustomerNodeDB).where(
                CustomerNodeDB.customer_id == current_user.customer_id,
                CustomerNodeDB.node_name == str(node["parent_node_name"]),
            )
        )
        parent_cust_node = p_res.scalar_one_or_none()
    
    if current_user.role != "system_admin":
        if node.get("customer_id") is not None and str(node.get("customer_id")) != str(current_user.customer_id):
            return {"error": "Node not found or not enabled by admin"}
        if not cust_node or not cust_node.is_enabled:
            return {"error": "Node not found or not enabled by admin"}
        if node.get("is_configured_tool") and node.get("parent_node_name"):
            if parent_cust_node is not None and not parent_cust_node.is_enabled:
                return {"error": "Parent base tool is disabled by admin"}
            
    parent_props = (parent_cust_node.properties or {}) if (parent_cust_node and parent_cust_node.properties) else {}
    own_props = (cust_node.properties or {}) if (cust_node and cust_node.properties) else {}
    overrides = {**parent_props, **own_props}
    is_sys_admin = current_user.role == "system_admin"
    merged_node = _merge_customer_config_into_node(
        node,
        overrides,
        mask_sensitive=not is_sys_admin,
        hide_admin_secrets=not is_sys_admin,
    )
    merged_node["is_enabled"] = cust_node.is_enabled if cust_node else True
    # Disabled: NodeDB (manifest.json) is sole SOT for contracts & label
    # (EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)
    # if cust_node:
    #     if cust_node.input_contract is not None:
    #         merged_node["input_contract"] = cust_node.input_contract
    #     if cust_node.output_contract is not None:
    #         merged_node["output_contract"] = cust_node.output_contract
    #     if getattr(cust_node, "label", None) is not None:
    #         merged_node["label"] = cust_node.label
    return {"node": merged_node}


@router.get("/id/{id}")
async def get_node_by_id(
    id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Fetches a specific node definition by ID, merged with customer overrides."""
    node = await _fetch_node(
        db,
        _nodes_with_categories_query().where(cast(NodeDB.id, String) == id),
    )
    if not node:
        return {"error": "Node not found"}
        
    stmt = select(CustomerNodeDB).where(
        CustomerNodeDB.customer_id == current_user.customer_id,
        CustomerNodeDB.node_name == node["name"]
    )
    result = await db.execute(stmt)
    cust_node = result.scalar_one_or_none()
    parent_cust_node = None
    if node.get("is_configured_tool") and node.get("parent_node_name"):
        p_res = await db.execute(
            select(CustomerNodeDB).where(
                CustomerNodeDB.customer_id == current_user.customer_id,
                CustomerNodeDB.node_name == str(node["parent_node_name"]),
            )
        )
        parent_cust_node = p_res.scalar_one_or_none()
    
    if current_user.role != "system_admin":
        if node.get("customer_id") is not None and str(node.get("customer_id")) != str(current_user.customer_id):
            return {"error": "Node not found or not enabled by admin"}
        if not cust_node or not cust_node.is_enabled:
            return {"error": "Node not found or not enabled by admin"}
        if node.get("is_configured_tool") and node.get("parent_node_name"):
            if parent_cust_node is not None and not parent_cust_node.is_enabled:
                return {"error": "Parent base tool is disabled by admin"}
            
    parent_props = (parent_cust_node.properties or {}) if (parent_cust_node and parent_cust_node.properties) else {}
    own_props = (cust_node.properties or {}) if (cust_node and cust_node.properties) else {}
    overrides = {**parent_props, **own_props}
    is_sys_admin = current_user.role == "system_admin"
    merged_node = _merge_customer_config_into_node(
        node,
        overrides,
        mask_sensitive=not is_sys_admin,
        hide_admin_secrets=not is_sys_admin,
    )
    merged_node["is_enabled"] = cust_node.is_enabled if cust_node else True
    if cust_node:
        # Disabled: NodeDB is SOT for contracts
        # if cust_node.input_contract is not None:
        #     merged_node["input_contract"] = cust_node.input_contract
        # if cust_node.output_contract is not None:
        #     merged_node["output_contract"] = cust_node.output_contract
        if getattr(cust_node, "label", None) is not None:
            merged_node["label"] = cust_node.label
    return {"node": merged_node}


async def _resolve_category_id(category_val: str, db: AsyncSession) -> str:
    if not category_val:
        return category_val
    try:
        stmt = select(CategoryDB).where(
            or_(
                cast(CategoryDB.id, String) == category_val,
                CategoryDB.group == category_val,
                CategoryDB.label == category_val
            )
        )
        result = await db.execute(stmt)
        category_obj = result.scalar_one_or_none()
        if category_obj:
            return str(category_obj.id)
    except Exception as e:
        logger.error("error_resolving_category_id", error=str(e))
    return category_val


# ==============================================================================
# BLOCK COMMENT: DISABLED DIRECT NODE CATALOG CREATION & SCHEMA/CONTRACT UPDATE
# Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
# Description:
#     Global node definitions, property schemas (`user_properties` and
#     `system_properties`), and contracts (`input_contract`, `output_contract`)
#     are strictly defined via co-located `manifest.json` files and synced on
#     semantic version bump. Direct catalog creation/mutation from UI is disabled
#     for all users (including system_admin and tenant_admin).
# ==============================================================================
# @router.put("/{node_name}")
# async def update_node(
#     node_name: str,
#     node_data: dict,
#     current_user: User = Depends(require_system_admin),
#     db: AsyncSession = Depends(get_db)
# ):
#     ... (disabled — see EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)
#
# @router.post("")
# async def create_node(
#     node_data: dict,
#     current_user: User = Depends(require_system_admin),
#     db: AsyncSession = Depends(get_db)
# ):
#     ... (disabled — see EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)


@router.get("/categories/{category_id}")
async def get_nodes_by_category(
    category_id: str,
    designer_only: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Fetches all nodes belonging to a specific category, filtered by tenant configuration."""
    stmt = select(CustomerNodeDB).where(CustomerNodeDB.customer_id == current_user.customer_id)
    result = await db.execute(stmt)
    cust_nodes = {cn.node_name: cn for cn in result.scalars().all()}

    nodes = await _fetch_nodes(
        db,
        _nodes_with_categories_query().where(cast(CategoryDB.id, String) == category_id),
    )

    filtered_nodes = []
    for node in nodes:
        node_name = node.get("name")
        node_cust_id = node.get("customer_id")
        is_conf_tool = bool(node.get("is_configured_tool"))
        parent_base_name = node.get("parent_node_name")
        # STORY-NODE-VISIBILITY-001: Hide non-end-user nodes from non-system-admins and designer surfaces
        if node.get("available_for_end_user") is False:
            if current_user.role != "system_admin" or designer_only:
                continue
        if current_user.role != "system_admin" and node_cust_id is not None:
            if str(node_cust_id) != str(current_user.customer_id):
                continue
        cust_node = cust_nodes.get(node_name)
        parent_cust_node = cust_nodes.get(parent_base_name) if parent_base_name else None
        parent_allowed = parent_cust_node.is_enabled if parent_cust_node is not None else True
        if is_conf_tool and current_user.role != "system_admin":
            if cust_node is None or not cust_node.is_enabled or not parent_allowed:
                continue

        parent_props = (parent_cust_node.properties or {}) if (is_conf_tool and parent_cust_node and parent_cust_node.properties) else {}
        own_props = (cust_node.properties or {}) if (cust_node and cust_node.properties) else {}
        combined_overrides = {**parent_props, **own_props}

        if current_user.role == "system_admin" or _is_tenant_admin_user(current_user):
            overrides = combined_overrides
            is_sys_admin = current_user.role == "system_admin"
            merged = _merge_customer_config_into_node(
                node,
                overrides,
                mask_sensitive=not is_sys_admin,
                hide_admin_secrets=not is_sys_admin,
            )
            merged["is_enabled"] = bool((cust_node.is_enabled if cust_node else True) and parent_allowed)
            if current_user.role != "system_admin" and not merged["is_enabled"]:
                continue
            filtered_nodes.append(merged)
        else:
            is_allowed = (cust_node.is_enabled if cust_node else True) and parent_allowed
            if is_allowed:
                overrides = combined_overrides
                merged = _merge_customer_config_into_node(node, overrides, mask_sensitive=True)
                if not merged.get("show_in_palette", True):
                    continue
                merged["is_enabled"] = True
                # Disabled: NodeDB (manifest.json) is sole SOT for contracts & label
                # (EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001)
                # if cust_node:
                #     if cust_node.input_contract is not None:
                #         merged["input_contract"] = cust_node.input_contract
                #     if cust_node.output_contract is not None:
                #         merged["output_contract"] = cust_node.output_contract
                #     if getattr(cust_node, "label", None) is not None:
                #         merged["label"] = cust_node.label
                filtered_nodes.append(merged)

    return {"nodes": filtered_nodes}


import shutil
from pathlib import Path

@router.delete("/{node_name}")
async def delete_node(
    node_name: str,
    force: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Deletes a custom node.
    Only System Admins (for global/system nodes) or Tenant Admins (for their customer-scoped nodes) can delete.
    If the node is used in workflows, it flags them unless force=True is passed.
    """
    if current_user.role != "system_admin" and not _is_tenant_admin_user(current_user):
        raise HTTPException(status_code=403, detail="Admin permissions required to delete nodes")

    # Fetch the node definition
    stmt = select(NodeDB).where(NodeDB.name == node_name)
    res = await db.execute(stmt)
    node = res.scalar_one_or_none()
    
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_name}' not found")

    # STORY-NODE-VISIBILITY-001: Protect base/system-protected and non-end-user nodes from deletion
    if (
        bool(getattr(node, "is_protected", False))
        or node.name == "base_node"
        or getattr(node, "available_for_end_user", True) is False
    ):
        raise HTTPException(
            status_code=403,
            detail=f"Node '{node_name}' is protected and cannot be deleted.",
        )

    # Check authorization:
    if current_user.role != "system_admin":
        if node.customer_id is None or str(node.customer_id) != str(current_user.customer_id):
            raise HTTPException(status_code=403, detail="You do not have permission to delete this node")

    # Scan workflows to check if node is in use
    from app.models.db_models import WorkflowDB
    import json
    
    workflow_stmt = select(WorkflowDB)
    workflow_res = await db.execute(workflow_stmt)
    workflows = workflow_res.scalars().all()
    
    used_in_workflows = []
    for workflow in workflows:
        nodes = []
        nodes_structure_str = workflow.nodes_structure
        if nodes_structure_str:
            try:
                nodes = json.loads(nodes_structure_str)
            except Exception:
                pass
        elif workflow.definition:
            definition = workflow.definition
            if isinstance(definition, str):
                try:
                    definition = json.loads(definition)
                except Exception:
                    pass
            if isinstance(definition, dict):
                nodes = definition.get("nodes") or definition.get("nodes_structure") or []
                
        for n in nodes:
            node_data = n.get("data", {})
            n_name = node_data.get("name") or n.get("name")
            if n_name == node_name:
                used_in_workflows.append({
                    "id": workflow.id,
                    "name": workflow.name
                })
                break
                
    if used_in_workflows and not force:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "NODE_IN_USE",
                "message": f"Node '{node_name}' is currently used in active workflows. Deleting it will mark these workflows as unrunnable.",
                "workflows": used_in_workflows
            }
        )

    # Delete database records from NodeDB and CustomerNodeDB
    await db.execute(delete(CustomerNodeDB).where(CustomerNodeDB.node_name == node_name))
    await db.execute(delete(NodeDB).where(NodeDB.name == node_name))
    await db.commit()

    # Evict from NodesRegistry memory map
    from app.nodes.registry import NodesRegistry
    if node_name in NodesRegistry._nodes:
        del NodesRegistry._nodes[node_name]

    # Delete files from disk if it's a plugin node
    base_plugins_path = Path("plugins/nodes")
    clean_name = node_name
    if node.customer_id is not None:
        prefix = f"customer_{node.customer_id}_"
        if clean_name.startswith(prefix):
            clean_name = clean_name[len(prefix):]

    target_paths = [
        base_plugins_path / "system" / clean_name,
        base_plugins_path / "client" / str(node.customer_id) / clean_name if node.customer_id is not None else None,
    ]
    
    for path in target_paths:
        if path and path.exists() and path.is_dir():
            try:
                shutil.rmtree(path)
                logger.info("deleted_plugin_directory", path=str(path))
            except Exception as e:
                logger.error("failed_to_delete_plugin_directory", path=str(path), error=str(e))

    # Synchronize all workflows runnability
    from app.workflows.service import sync_workflows_runnability
    await sync_workflows_runnability(db)

    return {"message": f"Node '{node_name}' has been successfully removed."}

@router.post("/json-samples")
async def get_json_samples(
    payload:dict,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
   
):
    """
    Returns a sample JSON based on the schema
    """
    return generate_sample_json(payload["schema"])

# BLOCK COMMENT: Isolated node testing endpoints with tenant safety switch (allow_node_testing)
@router.post("/test-node")
@router.post("/{node_name}/test")
@router.post("/api/nodes/test-node")
@router.post("/api/nodes/{node_name}/test")
async def test_node_directly(
    payload: dict,
    node_name: Optional[str] = None,
    current_user: User = Depends(dynamic_api_guard),
    db: AsyncSession = Depends(get_db),
    http_request: Request = None,
):
    """
    Executes a specific node directly for testing/playground purposes.
    Controlled by tenant/node property `allow_node_testing`.
    Only accessible by Admin and System Admin.
    """
    import json
    import time
    from fastapi import HTTPException
    from app.core.types.common import NodeInput
    from app.nodes.registry import NodesRegistry
    
    target_node_name = node_name or payload.get("node_name")
    if not target_node_name:
        raise HTTPException(status_code=400, detail="Missing required field 'node_name'")
        
    node = NodesRegistry.get_node(target_node_name)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{target_node_name}' not found")

    from app.api.auth.dependencies import verify_node_tenant_access
    await verify_node_tenant_access(node_name=target_node_name, current_user=current_user, db=db)

    # BLOCK COMMENT: Default disabled for isolated node testing unless explicitly enabled
    if current_user.role != "system_admin" and current_user.customer_id is not None:
        allow_testing = False
        
        # 1. Check workflow node instance level if workflow_id and agent_node_id are passed
        workflow_id = payload.get("workflow_id")
        agent_node_id = payload.get("agent_node_id") or payload.get("node_id")
        if workflow_id and agent_node_id:
            from app.models.db_models import WorkflowNodePropertyDB
            wf_prop_res = await db.execute(
                select(WorkflowNodePropertyDB).where(
                    WorkflowNodePropertyDB.workflow_id == str(workflow_id),
                    WorkflowNodePropertyDB.agent_node_id == str(agent_node_id)
                )
            )
            wf_prop_row = wf_prop_res.scalars().first()
            if wf_prop_row:
                if wf_prop_row.allow_node_testing is not None:
                    allow_testing = bool(wf_prop_row.allow_node_testing)
                elif wf_prop_row.properties and isinstance(wf_prop_row.properties, dict) and "allow_node_testing" in wf_prop_row.properties:
                    allow_testing = bool(wf_prop_row.properties["allow_node_testing"])

        # 2. Check tenant CustomerNodeDB if not determined at workflow level
        if not allow_testing:
            stmt = select(CustomerNodeDB).where(
                CustomerNodeDB.customer_id == current_user.customer_id,
                CustomerNodeDB.node_name == target_node_name
            )
            res = await db.execute(stmt)
            cust_node_row = res.scalars().first()
            if cust_node_row and cust_node_row.properties and isinstance(cust_node_row.properties, dict):
                if "allow_node_testing" in cust_node_row.properties:
                    allow_testing = bool(cust_node_row.properties.get("allow_node_testing", False))

        if not allow_testing:
            raise HTTPException(
                status_code=403,
                detail=f"Isolated node testing is disabled for node '{target_node_name}'. An administrator must enable testing for this node."
            )

    config_override = payload.get("config") or payload.get("properties") or {}
    data_val = payload #.get("data") or payload.get("input") or payload.get("input_payload")
    context = payload.get("context") or {}
    
    # Secure customer isolation: override or inject user's customer_id
    user_data = {
        "user_id": current_user.id,
        "customer_id": current_user.customer_id,
        "role": current_user.role
    }
    context["user_data"] = user_data
    context["customer_id"] = current_user.customer_id
    context["tenant_id"] = current_user.customer_id

    # DESIGN CHANGE (inbound request capture, all endpoints): server-side request
    # snapshot overrides any client-supplied context["request"] (anti-spoofing).
    trace_id = str(uuid.uuid4())
    if http_request is not None:
        context["request"] = extract_request_info(
            http_request,
            body=await http_request.body(),
            source="node_test",
            trace_id=trace_id,
            extra={
                "node_name": target_node_name,
                "user_id": current_user.id,
                "tenant_id": current_user.customer_id,
                "role": current_user.role,
            },
        )

    # If node has test method on BaseNode, run isolated test
    if hasattr(node, "test") and callable(node.test) and isinstance(data_val, dict):
        try:
            test_result = await node.test(
                test_input=data_val,
                override_properties=config_override,
                context=context,
                trace_id=trace_id,
            )
            return test_result
        except Exception as e:
            logger.exception("isolated_node_test_method_failed", node_name=target_node_name)

    # Fallback to standard node.run / node.execute
    if isinstance(data_val, (dict, list)):
        data_str = json.dumps(data_val)
    elif data_val is not None:
        data_str = str(data_val)
    else:
        data_str = ""
        
    resolved_config = node.get_resolved_properties(instance_overrides=config_override) if hasattr(node, "get_resolved_properties") else config_override

    node_input = NodeInput(
        trace_id=trace_id,
        data=data_str,
        config=resolved_config,
        context=context
    )
    
    try:
        node_output = await node.run(node_input)
        
        output_data = node_output.data
        try:
            output_data = json.loads(node_output.data)
        except Exception:
            pass
            
        return {
            "status": node_output.status,
            "data": output_data,
            "error_message": node_output.error_message,
            "error_code": node_output.error_code,
            "violations": node_output.violations,
            "metadata": node_output.metadata,
            # DESIGN CHANGE (node timing -> metadata): latency read from node metadata
            "latency_ms": (node_output.metadata or {}).get("latency_ms", 0.0)
        }
    except Exception as e:
        logger.exception("direct_node_execution_failed", node_name=target_node_name)
        raise HTTPException(status_code=500, detail=f"Direct node execution failed: {str(e)}")


# ==============================================================================
# BLOCK COMMENT: SECURED NER PROVIDER CACHE & STAGING STATUS ENDPOINT
# Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002
# Description:
#     Allows System Admins and Tenant Admins to inspect `NLP_MODEL_CACHE_DIR`,
#     registered `nlp_providers` (`spacy`, `huggingface`, `custom`), disk/env
#     availability, and active RAM cache occupancy without loading any model.
# ==============================================================================
@router.get("/nlp_query_analyzer/models/status")
async def get_nlp_models_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "system_admin" and not _is_tenant_admin_user(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.nodes.built_in.nlp.nlp_analyzer.model_manager import NLPModelManager
    from app.nodes.built_in.nlp.nlp_analyzer.providers.registry import parse_nlp_providers

    stmt = select(NodeDB).where(NodeDB.name == "nlp_query_analyzer")
    res = await db.execute(stmt)
    db_node = res.scalars().first()
    sys_props = property_entries_to_dict(db_node.system_properties) if db_node else {}
    providers_cfg = parse_nlp_providers(sys_props)
    ttl_sec = float(sys_props.get("model_idle_ttl_seconds") or 300.0)

    manager = NLPModelManager.get_instance()
    return manager.list_provider_status(providers_cfg, idle_ttl_seconds=ttl_sec)




