import structlog
from typing import Optional
from fastapi import HTTPException
from datetime import datetime
from sqlalchemy import update, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import AsyncSessionLocal
from app.models.db_models import NodeDB
from typing import Dict, Any, List, Optional, Callable
import json
import uuid
from app.models.db_models import WorkflowDB, WorkflowNodePropertyDB
from app.workflows.store import (
    save_workflow_to_store,
    load_workflow_from_store,
    get_workflow_by_identifier as get_workflow_by_identifier_store,
    delete_workflow_from_store,
    get_workflow_user_customer_id as get_workflow_user_customer_id_store
)
from app.core.cache import workflow_cache
from app.workflows.builder import build_graph_from_definition
from app.workflows.class_models import WorkflowDefinition
from app.utils.json_utils import try_parse_json

logger = structlog.get_logger(__name__)

async def save_workflow(definition: WorkflowDefinition, customer_id: Optional[str] = None) -> dict:
    """Public service method"""
    logger.info("workflow_save_initiated", workflow_id=definition.id, user_id=definition.user_id, tenant_id=customer_id)
    definition.updated_at = datetime.utcnow()  # Update the timestamp

    result = await save_workflow_to_store(definition, customer_id=customer_id)
    
    # Pre-compile and cache graph if the workflow is enabled on publish/edit,
    # and keep live trigger tasks (e.g. scheduler_agent) synced with is_enabled.
    if definition.is_enabled:
        try:
            await get_compiled_workflow(definition.id, str(definition.version))
            logger.info("workflow_graph_cached_on_save", workflow_id=definition.id)
        except Exception as ce:
            logger.error("failed_to_cache_workflow_on_save", workflow_id=definition.id, error=str(ce))
        try:
            await activate_workflow(definition)
        except Exception as ae:
            logger.error("failed_to_activate_workflow_on_save", workflow_id=definition.id, error=str(ae))
    else:
        try:
            await deactivate_workflow(definition)
        except Exception as de:
            logger.error("failed_to_deactivate_workflow_on_save", workflow_id=definition.id, error=str(de))
    
    logger.info("workflow_save_completed", workflow_id=definition.id, user_id=definition.user_id)
    return result

async def deactivate_workflow(workflow: WorkflowDefinition):
    """
    Cancels/unregisters background trigger listeners (e.g. scheduler_agent tasks)
    for a workflow when disabled or deleted.
    """
    from app.nodes.registry import NodesRegistry
    from app.nodes.base import TriggerNode
    workflow_config = workflow.model_dump()
    nodes = workflow_config.get("nodes_structure") or (workflow_config.get("definition") or {}).get("nodes") or []
    for node in nodes:
        node_data = node.get("data", {})
        node_props = node_data.get("properties") or {}
        node_type = str(node_props.get("node_type") or node_data.get("node_type") or node.get("type") or "").lower()
        agent_name = node_data.get("name") or node.get("name")
        if not agent_name:
            continue
        agent = NodesRegistry.get_node(agent_name)
        if node_type.upper() == "TRIGGER" or isinstance(agent, TriggerNode):
            if agent and hasattr(agent, "deactivate"):
                await agent.deactivate(node["id"])

async def activate_workflow(workflow: WorkflowDefinition):
    """
    Finds trigger nodes within a workflow and registers them with their 
    respective Agent instances to activate background listeners.
    """
    from app.nodes.registry import NodesRegistry
    from app.nodes.base import TriggerNode
    logger.info("activating workflows", name=__name__)
    workflow_config = workflow.model_dump()
    nodes = workflow_config.get("nodes_structure") or (workflow_config.get("definition") or {}).get("nodes") or []
    for node in nodes:
        logger.info("activating workflow", workflow_id=workflow_config.get("id"), node_count=len(nodes))
        node_data = node.get("data", {})
        node_props =  node_data.get("properties") or {}
        n_type = node.get("type", "agent") or "agent"
        
        # Identify functional node type (Trigger/Start)
        node_type = str(node_props.get("node_type") or node_data.get("node_type") or node.get("type") or "").lower()
        agent_name = node_data.get("name") or node.get("name")
        agent = NodesRegistry.get_node(agent_name)
        
        # Activate if explicitly defined as a trigger or if the instance inherits from TriggerNode
        if node_type.upper() in {"TRIGGER"} or isinstance(agent, TriggerNode):
            if agent and hasattr(agent, "activate"):
                await agent.activate(node["id"], workflow_config)

async def workflow_auto_discover():
    """
    Scans the database for all saved workflows and initializes their triggers.
    """
    from app.workflows.store import list_workflows_from_store
    logger.info("workflow_auto_discover_started")
    try:
        workflows = await list_workflows_from_store()
        logger.info("workflows", workflows_count=workflows.__len__())
        for workflow in workflows:
            logger.info("workflow_auto_discover_node", workflow=workflow.name)
            if workflow.is_enabled:
                logger.info("workflow is enabled, will start activating ...", workflow_name=workflow.name)
                await activate_workflow(workflow)
                
                # Pre-compile and cache graph at startup
                try:
                    await get_compiled_workflow(workflow.id, workflow.version,workflow.customer_id)
                    logger.info("workflow_graph_cached_at_startup", workflow_id=workflow.id)
                except Exception as ce:
                    logger.error("failed_to_cache_workflow_at_startup", workflow_id=workflow.id, error=str(ce))
            else:
                logger.info("workflow not enabled, will not start activating", workflow_name=workflow.name)    
        logger.info("workflow_auto_discover_completed", count=len(workflows))
    except Exception as e:
        logger.error("workflow_auto_discover_failed", error=str(e))


async def sync_workflows_runnability(db: AsyncSession) -> None:
    """
    Audits all workflows in the database to verify if all their referenced nodes
    are present and loaded in the NodesRegistry.
    Marks workflows as runnable (is_runnable=True) or unrunnable (is_runnable=False).
    """
    from app.nodes.registry import NodesRegistry
    from app.models.db_models import WorkflowDB
    
    logger.info("sync_workflows_runnability_started")
    try:
        # Fetch all workflows
        result = await db.execute(select(WorkflowDB))
        workflows = result.scalars().all()
        
        registered_node_names = set(NodesRegistry._nodes.keys())
        
        for workflow in workflows:
            runnable = True
            # Load/parse nodes_structure or definition
            nodes_structure_str = workflow.nodes_structure
            nodes = []
            if nodes_structure_str:
                try:
                    nodes = json.loads(nodes_structure_str)
                except Exception:
                    pass
            elif workflow.definition:
                # Fallback to definition
                definition = workflow.definition
                if isinstance(definition, str):
                    try:
                        definition = json.loads(definition)
                    except Exception:
                        pass
                if isinstance(definition, dict):
                    nodes = definition.get("nodes") or definition.get("nodes_structure") or []
            
            # Check each node in the workflow structure
            referenced_node_names = []
            for node in nodes:
                # ReactFlow structure puts node metadata in "data" attribute
                node_data = node.get("data", {})
                node_name = node_data.get("name") or node.get("name")
                if node_name:
                    referenced_node_names.append(node_name)
            
            for name in referenced_node_names:
                if name not in registered_node_names:
                    logger.warning("workflow_unrunnable_due_to_missing_node", workflow_id=workflow.id, node_name=name)
                    runnable = False
                    break
            
            if workflow.is_runnable != runnable:
                logger.info("updating_workflow_runnability", workflow_id=workflow.id, old_status=workflow.is_runnable, new_status=runnable)
                workflow.is_runnable = runnable
                db.add(workflow)
                
        await db.commit()
        logger.info("sync_workflows_runnability_completed")
    except Exception as e:
        logger.error("sync_workflows_runnability_failed", error=str(e))


async def delete_workflow(workflow_id: str, version: Optional[str] = None, client_id: Optional[str] = None) -> bool:
    """Public service method to delete workflow"""
    logger.info("delete_workflow_request", workflow_id=workflow_id, version=version, tenant_id=client_id)
    wf = await load_workflow_from_store(workflow_id, version, customer_id=client_id)
    if client_id is not None and wf.customer_id is not None and str(wf.customer_id) != str(client_id):
        raise HTTPException(status_code=403, detail="Access denied: workflow belongs to another tenant")
    deleted = await delete_workflow_from_store(workflow_id, version)
    if deleted:
        try:
            await deactivate_workflow(wf)
        except Exception as de:
            logger.warning(
                "failed_to_deactivate_workflow_on_delete",
                workflow_id=workflow_id,
                error=str(de),
                exc_info=True,
            )
    return deleted


async def get_workflow(workflow_id: str, version: Optional[str] = None) -> WorkflowDefinition:
    """Public service method to get a workflow definition."""
    return await load_workflow_from_store(workflow_id, version)

# =============================================================================
# BLOCK COMMENT: RESOLVE WORKFLOW BY IDENTIFIER (EPIC-ARCH-001)
# Resolves workflow by either UUID/ID or slug/name for decoupled domain plants.
# =============================================================================
async def get_workflow_by_identifier(identifier: str, version: Optional[str] = None, customer_id: Optional[str] = None) -> WorkflowDefinition:
    """Public service method to get a workflow definition by id, name, or slug."""
    return await get_workflow_by_identifier_store(identifier, version, customer_id=customer_id)

async def get_workflow_user_customer_id(workflow_id: str, version: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """Public service method to get the user_id and customer_id of a workflow."""
    return await get_workflow_user_customer_id_store(workflow_id)


async def get_compiled_workflow(workflow_id: str, version: Optional[str] = None, client_id: Optional[str] = None):
    """Internal service method to get compiled LangGraph with Redis cache"""
    logger.info("get_compiled_workflow_request", workflow_id=workflow_id, version=version, tenant_id=client_id)
    wf_data = await get_compiled_workflow_data(workflow_id, version, customer_id=client_id)
    return wf_data["compiled_graph"]


class _SafeAttrDict(dict):
    """
    Dot-accessible dict for condition expressions (PRD-EXEC-001 / FE-9).
    Missing keys resolve to None so skipped conditional branch checks remain safe.
    """
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        val = self.get(name)
        return _SafeAttrDict(val) if isinstance(val, dict) else val

    def __getitem__(self, key: Any) -> Any:
        val = self.get(key)
        return _SafeAttrDict(val) if isinstance(val, dict) else val


class _SafeNodesMap(dict):
    """
    Read-only per-node I/O map for condition expressions.
    Missing node IDs (e.g. skipped conditional branches) return an empty
    {input: {}, output: {}} structure so chained field lookups
    resolve to None instead of raising AttributeError.
    """
    @staticmethod
    def _empty_entry() -> _SafeAttrDict:
        return _SafeAttrDict({"input": {}, "output": {}})

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self:
            return self._empty_entry()
        val = self[name]
        return _SafeAttrDict(val) if isinstance(val, dict) else val

    def __getitem__(self, key: Any) -> Any:
        if key not in self:
            return self._empty_entry()
        val = super().__getitem__(key)
        return _SafeAttrDict(val) if isinstance(val, dict) else val


def _build_nodes_io_map(state: Any) -> Dict[str, Dict[str, Any]]:
    """
    Builds a read-only per-node I/O map keyed by node_id from state.agents_executed
    (PRD-EXEC-001 / FE-9). Latest execution record per node_id wins.

    Structure per entry:
        {
            "node_id": "...",
            "agent_name": "...",
            "label": "...",
            "status": "...",
            "input": { ... },
            "output": { ... },
        }
    """
    nodes_map: Dict[str, Dict[str, Any]] = {}
    for record in (getattr(state, "agents_executed", None) or []):
        if not isinstance(record, dict) or not record.get("node_id"):
            continue
        nid = str(record["node_id"])
        rec_meta = record.get("metadata") or {}
        nodes_map[nid] = {
            "node_id": nid,
            "agent_name": record.get("agent_name"),
            "label": record.get("label") or rec_meta.get("label") or record.get("agent_name"),
            "status": record.get("status") or rec_meta.get("status") or "success",
            "input": record.get("input"),
            "output": record.get("output"),
        }
    return nodes_map


def _get_node_metadata(state: Any, node_id: Optional[str]) -> Dict[str, Any]:
    """
    Returns the metadata of the LATEST execution record of node_id or {}.
    DESIGN CHANGE (shared state refactor): reads state.agents_executed (list of
    records) instead of the removed context["nodes"][node_id].
    """
    if not node_id:
        return {}
    for record in reversed(getattr(state, "agents_executed", None) or []):
        if isinstance(record, dict) and record.get("node_id") == node_id:
            meta = record.get("metadata")
            return meta if isinstance(meta, dict) else {}
    return {}


def evaluate_condition_expression(expression: str, state: Any, source_node_id: Optional[str] = None) -> bool:
    """
    Evaluates a condition expression (e.g. "profit > 10" or "output.score < 0.5")
    against the state data/context/metadata.

    DESIGN CHANGE (node-scoped metadata refactor): node-generated metadata is no longer
    in workflow-level state.metadata, so the source node's latest
    agents_executed record metadata keys are exposed as variables too.
    """
    logger.debug("evaluating_condition_expression", expression=expression)
    variables = {}
    output_dict = {}

    # 1. Parse node output content directly (flat JSON, no "data" envelope)
    if state.content:
        try:
            parsed = json.loads(state.content)
            if isinstance(parsed, dict):
                output_dict.update(parsed)
        except Exception:
            output_dict["value"] = state.content

    # 2. Expose the "output" variable directly as a dictionary
    variables["output"] = output_dict
    
    # 3. Also expose output keys directly at the root level of the environment
    variables.update(output_dict)

    # 4. Merge context and metadata into the evaluation context
    if isinstance(state.context, dict):
        variables.update(state.context)
    if isinstance(state.metadata, dict):
        variables.update(state.metadata)
    # Source node's own metadata (e.g. sentiment, score, condition_result)
    variables.update(_get_node_metadata(state, source_node_id))
    # PRD-EXEC-001 / FE-9: expose per-node isolated I/O as `nodes.<node_id>.output.<field>`
    variables["nodes"] = _SafeNodesMap(_build_nodes_io_map(state))

    # 5. Evaluate the expression safely
    try:
        # Sanitize common symbols (like % or quotes)
        expr_clean = expression.replace("%", "").strip()
        
        # Build local context and try to cast strings to numeric types for comparison
        local_context = {}
        for k, v in variables.items():
            if isinstance(v, str):
                try:
                    if "." in v:
                        local_context[k] = float(v)
                    else:
                        local_context[k] = int(v)
                except ValueError:
                    local_context[k] = v
            else:
                local_context[k] = v

        # We construct a clean and restricted environment
        allowed_globals = {"__builtins__": None}
        
        # Safely evaluate
        result = eval(expr_clean, allowed_globals, local_context)
        logger.info("condition_evaluated", expression=expression, result=bool(result))
        return bool(result)
    except Exception as e:
        logger.error("condition_evaluation_error", expression=expression, error=str(e))
        return False


def validate_no_cycles(nodes: List[Dict], edges: List[Dict]):
    """Performs DFS to detect cycles in the graph definition."""
    adj = {}
    for edge in edges:
        src = edge.get("source") or edge.get("from_node")
        tgt = edge.get("target") or edge.get("to_node")
        if src and tgt:
            adj.setdefault(src, []).append(tgt)
    
    visited, rec_stack = set(), set()
    def has_cycle(v):
        visited.add(v)
        rec_stack.add(v)
        for neighbor in adj.get(v, []):
            if neighbor not in visited:
                if has_cycle(neighbor): return True
            elif neighbor in rec_stack: return True
        rec_stack.remove(v)
        return False

    for node in nodes:
        node_id = node["id"]
        if node_id not in visited:
            if has_cycle(node_id):
                raise ValueError(f"Infinite loop detected involving node: {node_id}")


def create_conditional_router(mapping: Dict[str, Dict[str, Any]], source_node_id: Optional[str] = None):
    """
    Factory function to generate the conditional router.

    DESIGN CHANGE (node-scoped metadata refactor): source_node_id lets the router read
    the source node's metadata from its latest agents_executed record.
    Also records every routing decision (evaluated conditions, matched branches,
    and selected targets) per trace_id so run traces show which path executed.
    """
    import time as _time
    from app.utils.time_utils import to_iso_utc

    async def router(state: Any) -> Any:
        trace_id = getattr(state, "trace_id", None)
        logger.info(
            "routing_evaluation_started",
            source_node_id=source_node_id,
            violations=state.violations,
            metadata=state.metadata,
            trace_id=trace_id,
        )

        def _record(mode: str, matched: List[str], evaluated: List[Dict[str, Any]], selected: List[str]) -> None:
            if not trace_id:
                return
            ts = _time.time()
            record_routing_decision(
                trace_id,
                {
                    "source_node_id": source_node_id,
                    "mode": mode,
                    "matched_conditions": matched,
                    "evaluated": evaluated,
                    "selected_targets": selected,
                    "timestamp": ts,
                    "timestamp_iso": to_iso_utc(ts),
                },
            )

        # STORY-HITL-WF-001: If this node paused execution for Human-in-the-Loop approval,
        # halt downstream traversal cleanly until an approver acts or SLA/hold expires.
        src_node_meta = _get_node_metadata(state, source_node_id)
        if src_node_meta.get("paused_hitl"):
            logger.info("node_paused_hitl_halting_edges", source_node_id=source_node_id, trace_id=trace_id)
            _record(
                "paused_hitl",
                ["paused_hitl"],
                [{"condition": "paused_hitl", "expression": None, "matched": True, "targets": []}],
                ["__end__"],
            )
            return "__end__"

        # Check for failure
        has_failed = bool(state.violations)

        if has_failed:
            logger.info("node_failed_routing_checking", source_node_id=source_node_id, trace_id=trace_id, mapping_keys=list(mapping.keys()))
            targets = []
            matched_cond: List[str] = []
            # Check failure / has_violations conditions
            if "failure" in mapping:
                targets = list(mapping["failure"]["targets"])
                matched_cond = ["failure"]
            elif "has_violations" in mapping:
                targets = list(mapping["has_violations"]["targets"])
                matched_cond = ["has_violations"]

            if not targets:
                logger.info("no_failure_path_defined_graceful_stop", source_node_id=source_node_id, trace_id=trace_id)
                _record("stop", [], [{"condition": "failure", "expression": None, "matched": False, "targets": []}], ["__end__"])
                return "__end__"

            logger.info("following_failure_path", source_node_id=source_node_id, targets=targets, trace_id=trace_id)
            _record(
                "failure",
                matched_cond,
                [{"condition": matched_cond[0], "expression": None, "matched": True, "targets": targets}],
                targets,
            )
            return targets[0] if len(targets) == 1 else targets

        # On Success:
        # 1. Evaluate custom expression conditions
        special_keys = {"success", "failure", "has_violations", "default"}
        matched_expression_targets: List[str] = []
        matched_conditions: List[str] = []
        evaluated: List[Dict[str, Any]] = []

        for cond_name, info in mapping.items():
            if cond_name not in special_keys:
                expr_to_eval = info.get("expression") or cond_name
                is_match = evaluate_condition_expression(expr_to_eval, state, source_node_id)
                evaluated.append({
                    "condition": cond_name,
                    "expression": expr_to_eval,
                    "matched": bool(is_match),
                    "targets": list(info["targets"]),
                })
                if is_match:
                    logger.info(
                        "expression_condition_matched",
                        source_node_id=source_node_id,
                        condition=cond_name,
                        expression=expr_to_eval,
                        targets=info["targets"],
                        trace_id=trace_id,
                    )
                    matched_conditions.append(cond_name)
                    matched_expression_targets.extend(info["targets"])

        # 2. Check standard success conditions / unconditional edges
        success_targets: List[str] = []
        mode = "expression" if matched_expression_targets else "success"

        # If a condition_result is explicitly defined by the source node (e.g. custom logic / approval_gate node).
        # Node-scoped metadata first, workflow-level metadata as fallback.
        condition_result = src_node_meta.get("condition_result") or state.metadata.get("condition_result")
        if condition_result:
            # Case-insensitive match supports APPROVED/approved, AUTO_APPROVED/auto_approved, etc.
            matched_key = next(
                (k for k in mapping.keys() if str(k).strip().lower() == str(condition_result).strip().lower()),
                None,
            )
            if matched_key is not None:
                cond_targets = list(mapping[matched_key]["targets"])
                success_targets.extend(cond_targets)
                matched_conditions.append(str(matched_key))
                mode = "condition_result"
                evaluated.append({
                    "condition": str(matched_key),
                    "expression": None,
                    "matched": True,
                    "targets": cond_targets,
                })

        # Unconditional edges (condition is empty or default) or explicit "success" edge
        if "success" in mapping:
            s_targets = list(mapping["success"]["targets"])
            success_targets.extend(s_targets)
            matched_conditions.append("success")
            evaluated.append({
                "condition": "success",
                "expression": None,
                "matched": True,
                "targets": s_targets,
            })

        # Preserve deterministic target order while deduplicating.
        all_success_targets = list(dict.fromkeys(matched_expression_targets + success_targets))

        if not all_success_targets:
            logger.info("no_matching_success_path_stop", source_node_id=source_node_id, trace_id=trace_id)
            _record("stop", matched_conditions, evaluated, ["__end__"])
            return "__end__"

        logger.info("following_success_paths", source_node_id=source_node_id, targets=all_success_targets, trace_id=trace_id)
        _record(mode, list(dict.fromkeys(matched_conditions)), evaluated, all_success_targets)
        return all_success_targets[0] if len(all_success_targets) == 1 else all_success_targets
    return router


_db_cache: Dict[str, Dict[str, Any]] = {}
# Per-trace ordered list of conditional routing decisions emitted during execution.
_routing_decisions: Dict[str, List[Dict[str, Any]]] = {}


def record_routing_decision(trace_id: str, decision: Dict[str, Any]) -> None:
    """Append a routing decision for a running trace."""
    _routing_decisions.setdefault(trace_id, []).append(decision)


def get_routing_decisions(trace_id: str) -> List[Dict[str, Any]]:
    """Return a copy of routing decisions recorded for a trace."""
    return list(_routing_decisions.get(trace_id, []))


async def populate_execution_cache(trace_id: str, customer_id: Optional[str], workflow_id: Optional[str]):
    """Pre-fetch and cache all required db models for the execution to avoid queries inside node wrapper."""
    from app.models.db_models import (
        CustomerNodeDB,
        TenantNodeConfigDB,
        TenantToolDB,
        ToolVersionDB,
        WorkflowNodePropertyDB,
    )

    customer_nodes = {}
    node_configs = {}
    tenant_tools = {}
    tool_versions = {}
    workflow_properties = {}

    async with AsyncSessionLocal() as session:
        if customer_id is not None:
            stmt = select(CustomerNodeDB).where(CustomerNodeDB.customer_id == customer_id)
            res = await session.execute(stmt)
            for row in res.scalars():
                customer_nodes[row.node_name] = row

            cfg_res = await session.execute(
                select(TenantNodeConfigDB).where(TenantNodeConfigDB.customer_id == customer_id)
            )
            for row in cfg_res.scalars():
                node_configs[row.id] = row

            tool_res = await session.execute(
                select(TenantToolDB).where(TenantToolDB.customer_id == customer_id)
            )
            tool_ids = []
            for row in tool_res.scalars():
                tenant_tools[row.id] = row
                tool_ids.append(row.id)

            if tool_ids:
                ver_res = await session.execute(
                    select(ToolVersionDB).where(ToolVersionDB.tool_id.in_(tool_ids))
                )
                for row in ver_res.scalars():
                    tool_versions[(row.tool_id, int(row.version_number))] = row

        if workflow_id:
            stmt = select(WorkflowNodePropertyDB).where(WorkflowNodePropertyDB.workflow_id == workflow_id)
            res = await session.execute(stmt)
            for row in res.scalars():
                workflow_properties[row.agent_node_id] = row

    _db_cache[trace_id] = {
        "customer_nodes": customer_nodes,
        "node_configs": node_configs,
        "tenant_tools": tenant_tools,
        "tool_versions": tool_versions,
        "workflow_properties": workflow_properties,
    }

async def get_or_populate_cache(trace_id: str, customer_id: Optional[str], workflow_id: Optional[str]):
    if trace_id not in _db_cache:
        await populate_execution_cache(trace_id, customer_id, workflow_id)
    return _db_cache[trace_id]

def clear_execution_cache(trace_id: str):
    _db_cache.pop(trace_id, None)
    _routing_decisions.pop(trace_id, None)


def create_node_execution_wrapper(
    agent: Any,
    node_config: Dict[str, Any],
    node_id: str,
    agent_config: Dict[str, Any],
    node_label: Optional[str] = None,
    node_binding: Optional[Dict[str, Any]] = None,
):
    """
    Standardized node execution wrapper.
    """
    import json
    from datetime import datetime
    from opentelemetry import trace
    from app.nodes.base import NodeInput
    
    tracer = trace.get_tracer(__name__)
    
    agent_name = getattr(agent, "name", "unknown")
    logger.info("creating_node_wrapper", agent_node_id=node_id, agent_name=agent_name, tenant_id=agent_config.get("customer_id"),version=agent_config.get("version"),workflow_id=agent_config.get("id"))

    async def agent_node(state: Any) -> Dict[str, Any]:
        with tracer.start_as_current_span(f"node_exec:{node_id}") as span:
            if agent_name:
                span.set_attribute("agent.name", str(agent_name))
            if node_id:
                span.set_attribute("node.id", str(node_id))
            if getattr(state, "trace_id", None):
                span.set_attribute("trace_id", str(state.trace_id))
            if isinstance(agent_config, dict):
                if agent_config.get("customer_id") is not None:
                    span.set_attribute("tenant.id", str(agent_config.get("customer_id")))
                if agent_config.get("id") is not None:
                    span.set_attribute("workflow.id", str(agent_config.get("id")))
            
            # DESIGN CHANGE (node timing -> metadata): wrapper-level start mark so the
            # exception path below (DB/config resolution failures before run()) also
            # records start/end/latency instead of latency_ms=None.
            import time
            from app.utils.time_utils import build_timing_metadata
            wrapper_start_ts, wrapper_perf_start = time.time(), time.perf_counter()
            try:
                #logger.info("node_execution_started", node_id=node_id, agent=agent_name, trace_id=state.trace_id)
                
                customer_id = None
                if hasattr(agent_config, "customer_id"):
                    customer_id = agent_config.customer_id
                elif isinstance(agent_config, dict):
                    customer_id = agent_config.get("customer_id")
                    
                workflow_id = None
                if isinstance(agent_config, dict):
                    workflow_id = agent_config.get("id")
                elif hasattr(agent_config, "id"):
                    workflow_id = agent_config.id

                # Resolve DB config using execution cache (Single SOT: EPIC-RESOURCE-001)
                db_cache_data = await get_or_populate_cache(state.trace_id, customer_id, workflow_id)
                binding = node_binding or {}
                tool_id = binding.get("tool_id")
                node_config_id = binding.get("node_config_id") or binding.get("resource_id")
                pinned_version = binding.get("pinned_version_number")
                base_node_name = binding.get("base_node_name") or agent_name

                cust_node = db_cache_data["customer_nodes"].get(base_node_name)
                wf_node_prop = db_cache_data["workflow_properties"].get(node_id)

                if customer_id is not None:
                    if not cust_node or not cust_node.is_enabled:
                        raise ValueError(
                            f"Workflow execution halted: Base Node '{base_node_name}' is disabled or not assigned to the customer."
                        )

                def _parse_json_dict(raw: Any) -> Dict[str, Any]:
                    if isinstance(raw, str):
                        try:
                            raw = json.loads(raw)
                        except Exception:
                            return {}
                    return dict(raw) if isinstance(raw, dict) else {}

                # ==============================================================================
                # SINGLE-SOT PROPERTY RESOLUTION (EPIC-RESOURCE-001, zero legacy fallback):
                #   Base Node defaults < TenantNodeConfig.system_properties
                #   < ToolVersion.locked_functional_config < WorkflowNodeProperty (narrowing only)
                # ==============================================================================
                effective_config = dict(node_config or {})
                from app.nodes.properties import property_entries_to_dict
                sys_props_map = property_entries_to_dict(getattr(agent, "system_properties", None))
                user_props_map = property_entries_to_dict(getattr(agent, "user_properties", None))
                sys_only_keys = set(sys_props_map.keys()) - set(user_props_map.keys())
                locked_keys = set(sys_only_keys)

                if tool_id:
                    t_row = db_cache_data.get("tenant_tools", {}).get(tool_id)
                    if not t_row or not t_row.is_enabled:
                        raise ValueError(
                            f"Workflow execution halted: Tool '{tool_id}' is missing, disabled, or not owned by this tenant."
                        )
                    parent_cfg = db_cache_data.get("node_configs", {}).get(t_row.parent_resource_id)
                    if not parent_cfg or not parent_cfg.is_enabled:
                        raise ValueError(
                            f"Workflow execution halted: Parent Node Config for tool '{t_row.slug}' is missing or disabled."
                        )
                    target_ver = int(pinned_version or t_row.active_version_number)
                    ver_row = db_cache_data.get("tool_versions", {}).get((tool_id, target_ver))
                    if not ver_row:
                        raise ValueError(
                            f"Workflow execution halted: Tool '{t_row.slug}' version v{target_ver} not found."
                        )
                    parent_sys_props = _parse_json_dict(parent_cfg.system_properties)
                    for k, v in parent_sys_props.items():
                        if v != "••••••••":
                            effective_config[k] = v
                            locked_keys.add(k)
                    tool_locked_props = _parse_json_dict(ver_row.locked_functional_config)
                    for k, v in tool_locked_props.items():
                        if k not in locked_keys and v != "••••••••":
                            effective_config[k] = v
                            locked_keys.add(k)
                elif node_config_id:
                    cfg_row = db_cache_data.get("node_configs", {}).get(node_config_id)
                    if not cfg_row or not cfg_row.is_enabled:
                        raise ValueError(
                            f"Workflow execution halted: Node Config '{node_config_id}' is missing, disabled, or not owned by this tenant."
                        )
                    if cfg_row.resource_mode != "RUNNABLE":
                        raise ValueError(
                            f"Workflow execution halted: Node Config '{cfg_row.slug}' is BASE_ONLY and cannot be executed directly in a workflow."
                        )
                    cfg_sys_props = _parse_json_dict(cfg_row.system_properties)
                    for k, v in cfg_sys_props.items():
                        if v != "••••••••":
                            effective_config[k] = v
                            locked_keys.add(k)

                if wf_node_prop and wf_node_prop.properties:
                    wf_props = _parse_json_dict(wf_node_prop.properties)
                    safe_wf_props = {
                        k: v for k, v in wf_props.items()
                        if k not in locked_keys and v != "••••••••"
                    }
                    effective_config.update(safe_wf_props)
                # ==============================================================================

                # ==============================================================================
                # BLOCK COMMENT: DISABLED CUSTOMER CONTRACT OVERRIDE AT EXECUTION (MANIFEST SOT)
                # Reference: EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001
                # Description:
                #     Node contracts (`input_contract`, `output_contract`) are locked to
                #     manifest.json / NodeDB. CustomerNodeDB contract overrides are disabled.
                # ==============================================================================
                from app.nodes.contracts import (
                    build_node_output_contract,
                    contract_from_expected_output,
                )

                input_schema = getattr(agent, "input_contract", {})
                trigger_node = str(getattr(agent, "node_type", "") or "").strip().upper() == "TRIGGER"
                if wf_node_prop and trigger_node and wf_node_prop.input_contract is not None:
                    input_schema = wf_node_prop.input_contract
                # Enforce strict top-level schema validation when trigger enables strict_schema.
                if trigger_node and effective_config.get("strict_schema") and isinstance(input_schema, dict) and input_schema:
                    input_schema = {**input_schema, "additionalProperties": False, "additional_fields": False}

                # ==================================================================
                # BLOCK COMMENT: ISOLATED NODE OUTPUT SCHEMA RESOLUTION
                # Reference: PRD-EXEC-001 / FE-9
                # Description:
                #     Builds THIS node's own `output_schema` strictly from its base
                #     or dynamic (`expected_output`) contract plus saved `stateable`/
                #     `required` overlays — never merging upstream node contracts.
                # ==================================================================

                saved_out_contract = wf_node_prop.output_contract if wf_node_prop else None
                base_output_schema: Optional[dict] = getattr(agent, "output_contract", {})
                node_expected_output = effective_config.get("expected_output")
                dynamic_output_contract = contract_from_expected_output(node_expected_output)
                if dynamic_output_contract is not None:
                    base_output_schema = None

                output_schema = build_node_output_contract(
                    base_output_contract=base_output_schema,
                    dynamic_output_contract=dynamic_output_contract,
                    saved_output_contract=saved_out_contract,
                    preserve_saved_custom_rules=trigger_node,
                )

                # Pass incoming payload directly without wrapping in a "data" envelope (PRD-EXEC-001 / FE-9)
                node_data = state.masked_content or state.content or "{}"

                # Pass a shallow copy of state.context with the read-only `nodes` I/O map
                # derived from state.agents_executed (avoids duplicating node I/O in state.context).
                run_context = dict(state.context or {})
                run_context["nodes"] = _build_nodes_io_map(state)
                # Populate identifiers BEFORE constructing NodeInput — Pydantic v2 copies
                # dicts at model creation, so post-init mutation would not reach the node.
                run_context.setdefault("node_id", node_id)
                run_context.setdefault("workflow_id", workflow_id)
                if customer_id and not run_context.get("customer_id"):
                    run_context["customer_id"] = customer_id

                resolved_label = (
                    (wf_node_prop.label if wf_node_prop and wf_node_prop.label else None)
                    or node_label
                    or getattr(agent, "label", None)
                    or agent_name
                )

                agent_input = NodeInput(
                    trace_id=state.trace_id,
                    data=node_data,
                    config=effective_config,
                    context=run_context,
                    metadata=state.metadata,
                    input_schema=input_schema,
                    output_schema=output_schema
                ) 

                # Call run() to leverage the standardized wrapper (logging, validation, timing)
                result = await agent.run(agent_input)

                span.set_attribute("node.status", str(result.status))
                if isinstance(result.metadata, dict) and result.metadata.get("latency_ms") is not None:
                    span.set_attribute("node.latency_ms", float(result.metadata["latency_ms"]))
                if result.status == "failure":
                    from opentelemetry.trace import Status, StatusCode
                    span.set_status(Status(StatusCode.ERROR, result.error_message or "Node execution failed"))
                
                logger.info(
                    "node_execution_completed",
                    function_name="agent_node",
                    workflow_id=workflow_id,
                    trace_id=state.trace_id,
                    node_id=node_id,
                    description=f"Executed node {agent_name} successfully" if result.status == "success" else f"Node {agent_name} execution failed"
                )
                
                def try_parse_json(val):
                    if not val: return None
                    try: return json.loads(val)
                    except: return val

                node_input_data = try_parse_json(agent_input.data)
                node_output_data = try_parse_json(result.data)

                # DESIGN CHANGE (shared state refactor):
                # - Per-node execution record (input/output data + metadata) is appended to
                #   agents_executed (ordered list; operator.add reducer) instead of
                #   context["nodes"][node_id].
                # - Stateable output fields (result.metadata["state_published"]) are merged
                #   into context["state"] (deep merge, last writer always wins).
                # Execution keys placed last so they stay authoritative over node-generated keys.
                # DESIGN CHANGE (node timing -> metadata): start_time/start_time_iso/end_time/
                # end_time_iso/latency_ms come from result.metadata (stamped by BaseNode.run).
                node_metadata = {
                    **(result.metadata or {}),
                    "agent_name": agent_name,
                    "status": result.status,
                    "error": result.error_message,
                }

                # Violations are merged by LangGraph reducers.
                node_violations = list(result.violations or [])
                if result.status == "failure":
                    node_violations.append(f"node_failure:{node_id}")
                    logger.error("agent_execution_failed", agent=agent_name, error_message=result.error_message, node_id=node_id, violations=result.violations, trace_id=state.trace_id)

                # Every node replaces WorkflowState.final_response with its canonical response
                # (parsed output on success; structured error details on failure) so whichever
                # path completes always holds the workflow's final response.
                if result.status == "failure":
                    err_code = result.error_code if (result.error_code and result.error_code != 200) else 500
                    err_msg = result.error_message or (
                        f"Node '{node_id}' failed with violations: {', '.join(str(v) for v in node_violations)}"
                        if node_violations else "Node execution failed"
                    )
                    node_response: Any = {
                        "error": err_msg,
                        "error_code": err_code,
                        "node_id": node_id,
                        "agent_name": agent_name,
                        "violations": list(node_violations),
                    }
                else:
                    node_response = result.response if result.response is not None else node_output_data

                # Return ONLY the fields that changed.
                updates = {
                    "content": result.data,
                    "masked_content": result.data,
                    "final_response": node_response,
                    "violations": node_violations,
                }
                if result.status == "failure":
                    updates["status"] = "failure"
                    updates["error_message"] = err_msg
                    updates["error_code"] = err_code

                published_state = node_metadata.get("state_published")
                if isinstance(published_state, dict) and published_state:
                    updates["context"] = {"state": published_state}
               
                # Append this node's isolated execution record with direct input & output JSON fields (PRD-EXEC-001 / FE-9)
                updates["agents_executed"] = [{
                    "node_id": node_id,
                    "agent_name": agent_name,
                    "label": resolved_label,
                    "status": result.status,
                    "input": node_input_data,
                    "output": node_output_data,
                    "metadata": node_metadata,
                }]

                return updates

            except Exception as e:
                logger.error(
                    "node_execution_failed",
                    function_name="agent_node",
                    workflow_id=workflow_id,
                    trace_id=state.trace_id,
                    node_id=node_id,
                    description=f"Node execution raised exception: {str(e)}"
                )
                logger.error("agent_execution_failed", agent=agent_name, node_id=node_id, error=str(e), trace_id=state.trace_id)
                
                # DESIGN CHANGE (shared state refactor): exception record appended to
                # agents_executed with direct input & output JSON fields; final_response
                # is replaced with structured error details so stale upstream output never leaks.
                err_violations = [f"node_exception:{node_id}"]
                return {
                    "status": "failure",
                    "error_message": str(e),
                    "error_code": 500,
                    "final_response": {
                        "error": str(e),
                        "error_code": 500,
                        "node_id": node_id,
                        "agent_name": agent_name,
                        "violations": err_violations,
                    },
                    "violations": err_violations,
                    "agents_executed": [{
                        "node_id": node_id,
                        "agent_name": agent_name,
                        "label": node_label or getattr(agent, "label", None) or agent_name,
                        "status": "exception",
                        "input": None,
                        "output": None,
                        "metadata": {
                            "agent_name": agent_name,
                            "status": "exception",
                            "error": str(e),
                            **build_timing_metadata(wrapper_start_ts, perf_start=wrapper_perf_start),
                        },
                    }],
                }
    return agent_node


def build_workflow_graph(agent_config: Dict[str, Any], entry_targets: Optional[List[str]] = None) -> Any:
    """
    Builds StateGraph from Workflow agent_config (uncompiled).
    Separates graph construction concern.
    """
    logger.info("building_workflow_graph", workflow_id=agent_config.get("id"), version=agent_config.get("version"), tenant_id=agent_config.get("customer_id"))
    nodes_raw = agent_config.get("nodes_structure", [])
    edges_raw = agent_config.get("edges", [])
    edges_list = list(edges_raw.values()) if isinstance(edges_raw, dict) else list(edges_raw or [])

    # Validate Graph Structure on initialization
    validate_no_cycles(nodes_raw, edges_list)

    from langgraph.graph import StateGraph, END, START
    from langgraph.types import RetryPolicy
    from app.utils.state import WorkflowState as AgentState

    graph = StateGraph(AgentState)
    default_retry_policy = RetryPolicy(max_attempts=2, backoff_factor=2.0, retry_on=(Exception,))

    # Add Nodes to the graph
    logger.info("starting_building_workflow_graph_nodes", workflow_id=agent_config.get("id"), version=agent_config.get("version"), tenant_id=agent_config.get("customer_id"))
    from app.nodes.properties import property_entries_to_dict
    for node in nodes_raw:
        agent_node_id = node["id"]
        node_data = node.get("data", {})
        
        node_props = {}
        if isinstance(node_data.get("properties"), dict):
            node_props.update(node_data["properties"])
        elif isinstance(node_data.get("properties"), list):
            node_props.update(property_entries_to_dict(node_data["properties"]))

        if isinstance(node_data.get("user_properties"), dict):
            node_props.update(node_data["user_properties"])
        elif isinstance(node_data.get("user_properties"), list):
            node_props.update(property_entries_to_dict(node_data["user_properties"]))

        if isinstance(node.get("config"), dict):
            node_props.update(node["config"])
        
        raw_type = str(node_data.get("node_type") or node.get("type") or "NODE").upper()
        if raw_type in {"START", "TRIGGER"}:
            node_type = "TRIGGER"
        elif raw_type in {"CONDITION", "CONDITIONAL"}:
            node_type = "CONDITIONAL"
        else:
            node_type = "NODE"

        agent_name = node_data.get("name") or node.get("name")
        base_node_name = node_data.get("base_node_name") or agent_name
        if not base_node_name and raw_type == "LLM":
            base_node_name = "llm_node"
            agent_name = "llm_node"

        from app.nodes.registry import NodesRegistry
        agent = NodesRegistry.get_node(base_node_name)
        if not agent:
            logger.error("building_workflow_graph:agent_not_found in nodes_registry, passing thru as empty agent", agent_name=base_node_name)
            from app.nodes.base import BaseNode, NodeOutput
            class PassthroughNode(BaseNode):
                async def execute(self, inp): 
                    return NodeOutput(trace_id=inp.trace_id, data=inp.data)
                async def init(self): pass
                async def validate_input(self, inp): return None
            agent = PassthroughNode(name=base_node_name or "passthrough")

        node_config = node_props or {}
        canvas_label = node_data.get("label") or node.get("label")
        node_binding = {
            "tool_id": node_data.get("tool_id"),
            "node_config_id": node_data.get("node_config_id") or node_data.get("resource_id"),
            "pinned_version_number": node_data.get("pinned_version_number"),
            "base_node_name": base_node_name,
        }

        node_wrapper = create_node_execution_wrapper(
            agent,
            node_config,
            node_id=agent_node_id,
            agent_config=agent_config,
            node_label=canvas_label,
            node_binding=node_binding,
        )
        logger.info("building_workflow_graph:adding_node_to_graph", agent_node_id=agent_node_id, agent_name=agent_name, tenant_id=agent_config.get("customer_id"),version=agent_config.get("version"),workflow_id=agent_config.get("id"))
    
        graph.add_node(
            agent_node_id, 
            node_wrapper,
            retry=default_retry_policy
        )

    # Add Edges to the graph
    source_edges = {}
    logger.info("building_workflow_graph:adding_edges_graph", edge_count=len(edges_list), workflow_id=agent_config.get("id"), version=agent_config.get("version"), tenant_id=agent_config.get("customer_id"))

    for edge in edges_list:
        logger.info("building_workflow_graph:building_workflow_graph, adding edges", edge=edge)
        source = edge.get("source") or edge.get("from_node")
        target = edge.get("target") or edge.get("to_node")
        condition = edge.get("condition")
        expression = edge.get("expression")
        
        if not condition or str(condition).strip() in {"", "default"}:
            condition = "success"
            
        if source and target:
            source_edges.setdefault(source, {}).setdefault(condition, {"targets": [], "expression": expression})
            source_edges[source][condition]["targets"].append(target)

    logger.info("building_workflow_graph:building_workflow_source_mappings", source_edges=len(source_edges), workflow_id=agent_config.get("id"), version=agent_config.get("version"), tenant_id=agent_config.get("customer_id"))

    for source, mapping in source_edges.items():
        path_map = {}
        for info in mapping.values():
            for target in info["targets"]:
                path_map[target] = target
        path_map["__end__"] = END
        
        graph.add_conditional_edges(
            source,
            create_conditional_router(mapping, source_node_id=source),
            path_map
        )

    # Entry Point Detection
    logger.info("building_workflow_graph:finding_workflow_entry_point", nodes_raw=len(nodes_raw), workflow_id=agent_config.get("id"), version=agent_config.get("version"), tenant_id=agent_config.get("customer_id"))
    entry_node_id = None
    for node in nodes_raw:
        raw_type = str(node.get("data", {}).get("node_type") or node.get("type") or "").upper()
        if raw_type in {"TRIGGER", "START"}:
            entry_node_id = node["id"]
            break
    
    if nodes_raw:
        if entry_targets:
            # STORY-HITL-WF-001: Resume graph directly from approval_gate outcome target(s)
            valid_node_ids = {n["id"] for n in nodes_raw}
            resolved_targets = [t for t in entry_targets if t in valid_node_ids]
            if resolved_targets:
                for tgt in resolved_targets:
                    graph.add_edge(START, tgt)
            else:
                graph.add_edge(START, entry_node_id or nodes_raw[0]["id"])
        else:
            graph.add_edge(START, entry_node_id or nodes_raw[0]["id"])
        for node in nodes_raw:
            if node["id"] not in source_edges:
                graph.add_edge(node["id"], END)
    logger.info("building_workflow_graph_completed", workflow_id=agent_config.get("id"), version=agent_config.get("version"), tenant_id=agent_config.get("customer_id"))
    return graph


def compile_workflow_graph(graph_or_config: Any) -> Any:
    """
    Compiles the built StateGraph into a CompiledStateGraph.
    For backward compatibility, if a dictionary config is passed instead of StateGraph,
    it builds it first.
    """
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.graph import StateGraph
    
    if isinstance(graph_or_config, StateGraph):
        compiled = graph_or_config.compile()
        logger.info("workflow_graph_compiled_directly")
        return compiled
        
    # Backward compatibility fallback
    if isinstance(graph_or_config, dict):
        graph = build_workflow_graph(graph_or_config)
        compiled = graph.compile()
        logger.info("workflow_graph_compiled_fallback")
        return compiled
        
    raise ValueError(f"Invalid argument type for compile_workflow_graph: {type(graph_or_config)}")


async def discover_and_compile_workflow(workflow_id: str, version: Optional[str] = None, customer_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Workflow discovery:
    1. Read workflow from DB
    2. Check if all nodes are executable (registered) and enabled
    3. Build graph
    4. Compile graph
    5. Cache compiled workflow details
    """
    from app.models.db_models import CustomerNodeDB, TenantNodeConfigDB, TenantToolDB
    from app.nodes.registry import NodesRegistry

    logger.info("discovering_and_compiling_workflow", workflow_id=workflow_id, version=version, tenant_id=customer_id)
    workflow_def = await load_workflow_from_store(workflow_id, version, customer_id)
    agent_config = workflow_def.model_dump()
    nodes_raw = agent_config.get("nodes_structure", [])

    # Get registered node names
    registered_node_names = set(NodesRegistry._nodes.keys())

    # Get tenant entitlements and v2 Node Configs / Tools (Single SOT: EPIC-RESOURCE-001)
    customer_nodes = {}
    node_configs = {}
    tenant_tools = {}
    if customer_id is not None:
        async with AsyncSessionLocal() as session:
            stmt = select(CustomerNodeDB).where(CustomerNodeDB.customer_id == customer_id)
            res = await session.execute(stmt)
            for row in res.scalars():
                customer_nodes[row.node_name] = row

            cfg_res = await session.execute(
                select(TenantNodeConfigDB).where(TenantNodeConfigDB.customer_id == customer_id)
            )
            for row in cfg_res.scalars():
                node_configs[row.id] = row

            tool_res = await session.execute(
                select(TenantToolDB).where(TenantToolDB.customer_id == customer_id)
            )
            for row in tool_res.scalars():
                tenant_tools[row.id] = row

    for node in nodes_raw:
        node_data = node.get("data", {})
        agent_name = node_data.get("name") or node.get("name")
        tool_id = node_data.get("tool_id")
        node_config_id = node_data.get("node_config_id") or node_data.get("resource_id")
        base_node_name = node_data.get("base_node_name") or agent_name
        if not base_node_name:
            raw_type = str(node_data.get("node_type") or node.get("type") or "NODE").upper()
            if raw_type == "LLM":
                base_node_name = "llm_node"

        raw_type = str(node_data.get("node_type") or node.get("type") or "NODE").upper()
        is_trigger_or_conditional = raw_type in {"START", "TRIGGER", "CONDITION", "CONDITIONAL"} or agent_name == "Start"

        if base_node_name and not is_trigger_or_conditional:
            # 1. Validate v2 binding (Tier-2 Tool or RUNNABLE Tier-1 Node Config)
            if customer_id is not None:
                if tool_id:
                    t_row = tenant_tools.get(tool_id)
                    if not t_row or not t_row.is_enabled:
                        raise ValueError(
                            f"Workflow compilation failed: Tool '{tool_id}' is missing, disabled, or not owned by this tenant."
                        )
                    p_cfg = node_configs.get(t_row.parent_resource_id)
                    if not p_cfg or not p_cfg.is_enabled:
                        raise ValueError(
                            f"Workflow compilation failed: Parent Node Config for tool '{t_row.slug}' is missing or disabled."
                        )
                    base_node_name = p_cfg.base_node_name
                elif node_config_id:
                    cfg_row = node_configs.get(node_config_id)
                    if not cfg_row or not cfg_row.is_enabled:
                        raise ValueError(
                            f"Workflow compilation failed: Node Config '{node_config_id}' is missing, disabled, or not owned by this tenant."
                        )
                    if cfg_row.resource_mode != "RUNNABLE":
                        raise ValueError(
                            f"Workflow compilation failed: Node Config '{cfg_row.slug}' is BASE_ONLY and cannot be used directly in a DAG."
                        )
                    base_node_name = cfg_row.base_node_name

            # 2. Executable check on Base Node blueprint
            if base_node_name not in registered_node_names:
                logger.error("node_not_executable", agent_name=base_node_name, workflow_id=workflow_id)
                raise ValueError(f"Workflow compilation failed: Node '{base_node_name}' is not registered or executable.")

            # 3. Tenant entitlement gate (customer_nodes.is_enabled only)
            if customer_id is not None:
                cust_node = customer_nodes.get(base_node_name)
                if not cust_node or not cust_node.is_enabled:
                    logger.error("node_disabled_for_customer", agent_name=base_node_name, tenant_id=customer_id, workflow_id=workflow_id)
                    raise ValueError(f"Workflow compilation failed: Node '{base_node_name}' is disabled or not assigned to the customer.")

    # Build Graph
    graph = build_workflow_graph(agent_config)

    # Compile Graph
    compiled_graph = compile_workflow_graph(graph)

    # Find starting node
    starting_node = None
    for node in nodes_raw:
        node_data = node.get("data", {})
        raw_type = str(node_data.get("node_type") or node.get("type") or "").upper()
        if raw_type in {"TRIGGER", "START"}:
            starting_node = node["id"]
            break
    if not starting_node and nodes_raw:
        starting_node = nodes_raw[0]["id"]

    wf_data = {
        "compiled_graph": compiled_graph,
        "agent_config": agent_config,
        "starting_node": starting_node
    }

    # Cache compiled workflow data
    await workflow_cache.set_compiled_workflow_data(workflow_id, version or str(workflow_def.version), wf_data)
    
    # Also cache the legacy compiled graph alone for compatibility
    await workflow_cache.set_compiled_graph(workflow_id, version or str(workflow_def.version), compiled_graph)

    return wf_data


async def get_compiled_workflow_data(workflow_id: str, version: Optional[str] = None, customer_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Retrieves workflow data bundle from cache, or triggers discovery and compilation on miss.
    """
    cached = await workflow_cache.get_compiled_workflow_data(workflow_id, version, customer_id)
    if cached is not None:
        logger.info("compiled_workflow_data_cache_hit", workflow_id=workflow_id, version=version,tenant_id=customer_id)
        return cached

    logger.info("compiled_workflow_data_cache_miss", workflow_id=workflow_id, version=version,tenant_id=customer_id)
    return await discover_and_compile_workflow(workflow_id, version, customer_id)

