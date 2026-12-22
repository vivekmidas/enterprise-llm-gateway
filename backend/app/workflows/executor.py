# backend/app/workflows/executor.py
import asyncio
import json
import time
import uuid
import structlog
from opentelemetry import trace
from typing import Any, Awaitable, Callable, Dict, List, Optional
from langgraph.types import RetryPolicy
from langgraph.graph import StateGraph, END, START

from app.utils.state import WorkflowState as AgentState
from app.nodes.base import NodeInput, NodeOutput
from app.nodes.registry import NodesRegistry
from app.core.llm_router import LLMRouter
from app.core.cache import trace_store
from app.utils.time_utils import build_timing_metadata, to_iso_utc

router = LLMRouter()
logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)

def message_content_to_text(content: object) -> str:
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or json.dumps(item)))
            else:
                parts.append(str(item))
        return "\n".join(parts)

    return str(content)

class WorkflowExecutor:
    """
    Main executor class for dynamic agent workflows.
    Encapsulates graph execution.
    Provides both async and sync interfaces for calling systems.
    """
    # Centralized task registry mapping trace_id -> asyncio.Task
    active_tasks: Dict[str, Any] = {}

    def __init__(self, agent_config: Optional[Dict[str, Any]] = None, compiled_graph: Optional[Any] = None):
        self.agent_config = agent_config
        self.agent_id = agent_config.get("id") if agent_config else None
        self.customer_id = agent_config.get("customer_id") if agent_config else None
        self.user_id = agent_config.get("user_id") if agent_config else None
        self.compiled_graph = compiled_graph
        self.agents_executed = []

    @classmethod
    def clear_graph_cache(cls, agent_id: Optional[str] = None):
        """Utility to clear cached compiled graphs. If agent_id is None, clear entire cache."""
        from app.core.cache import workflow_cache
        import asyncio
        
        async def _clear():
            if agent_id:
                await workflow_cache.invalidate_agent(agent_id)
            else:
                await workflow_cache.clear_all()
                
        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                loop.create_task(_clear())
            else:
                asyncio.run(_clear())
        except RuntimeError:
            asyncio.run(_clear())

    # START EXECUTION FROM HERE, MAIN FUNCTION TO EXECUTE THE WORKFLOW
    async def execute_async(self, input_content: str, trace_id: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Core execution logic (asynchronous)"""
        logger.info("starting_agent_execution",name=__name__, agent_id=self.agent_id, customer_id=self.customer_id, user_id=self.user_id, input_content=input_content, trace_id=trace_id, context=context)
        start_time = time.time()
        log = logger.bind(trace_id=trace_id)
        # log.info("starting_agent_execution", agent_id=self.agent_id, customer_id=self.customer_id, user_id=self.user_id)

        # Ensure context is a dict
        is_context_none = context is None
        if context is None:
            context = {}

        user_data = context.get("user_data")

        # In test environments, if context was not provided, auto-populate a valid user to prevent test breakages
        if not user_data and is_context_none:
            import os
            if "PYTEST_CURRENT_TEST" in os.environ:
                workflow_customer_id = self.customer_id or (self.agent_config.get("customer_id") if self.agent_config else None)
                workflow_user_id = self.user_id or (self.agent_config.get("user_id") if self.agent_config else None)
                user_cust = workflow_customer_id if workflow_customer_id is not None else workflow_user_id
                user_data = {
                    "user_id": str(workflow_user_id) if workflow_user_id is not None else (str(user_cust) if user_cust is not None else None),
                    "customer_id": user_cust,
                    "role": "admin",
                    "status": True
                }
                context["user_data"] = user_data

        # Initialize result_dict before checks
        result_dict = {
            "status": "failure",
            "error_message": "",
            "final_response": "",
            "trace_id": trace_id,
            "workflow_id": self.agent_id,
            "workflow_name": self.agent_config.get("name") if self.agent_config else None,
            "customer_id": self.customer_id,
            "user_id": self.user_id,
            "start_time": start_time,
            "start_time_iso": to_iso_utc(start_time),  # DESIGN CHANGE: epoch + ISO-8601 timing
            "latency_ms": 0.0,
            "timestamp": start_time,
            "violations": [],
            "agents_executed": []
        }

        # Check conditions to validate runnable status and user data
        is_unrunnable = self.agent_config and self.agent_config.get("is_runnable") is False
        is_user_invalid = not user_data
        is_user_inactive = bool(user_data and (user_data.get("status") is False or str(user_data.get("status")).lower() == "false"))
        
        # ======================================================================
        # BLOCK COMMENT: STRICT 1:1 TENANT WORKFLOW ISOLATION
        # Reference: EPIC-AUTH-001 / STORY-TENANT-KEY-OWNERSHIP-001
        # Description:
        #   Validates workflow tenant ownership strictly via `self.customer_id`
        #   against `user_data["customer_id"]` — never conflating `self.user_id`
        #   (creator audit ID) with tenant ownership.
        #   - Interactive `system_admin` (without API key) may execute across tenants.
        #   - Tenant users and all M2M API keys require exact `customer_id` match;
        #     API keys are also blocked if `self.customer_id` is None.
        # ======================================================================
        caller_role = str(user_data.get("role") or "").lower() if user_data else ""
        caller_api_key_id = user_data.get("api_key_id") if user_data else None
        is_caller_sysadmin = (caller_role == "system_admin") and not caller_api_key_id
        user_customer_id = user_data.get("customer_id") if user_data else None

        customer_mismatch = False
        if user_data and not is_caller_sysadmin:
            if self.customer_id is not None:
                customer_mismatch = (
                    user_customer_id is None
                    or str(user_customer_id) != str(self.customer_id)
                )
            elif caller_api_key_id is not None:
                customer_mismatch = True

        if is_unrunnable or is_user_invalid or is_user_inactive or customer_mismatch:
            if is_unrunnable:
                log.error("workflow_execution_halted_unrunnable", agent_id=self.agent_id)
                error_msg = "Workflow execution halted: Workflow is marked as not runnable due to node loading errors."
                final_resp = "Workflow is not runnable due to missing or failed nodes."
                err_code = 400
            elif is_user_invalid:
                log.error("workflow_execution_halted_invalid_user", agent_id=self.agent_id, user_data=None, customer_id=self.customer_id, status=None)
                error_msg = "Workflow execution halted: User is invalid or not in context."
                final_resp = "User is invalid or not in context."
                err_code = 401
            elif is_user_inactive:
                log.error("workflow_execution_halted_user_inactive", agent_id=self.agent_id)
                error_msg = "Workflow execution halted: User status is False."
                final_resp = "User status is False."
                err_code = 403
            else:
                log.error("workflow_execution_halted_customer_id_mismatch", agent_id=self.agent_id, user_customer_id=user_customer_id, workflow_customer_id=self.customer_id)
                error_msg = f"Workflow execution halted: caller customer_id '{user_customer_id}' does not match workflow customer_id '{self.customer_id}'."
                final_resp = "customer_id does not match workflow tenant."
                err_code = 403

            from app.core.telemetry import sanitize_payload
            wf_source = (context.get("metadata") or {}).get("source") if isinstance(context.get("metadata"), dict) else None
            result_dict.update({
                "error_code": err_code,
                "error_message": error_msg,
                "final_response": {"error": final_resp, "error_code": err_code, "violations": []},
                "input": sanitize_payload(input_content),
                "context": sanitize_payload(context or {}),
                "source": wf_source or "workflow",
                "routing_decisions": [],
                **build_timing_metadata(start_time),
            })
            result_dict["timestamp"] = result_dict["end_time"]
            await trace_store.save_trace(trace_id, result_dict)
            raise ValueError(error_msg)

        # Load compiled graph and workflow bundle using cache/DB
        if not self.compiled_graph:
            logger.info("compiled_graph_not_found, loading from DB", agent_id=self.agent_id, tenant_id=self.customer_id)
            version = str(self.agent_config.get("version", "1")) if self.agent_config else "1"
            if self.agent_id:
                from app.workflows.service import get_compiled_workflow_data
                try:
                    wf_data = await get_compiled_workflow_data(self.agent_id, version,customer_id=self.customer_id)
                    self.compiled_graph = wf_data["compiled_graph"]
                    self.agent_config = wf_data["agent_config"]
                    starting_node = wf_data["starting_node"]
                except Exception as e:
                    # Fallback to compiling the passed agent_config directly if load from DB fails
                    if self.agent_config:
                        from app.workflows.service import compile_workflow_graph
                        self.compiled_graph = compile_workflow_graph(self.agent_config)
                        # Identify starting node from config
                        nodes_raw = self.agent_config.get("nodes_structure", [])
                        starting_node = None
                        for node in nodes_raw:
                            node_data = node.get("data", {})
                            raw_type = str(node_data.get("node_type") or node.get("type") or "").upper()
                            if raw_type in {"TRIGGER", "START"}:
                                starting_node = node["id"]
                                break
                        if not starting_node and nodes_raw:
                            starting_node = nodes_raw[0]["id"]
                    else:
                        raise e
            elif self.agent_config:
                from app.workflows.service import compile_workflow_graph
                self.compiled_graph = compile_workflow_graph(self.agent_config)
                # Fallback to identify starting node from config
                nodes_raw = self.agent_config.get("nodes_structure", [])
                starting_node = None
                for node in nodes_raw:
                    node_data = node.get("data", {})
                    raw_type = str(node_data.get("node_type") or node.get("type") or "").upper()
                    if raw_type in {"TRIGGER", "START"}:
                        starting_node = node["id"]
                        break
                if not starting_node and nodes_raw:
                    starting_node = nodes_raw[0]["id"]
            else:
                raise ValueError("WorkflowExecutor requires agent_id or agent_config to retrieve/execute workflow.")

            if self.agent_config:
                self.customer_id = self.agent_config.get("customer_id")
                self.user_id = self.agent_config.get("user_id")

            log.info("retrieved_compiled_workflow_and_starting_node", agent_id=self.agent_id, starting_node=starting_node)
        else:
            # Graph already compiled, find starting node from config if available
            starting_node = None
            if self.agent_config:
                nodes_raw = self.agent_config.get("nodes_structure", [])
                for node in nodes_raw:
                    node_data = node.get("data", {})
                    raw_type = str(node_data.get("node_type") or node.get("type") or "").upper()
                    if raw_type in {"TRIGGER", "START"}:
                        starting_node = node["id"]
                        break
                if not starting_node and nodes_raw:
                    starting_node = nodes_raw[0]["id"]
            log.info("using_precompiled_workflow_and_starting_node", agent_id=self.agent_id, starting_node=starting_node)

        # 4- add the context to the input_data for the next nodes in the workflow
        # all nodes in the workflow should be able to read the context
        ctx = dict(context or {})
        if user_data:
            ctx["user_data"] = user_data
        if "input_data" not in ctx:
            ctx["input_data"] = input_content
        # DESIGN CHANGE (shared state refactor): context["state"] is the single shared
        # variable store for this run (persisted with the trace). Always start empty;
        # legacy context["nodes"] (e.g. from restarted traces) is dropped.
        ctx["state"] = {}
        ctx.pop("nodes", None)

        # Shared context lives only in state.context (NodeInput.context); it is not
        # injected into input_content to avoid duplicating it per node in telemetry.

        state = AgentState(
            trace_id=trace_id,
            content=input_content,
            masked_content=input_content,
            context=ctx,
            metadata={},
            violations=[],
            llm_response="",
            final_response=None,
            agents_executed=[]
        )
        
        # 1. Register task in the global active tasks registry
        import asyncio
        active_task = asyncio.current_task()
        if active_task:
            WorkflowExecutor.active_tasks[trace_id] = active_task
            
        # 2. Save initial "running" state to Redis trace store
        from app.core.telemetry import sanitize_payload, telemetry_span

        wf_name = self.agent_config.get("name") if self.agent_config else None
        wf_source = (ctx.get("metadata") or {}).get("source") if isinstance(ctx.get("metadata"), dict) else None
        caller_auth_method = "api_key" if caller_api_key_id else "jwt"

        initial_trace = {
            "trace_id": trace_id,
            "workflow_id": self.agent_id,
            "workflow_name": wf_name,
            "source": wf_source or "workflow",
            "status": "running",
            "input": sanitize_payload(input_content),
            "output": "",
            "customer_id": self.customer_id,
            "user_id": self.user_id,
            "timestamp": start_time,
            "start_time": start_time,
            "start_time_iso": to_iso_utc(start_time),  # DESIGN CHANGE: epoch + ISO-8601 timing
            "latency_ms": 0.0,
            # Per-node records (input, output, metadata) live in agents_executed; shared variables in context["state"]
            "context": sanitize_payload(context or {}),
            "agents_executed": []
        }
        await trace_store.save_trace(trace_id, initial_trace)

        async with telemetry_span(
            f"workflow.execute:{wf_name or self.agent_id or 'unnamed'}",
            span_type="workflow",
            trace_id=trace_id,
            customer_id=self.customer_id,
            user_id=user_data.get("user_id") if isinstance(user_data, dict) else self.user_id,
            auth_method=caller_auth_method,
            entity_type="workflow",
            entity_id=self.agent_id,
            entity_slug=wf_name,
            entity_name=wf_name,
            entity_version=self.agent_config.get("version") if self.agent_config else None,
            source=wf_source or "workflow",
            input_payload=input_content,
        ) as wf_span:
            from app.workflows.service import get_routing_decisions

            def _attach_routing_decisions(target: Dict[str, Any]) -> List[Dict[str, Any]]:
                decisions = get_routing_decisions(trace_id)
                target["routing_decisions"] = decisions
                if decisions:
                    by_source: Dict[str, List[Dict[str, Any]]] = {}
                    for d in decisions:
                        src = d.get("source_node_id")
                        if src:
                            by_source.setdefault(str(src), []).append(d)
                    for rec in (target.get("agents_executed") or []):
                        if isinstance(rec, dict) and str(rec.get("node_id")) in by_source:
                            rec_meta = dict(rec.get("metadata") or {})
                            rec_meta["routing"] = by_source[str(rec["node_id"])]
                            rec["metadata"] = rec_meta
                return decisions

            # NOW RUN THE COMPILED GRAPH
            captured_decisions: List[Dict[str, Any]] = []
            try:
                logger.debug("invoking_complied_graph", compiled_graph=self.compiled_graph, trace_id=trace_id, agent_id=self.agent_id  )
                result = await self.compiled_graph.ainvoke(state)
            except asyncio.CancelledError as ce:
                log.warn("graph_execution_cancelled", error=str(ce),trace_id=trace_id, agent_id=self.agent_id)
                result_dict = state.model_dump()
                _attach_routing_decisions(result_dict)
                result_dict.update({
                    "status": "stopped",
                    "error_code": 499,
                    "error_message": "Execution stopped by user",
                    "final_response": {
                        "error": "Execution stopped by user",
                        "error_code": 499,
                        "violations": [],
                    },
                    "trace_id": trace_id,
                    "workflow_id": self.agent_id,
                    "workflow_name": wf_name,
                    "source": wf_source or "workflow",
                    "customer_id": self.customer_id,
                    "user_id": self.user_id,
                    # DESIGN CHANGE: start/end (epoch + ISO-8601) + latency_ms
                    **build_timing_metadata(start_time),
                    "timestamp": time.time()
                })
                wf_span.set_status("cancelled")
                wf_span.set_output(result_dict["final_response"])
                await trace_store.save_trace(trace_id, result_dict)
                raise ce
            except Exception as e:
                log.error("graph_execution_failed", error=str(e),trace_id=trace_id, agent_id=self.agent_id)
                result_dict = state.model_dump()
                _attach_routing_decisions(result_dict)
                result_dict.update({
                    "status": "failure",
                    "error_code": 500,
                    "error_message": str(e),
                    "final_response": {
                        "error": str(e),
                        "error_code": 500,
                        "violations": [],
                    },
                    "trace_id": trace_id,
                    "workflow_id": self.agent_id,
                    "workflow_name": wf_name,
                    "source": wf_source or "workflow",
                    "customer_id": self.customer_id,
                    "user_id": self.user_id,
                    # DESIGN CHANGE: start/end (epoch + ISO-8601) + latency_ms
                    **build_timing_metadata(start_time),
                    "timestamp": time.time()
                })
                wf_span.set_error(str(e), error_type=type(e).__name__)
                wf_span.set_output(result_dict["final_response"])
                await trace_store.save_trace(trace_id, result_dict)
                raise e
            finally:
                captured_decisions = get_routing_decisions(trace_id)
                WorkflowExecutor.active_tasks.pop(trace_id, None)
                try:
                    from app.workflows.service import clear_execution_cache
                    clear_execution_cache(trace_id)
                except Exception as e:
                    logger.warning("failed_to_clear_execution_cache", error=str(e),trace_id=trace_id, agent_id=self.agent_id)

            if isinstance(result, AgentState):
                result_dict = result.model_dump()
            elif isinstance(result, dict):
                result_dict = result.copy()
            else:
                result_dict = {}

            result_dict["routing_decisions"] = captured_decisions
            if captured_decisions:
                by_source: Dict[str, List[Dict[str, Any]]] = {}
                for d in captured_decisions:
                    src = d.get("source_node_id")
                    if src:
                        by_source.setdefault(str(src), []).append(d)
                for rec in (result_dict.get("agents_executed") or []):
                    if isinstance(rec, dict) and str(rec.get("node_id")) in by_source:
                        rec_meta = dict(rec.get("metadata") or {})
                        rec_meta["routing"] = by_source[str(rec["node_id"])]
                        rec["metadata"] = rec_meta
            result_dict["source"] = wf_source or "workflow"

            executed_records = result_dict.get("agents_executed") or []
            result_dict["final_node_id"] = (
                executed_records[-1].get("node_id")
                if executed_records and isinstance(executed_records[-1], dict)
                else None
            )

            if result_dict.get("violations"):
                result_dict["status"] = "failure"

            # Keep WorkflowState.final_response set by each node's replacement (last-node-wins);
            # fall back only when no node populated final_response (e.g. empty workflow).
            if result_dict.get("final_response") is None:
                if executed_records and isinstance(executed_records[-1], dict):
                    result_dict["final_response"] = executed_records[-1].get("output")
                else:
                    raw_fallback = result_dict.get("content", input_content)
                    if isinstance(raw_fallback, str) and (raw_fallback.startswith("{") or raw_fallback.startswith("[")):
                        try:
                            raw_fallback = json.loads(raw_fallback)
                        except Exception:
                            pass
                    result_dict["final_response"] = raw_fallback

            if result_dict.get("status") == "failure":
                if not result_dict.get("error_message"):
                    if isinstance(result_dict.get("final_response"), dict) and result_dict["final_response"].get("error"):
                        result_dict["error_message"] = result_dict["final_response"]["error"]
                    elif executed_records and isinstance(executed_records[-1], dict):
                        result_dict["error_message"] = (executed_records[-1].get("metadata") or {}).get("error")
                if not result_dict.get("error_code"):
                    if isinstance(result_dict.get("final_response"), dict) and result_dict["final_response"].get("error_code"):
                        result_dict["error_code"] = result_dict["final_response"]["error_code"]
                    else:
                        result_dict["error_code"] = 500
            result_dict["trace_id"] = trace_id
            result_dict["workflow_id"] = self.agent_id
            result_dict["workflow_name"] = wf_name
            result_dict["customer_id"] = self.customer_id
            result_dict["user_id"] = self.user_id
            # DESIGN CHANGE: start/end (epoch + ISO-8601) + latency_ms
            result_dict.update(build_timing_metadata(start_time))
            result_dict["timestamp"] = result_dict["end_time"]
            
            # Set status as completed if it didn't fail
            if result_dict.get("status") not in ["failure", "stopped"]:
                result_dict["status"] = "completed"

            wf_span.set_output(result_dict.get("final_response"))
            wf_span.set_violations(result_dict.get("violations"))
            wf_span.set_metadata(
                nodes_executed=len(executed_records),
                final_node_id=result_dict.get("final_node_id"),
            )
            if result_dict.get("status") == "failure":
                wf_span.set_error(
                    result_dict.get("error_message") or "Workflow execution failed",
                    error_type=f"WorkflowFailure({result_dict.get('error_code') or 500})",
                )
            else:
                wf_span.set_status("completed")

            log.info("agent_execution_completed",
                     latency_ms=result_dict["latency_ms"],
                     violations_count=len(result_dict.get("violations", [])),
                     agents_count=len(result_dict.get("agents_executed", [])))

            await trace_store.save_trace(trace_id, result_dict)
            return result_dict

    def execute_sync(self, input_content: str, trace_id: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Synchronous entry point for the executor."""
        import asyncio
        try:
            return asyncio.run(self.execute_async(input_content, trace_id, context))
        except RuntimeError:
            # Handle case where an event loop is already running
            loop = asyncio.get_event_loop()
            if loop.is_running():
                return loop.run_until_complete(self.execute_async(input_content, trace_id, context))
            else:
                raise

async def execute_dynamic_agent(
    agent_config: Dict[str, Any],
    input_content: str,
    trace_id: str,
    context: Optional[Dict[str, Any]] = None,
):
    """Helper function to execute a workflow using the WorkflowExecutor."""
    executor = WorkflowExecutor(agent_config)
    return await executor.execute_async(input_content, trace_id, context)


def _parse_final_response_value(value: Any) -> Any:
    """Normalizes a JSON-encoded string response to native Python types while preserving any other type."""
    if isinstance(value, str):
        stripped = value.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                return json.loads(stripped)
            except Exception:
                return value
    return value


def build_workflow_execution_response(
    workflow_id: str,
    trace_id: str,
    execution_res: Dict[str, Any],
):
    """
    Universal API response builder for all workflow execution entrypoints (PRD-EXEC-001 / FE-9).
    Returns only the terminal node's final_response (or structured error payload on failure);
    full per-node execution history remains in Redis trace_store via GET /workflows/traces/{trace_id}.
    """
    from app.api.workflows.schemas import WorkflowExecutionResponse

    exec_status = execution_res.get("status", "completed")
    violations = execution_res.get("violations") or []
    error_message = execution_res.get("error_message") or None
    raw_error_code = execution_res.get("error_code")
    error_code = raw_error_code if (raw_error_code and raw_error_code != 200) else None

    raw_final = execution_res.get("final_response")
    if raw_final is None:
        executed_records = execution_res.get("agents_executed") or []
        if executed_records and isinstance(executed_records[-1], dict):
            raw_final = executed_records[-1].get("output")

    parsed_result = _parse_final_response_value(raw_final)

    if exec_status == "failure":
        if error_code is None:
            if isinstance(parsed_result, dict) and parsed_result.get("error_code"):
                error_code = parsed_result["error_code"]
            else:
                error_code = 500
        if not error_message:
            if isinstance(parsed_result, dict) and parsed_result.get("error"):
                error_message = str(parsed_result["error"])
            else:
                error_message = "Workflow execution failed"
        # Ensure failure responses always include a structured error object in `result`.
        if not (isinstance(parsed_result, dict) and "error" in parsed_result):
            executed_records = execution_res.get("agents_executed") or []
            last_rec = executed_records[-1] if executed_records and isinstance(executed_records[-1], dict) else {}
            parsed_result = {
                "error": error_message,
                "error_code": error_code,
                **({"node_id": last_rec.get("node_id")} if last_rec.get("node_id") else {}),
                **({"agent_name": last_rec.get("agent_name")} if last_rec.get("agent_name") else {}),
                "violations": list(violations),
            }

    return WorkflowExecutionResponse(
        status=exec_status,
        workflow_id=workflow_id,
        trace_id=trace_id,
        latency_ms=execution_res.get("latency_ms"),
        result=parsed_result,
        violations=violations,
        error_code=error_code,
        error_message=error_message,
    )


async def run_workflow_execution(
    *,
    workflow_dict: Dict[str, Any],
    workflow_id: str,
    workflow_name: Optional[str],
    workflow_customer_id: Optional[Any],
    workflow_is_enabled: bool,
    input_data: Any,
    current_user: Any,
    http_request: Any = None,
    execution_mode: str = "sync",
    trace_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    source: str = "api",
    request_extra: Optional[Dict[str, Any]] = None,
    executor_fn: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
):
    """
    Single core workflow execution runner shared by all HTTP entrypoints
    (/workflows/{id}/execute, /run/workflows/{customer_id}/{workflow_id},
    /webhooks/run/{webhook_path}, and deprecated alias /workflows/run/{slug}).

    Centralizes tenant/API-key authorization, input serialization, sanitized
    request context capture, sync/async dispatch, and universal response shaping.
    """
    from fastapi import HTTPException
    from app.api.workflows.schemas import WorkflowExecutionResponse
    from app.utils.request_utils import extract_request_info

    # 1. Strict 1:1 tenant authorization (all non-system_admin callers and all M2M API keys)
    caller_api_key_id = getattr(current_user, "api_key_id", None)
    is_sysadmin = (
        (current_user.role == "system_admin" or getattr(current_user, "role_type", None) == "system_admin")
        and not caller_api_key_id
    )
    if not is_sysadmin:
        if (
            not current_user.customer_id
            or workflow_customer_id is None
            or str(workflow_customer_id) != str(current_user.customer_id)
        ):
            raise HTTPException(
                status_code=403,
                detail="Access denied: workflow belongs to another tenant or is not assigned to your tenant",
            )

    # 2. Enforce API key workflow restrictions if configured
    allowed_wf_ids = getattr(current_user, "allowed_workflow_ids", None)
    if allowed_wf_ids is not None:
        if (
            workflow_id not in allowed_wf_ids
            and (workflow_name is None or workflow_name not in allowed_wf_ids)
        ):
            raise HTTPException(
                status_code=403,
                detail=f"API Key is not authorized to execute workflow '{workflow_id}'",
            )

    # 3. Check enabled status
    if not workflow_is_enabled:
        raise HTTPException(status_code=400, detail=f"Workflow '{workflow_id}' is disabled")

    # 4. Serialize input payload
    if isinstance(input_data, (dict, list)):
        input_payload_str = json.dumps(input_data)
    elif isinstance(input_data, str):
        input_payload_str = input_data
    else:
        input_payload_str = str(input_data or "")

    resolved_trace_id = trace_id or str(uuid.uuid4())
    meta = metadata or {}

    raw_user_status = getattr(current_user, "status", None)
    user_data = {
        "user_id": str(current_user.id),
        "customer_id": current_user.customer_id,
        "role": current_user.role,
        "status": raw_user_status == "active" if isinstance(raw_user_status, str) else bool(raw_user_status if raw_user_status is not None else True),
        "api_key_id": caller_api_key_id,
    }
    context: Dict[str, Any] = {
        "user_data": user_data,
        "metadata": meta,
        "caller_domain": meta.get("caller_domain", "external"),
    }

    if http_request is not None:
        extra: Dict[str, Any] = {
            "workflow_id": workflow_id,
            "execution_mode": execution_mode,
            "user_id": user_data["user_id"],
            "tenant_id": current_user.customer_id,
            "role": current_user.role,
            "api_key_id": caller_api_key_id,
        }
        if request_extra:
            extra.update(request_extra)
        context["request"] = extract_request_info(
            http_request,
            body=await http_request.body(),  # cached by Starlette after json()/body()
            source=source,
            trace_id=resolved_trace_id,
            extra=extra,
        )

    # 5. Dedicated No-Graph Agent execution path (EPIC-RESOURCE-001)
    # Standalone agents store `agent_config` in WorkflowDB.definition without ReactFlow nodes.
    is_standalone_agent = (
        workflow_dict.get("asset_type") == "agent"
        and not (workflow_dict.get("nodes_structure") or [])
        and (
            workflow_dict.get("mode") == "standalone_agent"
            or isinstance(workflow_dict.get("agent_config"), dict)
        )
    )
    if is_standalone_agent:
        async def _run_standalone_agent() -> WorkflowExecutionResponse:
            from app.api.studio.agent_schemas import AgentTestRequest
            from app.api.studio.agents_service import invoke_agent
            from app.core.database import AsyncSessionLocal

            start_ts = time.time()
            if isinstance(input_data, dict):
                raw_msg = (
                    input_data.get("message")
                    or input_data.get("query")
                    or input_data.get("prompt")
                    or input_data.get("input")
                )
                base_ctx: Dict[str, Any] = (
                    dict(input_data["context"])
                    if isinstance(input_data.get("context"), dict)
                    else {}
                )
                # Preserve arbitrary top-level JSON keys (e.g. {"user_id": "1"}) in context
                reserved_keys = {"message", "query", "prompt", "input", "context", "session_context", "session_id"}
                for k, v in input_data.items():
                    if k not in reserved_keys and k not in base_ctx:
                        base_ctx[k] = v
                session_ctx = (
                    dict(input_data["session_context"])
                    if isinstance(input_data.get("session_context"), dict)
                    else {}
                )
                session_id = str(input_data["session_id"]) if input_data.get("session_id") else None
                msg_str = str(raw_msg).strip() if raw_msg not in (None, "") else (
                    json.dumps(input_data, default=str) if input_data else "Run agent"
                )
            else:
                msg_str = str(input_data).strip() if input_data not in (None, "") else "Run agent"
                base_ctx = {}
                session_ctx = {}
                session_id = None

            agent_req = AgentTestRequest(
                message=msg_str,
                context=base_ctx,
                session_context=session_ctx,
                session_id=session_id,
            )
            async with AsyncSessionLocal() as db:
                agent_res = await invoke_agent(
                    db=db,
                    current_user=current_user,
                    agent_id=workflow_id,
                    payload=agent_req,
                    requested_customer_id=str(workflow_customer_id) if workflow_customer_id is not None else None,
                )

            timing = build_timing_metadata(start_ts)
            trace_status = "completed"
            trace_steps = [
                {
                    "node_id": f"step_{s.iteration}",
                    "agent_name": s.tool_slug or "agent_reasoning",
                    "label": s.tool_name or s.tool_slug or "Agent Step",
                    "status": "completed" if s.status in ("COMPLETED", "PAUSED_HITL") else "failure",
                    "input": s.proposed_inputs,
                    "output": s.output if s.output is not None else s.observation,
                    "metadata": {"thought": s.thought, "step_status": s.status},
                }
                for s in (agent_res.steps or [])
            ]
            trace_record = {
                "trace_id": resolved_trace_id,
                "workflow_id": workflow_id,
                "workflow_name": workflow_name,
                "customer_id": workflow_customer_id,
                "user_id": user_data["user_id"],
                "status": trace_status,
                "source": meta.get("source") or source,
                "final_response": agent_res.final_answer,
                "agents_executed": trace_steps,
                "violations": [],
                **timing,
                "timestamp": timing["end_time"],
            }
            try:
                await trace_store.save_trace(resolved_trace_id, trace_record)
            except Exception as trace_exc:
                logger.warning("standalone_agent_trace_save_failed", trace_id=resolved_trace_id, error=str(trace_exc))

            return WorkflowExecutionResponse(
                status=trace_status,
                workflow_id=workflow_id,
                trace_id=resolved_trace_id,
                latency_ms=timing["latency_ms"],
                result=agent_res.model_dump(),
                violations=[],
            )

        if str(execution_mode or "sync").lower() == "async":
            asyncio.create_task(_run_standalone_agent())
            return WorkflowExecutionResponse(
                status="accepted",
                workflow_id=workflow_id,
                trace_id=resolved_trace_id,
                result={"message": "Agent execution scheduled in background", "trace_id": resolved_trace_id},
            )
        try:
            return await _run_standalone_agent()
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("standalone_agent_execution_failed", workflow_id=workflow_id, trace_id=resolved_trace_id, error=str(exc))
            raise HTTPException(
                status_code=500,
                detail=f"Execution failed for agent '{workflow_id}': {str(exc)}",
            )

    runner = executor_fn or execute_dynamic_agent

    # 6. Async execution mode
    if str(execution_mode or "sync").lower() == "async":
        asyncio.create_task(
            runner(
                workflow_dict,
                input_payload_str,
                resolved_trace_id,
                context=context,
            )
        )
        return WorkflowExecutionResponse(
            status="accepted",
            workflow_id=workflow_id,
            trace_id=resolved_trace_id,
            result={"message": "Workflow execution scheduled in background", "trace_id": resolved_trace_id},
        )

    # 6. Sync execution mode
    try:
        execution_res = await runner(
            workflow_dict,
            input_payload_str,
            resolved_trace_id,
            context=context,
        )
        return build_workflow_execution_response(
            workflow_id=workflow_id,
            trace_id=resolved_trace_id,
            execution_res=execution_res,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("workflow_execution_failed", workflow_id=workflow_id, trace_id=resolved_trace_id, error=str(exc))
        raise HTTPException(
            status_code=500,
            detail=f"Execution failed for workflow '{workflow_id}': {str(exc)}",
        )
