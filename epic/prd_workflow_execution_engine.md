# Product Requirements Document (PRD): Workflow Execution Engine

## Document Metadata
* **Document ID:** PRD-EXEC-001  
* **Title:** Workflow Execution Engine Specification  
* **Status:** Under Review  
* **Version:** 1.1.0 (Living Document)  
* **Author:** AdiTech (Lead Architect) & AdI Jain (Business Analyst)  
* **Target Release:** v0.4.0  

---

## 1. Executive Summary

The **Workflow Execution Engine** is the core orchestration layer of the Enterprise LLM Gateway. Built on top of `langgraph`, it enables multi-tenant, dynamic, and stateful execution of workflows composed of heterogeneous nodes (Triggers, LLMs, Guardrails, DB Connectors, Vector DBs, Custom Agents). 

This document provides a comprehensive blueprint of the execution engine. It covers the end-to-end execution lifecycle, runtime routing, property resolution rules, contract validation, and integration boundaries. It serves as a living document to guide future feature updates, performance optimizations, and security patches.

---

## 2. Parent Epics & Reference Documents

The execution engine implementation coordinates several features defined in the following epics:

* **[Epic: Workflow Observability, Run Control, and Multi-Version Commits](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_workflow_observability_control.md)**: Outlines the design for trace indexing, stopping/cancelling executing workflows, and replay controls.
* **[PRD: Workflow Observability and Run Control (Part 1)](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/prd_workflow_observability.md)**: Defines functional requirements for real-time node monitoring, payload auditing, and Redis logging.
* **[Epic: Support for Multiple Entry Points (Triggers) per Workflow](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_multiple_triggers.md)**: Specifies the support for multiple triggers per canvas and how runtime graph execution selects the correct starting node.
* **[Epic: Tenant & Owner Scoped Observability Logging](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_tenant_scoped_logging.md)**: Outlines security partitioning of execution logs using multi-tenant Redis indexes.
* **[Epic: Simple Customer Node Assignment & Onboarding Scoping](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_customer_nodes.md)**: Details the explicit node entitlement mapping for customers using the `customer_nodes` schema.

---

## 3. Core Feature List

| ID | Feature Name | Description | Requirements / Constraints |
|:---|:---|:---|:---|
| **FE-1** | **Dynamic Graph Construction** | Parses JSON-defined workflow structures (nodes, edges) and compiles them into executable LangGraph state machines. | Must perform cycle detection (DFS validation) on compile. Caches compiled graphs globally using `agent_id` to avoid rebuild overhead. |
| **FE-2** | **Multi-Tenant Scoping & Control** | Restricts node execution based on customer entitlements and active tenant limits. | Queries `customer_nodes` at runtime. Halts execution with an authorization error if a node is disabled or not assigned to the tenant. |
| **FE-3** | **Standardized Node Lifecycle** | Executes every node through a five-step lifecycle: Property Resolution, Mapping Translation, Input Contract Validation, Variable Replacement, and Execution. | Enforced by the `BaseNode.run()` wrapper. Handles exceptions gracefully by appending a `node_exception` violation instead of crashing the process. |
| **FE-4** | **Jinja2 Mapping Templates** | Dynamically resolves and maps outputs of preceding nodes (or global context) into the input of subsequent nodes. | Supports nested fields, array index maps (e.g. `root[].field`), and standard Python castings. |
| **FE-5** | **Input Contract Validation** | Validates node inputs against schemas defined in the Node Catalog or overridden by the Tenant Admin. | Emits `contract_violation` status code 400 and halts execution if constraints are breached. |
| **FE-6** | **In-Flight Redis Trace Store** | Logs real-time step transitions, inputs, outputs, and status to Redis trace keys. | Emits status transitions: `running` -> `success`, `failure`, `exception`, or `stopped`. TTL expires in 24 hours. |
| **FE-7** | **Active Task Registry & Interruption** | Registers active coroutines in an in-memory dictionary to support immediate task cancellation. | Maps `trace_id -> asyncio.Task`. Handles `asyncio.CancelledError` and marks the trace as `Stopped`. |
| **FE-8** | **Failed Task Replay** | Re-triggers failed workflows with identical inputs using lineage mapping. | Generates a new `trace_id` while linking to the original `parent_trace_id` in metadata. |
| **FE-9** | **Per-Node Isolated I/O, Ancestor Mapping & Universal Final Response** | Passes direct flat JSON payloads for every node's input and output (no `"data"` wrapper envelope) via concrete `BaseNode.set_output_data()`, isolates each node's input/output without flat upstream merging, records full per-node telemetry (`agents_executed`) in Redis trace storage, exposes full ancestor node I/O (`nodes.<node_id>.output.*` / `nodes.<node_id>.input.*`), replaces `WorkflowState.final_response: Any` on every node execution via `BaseNode.run()` -> `NodeOutput.response`, and returns only the final node's response (or structured error payload on failure) universally across all HTTP execution endpoints via a single core runner. | No `"data"` envelope wrapping/unwrapping. No upstream keys merged into downstream node outputs. Skipped conditional branches resolve to `null`/configured default. Full per-node `agents_executed` trace remains accessible via `GET /workflows/traces/{trace_id}` and `/observability/traces/{trace_id}`, never bloated into synchronous execution responses. Workflow Builder picker displays full upstream ancestor tree (`Output` and `Input` contracts per node). |

---

## 4. Property Resolution & Configuration Precedence

> [!IMPORTANT]
> **Updated per [`EPIC-RESOURCE-001`](./epic_unified_resource_tool_hitl_model.md):** `NodeDB` (`nodes`) no longer stores `system_properties` or System Admin defaults. **Tenant Admin** owns all locked tenant `system_properties` via Tier-1 `tenant_resources`.

Runtime configuration resolves strictly top-down with **one-way narrowing** (lower layers may lock additional inputs, never unlock or widen parent `system_properties`):

1. **Layer 0 — Base Node (`nodes`):** Platform schema & immutable `platform_safety_caps` only (zero tenant properties).
2. **Layer 1 — Tenant Base Resource (`tenant_resources`):** Tenant Admin locked `system_properties` (URLs, credentials, allowed tables) and overridable `default_properties`.
3. **Layer 2 — Versioned Tool (`tool_versions`):** Locked functional configuration (parameterized queries, endpoints) and `exposed_input_schema`.
4. **Layer 3 — Workflow Step / Agent Binding (`workflow_node_properties` / `agent_tool_bindings`):** Optional extra step/agent locks, opt-in HITL, and SLA overrides.
5. **Layer 4 — Runtime Inputs:** Mapped upstream data or LLM-supplied tool arguments (validated against `exposed_input_schema`).

---

## 5. System Diagrams

### 5.1 Data Flow Diagram (DFD)

This diagram visualizes how data flows from external clients or event sources through the API routers, databases, execution handlers, and observability stores during execution.

```mermaid
graph TD
    %% External Nodes
    Client([External Client / Webhook Source])
    User([Portal User / Admin])
    
    %% API / Service Boundary
    subgraph Gateway [API Gateway & Service Layer]
        Router[Webhooks / Execution Router]
        Executor[Workflow Executor]
        Cache[(Graph Compiler Cache)]
        Registry[Nodes Registry]
    end

    %% Storage Layer
    subgraph Storage [Databases & Cache Store]
        DB[(SQLite DB)]
        Redis[(Redis Trace Store)]
    end

    %% Node Execution Layer
    subgraph Nodes [Node Execution Container]
        BaseNode[BaseNode Run Wrapper]
        ChildNode[Specific Node Execute]
    end

    %% Flow Definitions
    Client -->|1. Triggers Event| Router
    User -->|1. Triggers Execution / Stop / Replay| Router
    Router -->|2. Resolve Config| DB
    DB -.->|3. Retrieve Definition & Version| Router
    Router -->|4. Dispatch Run| Executor
    
    Executor -->|5. Get Compiled Graph| Cache
    Cache -->|6. Compile Graph if Cache Miss| Executor
    Registry -->|Provides Node Subclasses| Executor
    
    Executor -->|7. Write Initial Trace| Redis
    Executor -->|8. Run Graph Steps| BaseNode
    
    BaseNode -->|9. Fetch Properties & Contracts| DB
    BaseNode -->|10. Execute Custom Logic| ChildNode
    BaseNode -->|11. Update Step History| Redis
    
    Executor -->|12. Write Final Trace| Redis
    Executor -->|13. Return Response| Router
    Router -->|14. Respond to Client| Client
```

---

### 5.2 Sequence Diagram: End-to-End Workflow Run

This diagram outlines the synchronous/asynchronous lifecycle of a workflow execution, detailing the operations performed at the node execution boundaries.

```mermaid
sequenceDiagram
    autonumber
    actor Client as External Client / User
    participant Router as API Router
    participant Exec as Workflow Executor
    participant Service as Service Layer (service.py)
    participant Cache as Redis/Memory Hybrid Cache
    participant DB as SQLite DB
    participant Engine as LangGraph Engine
    participant Node as Node (BaseNode Wrapper)
    participant Core as Node Core Logic (Execute)

    Client->>Router: POST /api/webhooks/incoming or /refresh-token
    Router->>DB: Fetch active workflow definition
    DB-->>Router: Return definition (nodes, edges, client config)
    
    Router->>Exec: execute_async(input_content, trace_id, context)
    activate Exec
    
    Exec->>Cache: Save Initial Trace (status="running")
    Exec->>Cache: Get Compiled Graph (workflow_cache.get_compiled_graph)
    
    alt Cache Hit
        Cache-->>Exec: Return CompiledStateGraph
    else Cache Miss / JIT compilation
        Cache-->>Exec: None
        Exec->>Service: get_compiled_workflow(workflow_id)
        activate Service
        Service->>DB: Load workflow definition from store
        DB-->>Service: Return definition
        Service->>Service: compile_workflow_graph(config)
        Service->>Cache: Set Compiled Graph (workflow_cache.set_compiled_graph)
        Service-->>Exec: Return CompiledStateGraph
        deactivate Service
    end
    
    Exec->>Engine: ainvoke(AgentState)
    activate Engine
    
    %% Loop over each node
    Note over Engine, Node: For each node in the execution graph
    Engine->>Node: run(NodeInput)
    activate Node
    
    Node->>Cache: Write Node Status (status="running", timestamp)
    
    Node->>DB: Query Tenant Assignments (CustomerNodeDB)
    DB-->>Node: Return assignment record
    
    alt Node is disabled or not assigned to tenant
        Node-->>Engine: Halt execution (ValueError)
        Note over Engine: Halts downstream execution
    else Node is enabled
        Node->>Node: Resolve Properties (Instance > Tenant > Global)
        Node->>Node: Apply Jinja2 mapping templates (input_mappings)
        Node->>Node: Validate Input Contract
        
        alt Contract Validation Fails
            Node-->>Engine: Return NodeOutput (status="failure", violations=["contract_violation"])
        else Contract Validation Succeeds
            Node->>Node: Resolve templates in config variables
            Node->>Core: execute(NodeInput)
            activate Core
            Core-->>Node: Return raw NodeOutput
            deactivate Core
            
            Node->>Node: Calculate latency and enrich metadata
            Node-->>Engine: Return final NodeOutput
            deactivate Node
        end
        
        Engine->>Cache: Update Trace (agents_executed with isolated per-node input/output, context.state, violations)
    end
    
    deactivate Engine
    
    Exec->>Cache: Update Final Trace (status="completed" or "failure", latency_ms)
    Exec-->>Router: Return execution results dict
    deactivate Exec
    
    Router-->>Client: Return API response
```

---

### 5.3 Class Diagram

This diagram maps the Python classes responsible for building and executing workflows, alongside the SQLAlchemy ORM models they interact with.

```mermaid
classDiagram
    class WorkflowExecutor {
        +Dict active_tasks$
        +Dict agent_config
        +str agent_id
        +int customer_id
        +str user_id
        +CompiledStateGraph compiled_graph
        +List agents_executed
        +__init__(agent_config: Dict, compiled_graph: Optional[Any])
        +clear_graph_cache(agent_id: Optional[str])$
        +execute_async(input_content: str, trace_id: str, context: Optional[Dict]) Dict
        +execute_sync(input_content: str, trace_id: str, context: Optional[Dict]) Dict
    }

    class ServiceCompiler {
        <<Module: service.py>>
        +compile_workflow_graph(agent_config: Dict) CompiledStateGraph
        +create_node_execution_wrapper(agent: BaseNode, node_config: Dict, node_id: str, agent_config: Dict) Callable
        +create_conditional_router(mapping: Dict) Callable
        +evaluate_condition_expression(expression: str, state: AgentState) bool
        +validate_no_cycles(nodes: List, edges: List) void
    }

    class BaseNode {
        <<Abstract>>
        +str name
        +str label
        +str description

        +str version
        +str category
        +str node_type
        +str group
        +Dict input_contract
        +Dict output_contract
        +str icon
        +str color
        +str badge
        +str sub_label
        +Dict user_properties
        +Dict system_properties
        +Dict properties
        +init() void*
        +run(inp: NodeInput) NodeOutput
        +validate_input_contract(inp: NodeInput) NodeOutput
        +get_input_data(inp: NodeInput) Any
        +set_output_data(inp: NodeInput, new_data: Any) str
        +transform_strings(val: Any, func: Callable) Any
        +collect_strings(val: Any) List
        +validate_input(inp: NodeInput)* NodeOutput
        +execute(inp: NodeInput)* NodeOutput
        -_get_db_node_data() Dict
        -_resolve_jinja_templates(template: Any, render_context: Dict) Any
        -_resolve_variables(template: Any, data: Dict) Any
    }

    class TriggerNode {
        <<Abstract>>
        +str node_type
        -Dict _workflows
        +init() void
        +execute(inp: NodeInput) NodeOutput
        +validate_input(inp: NodeInput) NodeOutput
        +activate(agent_node_id: str, workflow_config: Dict) void
        +execute_dynamic_agent(agent_node_id: str, payload: Any, trace_id: Optional[str]) Dict
    }

    class WorkflowState {
        +str trace_id
        +str content
        +str masked_content
        +Dict context
        +Dict metadata
        +List violations
        +str llm_response
        +Any final_response
        +Optional~str~ error_message
        +Optional~int~ error_code
        +str status
        +List agents_executed
    }

    class NodesRegistry {
        +Dict _nodes$
        +register(agent: BaseNode)$
        +get_node(name: str)$ BaseNode
        +list_nodes()$ List
        +node_auto_discover()$ void
        +sync_with_db()$ void
    }

    class WorkflowDB {
        +str id
        +str name
        +str description
        +int version
        +str edges
        +str category
        +str nodes_structure
        +JSON definition
        +str updated_at
        +bool is_enabled
        +int customer_id
        +str user_id
    }

    class NodeDB {
        +int id
        +str name
        +str label
        +str node_type
        +str description
        +str version
        +str category
        +str group
        +str icon
        +str color
        +str badge
        +str sub_label
        +JSON user_properties
        +JSON system_properties
        +JSON input_contract
        +JSON output_contract
    }

    class CustomerNodeDB {
        +int id
        +int customer_id
        +str node_name
        +JSON properties
        +bool is_enabled
        +JSON input_contract
        +JSON output_contract
        +str label
        +str updated_at
    }

    class WorkflowNodePropertyDB {
        +int id
        +str workflow_id
        +str agent_node_id
        +str agent_name
        +JSON properties
        +str label
    }

    BaseNode <|-- TriggerNode
    NodesRegistry o-- BaseNode : manages
    WorkflowExecutor o-- BaseNode : calls
    WorkflowExecutor ..> WorkflowState : manages state
    
    %% Relationships to Database Models
    WorkflowExecutor ..> WorkflowDB : reads config
    BaseNode ..> NodeDB : reads defaults
    BaseNode ..> CustomerNodeDB : reads tenant config
    BaseNode ..> WorkflowNodePropertyDB : reads custom overrides
```

---

## 6. Per-Node Isolated I/O Protocol, Direct Flat JSON & Ancestor Mapping (`FE-9`)

### 6.1 Problem Statement
Flat additive merging of upstream payloads into downstream node outputs causes silent key collisions across repeated node types (e.g., two LLM nodes) and leaks internal intermediate fields into downstream nodes and API responses. Likewise, wrapping every request, node I/O payload, and telemetry record in a redundant `{"data": ...}` envelope causes double-nesting (`output.data.data`, `data.output_data.data`) and unnecessary wrap/unwrap complexity across contracts, mappers, and runtime.

### 6.2 Core Runtime Rules
1. **Direct Flat JSON Payloads (No `"data"` Envelope):** Inbound HTTP/webhook requests (e.g., `{"query": "i need help with my tickets"}`), node inputs (`NodeInput.data`), node outputs (`NodeOutput.data`), contracts, and sample payloads carry the main JSON object directly with zero outer `"data"` wrapper.
2. **Concrete `BaseNode.set_output_data()` & `BaseNode.get_input_data()`:** `BaseNode.set_output_data(self, inp, new_data)` serializes `new_data` directly (`json.dumps(new_data, default=str)`) matching the node's own `output_contract` without copying or merging `inp.data` and without wrapping in `{"data": ...}`. `BaseNode.get_input_data(self, inp)` parses `inp.data` directly as JSON without extracting a `"data"` key.
3. **Strict Per-Node I/O Isolation:** Upstream node outputs are never flat-merged into downstream node outputs or downstream `output_contract` definitions. Each node validates and emits only its own `output_contract`.
4. **Contract Validation Boundary:** `validate_input_contract()` validates the node's direct input JSON against `input_contract`; `validate_output_contract()` validates the node's direct output JSON against `output_contract`.
5. **Per-Node Execution Lineage & Telemetry (`agents_executed` & `nodes` Namespace):**
   - Each executed node appends an immutable record to `state.agents_executed` (and Redis telemetry traces) with direct `input` and `output` JSON fields (no intermediate `"data": {"input_data", "output_data"}` nesting):
     `{ "node_id", "agent_name", "label", "status", "input": { ... }, "output": { ... }, "metadata": { ... } }`.
   - Before executing any node or evaluating a conditional edge, the engine exposes a read-only `nodes` lookup view derived from `state.agents_executed` keyed by `node_id` (`nodes.<node_id>.input.<field>`, `nodes.<node_id>.output.<field>`).
   - Backward-compatible immediate-upstream shorthand (`{{ <field> }}`) and shared workflow state (`{{ state.<field> }}`) remain supported.
6. **Skipped Conditional Branches:** When a downstream node references an ancestor node that did not execute on the active branch (e.g., `{{ nodes.branch_b.output.answer }}`), the lookup resolves cleanly to `None` (`null` in JSON) or any Jinja/contract `default` value configured by the workflow designer. Mandatory fields remain enforced by `input_contract`.
7. **Universal Final Response Replacement & Single Core Execution Runner:**
   - `NodeOutput` carries `response: Any` populated inside `BaseNode.run()` (parsed structured JSON or arbitrary value on `success`; structured error object `{ error, error_code, agent_name, violations }` on `failure`).
   - On every node execution, the workflow wrapper replaces `WorkflowState.final_response` (`Annotated[Any, overwrite]`) with the node's returned `response` (enriched with `node_id` on failure) and propagates `status`, `error_message`, and `error_code`. Irrespective of which branch executes, `WorkflowState.final_response` always holds the terminal node's output (or failure details).
   - Full per-node `agents_executed` records remain persisted in Redis `trace_store` for observability (`GET /workflows/traces/{trace_id}`, `/observability/traces/{trace_id}`) and are excluded from synchronous execution responses to minimize serialization overhead, response latency, and internal state leakage.
   - All HTTP workflow execution endpoints (`/workflows/{workflow_id}/execute`, `/run/workflows/{customer_id}/{workflow_id}`, `/webhooks/run/{webhook_path}`, and deprecated alias `/workflows/run/{workflow_slug}`) act as thin adapters delegating to a single core runner (`run_workflow_execution`) that enforces tenant/API-key auth, constructs sanitized request context, executes the graph, and returns the standardized `WorkflowExecutionResponse`.

### 6.3 Canonical Input, Output & API Response Examples

#### Per-Node Records (`agents_executed` & API Response)
- **Trigger (`trigger_1` — `api_webhook_agent`):**
  ```json
  {
    "node_id": "trigger_1",
    "agent_name": "api_webhook_agent",
    "label": "Webhook Trigger",
    "status": "success",
    "input": { "query": "analyze the text, my name is vivek", "question": "biggest planet in solar system" },
    "output": { "query": "analyze the text, my name is vivek", "question": "biggest planet in solar system" }
  }
  ```
- **Node-A (`nlp_node_1` — `nlp_query_analyzer`), mapped `message = "{{ nodes.trigger_1.output.question }}"`:**
  ```json
  {
    "node_id": "nlp_node_1",
    "agent_name": "nlp_query_analyzer",
    "label": "NLP Analyzer",
    "status": "success",
    "input": { "message": "biggest planet in solar system" },
    "output": {
      "person": "NA",
      "org": "NA",
      "entities_raw": [],
      "nlp_provider_used": "spacy_sm",
      "analysis_source": "local"
    }
  }
  ```
- **Node-B (`ollama_node_1796672698986` — `ollama_node`), mapped `context = "{{ nodes.nlp_node_1.input.message }}"`:**
  ```json
  {
    "node_id": "ollama_node_1796672698986",
    "agent_name": "ollama_node",
    "label": "Ollama Chat",
    "status": "success",
    "input": { "context": "biggest planet in solar system" },
    "output": {
      "answer": "Jupiter is the largest planet in our solar system.",
      "usage": { "prompt_tokens": 65, "completion_tokens": 78, "total_tokens": 143 },
      "model": "llama3.2",
      "timestamp": "2026-12-07T19:46:24.492507Z",
      "finish_reason": "stop"
    }
  }
  ```
- **Database Node (`mysql_node_1` — `generic_mysql_query_executor`):**
  ```json
  {
    "node_id": "mysql_node_1",
    "agent_name": "generic_mysql_query_executor",
    "label": "Fetch Planet Info",
    "status": "success",
    "input": { "query_type": "select", "table_name": "planets" },
    "output": { "rows": [{ "id": 5, "name": "Jupiter" }], "rowcount": 1 }
  }
  ```

#### Workflow Execution API Response (`WorkflowExecutionResponse`)
All HTTP workflow execution endpoints (`/workflows/{id}/execute`, `/run/workflows/{customer_id}/{workflow_id}`, `/webhooks/run/{webhook_path}`, and deprecated alias `/workflows/run/{slug}`) return the unified envelope containing only the final node's `result` (full per-node `agents_executed` history is retrieved on demand via `GET /workflows/traces/{trace_id}`):

- **Success Response:**
```json
{
  "status": "completed",
  "workflow_id": "generatellmresponse_abe9cb44",
  "trace_id": "c0bb4257-bfe4-423d-941f-e9d3e1b9a15e",
  "latency_ms": 6672.63,
  "result": {
    "answer": "Jupiter is the largest planet in our solar system.",
    "usage": { "prompt_tokens": 65, "completion_tokens": 78, "total_tokens": 143 },
    "model": "llama3.2",
    "timestamp": "2026-12-07T19:46:24.492507Z",
    "finish_reason": "stop"
  },
  "violations": [],
  "error_code": null,
  "error_message": null
}
```

- **Failure Response:**
```json
{
  "status": "failure",
  "workflow_id": "generatellmresponse_abe9cb44",
  "trace_id": "c0bb4257-bfe4-423d-941f-e9d3e1b9a15e",
  "latency_ms": 120.4,
  "result": {
    "error": "Missing required field 'message'",
    "error_code": 400,
    "node_id": "nlp_node_1",
    "agent_name": "nlp_query_analyzer",
    "violations": ["contract_violation", "node_failure:nlp_node_1"]
  },
  "violations": ["contract_violation", "node_failure:nlp_node_1"],
  "error_code": 400,
  "error_message": "Missing required field 'message'"
}
```

### 6.4 Workflow Builder UI Specification (Ancestor Tree Field Mapper)
- Both the inline `{}` picker in `PropertiesPanel.tsx` and the full-screen `FieldMapperModal.tsx` (via `FieldMappingController.tsx`) traverse `edges` backwards from the selected node to collect **all upstream ancestor nodes** in topological order (not only the single immediate predecessor).
- For every ancestor node, the UI renders a collapsible node section titled with the node's human display label (`data.label || data.name`) and node ID badge, containing:
  - **Output**: all fields from that ancestor node's own `output_contract`; clicking inserts `{{ nodes.<node_id>.output.<field> }}`.
  - **Input**: all fields from that ancestor node's own `input_contract`; clicking inserts `{{ nodes.<node_id>.input.<field> }}`.
- Existing **Shared Workflow State** (`{{ state.<field> }}`) remains available alongside ancestor node groups.
- All personas (`system_admin`, `admin`, `user` in read-only/design modes per RBAC) see consistent node-grouped contracts without inherited upstream field pollution.
