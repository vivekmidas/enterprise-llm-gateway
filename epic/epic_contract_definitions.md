# Technical and Visual Design: Input/Output Contract Definition

This document details the complete technical design, visual UI/UX layout, and runtime execution flow for defining and validating simple and complex types, inspired by **n8n** and **Zapier**.

---

## 1. Data Type Representation (n8n & Zapier Alignment)

In modern workflow builders, data payloads contain both simple primitives and complex file objects. We map these to standard formats under the hood while maintaining a user-friendly field-selection interface.

### Simple Types

Simple types map to standard JSON Schema types with specific semantic formats for validation:

- **String formats**: `email`, `phone`, `ip_address`, `url`, `uuid`, `date`, `datetime`.
- **Numeric primitives**: `integer`, `number` (with min/max boundaries).
- **Boolean & raw JSON**: `boolean`, `json` (generic parsed object).

### Complex Types (Files & Binary Data)

To handle files (like `pdf`, `doc`, `image`), we introduce a custom type alias `file`.
A `file` in the gateway can be passed in two ways:

1. **URI/Path String**: A path to local storage, a remote URL, or a `data:image/png;base64,...` data URI.
2. **Metadata Dictionary**: A structured object containing file info:
   ```json
   {
     "file_path": "path/to/file.pdf",
     "file_name": "report.pdf",
     "mime_type": "application/pdf",
     "size": 10245
   }
   ```
   Both formats are natively resolved and validated against the format specified (e.g. `pdf` checks if the extension is `.pdf` or mime-type is `application/pdf`).

---

## 2. Sequence Diagram (Runtime Flow)

The diagram below represents how contracts are defined in the builder and validated during runtime workflow execution:

```mermaid
sequenceDiagram
    autonumber
    actor User as Builder User
    participant UI as Workflow Builder UI
    participant FE as Frontend API Client
    participant BE as Gateway Backend (FastAPI)
    participant Engine as LangGraph Execution Engine

    %% Phase 1: Contract Definition
    Note over User, BE: Phase 1: Contract Definition
    User->>UI: Select Node & Open "Data Schema" Tab
    User->>UI: Click "Define from JSON Sample" & Paste JSON
    UI->>UI: Parse JSON & Render Interactive Tree Explorer
    User->>UI: Toggle checkboxes to select active keys & choose types
    User->>UI: Click "Apply Contract"
    UI->>FE: Update react-flow node state (input_contract)
    User->>UI: Click "Save Workflow"
    FE->>BE: POST /workflows (WorkflowSaveRequest with updated nodes)
    BE->>BE: Save ReactFlow definition to WorkflowDB

    %% Phase 2: Runtime Execution & Validation
    Note over BE, Engine: Phase 2: Runtime Execution & Validation
    User->>BE: Trigger Workflow execution (executeChat or Webhook)
    BE->>Engine: Run Compiled LangGraph Pipeline
    Engine->>Engine: Invoke Node Handler
    Engine->>BE: Call validate_input_contract(node.input_contract, current_state)
    Note over BE: Normalize contract schema & check types / file formats
    alt Validation Fails
        BE-->>Engine: Return NodeOutput (failure, 400 Bad Request, list of violations)
        Engine-->>User: Return error response with validation violations
    else Validation Passes
        BE-->>Engine: Return None (Proceed)
        Engine->>Engine: Execute node business logic & output response
    end
```

---

## 3. Visual UI Design (Wireframe & Layout)

Below is the visual layout design for the interactive **JSON Payload Selector Modal** that will be built using modern, premium aesthetics (dark header, glassmorphism, clean typography, dynamic badge colors).

```
+--------------------------------------------------------------------------------------------------+
|  [Icon] Define Schema from JSON Sample                                                       [X] |
+--------------------------------------------------------------------------------------------------+
| Paste a sample JSON payload below to automatically infer fields, toggle active data elements,   |
| and configure verification types.                                                                |
+--------------------------------------------------------------------------------------------------+
|  RAW JSON SOURCE TEXTAREA                        |  INTERACTIVE SCHEMA GENERATOR & TREE EXPLORER |
|  +--------------------------------------------+  |  +-----------------------------------------+ |
|  | {                                          |  |  | [x] data                   (object)     | |
|  |   "data": {                                |  |  |   |-[x] chunks             (array)      | |
|  |     "chunks": ["hello"],                   |  |  |   |-[x] chunk_count        (integer)    | |
|  |     "chunk_count": 1,                      |  |  |   |-[x] strategy           (string)     | |
|  |     "strategy": "recursive",               |  |  |   |-[x] chunk_size         (integer)    | |
|  |     "chunk_size": 1000,                    |  |  |   \-[x] chunk_overlap      (integer)    | |
|  |     "chunk_overlap": 200                   |  |  | [x] auth_token             (string)     | |
|  |   },                                       |  |  | [x] source_system          (string)     | |
|  |   "auth_token": "token",                   |  |  +-----------------------------------------+ |
|  |   "source_system": "localhost"             |  |  SELECTED FIELD SETTINGS                   | |
|  | }                                          |  |  +-----------------------------------------+ |
|  +--------------------------------------------+  |  | Field Path: data.chunks                 | |
|  | [Icon] Valid JSON Detected                 |  |  | Target Type: [ Array (string)  v ]      | |
|  +--------------------------------------------+  |  | [ ] Required / Mandatory Field          | |
|                                                  |  +-----------------------------------------+ |
+--------------------------------------------------------------------------------------------------+
|                                                           [ Cancel ] [ Generate & Apply Schema ] |
+--------------------------------------------------------------------------------------------------+
```

### Aesthetic Specifications:

1. **Interactive Tree**: Collapsible nested layers with visual guide lines (`|-`, `\-`) and colors matching our categories (indigo/emerald text, soft gray borders).
2. **Dynamic Selection**: Checking a parent object automatically select/deselects children (with manual overrides allowed).
3. **Type Badges**: Pill-shaped badges with custom tailwind gradients (e.g. `bg-purple-50 text-purple-600` for objects/arrays, `bg-blue-50 text-blue-600` for simple strings, and `bg-emerald-50 text-emerald-600` for file types).
4. **Validation Preview**: A live JSON preview pane that updates in real-time as checkboxes are clicked, displaying the actual JSON schema output.
5. **Direct Flat JSON Payloads (`PRD-EXEC-001 / FE-9`)**: Requests, contracts, and node I/O carry the main JSON object directly (e.g. `{"query": "i need help with my tickets"}`) with no outer `"data"` wrapper envelope. Downstream mappers display only the contract fields under `Output` and `Input` and emit `{{ nodes.<node_id>.output.<field> }}` / `{{ nodes.<node_id>.input.<field> }}`.

---

## 4. Inferred Contract Schema Output

When the user pastes the example JSON and applies the schema, it generates the following normalized **JSON Schema Contract** that is saved on the node instance:

```json
{
  "type": "object",
  "properties": {
    "data": {
      "type": "object",
      "properties": {
        "chunks": {
          "type": "array",
          "items": { "type": "string" }
        },
        "chunk_count": { "type": "integer" },
        "strategy": { "type": "string" },
        "chunk_size": { "type": "integer" },
        "chunk_overlap": { "type": "integer" }
      },
      "required": ["chunks", "chunk_count"]
    },
    "auth_token": { "type": "string" },
    "source_system": { "type": "string" }
  },
  "required": ["data", "auth_token"]
}
```

---

## 5. Input Contract Value Assignment & Output-to-Input Mapping Protocol (n8n & Zapier Model — EPIC-PROPS-CONTRACT-001)

Every operational parameter required by a node at execution time (for example, MySQL `query_type`, `table_name`, `query`, `fields`, `condition`, `condition_params`) is defined as a rule in the node's `input_contract`.

### A. Admin Schema & Allowed Values (`/admin/nodes`)
In `/admin/nodes`, System Admins and Tenant Admins can define on each `input_contract` rule:
- **`field_name` & `field_type`**: Name and primitive/complex type (`string`, `number`, `integer`, `boolean`, `object`, `array`, `enum`, `json`, etc.).
- **`allowed_values` (Dropdown Options)**: Optional array of valid values (e.g., `["select", "insert", "update", "delete", "raw"]` for `query_type`).
- **`default`**: Optional default value applied when the field is omitted at runtime (e.g., `"select"`).

### B. The Inline & Full-Screen Mapping Interface (`PropertiesPanel.tsx` & `FieldMapperModal.tsx`)

When a Workflow Designer selects a node on the canvas:

1. **Inline Input Parameters (`PropertiesPanel.tsx`)**:
   - Every field in the node's `input_contract` is rendered directly in the sidebar under **Input Parameters (`input_contract`)** (and in the full-screen `FieldMapperModal`).
   - Each field supports two modes via a **[Fixed | Map `{}`]** toggle:
     - **Fixed Value Mode**: The user enters a static constant directly in the typed input control (a `<select>` dropdown when `allowed_values` is defined, a boolean toggle, number input, SQL/multiline textarea, JSON input, or text input—e.g. `query_type = "select"`, `table_name = "users"`).
     - **Map `{}` Mode (Ancestor Nodes & `state` Picker — `PRD-EXEC-001 / FE-9`)**: The user clicks `{}` to open the **Source Fields Popover** (or opens the full-screen `FieldMapperModal`), populated with the **entire upstream ancestor tree** grouped by node display label. Each ancestor node exposes both its `Output` (`output_contract`) and `Input` (`input_contract`) fields, inserting node-scoped Jinja2 expressions (`{{ nodes.<node_id>.output.<field> }}` or `{{ nodes.<node_id>.input.<field> }}`), alongside shared workflow `state` variables (`{{ state.<field> }}`).
2. **Persistence**:
   - Both Fixed values and `{{ ... }}` mapped expressions are persisted in the workflow node's `properties.mapping_template` dictionary via `PUT /workflows/{workflow_id}/nodes/{agent_node_id}/properties`.

### C. Mapping Resolution Engine (`BaseNode.run()` Backend Runtime)

During execution of a node:

1. The backend loads the node's properties, including `mapping_template` (a JSON dictionary/string defining Fixed values and Jinja mappings for `input_contract` fields).
2. The backend constructs a `render_context` dictionary containing:
   - `nodes`: read-only per-node I/O map derived from `state.agents_executed` (`nodes.<node_id>.input.<field>`, `nodes.<node_id>.output.<field>`; unexecuted conditional branch lookups resolve to `None`/configured default).
   - Immediate upstream payload keys at top-level (for shorthand `{{ <field> }}`).
   - Shared `state`, `context`, and `metadata`.
3. The backend resolves `mapping_template`:
   - Static/fixed values remain intact.
   - String values containing `{{ ... }}` are compiled and rendered using `Jinja2` against `render_context`.
4. The resolved input payload is serialized directly as flat JSON (applying any `input_contract` rule `default` values for missing/null keys) before `validate_input_contract()` and `execute()` run. On output, `BaseNode.set_output_data()` serializes only the node's own output directly as JSON without wrapping in `{"data": ...}` or merging upstream fields.

---

## 6. Generic Trigger Payload Contracts & API Webhook Metadata (`STORY-TRIGGER-CONTRACT-001`)

**Status:** Approved for Implementation Planning  
**Applies To:** All `TRIGGER` nodes (`node_type == "TRIGGER"`), with primary reference implementation on `api_webhook_agent`.  
**Deferred / Out-of-Scope:** Admin Node Copy/Clone presets (`POST /customer/clone`) remain parked under `EPIC-NODE-SOT-001 / STORY-MANIFEST-LOCK-001` and will be addressed separately if reusable tenant-level presets are needed later.

### 6.1 Problem Statement & Design Principle

Unlike standard processing nodes (`NODE`) whose input/output schemas are fixed in `manifest.json`, external trigger nodes—especially `api_webhook_agent`—receive arbitrary workflow-specific JSON payloads from external systems. Hardcoding `"input_contract": {"message": "string"}` forces every external integration into a single `message` field and hides HTTP request context (`client_ip`, `method`, `url`, `query_params`, `auth_verified`, etc.) from downstream `{}` field mappers.

To keep `manifest.json` as the single Source of Truth while supporting arbitrary per-workflow trigger payloads:

1. **Trigger-Only Gating (`node_type == "TRIGGER"`)**: Instance-level contract editing is gated strictly on `node_type == "TRIGGER"` across frontend and backend (replacing legacy `"webhook" in agent_name.lower()` checks). All non-trigger `NODE` types remain strictly read-only on both UI and backend write paths.
2. **Per-Workflow Isolation (`workflow_node_properties`)**: Custom trigger contracts are persisted exclusively in `workflow_node_properties` (`WorkflowNodePropertyDB.input_contract` and `WorkflowNodePropertyDB.output_contract`) keyed by `(workflow_id, agent_node_id)`. Global catalog `nodes` (`NodeDB`) and `customer_nodes` (`CustomerNodeDB`) are never mutated by canvas edits.
3. **Baseline + Custom Output Merge**: `build_node_output_contract()` merges the trigger's manifest baseline `output_contract` (`request.*` metadata) with the workflow instance's saved custom payload rules (`preserve_saved_custom_rules=is_trigger_node`), ensuring baseline metadata is never lost while user-defined payload fields stay visible to all downstream nodes.

---

### 6.2 `api_webhook_agent` Manifest Specification (`manifest.json`)

#### A. `user_properties`
| Key | Type | Default | Required | Description |
| --- | --- | --- | --- | --- |
| `allowed_methods` | `choice` (multi) | `["POST"]` | Yes | Permitted HTTP methods (`POST`, `PUT`, `PATCH`, `GET`). Disallowed methods return `405 Method Not Allowed`. `GET` maps masked query params as payload. |

#### B. `input_contract` (Manifest Default)
- Defaults to `{}` (open JSON object) rather than hardcoded `{"message": "string"}`.
- Once a user defines fields via **Define from JSON** in `PropertiesPanel`, `WorkflowNodePropertyDB.input_contract` enforces incoming payload validation (400 on violation) at runtime.

#### C. `output_contract` (Manifest Baseline — Nested under `request`)
Nesting HTTP metadata under `request` prevents collisions if an external webhook body contains top-level keys such as `url`, `method`, or `request_id`. User-defined payload fields sit flat at the top level alongside `request`.

```json
{
  "type": "object",
  "properties": {
    "request": {
      "type": "object",
      "description": "Sanitized inbound HTTP request metadata (never contains raw credentials or tokens).",
      "properties": {
        "client_ip": { "type": "string", "description": "Socket peer IP address of the caller." },
        "forwarded_ip": { "type": "string", "nullable": true, "description": "First hop from X-Forwarded-For proxy header, if present." },
        "method": { "type": "string", "description": "Inbound HTTP method (POST, PUT, PATCH, GET)." },
        "url": { "type": "string", "description": "Sanitized request path and masked query string (never includes unmasked secret query values)." },
        "webhook_path": { "type": "string", "description": "Matched webhook base_path slug." },
        "query_params": { "type": "object", "description": "Sanitized query parameters with sensitive keys masked." },
        "request_id": { "type": "string", "description": "Correlation / request identifier." },
        "received_at": { "type": "string", "format": "datetime", "description": "ISO-8601 UTC timestamp when the webhook was received." },
        "auth_scheme": { "type": "string", "description": "Detected authentication scheme (bearer, api_key, custom_header, none)." },
        "auth_verified": { "type": "boolean", "description": "Whether header authentication succeeded (execution halts with 401 on false)." }
      },
      "required": ["method", "url", "webhook_path", "request_id", "received_at", "auth_verified"]
    }
  },
  "required": ["request"],
  "additionalProperties": true
}
```

---

### 6.3 Authentication & Token Isolation Rules

- **Gateway Bearer-Only Authentication**: Callers must authenticate strictly via the `Authorization: Bearer <JWT | gw_live_api_key>` HTTP header. `dynamic_api_guard` (`get_current_user`) verifies the token against the `api_keys` / `users` tables, tenant ownership, and `allowed_workflow_ids`, and `WebhookAgent.validate_request()` rejects requests missing a Bearer header (`401`).
- **Fail-Closed Execution**: If authentication fails (`auth_verified == false`), the request immediately returns `401 Unauthorized` (or `403 Forbidden`) and halts before invoking `execute_dynamic_agent()`.
- **Zero Token Propagation**: Raw Bearer token values are never placed into `NodeOutput.data`, `output_contract`, `context["request"]`, or `state`. Downstream nodes receive only `request.auth_verified: true` and `request.auth_scheme`.
- **Sanitized URL**: `request.url` is assembled from `request.url.path` plus the already-masked `query_params` from `extract_request_info()` (`request_utils._mask_query_params`), never raw `str(request.url)`.

---

### 6.4 Persona Matrix & Responsive Canvas UX (`PropertiesPanel.tsx`)

| Persona | `TRIGGER` Contract Editing (`Define from JSON`) | `TRIGGER` `required` / `stateable` Toggles | Non-Trigger `NODE` Contracts | `auth_token` Property Visibility |
| --- | --- | --- | --- | --- |
| **System Admin** (`system_admin`) | Allowed (reads & writes `workflow_node_properties`) | Allowed | Read-only (Manifest SOT) | Visible / Editable |
| **Tenant Admin** (`admin`) | Allowed (within tenant workflows) | Allowed | Read-only (Manifest SOT) | Visible / Editable |
| **Workflow Designer** (`user`) | Allowed (within own/tenant workflows) | Allowed | Read-only (Manifest SOT) | Masked (`"••••••••"`) on read |

#### Click-Through & UI Behavior
1. User selects a `TRIGGER` node on the workflow canvas and opens the **Data Contracts** tab in `PropertiesPanel.tsx`.
2. In **Input Structure**, a responsive **Define from JSON** button is shown **only** when `node_type === "TRIGGER"` (non-trigger nodes continue to show the `Read-only` lock badge).
3. Clicking **Define from JSON** opens `JsonSchemaGeneratorModal` pre-seeded with the trigger's current custom `input_contract` (excluding reserved `request.*` baseline metadata so the user edits only the incoming payload body).
4. The modal blocks defining a top-level custom key named `request` (reserved for baseline HTTP metadata) and displays an inline validation hint if attempted.
5. Clicking **Generate & Apply Schema**:
   - Updates `input_contract` with the user's custom payload rules (respecting `strict_schema`).
   - Syncs `output_contract` = locked manifest baseline `request.*` rules + user's custom payload rules (preserving `required` and `stateable` flags).
   - Immediately persists `input_contract` and `output_contract` to `workflow_node_properties` via `PUT /workflows/{workflow_id}/nodes/{agent_node_id}/properties` (with loading/error toast feedback) and updates ReactFlow `node.data` via `onUpdateNode`.
6. Selecting any downstream node and clicking `{}` (Inline Source Fields Popover or `FieldMapperModal`) immediately lists both the trigger's custom payload fields (`{{ nodes.<trigger_id>.output.<field> }}`) and its baseline request metadata (`{{ nodes.<trigger_id>.output.request.client_ip }}`, `request.method`, `request.url`, `request.auth_verified`, etc.).

---

### 6.5 End-to-End Sequence Diagram (Canvas Edit -> Downstream Mapping -> Runtime)

```mermaid
sequenceDiagram
    autonumber
    actor Designer as Tenant Admin / Workflow Designer
    participant UI as PropertiesPanel & JsonSchemaModal
    participant API as Workflows Router (/workflows/.../properties)
    participant DB as workflow_node_properties
    participant WH as Webhook Router (/webhooks/run/{path})
    participant Engine as LangGraph Engine & BaseWebhookAgent

    Note over Designer, DB: Phase 1 — Define Trigger Payload Contract on Canvas
    Designer->>UI: Select TRIGGER node -> Data Contracts -> "Define from JSON"
    Designer->>UI: Paste sample JSON, set types/required/stateable, click Apply
    UI->>UI: Sync custom payload -> input_contract & merge baseline request.* -> output_contract
    UI->>API: PUT /workflows/{wf_id}/nodes/{node_id}/properties (input_contract, output_contract)
    API->>API: Verify node_type == "TRIGGER" (reject contract writes for NODE)
    API->>DB: Upsert input_contract & output_contract on WorkflowNodePropertyDB
    API-->>UI: 200 OK (hydrated contracts)
    UI->>UI: Update ReactFlow node.data -> downstream {} mappers update immediately

    Note over WH, Engine: Phase 2 — Runtime Webhook Execution
    WH->>WH: Match base_path, check allowed_methods (405 if disallowed)
    WH->>WH: Run WebhookAgent.validate_request() on HTTP headers (401 & halt if false)
    WH->>Engine: execute_dynamic_agent(raw_payload, context={request: {...auth_verified: true}})
    Engine->>DB: Load WorkflowNodePropertyDB.input_contract & output_contract
    Engine->>Engine: validate_input_contract() -> 400 on schema violation
    Engine->>Engine: BaseWebhookAgent.execute() emits { ...payload, request: { client_ip, method, url, auth_verified, ... } }
    Engine->>Engine: Downstream nodes resolve {{ nodes.<trigger_id>.output.<field> }} & request.*
```

---

### 6.6 Verification Criteria (Definition of Done)

- **Manifest & Hydration**: `api_webhook_agent/manifest.json` declares `base_path`, `allowed_methods`, `auth_mode`, `auth_header_name`, `auth_token`, `strict_schema`, empty default `input_contract`, and baseline `request.*` `output_contract`.
- **Trigger-Only Gate**: Non-trigger `NODE` contracts cannot be modified via UI or `PUT /workflows/{workflow_id}/nodes/{agent_node_id}/properties`; `TRIGGER` nodes persist custom contracts strictly in `workflow_node_properties`.
- **Downstream Visibility**: Applying a JSON schema on a `TRIGGER` node immediately surfaces custom fields and `request.*` fields in downstream `{}` Field Mappers before and after page reload.
- **Header Auth & Token Safety**: Invalid header token returns `401` and stops execution; valid execution emits `request.auth_verified: true` and sanitized `request.url`/`request.query_params` with zero raw token leakage in node output, `context`, or downstream mappings.
- **Automated Tests**: Backend unit tests cover trigger-only write enforcement, header auth modes (`gateway_only`, `custom_header`), `allowed_methods` (`405` + `GET` query payload), `BaseWebhookAgent.execute()` output envelope + URL sanitization, and `build_node_output_contract()` merging baseline `request.*` + custom fields.

---

## Backlog: Derived Workflow State Provenance Index (`STORY-STATE-INDEX-001`)

- **Status**: Backlog
- **Priority**: Medium / Low
- **Problem**: Unlike `input_contract` and `output_contract` (explicit per node), shared workflow state (`context["state"]`) has no design-time registry or provenance index. Downstream nodes and designers cannot see:
  1. Which upstream node(s) write a given `state.<key>`.
  2. The declared type of each `state.<key>`.
  3. Last-writer-wins collisions when multiple upstream nodes write the same key.
  4. Broken template or edge-expression references to `state.<key>` that no upstream node publishes.
- **Proposed Solution (Zero New DB Tables)**:
  - Compute a derived **State Index** directly from the workflow DAG (extending [upstreamAncestors.ts](file:///Users/vivekjain/projects/enterprise-llm-gateway/frontend/app/workflow-builder/utils/upstreamAncestors.ts) and optionally validating on save in the backend):
    - Collect every `set_variable` entry with `scope: "context"`.
    - Collect every `output_contract` rule with `stateable: true`.
    - Produce entries shaped as:
      `{ key, type, writers: [{ nodeId, label, source: "set_variable" | "stateable_output" }] }`.
- **Optional Future Enhancements**:
  - Autocomplete `{{ state.<key> }}` with source node badge and declared type.
  - Non-blocking UI warning when `writers.length > 1` (last-writer-wins overwrite hazard).
  - Non-blocking UI warning when a downstream node template or edge condition references `state.<key>` with no upstream writer.
- **Out of Scope**:
  - Adding a new database table or changing runtime `context["state"]` deep-merge semantics.
  - Standalone Agent cross-tool `state` persistence (tracked separately from DAG workflow contracts).
