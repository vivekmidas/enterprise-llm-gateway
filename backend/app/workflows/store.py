import json
import copy
import structlog
from opentelemetry import trace
from typing import Any, Optional
from datetime import datetime
from fastapi import HTTPException
from app.workflows.class_models import NodeConfig, WorkflowDefinition
from app.core.cache import workflow_cache
from app.core.database import AsyncSessionLocal
from app.models.db_models import NodeDB, WorkflowDB, WorkflowNodeDB, WorkflowNodePropertyDB
from app.nodes.properties import property_entries_to_dict
from sqlalchemy import select, delete

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)


def _safe_set_span_attribute(span: Any, key: str, value: Any) -> None:
    if span and value is not None:
        if isinstance(value, (bool, str, bytes, int, float)):
            span.set_attribute(key, value)
        else:
            span.set_attribute(key, str(value))


def _safe_json_loads(value: Any, fallback: Any = None) -> Any:
    if value is None:
        return fallback
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return fallback


def _property_value_to_db(value: Any) -> str:
    return json.dumps(value)


def _property_value_from_db(value: str) -> Any:
    return _safe_json_loads(value, value)


def _node_to_dict(node: Any) -> dict:
    return node if isinstance(node, dict) else node.model_dump()


def _extract_node_properties(node: dict) -> dict:
    data = node.get("data") or {}
    properties = data.get("properties") or node.get("properties") or {}
    return properties if isinstance(properties, dict) else {}


# Transient ReactFlow execution state keys that must never persist in WorkflowDB.definition
TRANSIENT_NODE_DATA_KEYS = ("executionStatus", "output", "error")


def _strip_node_property_payload(node: dict) -> dict:
    stripped = copy.deepcopy(node)
    # for key in PROPERTY_KEYS:
    #     stripped.pop(key, None)

    data = stripped.get("data")
    if isinstance(data, dict):
        # STORY-OBS-CLEAR-001: Remove transient in-builder execution status/output/error
        # before persisting workflow definitions so saved graphs always remain idle.
        for key in TRANSIENT_NODE_DATA_KEYS:
            data.pop(key, None)

    return stripped


def _sanitize_workflow_definition(definition: WorkflowDefinition) -> WorkflowDefinition:
    sanitized = definition.model_copy(deep=True)
    sanitized.nodes_structure = [
        NodeConfig.model_validate(_strip_node_property_payload(_node_to_dict(node)))
        for node in (definition.nodes_structure or [])
    ]
    return sanitized


def _default_properties_from_node_definition(node_definition: NodeDB | None) -> dict:
    if not node_definition:
        return {}

    # ==========================================================================
    # BLOCK COMMENT: EXCLUDE EMPTY PLACEHOLDERS & GOVERNANCE FLAGS FROM INSTANCE SEED
    # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
    # Description:
    #     Omits empty ("", None) manifest placeholders and governance flags when
    #     initializing WorkflowNodePropertyDB so tenant-level property values
    #     configured in CustomerNodeDB.properties are not shadowed by empty strings.
    # ==========================================================================
    raw_defaults = property_entries_to_dict(node_definition.user_properties)
    return {
        k: v
        for k, v in raw_defaults.items()
        if v not in (None, "") and k not in ("allow_node_testing", "show_in_palette")
    }


async def _get_workflow_node(
    session,
    workflow_id: str,
    agent_node_id: str,
) -> WorkflowNodeDB | None:
    result = await session.execute(
        select(WorkflowNodeDB).where(
            WorkflowNodeDB.workflow_id == workflow_id,
            WorkflowNodeDB.agent_node_id == agent_node_id,
        )
    )
    return result.scalar_one_or_none()

async def _get_workflow_node_details(session,
    node_name: str,
) -> NodeDB | None:
   
    result = await session.execute(
        select(NodeDB).where(
            NodeDB.name == node_name
        )
    )
    return  result.scalar_one_or_none()


async def _load_workflow_node_properties(
    session,
    workflow_id: str,
    agent_node_id: str
) -> dict:
    result = await session.execute(
        select(WorkflowNodePropertyDB).where(
            WorkflowNodePropertyDB.workflow_id == workflow_id,
            WorkflowNodePropertyDB.agent_node_id == agent_node_id,
        )
    )
    row = result.scalar_one_or_none()
    if row:
        props = row.properties if isinstance(row.properties, dict) else _safe_json_loads(row.properties, {})
        if row.allow_node_testing is not None:
            props["allow_node_testing"] = row.allow_node_testing
        return props
    return {}


def _build_workflow_definition_from_db(db_workflow: WorkflowDB) -> WorkflowDefinition:
    """
    Reconstructs a WorkflowDefinition by merging column-level metadata 
    with the ReactFlow-specific graph data in the definition JSON.
    """
    raw_ui_data = _safe_json_loads(db_workflow.definition, {})
    
    # ReactFlow nodes and edges might be stored under specific keys
    nodes = raw_ui_data.get("nodes") or raw_ui_data.get("nodes_structure") or []
    edges = raw_ui_data.get("edges") or []

    # Reconstruct the definition object using DB columns for metadata
    definition_dict = {
        **raw_ui_data,  # Preserves extra UI state like viewport
        "id": db_workflow.id,
        "name": db_workflow.name,
        "description": db_workflow.description,
        "version": str(db_workflow.version),
        "category": db_workflow.category,
        "is_enabled": db_workflow.is_enabled,
        "is_runnable": getattr(db_workflow, "is_runnable", True),
        "asset_type": getattr(db_workflow, "asset_type", None) or "workflow",
        "tags": getattr(db_workflow, "tags", None) or [],
        "user_id": db_workflow.user_id or db_workflow.created_by,
        "customer_id": db_workflow.customer_id,
        "updated_at": db_workflow.updated_at,
        "nodes_structure": nodes,
        "edges": edges
    }
    return WorkflowDefinition.model_validate(definition_dict)


async def get_workflow_node_properties(workflow_id: str, agent_node_id: str) -> dict:
    async with AsyncSessionLocal() as session:
        workflow_node = await _get_workflow_node(session, workflow_id, agent_node_id)
        if not workflow_node:
            raise HTTPException(
                status_code=404,
                detail=f"Workflow node '{agent_node_id}' not found in workflow '{workflow_id}'",
            )
        
        # Load workflow metadata to get customer_id
        stmt = select(WorkflowDB).where(WorkflowDB.id == workflow_id)
        result = await session.execute(stmt)
        db_workflow = result.scalar_one_or_none()
        customer_id = db_workflow.customer_id if db_workflow else None
        
        system_node_properties = await _get_workflow_node_details(session, workflow_node.agent_name)

        # Load tenant overrides (inheriting parent Base Node tenant credentials for Configured Tools)
        tenant_overrides = {}
        if customer_id is not None and workflow_node.agent_name:
            from app.models.db_models import CustomerNodeDB
            parent_base_name = getattr(system_node_properties, "parent_node_name", None) if (system_node_properties and getattr(system_node_properties, "is_configured_tool", False)) else None
            if parent_base_name:
                p_res = await session.execute(
                    select(CustomerNodeDB).where(
                        CustomerNodeDB.customer_id == customer_id,
                        CustomerNodeDB.node_name == parent_base_name,
                    )
                )
                p_cn = p_res.scalar_one_or_none()
                if p_cn and p_cn.properties:
                    tenant_overrides.update(p_cn.properties)
            cust_res = await session.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == customer_id,
                    CustomerNodeDB.node_name == workflow_node.agent_name
                )
            )
            cust_node = cust_res.scalar_one_or_none()
            if cust_node and cust_node.properties:
                tenant_overrides.update(cust_node.properties)

        workflow_overrides = await _load_workflow_node_properties(session, workflow_id, agent_node_id)
        
        global_system_defaults = property_entries_to_dict(system_node_properties.system_properties) if system_node_properties else {}
        global_user_defaults = property_entries_to_dict(system_node_properties.user_properties) if system_node_properties else {}

        # System properties are sacrosanct (no tenant overrides for infra keys, but testing switch can resolve)
        resolved_system = dict(global_system_defaults)
        
        # User properties resolved with correct precedence (instance > tenant > global)
        global_user_defaults.pop("allow_node_testing", None)
        resolved_user = {}
        for k, v in global_user_defaults.items():
            if k == "allow_node_testing":
                continue
            if k in workflow_overrides:
                resolved_user[k] = workflow_overrides[k]
            elif k in tenant_overrides:
                resolved_user[k] = tenant_overrides[k]
            else:
                resolved_user[k] = v

        # Resolve allow_node_testing into system properties
        if "allow_node_testing" in workflow_overrides:
            resolved_system["allow_node_testing"] = bool(workflow_overrides["allow_node_testing"])
        elif "allow_node_testing" in tenant_overrides:
            resolved_system["allow_node_testing"] = bool(tenant_overrides["allow_node_testing"])

        # Preserve only explicit workflow-level custom keys (mapping_template, expected_output);
        # drop stale/undeclared keys from instance_overrides/tenant_overrides when node manifest exists.
        allowed_custom_keys = {"mapping_template", "expected_output"}
        if system_node_properties is not None:
            for k in allowed_custom_keys:
                if k in workflow_overrides and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = workflow_overrides[k]
                elif k in tenant_overrides and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = tenant_overrides[k]
        else:
            for k, v in workflow_overrides.items():
                if k != "allow_node_testing" and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = v
            for k, v in tenant_overrides.items():
                if k != "allow_node_testing" and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = v
                
        return {**resolved_system, **resolved_user}

async def get_nodes_properties(agent_name: str) -> dict:
    async with AsyncSessionLocal() as session:
        nodeProperties = await _get_nodes_properties(session,agent_name)
        if not nodeProperties:
            raise HTTPException(
                status_code=404,
                detail=f"Workflow node '{agent_name}' not found",
            )
        return await _load_workflow_node_properties(session,agent_name)

def is_trigger_node(
    catalog_node: Any = None,
    node_data: Optional[dict] = None,
    agent_name: Optional[str] = None,
) -> bool:
    """
    Determines whether a node is a TRIGGER (`node_type == "TRIGGER"`).
    Used as the single gate for per-workflow instance contract overrides in
    `workflow_node_properties` (STORY-TRIGGER-CONTRACT-001).
    """
    if catalog_node is not None:
        nt = getattr(catalog_node, "node_type", None)
        if nt:
            return str(nt).strip().upper() == "TRIGGER"
    if isinstance(node_data, dict):
        nt = node_data.get("node_type") or node_data.get("nodeType")
        if nt:
            return str(nt).strip().upper() == "TRIGGER"
    if agent_name:
        try:
            from app.nodes.registry import NodesRegistry
            reg_node = NodesRegistry.get_node(agent_name)
            if reg_node is not None:
                nt = getattr(reg_node, "node_type", None)
                if nt:
                    return str(nt).strip().upper() == "TRIGGER"
        except Exception:
            pass
    return False


async def update_workflow_node_properties(
    workflow_id: str,
    agent_node_id: str,
    properties: dict,
    label: Optional[str] = None,
    input_contract: Optional[dict] = None,
    output_contract: Optional[dict] = None,
    allow_node_testing: Optional[bool] = None,
) -> dict:
    if allow_node_testing is None and "allow_node_testing" in properties:
        allow_node_testing = bool(properties.pop("allow_node_testing"))
        
    async with AsyncSessionLocal() as session:
        async with session.begin():
            workflow_node = await _get_workflow_node(session, workflow_id, agent_node_id)
            if not workflow_node:
                stmt = select(WorkflowDB).where(WorkflowDB.id == workflow_id)
                res = await session.execute(stmt)
                db_wf = res.scalar_one_or_none()
                if not db_wf:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Workflow '{workflow_id}' not found when updating node '{agent_node_id}'",
                    )

                agent_name = properties.get("name") or properties.get("agent_name") or ""
                if not agent_name and db_wf.definition:
                    raw_ui_data = _safe_json_loads(db_wf.definition, {})
                    nodes = raw_ui_data.get("nodes") or raw_ui_data.get("nodes_structure") or []
                    for n in nodes:
                        n_dict = _node_to_dict(n)
                        if n_dict.get("id") == agent_node_id:
                            agent_name = (n_dict.get("data") or {}).get("name") or n_dict.get("name") or ""
                            break

                workflow_node = WorkflowNodeDB(
                    workflow_id=workflow_id,
                    agent_node_id=agent_node_id,
                    agent_name=agent_name,
                    updated_at=db_wf.updated_at
                )
                session.add(workflow_node)
                await session.flush()

            # Get existing label and contracts first, fallback to passed values
            existing_result = await session.execute(
                select(
                    WorkflowNodePropertyDB.label,
                    WorkflowNodePropertyDB.input_contract,
                    WorkflowNodePropertyDB.output_contract,
                    WorkflowNodePropertyDB.allow_node_testing
                ).where(
                    WorkflowNodePropertyDB.workflow_id == workflow_id,
                    WorkflowNodePropertyDB.agent_node_id == agent_node_id
                )
            )
            existing_row = existing_result.first()
            
            existing_label = None
            existing_input_contract = None
            existing_output_contract = None
            existing_allow_node_testing = None
            if existing_row:
                existing_label, existing_input_contract, existing_output_contract, existing_allow_node_testing = existing_row

            agent_name = (workflow_node.agent_name if workflow_node else "") or properties.get("name") or ""
            catalog_res = await session.execute(select(NodeDB).where(NodeDB.name == agent_name))
            catalog_node = catalog_res.scalars().first()
            trigger_node = is_trigger_node(catalog_node=catalog_node, agent_name=agent_name)

            final_label = label if label is not None else existing_label
            final_allow_testing = allow_node_testing if allow_node_testing is not None else existing_allow_node_testing
            
            # Only TRIGGER nodes may persist instance-level input/output contracts in workflow_node_properties.
            if trigger_node:
                final_input = input_contract if input_contract is not None else existing_input_contract
                final_output = output_contract if output_contract is not None else existing_output_contract
            else:
                final_input = None
                final_output = None

            await session.execute(
                delete(WorkflowNodePropertyDB).where(
                    WorkflowNodePropertyDB.workflow_id == workflow_id,
                    WorkflowNodePropertyDB.agent_node_id == agent_node_id,
                )
            )
            session.add(
                WorkflowNodePropertyDB(
                    workflow_id=workflow_id,
                    agent_node_id=agent_node_id,
                    agent_name=workflow_node.agent_name,
                    properties=properties,
                    label=final_label,
                    input_contract=final_input,
                    output_contract=final_output,
                    allow_node_testing=final_allow_testing,
                )
            )


        await workflow_cache.invalidate_agent(workflow_id)
        return {"workflow_id": workflow_id, "agent_node_id": agent_node_id, "properties": properties}


async def propagate_node_defaults_to_workflows(node_name: str, defaults: dict) -> None:
    if not defaults:
        return

    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                select(WorkflowNodeDB).where(WorkflowNodeDB.agent_name == node_name)
            )
            workflow_nodes = result.scalars().all()

            for workflow_node in workflow_nodes:
                result = await session.execute(
                    select(WorkflowNodePropertyDB).where(
                        WorkflowNodePropertyDB.workflow_id == workflow_node.workflow_id,
                        WorkflowNodePropertyDB.agent_node_id == workflow_node.agent_node_id,
                    )
                )
                row = result.scalar_one_or_none()
                if not row:
                    row = WorkflowNodePropertyDB(
                        workflow_id=workflow_node.workflow_id,
                        agent_node_id=workflow_node.agent_node_id,
                        agent_name=workflow_node.agent_name,
                        properties={}
                    )
                    session.add(row)
                
                props = dict(row.properties or {})
                updated = False
                for key, value in defaults.items():
                    if key not in props:
                        props[key] = value
                        updated = True
                if updated:
                    row.properties = props

        workflow_ids = {node.workflow_id for node in workflow_nodes}
        for workflow_id in workflow_ids:
            await workflow_cache.invalidate_agent(workflow_id)


async def _hydrate_workflow_definition(
    session,
    definition: WorkflowDefinition,
    customer_id: Optional[str] = None,
) -> WorkflowDefinition:
    hydrated = definition.model_copy(deep=True)
    hydrated_nodes = []

    for node in (definition.nodes_structure or []):
        n_dict = _node_to_dict(node)
        data = copy.deepcopy(n_dict.get("data") or {})
        # STORY-OBS-CLEAR-001: Strip any legacy persisted execution fields on load
        # so workflows never open with stale success/error badges.
        for transient_key in TRANSIENT_NODE_DATA_KEYS:
            data.pop(transient_key, None)
        agent_name = data.get("name") or n_dict.get("name")

        catalog_result = await session.execute(select(NodeDB).where(NodeDB.name == agent_name))
        catalog_node = catalog_result.scalars().first()
        global_system_defaults = property_entries_to_dict(catalog_node.system_properties) if catalog_node else {}
        global_user_defaults = _default_properties_from_node_definition(catalog_node)
        
        cust_node = None
        tenant_overrides = {}
        # Merge customer admin overrides if customer_id is provided
        # EPIC-NLP-001 / STORY-NLP-SPACY-003: customer_nodes strictly gates is_enabled for nlp_query_analyzer;
        # all NLP node configurations live in workflow_node_properties.
        if customer_id is not None and agent_name:
            from app.models.db_models import CustomerNodeDB
            parent_base_name = getattr(catalog_node, "parent_node_name", None) if (catalog_node and getattr(catalog_node, "is_configured_tool", False)) else None
            if parent_base_name:
                p_res = await session.execute(
                    select(CustomerNodeDB).where(
                        CustomerNodeDB.customer_id == customer_id,
                        CustomerNodeDB.node_name == parent_base_name,
                    )
                )
                p_cn = p_res.scalars().first()
                if p_cn and p_cn.properties:
                    tenant_overrides.update(p_cn.properties)
            result = await session.execute(
                select(CustomerNodeDB).where(
                    CustomerNodeDB.customer_id == customer_id,
                    CustomerNodeDB.node_name == agent_name
                )
            )
            cust_node = result.scalars().first()
            if cust_node and cust_node.properties and agent_name != "nlp_query_analyzer":
                tenant_overrides.update(cust_node.properties)

        # EPIC-PROPS-CONTRACT-001 / STORY-PROPS-001:
        # System properties provide baseline defaults; tenant_admin overrides in CustomerNodeDB.properties
        # apply to system_properties as well so locked tenant boundaries take effect at runtime.
        user_defined_keys = set(global_user_defaults.keys())
        resolved_system = {
            k: (tenant_overrides[k] if k in tenant_overrides and tenant_overrides[k] not in (None, "") else v)
            for k, v in global_system_defaults.items()
            if k not in user_defined_keys and k not in ("__base_node__", "show_in_palette")
        }

        # Load instance-specific overrides for user properties and label from the store
        prop_result = await session.execute(
            select(WorkflowNodePropertyDB).where(
                WorkflowNodePropertyDB.workflow_id == definition.id,
                WorkflowNodePropertyDB.agent_node_id == n_dict.get("id"),
            )
        )
        prop_row = prop_result.scalars().first()
        instance_overrides = {}
        if prop_row:
            if prop_row.properties:
                instance_overrides = prop_row.properties if isinstance(prop_row.properties, dict) else _safe_json_loads(prop_row.properties, {})
            if prop_row.label:
                data["label"] = prop_row.label

        # Clean out system-only keys and masked password placeholders ("••••••••") from instance_overrides
        only_system_keys = set(global_system_defaults.keys()) - user_defined_keys
        for k in only_system_keys:
            instance_overrides.pop(k, None)
        for mk in list(instance_overrides.keys()):
            if instance_overrides[mk] == "••••••••":
                instance_overrides.pop(mk, None)

        # Resolve user properties with the correct inheritance chain (instance > tenant > global user > global system)
        resolved_user = {}
        for k, v in global_user_defaults.items():
            if k in ("allow_node_testing", "show_in_palette"):
                continue
            base_val = v if v not in (None, "") else global_system_defaults.get(k, v)
            if k in instance_overrides:
                resolved_user[k] = instance_overrides[k]
            elif k in tenant_overrides:
                resolved_user[k] = tenant_overrides[k]
            else:
                resolved_user[k] = base_val

        # Preserve only explicit workflow-level custom keys (mapping_template, expected_output);
        # drop stale/undeclared keys from instance_overrides/tenant_overrides when manifest exists.
        allowed_custom_keys = {"mapping_template", "expected_output"}
        if catalog_node is not None:
            for k in allowed_custom_keys:
                if k in instance_overrides and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = instance_overrides[k]
                elif k in tenant_overrides and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = tenant_overrides[k]
        else:
            for k, v in instance_overrides.items():
                if k not in ("allow_node_testing", "show_in_palette") and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = v
            for k, v in tenant_overrides.items():
                if k not in ("allow_node_testing", "show_in_palette") and k not in resolved_user and k not in resolved_system:
                    resolved_user[k] = v

        # Check if the instance itself defines custom contracts
        # Disabled: read node level contracts dynamically from catalog/customer definitions, ignoring instance copy
        input_contract = {}
        output_contract = {}
        if catalog_node:
            input_contract = catalog_node.input_contract or {}
            output_contract = catalog_node.output_contract or {}
        # ======================================================================
        # BLOCK COMMENT: DISABLED CUSTOMER CONTRACT OVERRIDE (MANIFEST SOT)
        # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
        # Description:
        #     NodeDB (populated from manifest.json) is sole SOT for node
        #     input_contract and output_contract. CustomerNodeDB overrides are
        #     disabled so contracts cannot drift from manifest definitions.
        # ======================================================================
        # if cust_node:
        #     if cust_node.input_contract is not None:
        #         input_contract = cust_node.input_contract
        #     if cust_node.output_contract is not None:
        #         output_contract = cust_node.output_contract
        trigger_node = is_trigger_node(catalog_node=catalog_node, node_data=data, agent_name=agent_name)
        saved_output_contract = prop_row.output_contract if prop_row else None
        if prop_row and trigger_node:
            if prop_row.input_contract is not None:
                input_contract = prop_row.input_contract

        # ======================================================================
        # BLOCK COMMENT: ADDITIVE OUTPUT CONTRACT STAGING & NER PROVIDER OPTIONS
        # Reference: EPIC-NLP-001 / STORY-NLP-ADDITIVE-001 & STORY-NLP-NER-003
        # Description:
        #     `nlp_query_analyzer` uses its static manifest `output_contract`
        #     via the generic additive path, and populates `nlp_provider` dropdown
        #     options from System Admin `nlp_providers` registry keys.
        # ======================================================================
        from app.nodes.built_in.nlp.nlp_analyzer.providers.registry import parse_nlp_providers
        from app.nodes.contracts import contract_from_expected_output

        base_output_contract: Optional[dict] = output_contract
        expected_output = resolved_user.get("expected_output")
        dynamic_output = contract_from_expected_output(expected_output)
        if dynamic_output is not None:
            base_output_contract = None

        # Construct property schema with types
        property_schema = []
        if catalog_node:
            def parse_props(val, resolved_vals, category: str, skip_keys: Optional[set] = None):
                if not val:
                    return []
                if isinstance(val, str):
                    try:
                        val = json.loads(val)
                    except Exception:
                        return []
                if not isinstance(val, list):
                    return []
                
                flat_val = []
                for v_item in val:
                    if isinstance(v_item, list):
                        flat_val.extend(v_item)
                    else:
                        flat_val.append(v_item)

                res_list = []
                # EPIC-NODE-PROPS-UI-001 / STORY-CHOICE-TEXTAREA-VALUES-001:
                # normalize choice options before overwriting value with resolved value
                from app.nodes.properties import normalize_choice_entry
                for item in flat_val:
                    if isinstance(item, dict):
                        entry = normalize_choice_entry(dict(item))
                        key = entry.get("key")
                        if not key or key in ("allow_node_testing", "__base_node__"):
                            continue
                        if skip_keys and key in skip_keys:
                            continue
                        if agent_name == "nlp_query_analyzer" and key == "nlp_provider":
                            provider_keys = [p["key"] for p in parse_nlp_providers(resolved_system)]
                            entry["options"] = provider_keys
                            if not resolved_vals.get(key) and provider_keys:
                                resolved_vals[key] = resolved_system.get("default_provider") or provider_keys[0]
                        if key in resolved_vals:
                            entry["value"] = resolved_vals[key]
                        entry["category"] = category
                        res_list.append(entry)
                return res_list

            resolved_properties = {**resolved_system, **resolved_user}
            user_schema_list = parse_props(catalog_node.user_properties, resolved_properties, "user")
            seen_u_keys = {e["key"] for e in user_schema_list}
            property_schema.extend(user_schema_list)
            property_schema.extend(parse_props(catalog_node.system_properties, resolved_properties, "system", skip_keys=seen_u_keys))

        # Add mapping_template and expected_output if present in properties
        resolved_properties = {**resolved_system, **resolved_user}
        for custom_key in ["mapping_template", "expected_output"]:
            if custom_key in resolved_properties and not any(p["key"] == custom_key for p in property_schema):
                property_schema.append({
                    "key": custom_key,
                    "type": "textarea",
                    "label": custom_key.replace("_", " ").title(),
                    "default": "",
                    "value": resolved_properties[custom_key]
                })

        data["input_contract"] = input_contract
        data["_base_output_contract"] = base_output_contract
        data["_dynamic_output_contract"] = dynamic_output
        data["_saved_output_contract"] = saved_output_contract
        data["_is_trigger_node"] = trigger_node
        data["user_properties"] = resolved_user
        data["system_properties"] = resolved_system
        data["properties"] = resolved_properties
        data["property_schema"] = property_schema
        data["propertySchema"] = property_schema

        n_dict["data"] = data
        hydrated_nodes.append(n_dict)

    # ==========================================================================
    # BLOCK COMMENT: ISOLATED PER-NODE OUTPUT CONTRACT RESOLUTION
    # Reference: PRD-EXEC-001 / FE-9
    # Description:
    #     Computes each node's own `output_contract` strictly from its manifest/
    #     dynamic output contract and saved `stateable`/`required` flags without
    #     merging upstream node contracts.
    # ==========================================================================
    from app.nodes.contracts import build_node_output_contract

    for nd in hydrated_nodes:
        ndata = nd["data"]
        ndata["output_contract"] = build_node_output_contract(
            base_output_contract=ndata.pop("_base_output_contract", None),
            dynamic_output_contract=ndata.pop("_dynamic_output_contract", None),
            saved_output_contract=ndata.pop("_saved_output_contract", None),
            preserve_saved_custom_rules=bool(ndata.pop("_is_trigger_node", False)),
        )

    validated_nodes = [NodeConfig.model_validate(nd) for nd in hydrated_nodes]
    hydrated.nodes_structure = validated_nodes
    if hasattr(hydrated, "model_extra") and hydrated.model_extra and "nodes" in hydrated.model_extra:
        hydrated.model_extra["nodes"] = [n.model_dump() for n in validated_nodes]
    return hydrated

async def update_node_tokens_in_db(
    workflow_id: str,
    node_id: str,
    access_token: str,
    client_secret: str,
    refresh_token: Optional[str] = None,
) -> None:
    """
    Updates the 'access_token' and 'refresh_token' properties for a specific
    workflow node in the database.
    """
    async with AsyncSessionLocal() as session:
        async with session.begin():
            # 1. Verify the workflow node exists
            workflow_node = await _get_workflow_node(session, workflow_id, node_id)
            if not workflow_node:
                raise HTTPException(status_code=404, detail=f"Workflow node '{node_id}' not found in workflow '{workflow_id}'")

            # 2. Get existing row or create a new one
            result = await session.execute(
                select(WorkflowNodePropertyDB).where(
                    WorkflowNodePropertyDB.workflow_id == workflow_id,
                    WorkflowNodePropertyDB.agent_node_id == node_id
                )
            )
            row = result.scalar_one_or_none()
            if not row:
                row = WorkflowNodePropertyDB(
                    workflow_id=workflow_id,
                    agent_node_id=node_id,
                    agent_name=workflow_node.agent_name,
                    properties={}
                )
                session.add(row)

            # Update the JSON properties dictionary
            props = dict(row.properties or {})
            props["access_token"] = access_token
            if refresh_token:
                props["refresh_token"] = refresh_token
            
            # Re-assign to flag sqlalchemy session changes
            row.properties = props
        
        # 5. Invalidate the workflow cache to ensure the executor picks up new tokens
        await workflow_cache.invalidate_agent(workflow_id)
        logger.info("node_tokens_updated", workflow_id=workflow_id, node_id=node_id)

async def toggle_workflow_in_store(workflow_id: str) -> dict:
    """
    Toggles the is_enabled flag for a workflow.
    """
    async with AsyncSessionLocal() as session:
        async with session.begin():
            stmt = select(WorkflowDB).where(WorkflowDB.id == workflow_id)
            result = await session.execute(stmt)
            db_workflow = result.scalar_one_or_none()
            if not db_workflow:
                raise HTTPException(status_code=404, detail="Workflow not found")

            if not db_workflow.is_enabled:
                # Validate webhook path uniqueness before enabling
                from app.nodes.registry import NodesRegistry
                from app.nodes.built_in.webhook.base.base_webhook_agent import BaseWebhookAgent
                prop_stmt = select(WorkflowNodePropertyDB).where(WorkflowNodePropertyDB.workflow_id == workflow_id)
                prop_res = await session.execute(prop_stmt)
                for prop in prop_res.scalars().all():
                    node_instance = NodesRegistry.get_node(prop.agent_name)
                    if node_instance and isinstance(node_instance, BaseWebhookAgent):
                        base_path = (prop.properties or {}).get("base_path", "").strip("/")
                        if base_path:
                            conflict_stmt = (
                                select(WorkflowDB.name, WorkflowNodePropertyDB.properties)
                                .join(WorkflowNodePropertyDB, WorkflowNodePropertyDB.workflow_id == WorkflowDB.id)
                                .where(
                                    WorkflowDB.customer_id == db_workflow.customer_id,
                                    WorkflowDB.is_enabled == True,
                                    WorkflowDB.id != workflow_id
                                )
                            )
                            conflict_res = await session.execute(conflict_stmt)
                            for other_wf_name, other_props in conflict_res.all():
                                if not other_props or not isinstance(other_props, dict):
                                    continue
                                other_path = other_props.get("base_path", "").strip("/")
                                if other_path and other_path == base_path:
                                    raise HTTPException(
                                        status_code=400,
                                        detail=f"Webhook path '{base_path}' is already used by enabled workflow '{other_wf_name}'."
                                    )

            db_workflow.is_enabled = not db_workflow.is_enabled
            db_workflow.updated_at = datetime.utcnow().isoformat()
            
            await workflow_cache.invalidate_agent(workflow_id)
            return {"id": workflow_id, "is_enabled": db_workflow.is_enabled}

async def save_workflow_to_store(
    definition: WorkflowDefinition,
    user_id: str = None,
    customer_id: Optional[str] = None
) -> dict:
    """
    Save workflow definition to database + invalidate Redis cache.
    """
    with tracer.start_as_current_span("save_agent_to_store") as span:
        _safe_set_span_attribute(span, "agent_id", definition.id)
        _safe_set_span_attribute(span, "version", definition.version)
        _safe_set_span_attribute(span, "customer_id", customer_id)
        logger.info("saving_agent_to_store", agent_id=definition.id, version=definition.version)

        if not definition.id:
            raise HTTPException(status_code=400, detail="Agent id is required")

        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    # 1. Update/Insert Workflow Metadata
                    stmt = select(WorkflowDB).where(WorkflowDB.id == definition.id)
                    result = await session.execute(stmt)
                    db_workflow = result.scalar_one_or_none()
                    
                    is_new_workflow = db_workflow is None
                    if is_new_workflow:
                        resolved_creator = user_id or definition.user_id
                        db_workflow = WorkflowDB(
                            id=definition.id,
                            customer_id=customer_id if customer_id is not None else definition.customer_id,
                            user_id=resolved_creator,
                            created_by=resolved_creator,
                        )

                    # Validate webhook path uniqueness
                    if definition.is_enabled:
                        from app.nodes.registry import NodesRegistry
                        from app.nodes.built_in.webhook.base.base_webhook_agent import BaseWebhookAgent
                        for node in (definition.nodes_structure or []):
                            n_dict = _node_to_dict(node)
                            node_data = n_dict.get("data") or {}
                            agent_name = node_data.get("name") or n_dict.get("name")
                            
                            node_instance = NodesRegistry.get_node(agent_name)
                            if node_instance and isinstance(node_instance, BaseWebhookAgent):
                                catalog_result = await session.execute(select(NodeDB).where(NodeDB.name == agent_name))
                                catalog_node = catalog_result.scalars().first()
                                instance_properties = {
                                    **_default_properties_from_node_definition(catalog_node),
                                    **definition.properties.get(n_dict.get("id"), {}),
                                    **_extract_node_properties(n_dict),
                                }
                                base_path = instance_properties.get("base_path", "").strip("/")
                                if base_path=="docs" or base_path=="": #hack to ensure the workflos get saved 
                                    base_path=definition.name
                                if base_path:
                                    conflict_stmt = (
                                        select(WorkflowDB.name, WorkflowNodePropertyDB.properties)
                                        .join(WorkflowNodePropertyDB, WorkflowNodePropertyDB.workflow_id == WorkflowDB.id)
                                        .where(
                                            WorkflowDB.customer_id == customer_id,
                                            WorkflowDB.is_enabled == True,
                                            WorkflowDB.id != definition.id
                                        )
                                    )
                                    conflict_res = await session.execute(conflict_stmt)
                                    rows = conflict_res.all()
                                    for other_wf_name, other_properties in rows:
                                        if not other_properties or not isinstance(other_properties, dict):
                                            continue
                                        other_path = other_properties.get("base_path", "").strip("/")
                                        if other_path and other_path == base_path:
                                            logger.error(f"Webhook path '{base_path}' is already used by enabled workflow '{other_wf_name}'.")
                                            raise HTTPException(
                                                status_code=400,
                                                detail=f"Webhook path '{base_path}' is already used by enabled workflow '{other_wf_name}'."
                                            )

                    
                    sanitized_definition = _sanitize_workflow_definition(definition)

                    # Auto-promote to 'agent' if graph contains an Autonomous Agent node (forward-compatible with STORY-AGENT-003)
                    resolved_asset_type = getattr(sanitized_definition, "asset_type", "workflow") or "workflow"
                    for n in (sanitized_definition.nodes_structure or []):
                        nd = _node_to_dict(n)
                        ndata = nd.get("data") or {}
                        nprops = ndata.get("properties") or nd.get("properties") or {}
                        ntype = str(ndata.get("node_type") or nprops.get("node_type") or nd.get("type") or "").upper()
                        if ntype == "AGENT":
                            resolved_asset_type = "agent"
                            break

                    db_workflow.name = sanitized_definition.name
                    db_workflow.description = sanitized_definition.description or ""
                    db_workflow.version = int(sanitized_definition.version) if str(sanitized_definition.version).isdigit() else 1
                    db_workflow.is_enabled = sanitized_definition.is_enabled
                    db_workflow.asset_type = resolved_asset_type
                    db_workflow.tags = list(getattr(sanitized_definition, "tags", None) or [])
                    if not getattr(db_workflow, "created_at", None):
                        db_workflow.created_at = datetime.utcnow().isoformat()
                    db_workflow.is_runnable = sanitized_definition.is_runnable
                    db_workflow.category = sanitized_definition.category or "default"
                    
                    # Only store ReactFlow/UI specific data in the definition column
                    db_workflow.definition = {
                        "nodes": [n.model_dump(mode="json") for n in sanitized_definition.nodes_structure],
                        "edges": sanitized_definition.edges,
                        "entry_point": sanitized_definition.entry_point
                    }
                    
                    # Priority: 1. Explicit user_id argument, 2. user_id from definition
                    target_user_id = user_id or sanitized_definition.user_id
                    if target_user_id:
                        db_workflow.user_id = target_user_id
                        if not getattr(db_workflow, "created_by", None):
                            db_workflow.created_by = target_user_id
                        
                    target_customer_id = customer_id if customer_id is not None else definition.customer_id
                    if target_customer_id is not None:
                        db_workflow.customer_id = target_customer_id
                        
                    db_workflow.updated_at = datetime.utcnow().isoformat()

                    # Add only after validation queries and required field assignment
                    # to prevent premature autoflush with NULL columns (e.g. created_by).
                    if is_new_workflow:
                        session.add(db_workflow)
                    
                    # 2. Sync Node-to-Workflow associations
                    # Fetch existing saved properties before clearing
                    existing_props_res = await session.execute(
                        select(WorkflowNodePropertyDB).where(
                            WorkflowNodePropertyDB.workflow_id == definition.id
                        )
                    )
                    existing_rows = existing_props_res.scalars().all()
                    existing_props_map = {row.agent_node_id: (row.properties or {}) for row in existing_rows}
                    existing_contracts_map = {
                        row.agent_node_id: (row.input_contract, row.output_contract)
                        for row in existing_rows
                    }

                    await session.execute(
                        delete(WorkflowNodePropertyDB).where(
                            WorkflowNodePropertyDB.workflow_id == definition.id
                        )
                    )
                    await session.execute(delete(WorkflowNodeDB).where(WorkflowNodeDB.workflow_id == definition.id))
                    
                    # Map nodes from the definition into the association table
                    now_str = db_workflow.updated_at
                    for node in (definition.nodes_structure or []):
                        n_dict = _node_to_dict(node)
                        node_data = n_dict.get("data", {})
                        agent_name = node_data.get("name") or n_dict.get("name")
                        catalog_result = await session.execute(select(NodeDB).where(NodeDB.name == agent_name))
                        catalog_node = catalog_result.scalars().first()
                        saved_db_props = existing_props_map.get(n_dict.get("id"), {})
                        instance_properties = {
                            **_default_properties_from_node_definition(catalog_node),
                            **saved_db_props,
                            **definition.properties.get(n_dict.get("id"), {}),
                            **_extract_node_properties(n_dict),
                        }

                        trigger_node = is_trigger_node(
                            catalog_node=catalog_node,
                            node_data=node_data,
                            agent_name=agent_name,
                        )
                        existing_in_contract, existing_out_contract = existing_contracts_map.get(n_dict.get("id"), (None, None))
                        node_in_contract = None
                        node_out_contract = None
                        if trigger_node:
                            def _get_contract_candidate(*candidates):
                                for cand in candidates:
                                    if isinstance(cand, dict) and cand:
                                        return cand
                                return None

                            node_in_contract = _get_contract_candidate(
                                node_data.get("input_contract"),
                                node_data.get("inputContract"),
                                n_dict.get("input_contract"),
                                n_dict.get("inputContract"),
                                instance_properties.get("input_contract"),
                                existing_in_contract,
                                catalog_node.input_contract if catalog_node else None,
                            )
                            node_out_contract = _get_contract_candidate(
                                node_data.get("output_contract"),
                                node_data.get("outputContract"),
                                n_dict.get("output_contract"),
                                n_dict.get("outputContract"),
                                instance_properties.get("output_contract"),
                                existing_out_contract,
                                catalog_node.output_contract if catalog_node else None,
                            )
                        
                        workflow_node = WorkflowNodeDB(
                            workflow_id=definition.id,
                            agent_node_id=n_dict.get("id"),
                            agent_name=agent_name,
                            updated_at=now_str
                        )
                        session.add(workflow_node)
                        await session.flush()

                        session.add(
                            WorkflowNodePropertyDB(
                                workflow_id=definition.id,
                                agent_node_id=n_dict.get("id"),
                                agent_name=agent_name,
                                properties=instance_properties,
                                label=node_data.get("label") or n_dict.get("label"),
                                input_contract=node_in_contract,
                                output_contract=node_out_contract,
                            )
                        )

            # Critical: Invalidate Redis compiled graph cache
            await workflow_cache.invalidate_agent(definition.id)
            logger.info("workflow_saved_to_db", workflow_id=definition.id, version=definition.version)
            return {"id": definition.id, "version": definition.version, "status": "saved"}
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error("failed_to_save_agent", agent_id=definition.id, error=str(e))
            raise HTTPException(status_code=500, detail=f"Failed to save agent: {str(e)}")

async def get_workflow_user_customer_id(workflow_id: str) -> tuple[Optional[str], Optional[str]]:
    """
    Get the user_id associated with a workflow.
    """
    with tracer.start_as_current_span("get_workflow_id") as span:
        _safe_set_span_attribute(span, "workflow_id", workflow_id)

        try:
            async with AsyncSessionLocal() as session:
                stmt = select(WorkflowDB.user_id, WorkflowDB.customer_id).where(WorkflowDB.id == workflow_id)
                result = await session.execute(stmt)
                row = result.first()
                
                if not row:
                    logger.warning("workflow_not_found", workflow_id=workflow_id)
                    raise HTTPException(
                        status_code=404, 
                        detail=f"Workflow '{workflow_id}' not found"
                    )
                
                user_id, customer_id = row
                return user_id, customer_id
        except HTTPException:
            raise
        except Exception as e:
            logger.error("failed_to_get_workflow_user_id", workflow_id=workflow_id, error=str(e))
            raise HTTPException(status_code=500, detail=f"Failed to get workflow user id: {str(e)}")


async def load_workflow_from_store(agent_id: str, version: Optional[str] = None, customer_id: Optional[str] = None) -> WorkflowDefinition:
    """
    Load workflow definition from database and validate it.
    """
    with tracer.start_as_current_span("load_workflow_from_store") as span:
        _safe_set_span_attribute(span, "agent_id", agent_id)
        _safe_set_span_attribute(span, "version", version or "1.0")
        _safe_set_span_attribute(span, "customer_id", customer_id)
        try:
            async with AsyncSessionLocal() as session:
                stmt = select(WorkflowDB).where(WorkflowDB.id == agent_id)
                result = await session.execute(stmt)
                db_workflow = result.scalar_one_or_none()
                
                if not db_workflow:
                    raise FileNotFoundError
                
                definition = _build_workflow_definition_from_db(db_workflow)
                return await _hydrate_workflow_definition(session, definition, customer_id=db_workflow.customer_id)
        except FileNotFoundError:
            logger.warning("agent_not_found", agent_id=agent_id, version=version)
            raise HTTPException(
                status_code=404, 
                detail=f"Agent '{agent_id}' version '{version}' not found"
            )
        except Exception as e:
            logger.error("invalid_agent_data", agent_id=agent_id, error=str(e))
            raise HTTPException(
                status_code=500, 
                detail=f"Invalid agent data for {agent_id}: {str(e)}"
            )


# =============================================================================
# BLOCK COMMENT: RESOLVE WORKFLOW BY ID OR NAME/SLUG (EPIC-ARCH-001)
# Allows decoupled domain plants to invoke workflows by stable name or slug
# (e.g. "legal-matter-analysis") as well as UUID/ID.
# =============================================================================
async def get_workflow_by_identifier(
    identifier: str,
    version: Optional[str] = None,
    customer_id: Optional[str] = None
) -> WorkflowDefinition:
    with tracer.start_as_current_span("get_workflow_by_identifier") as span:
        _safe_set_span_attribute(span, "identifier", identifier)
        try:
            async with AsyncSessionLocal() as session:
                # 1. First try by exact ID
                stmt = select(WorkflowDB).where(WorkflowDB.id == identifier)
                if customer_id is not None:
                    stmt = stmt.where(WorkflowDB.customer_id == customer_id)
                res = await session.execute(stmt)
                db_workflow = res.scalar_one_or_none()

                # 2. If not found by ID, try by name
                if not db_workflow:
                    stmt = select(WorkflowDB).where(WorkflowDB.name == identifier)
                    if customer_id is not None:
                        stmt = stmt.where(WorkflowDB.customer_id == customer_id)
                    res = await session.execute(stmt)
                    db_workflow = res.scalars().first()

                # 3. If still not found, try slug match (name with dashes/underscores)
                if not db_workflow:
                    all_stmt = select(WorkflowDB)
                    if customer_id is not None:
                        all_stmt = all_stmt.where(WorkflowDB.customer_id == customer_id)
                    all_res = await session.execute(all_stmt)
                    norm_id = identifier.strip().lower().replace("_", "-")
                    for wf in all_res.scalars().all():
                        wf_slug = (wf.name or "").strip().lower().replace(" ", "-").replace("_", "-")
                        if wf_slug == norm_id:
                            db_workflow = wf
                            break

                if not db_workflow:
                    raise FileNotFoundError

                definition = _build_workflow_definition_from_db(db_workflow)
                return await _hydrate_workflow_definition(session, definition, customer_id=db_workflow.customer_id)
        except FileNotFoundError:
            logger.warning("workflow_not_found_by_identifier", identifier=identifier)
            raise HTTPException(
                status_code=404,
                detail=f"Workflow '{identifier}' not found"
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error("get_workflow_by_identifier_failed", identifier=identifier, error=str(e))
            raise HTTPException(
                status_code=500,
                detail=f"Error loading workflow: {str(e)}"
            )


async def list_workflows_from_store(customer_id: Optional[str] = None) -> list: 
    """List all available workflows."""
    workflows = []
    with tracer.start_as_current_span("list_workflows_from_store"):
        try:
            async with AsyncSessionLocal() as session:
                stmt = select(WorkflowDB)
                if customer_id is not None:
                    stmt = stmt.where(WorkflowDB.customer_id == customer_id)
                result = await session.execute(stmt)
                for workflow in result.scalars().all():
                    definition = _build_workflow_definition_from_db(workflow)
                    workflows.append(await _hydrate_workflow_definition(session, definition, customer_id=workflow.customer_id))
                return workflows
        except Exception as e:
            logger.error("failed_to_list_agents", error=str(e))
            return workflows


async def delete_workflow_from_store(workflow_id: str, version: Optional[str] = None) -> bool:
    """Delete workflow file and invalidate cache."""
    with tracer.start_as_current_span("delete_workflow_from_store") as span:
        _safe_set_span_attribute(span, "workflow_id", workflow_id)
        _safe_set_span_attribute(span, "version", version or "1.0")

        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(WorkflowNodePropertyDB).where(
                            WorkflowNodePropertyDB.workflow_id == workflow_id
                        )
                    )
                    await session.execute(delete(WorkflowNodeDB).where(WorkflowNodeDB.workflow_id == workflow_id))
                    await session.execute(delete(WorkflowDB).where(WorkflowDB.id == workflow_id))
                
                # await workflow_cache.invalidate_agent(workflow_id)
                return True
        except Exception as e:
            logger.error("failed_to_delete_workflow", workflow_id=workflow_id, error=str(e))
            return False
