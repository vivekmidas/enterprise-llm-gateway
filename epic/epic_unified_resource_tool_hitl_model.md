# Epic: Unified Base Nodes, Tenant Resources, Versioned Tools, Agent Bindings & HITL Control Plane (`EPIC-RESOURCE-001`)

## Document Metadata
* **Epic ID:** `EPIC-RESOURCE-001`
* **Title:** Unified Base Nodes, Tenant Resources (Tier 1), Live-Inheriting Versioned Tools (Tier 2), Agent Tool Bindings & HITL Pending Actions
* **Status:** Approved — Target Architecture Specification
* **Version:** 1.0.0
* **Supersedes:**
  * [epic_customer_nodes.md](./epic_customer_nodes.md) *(Deprecated — 1-to-1 `customer_nodes.properties` replaced by `tenant_capability_entitlements` + 1-to-many `tenant_resources`)*
  * [epic_llm_nodes.md](./epic_llm_nodes.md) (`EPIC-LLM-001`) *(Deprecated — System Admin `system_properties` lock superseded; standardized `context` & `output_contract` execution rules carried forward)*
  * Cloned-`NodeDB` implementation in `STORY-AGENT-002` of [epic_agent_framework_and_studio_control_panel.md](./epic_agent_framework_and_studio_control_panel.md) (`EPIC-AGENT-001`)
* **Aligns With:**
  * [prd_workflow_execution_engine.md](./prd_workflow_execution_engine.md) (`PRD-EXEC-001` — Section 4 Property Precedence updated)
  * [epic_agent_framework_and_studio_control_panel.md](./epic_agent_framework_and_studio_control_panel.md) (`EPIC-AGENT-001` — `STORY-AGENT-001`, `003`, `010`, `011`, `012`)
  * [epic_custom_node_publishing.md](./epic_custom_node_publishing.md) *(Path B custom plugins — disabled by default, System Admin opt-in)*

---

## 1. Executive Summary & Core Architectural Principles

This epic streamlines how **Base Nodes**, **Tenant Resources**, **Tools**, **Workflows (DAGs)**, **Agents**, and **Human-in-the-Loop (HITL)** approvals work together across the Enterprise Agentic Platform:

1. **All `nodes` (`NodeDB`) Are Strictly Platform Base Nodes (100% Manifest-Driven & Sacrosanct Contracts):**
   * `nodes` holds **platform blueprints only** (`mysql`, `ollama_llm`, `openai_llm`, `gemini_llm`, `http_api`, `slack`, `agent`, `webhook_trigger`, etc.). Every structural field (`property_schema`, `input_contract`, `output_contract`, `platform_safety_caps`, `requires_tenant_config`, `node_type`) is synced strictly from `manifest.json` — zero manual DB/UI editing.
   * **Sacrosanct Contracts:** `input_contract` and `output_contract` (including `Required` vs. `Optional` field flags) are strictly owned by `manifest.json` and **cannot be modified** by System Admin, Tenant Admin, or Designers.
   * **Major Shift:** Remove the `system_properties` column from `nodes` (`NodeDB`) completely. **System Admin sets zero tenant properties** (no shared Ollama URLs, no global DB credentials, no hardcoded system prompts). New Base Nodes are added via built-in code + `manifest.json` (synced on boot / `Sync Manifests`), or via Path-B ZIP plugin when `allow_custom_plugins` is opted-in per tenant.
2. **Tenant Admin Owns All `system_properties` via Tier-1 `tenant_resources`:**
   * Tenants create one or more **Base Resources** (e.g., `customer_tickets_db`, `legal_ollama_server`) from entitled Base Nodes.
   * Tenant-locked credentials, URLs, endpoints, and table/operation boundaries live in `tenant_resources.system_properties` (encrypted), with live updates and revision snapshots (`tenant_resource_revisions`) for zero-downtime credential rotation.
   * Each Tier-1 resource explicitly declares `resource_mode`: `BASE_ONLY` (extendable parent only; hidden from workflow/agent pickers) or `RUNNABLE` (usable directly).
3. **Tier-2 Specialized Tools Use Live Inheritance + Immutable Versioning (Zero Forks):**
   * Functional tools (`retrieve_customer_tickets`, `close_ticket`) live in `tenant_tools` + `tool_versions` (`v1`, `v2`, …) and **reference** their parent `tenant_resource_id` live — never copying secrets.
   * One-way narrowing only: child tools can lock *more* parameters, never view or unlock parent `system_properties`.
4. **Unified Storage — Same Database, Cleanly Separated Tables:**
   * **Capabilities & Resources (`nodes`, `tenant_resources`, `tenant_tools`, `tool_versions`)** and **Orchestrators (`workflows`, `agent_tool_bindings`)** reside in the **same application database** (for ACID integrity, foreign keys, tenant isolation, and impact analysis) in **separate tables** (because Resources/Tools are versioned leaf capabilities while Agents/Workflows are runnable orchestration graphs).
5. **Opt-In HITL with Tenant Admin Override + Unified Pending Actions (SLA & MTTR):**
   * No separate HITL tool is required for tool approvals. Tools support a **"Require Human Approval"** toggle with one-way governance: if Tenant Admin locks `hitl_policy = ADMIN_REQUIRED`, Designers cannot disable it; otherwise Designers may opt in per Agent/Workflow step.
   * All runtime pauses (`RUNTIME_EXECUTION`) and optional tool publish requests (`TOOL_PUBLISH`) flow into a single `pending_actions` table powering the Admin **Pending Actions (SLA & MTTR)** dashboard. `EXPIRED` actions fail safe (never execute) while remaining distinct from `REJECTED` for accurate SLA/MTTR analytics.
6. **Functional Categories Only:**
   * `categories` (global + tenant-defined, e.g., `customer_tickets`, `inventory`) are strictly for discovery and navigation — decoupled from RBAC and security policies.

---

## 2. Entity-Relationship Diagram

```mermaid
erDiagram
    NODE ||--o{ TENANT_CAPABILITY_ENTITLEMENT : "entitled to"
    CUSTOMER ||--o{ TENANT_CAPABILITY_ENTITLEMENT : "has"
    CUSTOMER ||--o{ CATEGORY : "owns custom (or uses global)"
    CUSTOMER ||--o{ TENANT_RESOURCE : "owns Tier-1"
    NODE ||--o{ TENANT_RESOURCE : "base blueprint for"
    TENANT_RESOURCE ||--o{ TENANT_RESOURCE_REVISION : "audit/rollback"

    TENANT_RESOURCE ||--o{ TENANT_TOOL : "live parent of Tier-2"
    CATEGORY ||--o{ TENANT_TOOL : "organizes"
    TENANT_TOOL ||--o{ TOOL_VERSION : "immutable versions"

    CUSTOMER ||--o{ WORKFLOW : "owns Workflows & Agents"
    WORKFLOW ||--o{ AGENT_TOOL_BINDING : "attaches tools/resources"
    TENANT_TOOL ||--o{ AGENT_TOOL_BINDING : "bound to agent"
    TENANT_RESOURCE ||--o{ AGENT_TOOL_BINDING : "bound if RUNNABLE"

    CUSTOMER ||--o{ PENDING_ACTION : "HITL & publish queue"
    TENANT_TOOL ||--o{ PENDING_ACTION : "triggers"
    WORKFLOW ||--o{ PENDING_ACTION : "paused run"
```

---

## 3. Data Model Specification

### 3.1 `nodes` (`NodeDB` — Strictly Platform Base Nodes)
* **Removed columns:** `system_properties`, `customer_id`, `is_configured_tool`, `parent_node_name`, `tool_slug`, `locked_inputs`, `is_mcp_exposed`.
* **Retained / added columns:**

| Field | Type | Description |
| :--- | :--- | :--- |
| `id` | `UUID (PK)` | Unique base node ID |
| `name` | `String (Unique)` | Canonical slug (`mysql`, `ollama_llm`, `openai_llm`, `gemini_llm`, `http_api`, `slack`, `agent`, `webhook_trigger`) |
| `label` / `description` | `String` / `Text` | Display name & platform description |
| `node_type` | `Enum` | `TRIGGER` \| `CONNECTOR` \| `LLM_PROVIDER` \| `UTILITY` \| `CONTROL` \| `AGENT` |
| `property_schema` | `JSON` | Declares all configurable fields, marking `secret`, `tier1_system` (infrastructure/connection), and `tier2_functional` |
| `input_contract` / `output_contract` | `JSON` | Standard I/O contract schemas (preserving `PRD-EXEC-001 / FE-9` flat JSON payloads and unified LLM `context` / `output_contract`) |
| `platform_safety_caps` | `JSON` | Immutable platform limits (max timeout, max rows, allowed protocols) — **zero tenant values** |
| `requires_tenant_config` | `Boolean` | `true` for connectors/LLMs; `false` for stateless utilities (`json_transform`, `router`) |
| `is_custom_plugin` | `Boolean` | `true` for Path-B custom code plugins (disabled by default per tenant) |
| `default_category_id` | `UUID (FK)` | Default functional category |

### 3.2 `tenant_capability_entitlements` *(Replaces `customer_nodes`)*
Pure entitlement join table (no tenant `properties` JSON blob):
* `id` (`UUID PK`), `customer_id` (`UUID FK`), `node_id` (`UUID FK → nodes.id`), `is_enabled` (`Boolean`), `allow_custom_plugins` (`Boolean`, default `false`, System Admin only), `updated_at`.

### 3.3 `categories` *(Enhanced for Tenant Functional Categories)*
* `id` (`UUID PK`), `customer_id` (`UUID FK, Nullable` — `NULL` for platform defaults, `<tenant_id>` for tenant-created categories like `customer_tickets`, `inventory`), `slug` (unique per `(customer_id, slug)`), `label`, `description`, `icon`, `color`.

### 3.4 `tenant_resources` & `tenant_resource_revisions` *(Tier 1 — Tenant Base Resources)*
Replaces both `nodes.system_properties` and 1-to-1 `customer_nodes.properties`. Supports 1-to-many resources per Base Node per tenant.

| Field (`tenant_resources`) | Type | Description |
| :--- | :--- | :--- |
| `id` | `UUID (PK)` | Unique resource ID |
| `customer_id` | `UUID (FK)` | Owning tenant |
| `base_node_id` | `UUID (FK)` | Reference to `nodes.id` |
| `category_id` | `UUID (FK)` | Functional category |
| `slug` / `name` / `description` | `String` / `Text` | Unique per tenant (`customer_tickets_db`, `legal_ollama`) |
| `resource_mode` | `Enum` | `BASE_ONLY` (parent only; hidden from workflow/agent pickers) \| `RUNNABLE` (usable directly) |
| `system_properties` | `JSON (Encrypted)` | **Tenant-owned locked properties:** DB host/port/user/password, API keys, Ollama/LLM endpoints, allowed tables, read-only flags. Never exposed to Designers or unlockable by children. |
| `default_properties` | `JSON` | Overridable defaults inherited by Tier-2 Tools |
| `is_enabled` | `Boolean` | Master kill-switch (disabling immediately blocks all inheriting Tier-2 Tools) |
| `created_by` / `created_at` / `updated_at` | `UUID` / `Timestamp` | Author & audit |

`tenant_resource_revisions` stores `(id, resource_id, revision_number, properties_snapshot [Encrypted], changed_by, changed_at, change_note)` for 1-click rollback on live credential updates.

### 3.5 `tenant_tools` & `tool_versions` *(Tier 2 — Live-Inheriting Versioned Tools)*

| Field (`tenant_tools`) | Type | Description |
| :--- | :--- | :--- |
| `id` | `UUID (PK)` | Stable tool ID |
| `customer_id` | `UUID (FK)` | Owning tenant |
| `parent_resource_id` | `UUID (FK)` | Live reference to `tenant_resources.id` (never copies secrets) |
| `category_id` | `UUID (FK)` | Functional category (`customer_tickets`, `inventory`) |
| `slug` / `name` / `description` | `String` / `Text` | Clean LLM/MCP slug (`retrieve_customer_tickets`, `close_ticket`) & plain-English purpose |
| `author_id` | `UUID (FK)` | Creator (surfaced in Tool Picker) |
| `visibility` | `Enum` | `PRIVATE` (personal draft/sandbox) \| `TENANT_SHARED` (published to Tenant Catalog) |
| `lifecycle_status` | `Enum` | `DRAFT` \| `PENDING_APPROVAL` \| `PUBLISHED` \| `DEPRECATED` |
| `active_version_id` | `UUID (FK)` | Latest published `tool_versions.id` |
| `risk_level` | `Enum` | `READ_ONLY` \| `MUTATING` |
| `hitl_policy` | `Enum` | `OPTIONAL` (Designer decides) \| `ADMIN_REQUIRED` (locked ON by Tenant Admin) |
| `default_sla_seconds` | `Integer (Nullable)` | Tool-level SLA override (seconds; falls back to Tenant default) |
| `is_mcp_exposed` | `Boolean` | Exposed via Gateway MCP endpoint (`POST /api/mcp`) |
| `is_enabled` | `Boolean` | Enable/disable switch |

`tool_versions`:
* `id` (`UUID PK`), `tool_id` (`UUID FK`), `version_number` (`1, 2, 3…`), `locked_functional_config` (`JSON` — table, parameterized query template, fixed path/headers; cannot override parent `system_properties`), `exposed_input_schema` (`JSON` — typed dynamic inputs exposed to Workflows & LLMs), `output_schema` (`JSON`), `is_breaking_change` (`Boolean`), `changelog` (`Text`), `published_by`, `published_at`.

### 3.6 `workflows` & `agent_tool_bindings` *(Orchestration — Same DB, Separate Tables)*
* `workflows` (`WorkflowDB`) continues storing both **Workflows** (`asset_type = 'workflow'`) and **Agents** (`asset_type = 'agent'`) so both share Studio Hub (`/studio`), execution tracing, API/Webhook endpoints, and pinning.
* `agent_tool_bindings` explicitly records every Tool / Runnable Resource / MCP Tool / Published Workflow attached to an Agent:

| Field (`agent_tool_bindings`) | Type | Description |
| :--- | :--- | :--- |
| `id` | `UUID (PK)` | Binding ID |
| `workflow_id` | `UUID (FK)` | Parent Agent / Workflow (`workflows.id`) |
| `agent_node_id` | `String` | Canvas ID of the Agent node |
| `target_type` | `Enum` | `TENANT_TOOL` \| `TENANT_RESOURCE` *(if `RUNNABLE`)* \| `WORKFLOW_AS_TOOL` \| `MCP_TOOL` |
| `target_id` | `UUID` | Bound asset ID |
| `pinned_version_number` | `Integer (Nullable)` | Pinned `tool_versions.version_number` |
| `pin_strategy` | `Enum` | `EXACT_VERSION` \| `LATEST_COMPATIBLE` |
| `agent_locked_inputs` | `JSON (Nullable)` | Optional extra parameter locks narrowed for this Agent |
| `require_hitl` | `Boolean` | Designer opt-in checkbox (**Effective HITL = `tool.hitl_policy == 'ADMIN_REQUIRED' OR binding.require_hitl`**) |
| `sla_seconds_override` | `Integer (Nullable)` | Optional SLA override (normalized to seconds, UI supports `s` / `m` / `h`, capped by Tenant max) |
| `usage_instructions_override` | `Text (Nullable)` | Agent-specific guidance for when the LLM should invoke this tool |
| `is_enabled` | `Boolean` | Toggle per Agent |

### 3.7 `pending_actions` *(Unified HITL & Publish Approval Queue)*
* `id` (`UUID PK`), `customer_id` (`UUID FK`), `action_type` (`RUNTIME_EXECUTION` | `TOOL_PUBLISH`), `status` (`PENDING` | `APPROVED` | `REJECTED` | `EXPIRED`), `workflow_id`, `run_id`, `agent_node_id`, `tool_id`, `tool_version_id`, `requested_by`, `assigned_approver_role`, `summary`, `proposed_payload` (`JSON`), `sla_seconds`, `sla_deadline_at` (`Timestamp, Indexed`), `decided_by`, `decided_at`, `decision_comment`, `modified_payload` (`JSON`), `mttr_seconds` (`Integer`), `created_at`.
* Tenant-level settings on `customers`: `default_hitl_sla_seconds`, `max_hitl_sla_seconds`, `require_tool_publish_approval` (default `false`).

---

## 4. Property Resolution & Governance Rules

1. **Top-Down One-Way Narrowing:**
   `Base Node (Platform Safety Caps)` → `Tenant Resource (Locked system_properties)` → `Tool Version (Locked Functional Config)` → `Workflow Step / Agent Binding (Optional Extra Locks + HITL + SLA)` → `Runtime Inputs (Upstream Mapping or LLM Args)`.
2. **Kill-Switch Cascade:** Runtime checks `tenant_capability_entitlements.is_enabled` → `tenant_resources.is_enabled` → `tenant_tools.is_enabled` before every execution.
3. **HITL Expiry Semantics:** `EXPIRED` fails safe (never executes the action; routes to fallback/rejection path), while keeping `EXPIRED` distinct from `REJECTED` in `pending_actions` for SLA & MTTR analytics.
4. **Rich Picker Metadata:** Workflow & Agent Tool Pickers surface **Name, Functional Category, Description, Author, Version, Status, Exposed Inputs/Outputs, and HITL/Risk Badges** so Designers can discover and reuse tools or chain follow-up workflows safely.
5. **Parameter-to-Manifest Runtime Bridge (No Orphan Parameters):**
   * Tier-2 Tools expose runtime inputs (`exposed_input_schema`) in 3 strictly validated modes without ever altering the Base Node's sacrosanct manifest contract:
     1. **Direct Manifest Field Exposure:** Unbound manifest inputs (e.g., Slack `message`) map 1-to-1 directly into `input_contract`.
     2. **Template Rendering / SQL `params` Packing:** Placeholders (`:param` / `{{param}}`) inside a locked manifest field (e.g., MySQL `query`, HTTP `path`, Slack `message`) are auto-extracted as Tool parameters; at runtime the bridge packs them into `params` (SQL) or renders the locked string before passing into the Base Node's sacrosanct contract.
     3. **Zero-Parameter Locked Actions:** All manifest inputs locked with no placeholders → callable with `{}`.
   * **Validation Invariant:** A Tool cannot expose any parameter that neither maps directly to an unbound manifest input nor appears as a placeholder in a locked field.
   * **Agent Parameter Pinning:** At runtime, Agents let the LLM autonomously choose tools and extract/chain exposed parameter values; Designers may optionally pin sensitive parameters (e.g., `customer_id = {{ session.customer_id }}`) in `agent_tool_bindings.agent_locked_inputs` so the LLM cannot view or spoof them.
6. **Three-Surface UI Separation:**
   * **`/admin/nodes` (System Admin only):** Read-only Manifest Base Node inspector showing `Required *` vs. `Optional` contract tables, `platform_safety_caps`, and `Sync Manifests`.
   * **`/studio/tools` (Tenant Admin & Designer):** 3-tab hub (`Tools` | `Resources` | `Base Nodes & MCP`) with drawer-based Tier-1 Resource and Tier-2 Tool creation (with inline Base Node / Parent Resource pickers and live placeholder detection).
   * **`/studio/agents` (Dedicated Agent Builder — No DAG Required):** Split-screen form builder (Model + Instructions + Attached Tools/Resources with HITL/SLA + Session Memory + Live Test Chat).
   * **`/workflow-builder` (Strict Deterministic DAG Canvas):** Collapsible category dropdown palette displaying **only** Triggers, Logic/Guardrails, Runnable Tools/Resources, and Published Agents (hiding `BASE_ONLY` resources).
7. **LLM Execution Standardization (Carried Forward from Deprecated `EPIC-LLM-001`):** LLM Base Nodes (`ollama_llm`, `openai_llm`, `gemini_llm`) continue enforcing compulsory `context` input mapping and unified `output_contract` (`answer`, `usage`, `model`, `timestamp`, `finish_reason`), while `system_prompt`, `user_prompt`, and model endpoint/profile binding are now owned by Tenant Admin / Designers via `tenant_resources` + `tenant_tools` (and `llm_profiles`), never hardcoded by System Admin.

---

## 5. Phased Implementation Plan

* **Phase A — Base Nodes, Tenant Resources & Versioned Tools:** Remove `system_properties` and cloned-tool columns from `nodes`; introduce `tenant_capability_entitlements`, `tenant_resources` (live in-place credential updates; `tenant_resource_revisions` UI deferred to v2), `tenant_tools` + `tool_versions`, and tenant-scoped `categories`; migrate existing `customer_nodes.properties` and cloned `NodeDB` tools; update `/admin/nodes` (read-only) and `/studio/tools` (3-tab UI + Resource/Tool drawers).
* **Phase B — Dedicated Agent Builder & Tool Binding (`STORY-AGENT-003`):** Introduce `agent_tool_bindings`, dynamic LLM Function-Calling / ReAct tool spec assembly + Parameter-to-Manifest Runtime Bridge, and the no-graph `/studio/agents` Builder + live Test Chat.
* **Phase C — HITL Pause/Resume & Pending Actions Dashboard (`STORY-AGENT-011`):** Introduce `pending_actions`, opt-in HITL checkbox + Tenant Admin `ADMIN_REQUIRED` lock, SLA expiry worker (seconds/minutes/hours), post-decision resume/branching, and `/studio/approvals` (SLA & MTTR) view.

---

## 6. Addendum — Separation of Node Configs, Tools & Anthropic/MCP Context Resources (v1.1.0)

Per Anthropic/MCP specification, **Resources** (read-only context attached by Host/Agent) and **Tools** (model-controlled executable actions) are **not interchangeable**.

1. **Direct Alpha Rename (`tenant_resources` → `tenant_node_configs`):**
   * Tier-1 tenant configuration of Base Nodes (DB host/port/username/password, API tokens, LLM endpoints) is renamed directly to **`tenant_node_configs`** (API: **`/api/studio/node-configs`**).
   * Strictly hidden from MCP exposure and Agent context; inherited live by Tier-2 `tenant_tools`.
2. **New Separate Context Resources (`context_resources`, API: `/api/studio/resources`):**
   * Phase 1 source types: **`STATIC_DOC`** (`doc://<slug>`, inline markdown/plain/JSON text) and **`KNOWLEDGE_BASE`** (`kb://<slug>`, referencing `knowledge_bases.id`).
   * Phase 2 (deferred): `SCHEMA` snapshots and dynamic `RECORD_TEMPLATE` URI templates.
   * Read-only, zero side effects, zero HITL. Supports `is_mcp_exposed` for MCP `resources/list` and `resources/read` (`capabilities.resources`).
3. **Strict Agent Binding Separation (`agent_resource_bindings` vs `agent_tool_bindings`):**
   * `agent_resource_bindings` attaches read-only `context_resources` (`ALWAYS_ATTACH` | `ON_DEMAND`) injected into Agent context before/during execution.
   * `agent_tool_bindings` accepts executable actions only (`TENANT_TOOL` | `WORKFLOW_AS_TOOL` | `MCP_TOOL`); `TENANT_RESOURCE` / `tenant_node_configs` are **rejected** (`400`).
4. **Updated Studio UI Information Architecture (Bottom-Up Build Order, Zero Regression):**
   * **`/studio/tools` (`Tools & Configs`):** 3 ordered tabs — `1. Base Nodes` (read-only blueprints + category filter) → `2. Node Configs` (tenant settings) → `3. Tools` (concrete actions, test drawer, MCP spec modal). All lists default to **List view** with **Grid toggle**, **search bar**, and **category/type filter**.
   * **`/studio/resources` (`Resources`):** Dedicated CRUD for `STATIC_DOC` & `KNOWLEDGE_BASE` context resources (List default / Grid toggle, search, type filter).
   * **`/studio/mcp` (`MCP Server`):** Dedicated MCP exposure page separated from Base Nodes (`POST /api/mcp`), splitting **Exposed Tools (`tools/*`)** vs **Exposed Resources (`resources/*`)**.
   * **`/studio/agents/[id]` (`Agent Builder` — last):** Separate **Context Resources** and **Tools** sections, inline `+ Create New` / `+ Attach Existing`, and native slide-over drawers to edit Tools, Node Configs, and Resources in place.

---

## 7. Addendum — First-Order Workflow Approval Gate Node (`STORY-HITL-WF-001`, v1.2.0)

Adds deterministic, first-order Human-in-the-Loop (HITL) governance directly to workflow DAGs, reusing the unified `pending_actions` table and `/studio/approvals` inbox without adding hidden state to conditional arrows.

### 7.1 Execution Lifecycle States & Pause Metadata
* Workflow runs expose a clear lifecycle state: `pending` | `running` | `paused` (with `pause_reason`, `paused_node_id`, `paused_node_label`, `assigned_to`, `pending_action_id`, and `sla_deadline_at`) | `completed` | `failure` | `cancelled` | `expired`.
* Multiple sequential or branched `approval_gate` nodes are supported in a single workflow run.

### 7.2 First-Order Built-In Node: `approval_gate`
* **Location:** `backend/app/nodes/built_in/approval_gate/` (`node_type: "NODE"`, `category: "logic"`, `group: "Governance"`).
* **Compact Canvas Variant (`CustomNode.tsx`):** Smaller card with `UserCheck` icon badge, node label, active authority/rule summary, status dot, multiple input handles (`target-left`, `target-top`), and outcome source handles (`approved`, `auto_approved`, `rejected`, `hold`, `escalated`, `expired`).
* **Ordered Approval Rules (`first match wins`):**
  * Each rule specifies `{ priority, label, condition, approver_type (role|user|expression), approver_role, approver_user_id, approver_expression, action (require_approval|auto_approve), sla_seconds, escalation_role }`.
  * **Zero implicit auto-approval:** `auto_approved` triggers *only* when an explicit rule with `action == "auto_approve"` matches. Timeouts and Hold expirations **never** auto-approve — they transition strictly to `EXPIRED` (fail-safe stop / branch) or `ESCALATED` (if `escalation_role` configured).
* **Hold & Escalation:**
  * Approvers can take `APPROVED`, `REJECTED`, `HOLD`, or `ESCALATED` actions.
  * Comments are optional on `APPROVED` and **required** (`400`) on `REJECTED`, `HOLD`, and `ESCALATED`.
  * Optional `hold_timeout_seconds` transitions overdue `HOLD` items to `EXPIRED` or `ESCALATED` (never auto-approved).

### 7.3 Unified Queue & Least-Privilege Routing (`pending_actions`)
* Adds `WORKFLOW_APPROVAL` action type and statuses `HOLD`, `ESCALATED` alongside `PENDING`, `APPROVED`, `REJECTED`, `EXPIRED`.
* Adds additive columns: `assigned_approver_user_id`, `escalation_role`, `pause_reason`, `matched_rule_summary`, `hold_expires_at`, `context_snapshot`, `workflow_history`, `resume_snapshot`, `audit_trail`.
* **Authorization:** Non-admin tenant users may view and decide **only** items assigned to their user ID or role within their tenant (`customer_id`). `system_admin` and `tenant_admin` retain tenant-scoped visibility and override.
* **Approver Inbox (`/studio/approvals`):** Shows **Waiting** (`PENDING` / `HOLD` / `ESCALATED`) and **History**, matched rule context, key workflow snapshot fields, prior-step history (including earlier gates' comments), and comment-enforced action controls.

### 7.4 Design System Color Coding & Inline Connector Labels
* Semantic outcome color tokens live in `frontend/app/globals.css`:
  `--hitl-auto-approved`, `--hitl-approved`, `--hitl-rejected`, `--hitl-hold`, `--hitl-escalated`, `--hitl-expired`, `--hitl-pending`.
* Outgoing connectors from condition and `approval_gate` nodes always display their condition/outcome text inline on the edge, tinted with the matching token color.
* `RunVisualizerModal.tsx` highlights the taken path and displays pause reason, paused step, and assignee.
