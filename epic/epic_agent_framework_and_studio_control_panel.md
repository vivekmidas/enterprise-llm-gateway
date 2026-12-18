# Epic: Enterprise Agent Framework, Single-Purpose Tools, MCP Support & Unified Studio Control Panel (`EPIC-AGENT-001`)

## Document Metadata
* **Epic ID:** `EPIC-AGENT-001`
* **Title:** Enterprise Agent Framework, Single-Purpose Tools, MCP Support & Unified Studio Control Panel
* **Status:** Draft — Pending Stakeholder Sign-Off
* **Version:** 1.0.0 (Living Document)
* **Target Release:** v0.5.0 (Phase 1 MVP) → v0.6.0 (Phase 2) → v0.7.0 (Phase 3)
* **Related Epics & PRDs:**
  * [Epic: Unified Base Nodes, Tenant Resources, Versioned Tools & HITL (`EPIC-RESOURCE-001`)](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_unified_resource_tool_hitl_model.md) *(Canonical Data Model SOT for `STORY-AGENT-002`, `003`, `011`, `012`)*
  * [PRD: Workflow Execution Engine (`PRD-EXEC-001`)](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/prd_workflow_execution_engine.md)
  * [Epic: Workflow Observability, Run Control, and Multi-Version Commits](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_workflow_observability_control.md)
  * [Epic: Tenant & Owner Scoped Observability Logging](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_tenant_scoped_logging.md)
  * [Epic: Independent Custom Node Publishing](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/epic_custom_node_publishing.md) *(Path B custom plugins — disabled by default)*

---

## 1. Executive Summary & Vision

**Product Goal:** Deliver a **demonstrable, enterprise-ready AI Studio** that enables teams to visually create, configure, test, run, and profile **both deterministic workflows and autonomous agents** (as well as hybrids combining both) — with effortless extensibility to add more **Tools**, **MCP Servers**, and **Specialized Agents**.

Today, our platform excels at **deterministic workflow orchestration** with enterprise-grade multi-tenancy, strict data contracts, centralized model profiles, and execution tracing. However, two major gaps hold it back from competing head-to-head with platforms like **Dify (`dify.ai`)**:
1. **No Autonomous Reasoning:** Workflows execute fixed, pre-wired paths and cannot make independent decisions about which tools to invoke to solve a goal.
2. **Missing Unified Control Panel:** Logging in drops workflow designers straight into the blank/open canvas rather than a central workspace where they can browse, manage, run, edit, and profile all their **Agents**, **Workflows**, **Configured Tools**, and **MCP Connections**.

This Epic closes both gaps in a clean, phased manner while preserving our strongest enterprise differentiators: multi-tenant isolation, locked system boundaries, approved model profiles, and full step-by-step auditability.

---

## 2. Platform Taxonomy & Architecture Concept

### 2.1 Four-Part Platform Taxonomy
Every building block in the platform is presented under four clear, intuitive categories:

| Category | Role in Platform | Examples |
| :--- | :--- | :--- |
| **Triggers** | Entry points that start a workflow or agent run. Remain triggers — never invoked by an LLM. | Webhook Trigger, Schedule Trigger, Email Trigger, File Watcher |
| **Models / LLMs** | Approved AI models and centralized provider profiles powering reasoning and generation. | OpenAI, Gemini, Ollama, Azure OpenAI profiles |
| **Tools** *(formerly action nodes)* | Focused, single-purpose capabilities configured from reusable platform **Base Tools** (connectors) or external **MCP Servers**. Usable both as fixed workflow steps and as LLM-callable tools inside an Agent. | *Get Customer Tickets* (from CRM Base Tool), *Update Slack* (from Slack Base Tool), *Reply to Email* (from Email Base Tool), *Search Knowledge Base* |
| **Agents** *(+ Logic & Guardrails)* | Autonomous reasoning units that pair a **Model / LLM** with **Tools** and optional built-in **Session Memory** to achieve a goal, wrapped inside deterministic routing and safety guardrails. | Support Triage Agent, Research Agent, Input/Output Guardrails, Conditional Routers |

### 2.2 Base Tools → Single-Purpose Configured Tools
LLMs perform dramatically better — and more safely — when given focused, single-purpose tools instead of raw generic connectors:
1. **Base Tool (Platform-Provided):** Generic reusable connector provided by the platform or uploaded as a custom plugin (e.g., *CRM*, *Database*, *External API*, *Slack*, *Email*, *Knowledge Retrieval*).
2. **Configured Tool (Single-Purpose):** Configured by an admin or designer from a Base Tool into a named, single-purpose capability (e.g., **"Get Customer Tickets"**, **"Update Slack"**, **"Reply to Email"**) by:
   - **Locking static/sensitive settings** (endpoints, credentials, table names, Slack channels).
   - **Exposing only safe, dynamic runtime parameters** (e.g., `customer_email`, `message_text`, `query`) with plain-English descriptions.

### 2.3 Two-Way Composition: Deterministic DAGs & Autonomous Agents
Deterministic workflows and autonomous agents compose seamlessly in **both directions**:
1. **Agent Inside a Deterministic DAG (Outer DAG, Inner Loop):** The outer canvas stays a strict, cycle-free DAG handling triggers, input guardrails, and output formatting. An **Agent Node** sits as one step inside it, running a bounded autonomous reasoning loop (`Model / LLM ↔ Tools`) internally before emitting a single clean output downstream.
2. **Deterministic Workflow Used by an Agent (Workflow-as-a-Tool):** Any published multi-step deterministic workflow (e.g., *Process Refund*) can be exposed as a single-purpose **Tool** so an autonomous Agent decides *when* to invoke it while the multi-step execution remains 100% deterministic and auditable.

```mermaid
flowchart TB
    subgraph Studio ["Unified Studio Control Panel (Post-Login Hub)"]
        direction LR
        HubAgents["My Agents"]
        HubWorkflows["My Workflows"]
        HubTools["Configured Tools & MCP"]
        HubProfile["Run & Profile Analytics"]
    end

    Studio -->|"Edit / Run / Profile"| OuterDAG

    subgraph OuterDAG ["Outer Deterministic Workflow (Strict DAG — Triggers & Guardrails)"]
        direction LR
        Trigger["Trigger (Webhook / Email / Chat)"] --> InGuard["Input Guardrails"]
        InGuard --> Agent["Autonomous Agent Node (Bounded LLM Loop)"]
        Agent --> OutGuard["Output Guardrails"]
        OutGuard --> Output["Final Response / Stream"]
    end

    Agent <-->|"Built-In Session Memory"| Memory["Session Store (History Contract)"]
    Agent <-->|"Autonomously Selects & Invokes"| ToolsCatalog
    Agent <-->|"Invokes Multi-Step Procedure (Phase 3)"| SubDAG

    subgraph ToolsCatalog ["Single-Purpose Configured Tools & MCP"]
        direction TB
        T1["Get Customer Tickets (CRM Base Tool)"]
        T2["Update Slack / Reply to Email"]
        T3["External MCP Server Tools"]
    end

    subgraph SubDAG ["Workflow-as-a-Tool (Deterministic Multi-Step DAG)"]
        direction LR
        S1["Validate Policy"] --> S2["Update Record"] --> S3["Audit & Notify"]
    end
```

---

## 3. User Personas, RBAC & Post-Login Experience

### 3.1 Post-Login Navigation Change
* **Current Behavior:** Logging in sends Workflow Designers directly into the Workflow Builder canvas (`/workflow-builder`), while Tenant Admins navigate separate administrative screens.
* **Target Behavior:** Logging in lands **Workflow Designers** and **Tenant Admins** on the **Unified Studio Control Panel** (e.g., `/studio`), where all their Agents, Workflows, Tools, MCP connections, and profiling analytics live in one place. From there, every asset has one-click actions to **Run**, **Edit in Builder**, **Profile / Inspect Traces**, or **Manage Settings**. **System Admins** retain access to both global system administration and the Studio Control Panel.

### 3.2 Persona & Capabilities Matrix

| Persona | Post-Login Landing | Studio Control Panel Capabilities | Governance Boundaries |
| :--- | :--- | :--- | :--- |
| **System Admin** | System Admin Dashboard (with 1-click switch to Studio) | Full cross-tenant visibility; manages Base Tools, certifies tool eligibility, approves global external systems & MCP servers, defines immutable platform safety guardrails, manages global LLM provider presets. | Controls sacrosanct system boundaries (external hosts, security locks, immutable safety prompts). |
| **Tenant Admin** | **Studio Control Panel** (Tenant Workspace) | Sees all Tenant Agents, Workflows, Configured Tools, Base Tool entitlements, Tenant MCP Servers, Model Profiles, and aggregate Run/Profile metrics. Can create, edit, run, profile, enable/disable assets, and govern team access. | Operates within System Admin boundaries; cannot alter immutable system infrastructure or platform safety prompts. |
| **Workflow / Agent Designer** | **Studio Control Panel** (Creator Workspace) | Sees Agents, Workflows, and Tools created by them or shared within their tenant. Can create new Agents/Workflows, configure single-purpose Tools from entitled Base Tools, attach entitled Tools/MCP tools to Agents, run/test in sandbox, and profile performance/traces. | Cannot enable restricted Base Tools or bypass tenant entitlements; operates within System & Tenant Admin boundaries. |
| **End User / API Consumer** | Published API / Webhook / Chat Endpoint | Consumes running Agents and Workflows via authenticated REST APIs, webhooks, or embeddable chat sessions with optional multi-turn memory. | Strict tenant and API-key scoping; zero access to builder or internal configurations. |

---

## 4. Readiness, Impact & Effort Summary Matrix

| Capability / Story Area | Current Readiness | Impact | Effort for 80% Working Experience | Key Missing Pieces for Working MVP |
| :--- | :---: | :---: | :---: | :--- |
| **Studio Control Panel Hub (`STORY-AGENT-001`)** | **40% – 45%** | **High** | **Low–Medium** (1.5–2 wks) | Unified post-login Studio hub, asset cards (Agents / Workflows / Tools), Run / Edit / Profile entry points |
| **Base Tools → Single-Purpose Tools (`STORY-AGENT-002`)** | **65% – 70%** | **High** | **Low–Medium** (1–2 wks) | Tool catalog rebrand, single-purpose Tool builder, locked vs. dynamic param binding, LLM tool spec adapter |
| **Autonomous Agent Node & Loop (`STORY-AGENT-003`)** | **35% – 40%** | **High (Critical)** | **Medium** (2–3 wks) | LLM tool-calling support, Agent Node, Function Calling + ReAct loop, iteration/token/timeout caps |
| **Built-In Multi-Turn Session Memory (`STORY-AGENT-004`)** | **35% – 40%** | **Medium–High** | **Low** (3–5 days) | Native runtime session store wrapping existing chat history contract + Agent toggle |
| **Governed MCP Client Connector (`STORY-AGENT-005`)** | **15% – 20%** | **High (Sales & Demo)** | **Low–Medium** (~1 wk) | MCP server registry, auto-discovery of MCP tools & schemas, governed tool invocation |
| **Builder UX & Test Drawer (`STORY-AGENT-006`)** | **60% – 65%** | **High** | **Low–Medium** (1.5–2 wks) | Agent Node card details, panel-based tool picker, in-builder interactive Run/Chat test drawer |
| **Reasoning Traces & Profiling (`STORY-AGENT-007`)** | **55% – 60%** | **High** | **Low** (~1 wk) | Nested `Thought → Tool → Observation` trace steps + Agent/Workflow Profile analytics view |

> [!TIP]
> **Total Estimated Effort for Phase 1 Demonstrable Product (80% Working Experience):**
> * **~6–8 engineering weeks** (parallelizable to **~4.5–5.5 weeks** with backend + frontend running concurrently).
> * **Phase 2 (Live Streaming & Reusable Agent Presets):** **+1.5–2 weeks**.

---

## 5. Phased Stories & Detailed Functional / UX Specifications

### Phase 1: Demonstrable Agent, Tools, MCP & Studio Control Panel MVP

---

#### `STORY-AGENT-001` — Unified Studio Control Panel (Post-Login Hub)
**Goal:** Introduce a clean, responsive Studio Control Panel sitting between Login and the Workflow Builder so Designers and Tenant Admins have full command over all their Agents, Workflows, Tools, and Profiling metrics.

**Approved Implementation Decisions (Signed Off):**
* **Tools & MCP Pre-`002`/`005` Display:** Render both sub-tabs immediately; entitled **Base Tools** work live on day 1, while **Configured Single-Purpose Tools** and **MCP Servers** render contract-backed empty states with upcoming Phase 1 CTAs.
* **Agent vs. Workflow Classification:** Explicit `asset_type` (`"workflow" | "agent"`) column on `WorkflowDB` (defaults existing rows to `"workflow"`; `+ New Agent` creates `"agent"` immediately; `STORY-AGENT-003` auto-promotes graphs containing an Agent Node).
* **Tenant Admin Governance Links:** Sidebar links directly to existing `/admin/profiles`, `/admin/nodes`, `/admin/api-keys`, and `/admin/users` pages; persistent top Header provides a 1-click `Studio` ↔ `Admin` switcher.
* **Disable / Archive Semantics:** Maps to existing `is_enabled` (`Active` / `Disabled`) toggle with status filter.

**Routes & Deep-Linkable CTR Map:**
* `/studio` — Overview (Home): 4 KPI summary cards, Quick Launch row (pinned via `user_pinned_assets` + recent backfill), Recent Executions feed (24h, reverse chronological order, permission-gated Stop/Replay tooltips).
* `/studio/agents` & `/studio/workflows` — Filterable Grid/Table catalogs (`All Tenant` / `My Created`, `Active` / `Disabled`, Model Profile, Search, Import/Export), with resolved bound model/profile info shown subtly beneath the asset **Name** (omitting a separate `Model` column/badge and never falling back to raw profile UUIDs), card actions **Run** (Studio Quick Runner Drawer: wide ~`760px` desktop slide-over in JSON Payload mode with expanded input editor and sticky bottom-aligned **Run Execution** button; Chat Mode hidden for Phase 1 simplicity), **Edit** (`/workflow-builder?workflowId=:id`), **Profile** (`/studio/profile/:id`), and overflow menu (**Duplicate**, **API & Webhook Integration Details Modal**, **Export JSON**, **Enable/Disable**, **Delete Confirmation Modal**).
* `/studio/tools` — Two sub-tabs (`?subtab=configured|base-mcp`) showing Configured Single-Purpose Tools (contract-ready empty state pre-`002`), Platform-Entitled Base Tools with **List (default) / Grid** view toggle, usage counts & contract drawer, and MCP Servers (contract-ready empty state pre-`005`).
* `/studio/runs` — Unified filterable Runs & Profiling table sorted strictly in **reverse chronological order** with **Ran At** timestamp column, Run/Trace ID rendered beneath the **Asset** name with a 1-click copy-to-clipboard icon, live `refetchInterval` polling, **Stop** / **Replay** (disabled with explanatory tooltip when a non-admin user lacks ownership permission to replay/stop another user's run), and `RunVisualizerModal` trace inspection.
* `/studio/profile/[workflowId]` — Asset Profiling View with Total Runs, Success Rate %, Avg & P95 Latency, Token totals, per-node/tool utilization breakdown, and reverse-chronological run history with permission-aware Stop/Replay tooltips.
* `/workflow-builder` — Deep-link support for `?workflowId=:id` and `?mode=new&type=agent|workflow`, plus `← Studio` back navigation.

**Backend API & Data Requirements:**
* Schema: Additive `WorkflowDB.asset_type`, `WorkflowDB.tags`, `WorkflowDB.created_at`; new `UserPinnedAssetDB` (`user_pinned_assets`); RBAC module `studio_hub` (`studio:hub:view`, `studio:hub:execute`, `studio:hub:manage`) + `/studio/**` route permissions.
* Post-login `default_route`: `/studio` for `workflow_designer` and `tenant_admin`; `/admin` for `system_admin` (with 1-click switch to `/studio` and Tenant Scope selector).
* Dedicated projected Studio router (`/api/studio/overview`, `/api/studio/assets`, `/api/studio/assets/{workflow_id}/profile`, `/api/studio/tools`, `/api/studio/runs`, `/api/studio/search`, `/api/studio/pins`, `/api/studio/pins/{workflow_id}`) + `POST /workflows/{workflow_id}/duplicate`.
* Observability fixes: UUID string `customer_id`, `tenant_admin` scoping, and batched Redis `MGET` in `TraceStore.get_traces_in_range`.

**UI Layout & Navigation (Responsive: Desktop Sidebar / Tablet Collapsible Rail / Mobile Bottom Nav):**
1. **Top Header Bar:**
   * Workspace / Tenant indicator (interactive Tenant Selector for `system_admin`), Global Search bar (`⌘K` searching Agents, Workflows, Tools by name/description/tag), and Primary CTA dropdown (`+ Create`: **New Agent**, **New Workflow**, **Configure New Tool**, **Connect MCP Server** [Admin]).
2. **Primary Navigation Tabs:**
   * **Overview (Home):**
     * 4 KPI Summary Cards: *Active Agents*, *Active Workflows*, *Configured Tools & MCPs*, *24h Runs & Success Rate*.
     * *Quick Launch* row (Recent / Pinned Agents & Workflows with 1-click **Run**, **Edit**, **Profile**, and Pin toggle).
     * *Recent Executions* feed with status badges (`Completed`, `Failed`, `Running`), latency, and 1-click trace inspection (`RunVisualizerModal`), Stop, and Replay.
   * **Agents:**
     * Filterable grid/table of Agent assets (filter by *My Created*, *All Tenant*, *Status: Active / Disabled*, *Model Profile*).
     * Each **Agent Card / Table Row** displays identical metadata and controls across both Grid and Table/List views:
       * **Name** (with asset-type icon badge — `Bot` for Agents, `Workflow` for Workflows, `Wrench` fallback for Tools — `v{version}` placed inline next to Name in Table/List view, resolved bound Model/Profile and `Missing node` indicator shown subtly beneath Name without a separate `Model` column, and Description stacked beneath Name with `No description provided.` fallback when empty, omitting a separate `Description` column).
       * **Status & Pin** (Quick Launch Pin star toggle + interactive Active/Disabled `role="switch"` toggle).
       * **Tools** (interactive `{N} Tool(s)` pill with `Wrench` icon that expands attached tool slugs on click).
       * **Last Run** (combined status + 24h average latency badge matching Card view, e.g. `completed · 140ms`, `failed · 236ms`, `running`, or `No recent runs`).
       * **Actions** — 3 primary action buttons + overflow menu:
         * **Run** → Opens the wide (~`760px` desktop) **Studio Quick Runner Drawer** in JSON Payload mode with a spacious input payload editor and sticky bottom-aligned **Run Execution** button (*Chat Mode* hidden to keep the runner simple until multi-turn Agent chat is introduced).
         * **Edit** → Opens the Agent directly in the Visual Workflow Builder (`/workflow-builder?workflowId=:id`).
         * **Profile** → Opens the **Asset Profiling View** (`/studio/profile/:id`).
         * Overflow menu (`...`): *Duplicate / Clone*, *API & Webhook Integration Details*, *Export JSON*, *Disable / Enable*, *Delete*.
   * **Workflows:**
     * Same full Grid-and-Table parity management experience for deterministic workflows (`Workflow` asset-type icon badge, `v{version}` next to **Name**, resolved bound model info and **Description** with `No description provided.` fallback stacked under **Name** without separate `Model` or `Description` columns, Pin star + interactive **Status** switch, expandable **Tools** popover pill, combined **Last Run & 24h Latency** badge, and **Run** / **Edit** / **Profile** / `...` overflow menu).
   * **Tools & MCP Catalog:**
     * Two clear sub-tabs:
       * **Configured Single-Purpose Tools:** Lists all named, single-purpose tools created by the team (e.g., *Get Customer Tickets*, *Update Slack*, *Reply to Email*) showing Parent Base Tool, Description, Exposed Dynamic Inputs count, Used By (*N* Agents/Workflows), and actions (**Test Tool**, **Edit Config**, **Clone**, **Disable**).
       * **Base Tools & MCP Servers:** Lists platform-entitled Base Tools in a **List (default) or Grid** view toggle (with `+ Create Single-Purpose Tool` CTA and contract viewer on each) and connected **MCP Servers** (showing connection health, discovered tool count, and enabled/disabled status).
   * **Runs & Profiling:**
     * Unified execution log and profiling dashboard sorted in **reverse chronological order**, filterable by Asset (Agent vs. Workflow), Status, Date Range, and User. Displays Run/Trace ID beneath the **Asset** name with a 1-click copy-to-clipboard button, **Ran At** timestamp, and permission-aware **Stop** / **Replay** buttons (disabled with tooltip `"Not allowed to replay another user's workflow"` when a non-admin views another user's execution) — clicking Inspect opens the full step-by-step execution & reasoning timeline.
3. **Tenant Admin Quick Access:**
   * Tenant Admins see an inline **Workspace Governance** section in the sidebar linking directly to *Model Profiles*, *Tool Entitlements*, *API Keys*, and *Team Users* without losing Studio context.

---

#### `STORY-AGENT-002` — Base Tools → Single-Purpose Configured Tools, Category Alignment & Anthropic MCP Exposure

> [!IMPORTANT]
> **Architecture Alignment (`EPIC-RESOURCE-001`):** The cloned-`NodeDB` storage mechanism below (`is_configured_tool = True` on `nodes`, `NodesRegistry._load_cloned_nodes_from_db`) is **superseded** by [`EPIC-RESOURCE-001`](./epic_unified_resource_tool_hitl_model.md): `nodes` stores Base Node blueprints only (zero `system_properties`), Tenant Admins create Tier-1 `tenant_resources`, and Configured Tools live in `tenant_tools` + immutable `tool_versions` with live parent inheritance. The `/studio/tools` UX, functional `CategoryDB` alignment, and Anthropic MCP exposure (`POST /api/mcp`) remain active.

**Goal:** Reframe action/capability nodes as **Base Tools** and allow Workflow Designers, Tenant Admins, and System Admins to create reusable, single-purpose **Configured Tools** inside `/studio/tools` by repurposing the platform's cloned-node architecture (`NodesRegistry.register_cloned_node`) — ensuring every Node and Tool attaches to a valid `CategoryDB` category, reusing `/workflow-builder` as-is, and optionally exposing tools via Anthropic's Model Context Protocol (MCP).

**Approved Implementation Decisions (Signed Off — Zero UI/CTR Drift):**
* **Single Management Hub (`/studio/tools` Only — No Extra Routes or Canvas CTAs):**
  * **No** `Create Tool` button on `PropertiesPanel.tsx` and **no** changes to `/studio/workflows` or new `/studio/tools/new` sub-routes.
  * All Tool creation and editing happens strictly inside `/studio/tools` via a clean slide-over drawer triggered by the existing **`+ Create Tool`** button on Base Tools (`/studio/tools?subtab=base-mcp`), the **`+ Create Tool`** / **`Edit`** actions on `/studio/tools?subtab=configured`, and `StudioTopBar` **`+ Create → Configure New Tool`** (`/studio/tools?subtab=configured&action=create`).
  * **100% Workflow Builder Reuse (`/workflow-builder`):** Once saved with a `CategoryDB` category, Configured Tools automatically appear in `AgentSidebar.tsx` under their category (badged `TOOL`). Dragging a Tool onto the canvas reuses the existing `PropertiesPanel.tsx` and builder execution/testing with zero duplicate UI.
* **100% `CategoryDB` Attachment Across All Nodes & Tools:**
  * Seed missing canonical `CategoryDB` rows (`fence` = *Safety Guardrails*, `cloud` = *External APIs & Cloud*, `tools` = *Tools & Integrations*) with icons and colors, backfill orphaned `NodeDB.category` rows (`fence`, `cloud`, `tools`, `test`, legacy `"1".."6"`), and require a valid `CategoryDB` category on every Node and Configured Tool.
* **System-Wide (`system_admin`) & Tenant-Scoped Tools:**
  * `workflow_designer` and `tenant_admin` create Tenant-Scoped Tools (`NodeDB.customer_id = <tenant_id>`, tenant-shared by default; edit/delete restricted to Creator, Tenant Admin, or System Admin).
  * `system_admin` can create either Tenant-Scoped Tools (when a tenant is selected) or **System-Wide Global Tools** (`NodeDB.customer_id = NULL`), which are authorized per tenant via `/admin` → Customers → `Manage Nodes` (`customer_nodes`), consistent with `epic_customer_nodes.md`.
* **Property & Secret Governance (`user_properties` vs. `input_contract`):**
  * **Workflow Designers:** Inherit tenant-configured secret `user_properties` (`password`, `api_key`, `token`, `secret`) masked (`••••••••`) from the parent Base Node; edit non-secret `user_properties`, select `CategoryDB`, set LLM Purpose, and bind `input_contract` fields as **Locked (Fixed)** or **Dynamic (Exposed)**.
  * **Tenant Admins & System Admins:** Can edit all `user_properties` including credentials/secrets.
* **Explicit `Expose to MCP` Button (Anthropic Standard):**
  * Each Configured Tool row/card in `/studio/tools?subtab=configured` includes an explicit **`Expose to MCP`** button (`is_mcp_exposed`, off by default; gated to Tenant Admin & System Admin) plus an **`MCP JSON`** viewer/copy modal showing the canonical Anthropic MCP `Tool` descriptor (`{ name, description, inputSchema }`) and Gateway MCP endpoint (`/api/mcp`).
  * Backend serves Anthropic-compliant MCP JSON-RPC 2.0 on `POST /api/mcp` (`initialize`, `tools/list`, `tools/call`) authenticated by Tenant Bearer API Key (`gw_live_...`), returning only tools that are both tenant-enabled and `is_mcp_exposed = True`.
* **Popout Test Drawer with Status, Formatted JSON & Copy:**
  * Clicking **`Test`** opens a popout slide-over drawer with pre-seeded formatted JSON input (+ **Format** & **Copy JSON** buttons), execution status badge (`Completed` / `Failed`) + latency (`ms`), and pretty-formatted JSON output with a 1-click **Copy JSON** button. Honors parent Base Node `allow_node_testing` for `workflow_designer` (always allowed for `tenant_admin` / `system_admin`).

**Backend API, Schema & Runtime Requirements:**
1. **Additive `NodeDB` Columns & `CategoryDB` Integrity:**
   * Additive columns on `NodeDB`: `is_configured_tool` (`Boolean`, default `False`, indexed), `parent_node_name` (`String(255)`, nullable, indexed), `tool_slug` (`String(255)`, nullable), `locked_inputs` (`JSON`, nullable), `is_mcp_exposed` (`Boolean`, default `False`, indexed), `created_by` (`String(36)`, nullable, indexed), `created_at` (`String(100)`), `updated_at` (`String(100)`).
   * Clean LLM/MCP slug `tool_slug` (`get_customer_tickets`) paired with deterministically namespaced `NodeDB.name` (`tool_{short_tenant}_{tool_slug}` or `tool_global_{tool_slug}`).
   * Startup hydration via unparked `NodesRegistry._load_cloned_nodes_from_db()` strictly for `is_configured_tool == True` rows (`manifest.json` stays immutable SOT for Base Nodes).
2. **Configured Tools & Anthropic MCP Endpoints:**
   * `POST /api/studio/tools/configured` — Create Configured Tool (`extra="forbid"` DTO).
   * `GET /api/studio/tools/configured/{tool_id}` — Get full tool config, parameter bindings, masked secrets, and Anthropic MCP + LLM function-calling specs.
   * `PUT /api/studio/tools/configured/{tool_id}` — Update Tool config, category, bindings, or `is_enabled`.
   * `PATCH /api/studio/tools/configured/{tool_id}/mcp` — Toggle `is_mcp_exposed` (Tenant Admin / System Admin).
   * `POST /api/studio/tools/configured/{tool_id}/clone` — Duplicate an existing Configured Tool.
   * `POST /api/studio/tools/configured/test` — Execute isolated Tool test merging properties + `locked_inputs` + dynamic JSON input.
   * `DELETE /api/studio/tools/configured/{tool_id}` — Delete Tool, evict from `NodesRegistry`, and audit workflow runnability.
   * `POST /api/mcp` — Anthropic MCP JSON-RPC 2.0 server endpoint (`initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`) scoped strictly to caller's tenant entitlements and `is_mcp_exposed == True`.
3. **Runtime Lock Overlay & Parent Entitlement Cascade:**
   * `BaseNode.run()` force-overlays `locked_inputs` onto `resolved_data` (`resolved_data = {**resolved_data, **locked_inputs}`) before `execute()` so neither LLM calls nor workflow mappings can tamper with locked values.
   * Disabling either the Configured Tool or its `parent_node_name` Base Node in `customer_nodes` immediately hides the Tool and blocks execution (`403` / runtime halt).

---

#### `STORY-AGENT-003` — Autonomous Agent Node & LLM Tool-Calling Runtime
**Goal:** Introduce an **Agent Node** that runs a bounded, autonomous reasoning loop inside deterministic workflows.

**Functional & UX Requirements:**
1. **Autonomous Decision-Making (No Hardcoded Tool Sequence):**
   * The designer attaches a set of single-purpose Tools (internal and/or MCP) to the Agent Node and provides a clear **Goal / Instructions** prompt.
   * At runtime, the **LLM autonomously decides** which tool(s) to invoke, in what order, and how many times until the goal is achieved.
   * Designers may write optional **soft sequencing/policy guidance** in the Agent's instructions (e.g., *"Always check open customer tickets before replying; notify Slack only for P1 incidents"*).
2. **Dual Reasoning Strategies:**
   * **Function Calling (Default for Capable Models):** Uses native structured tool-calling across supported providers (OpenAI, Gemini, tool-capable Ollama/Azure models).
   * **ReAct Fallback:** Uses structured prompt-driven `Thought → Action → Observation` parsing for local or open models without reliable native tool calling.
3. **Bounded Loop & Safety Ceilings:**
   * Configurable per Agent Node (capped by Tenant/System maximums): **Max Iterations** (default 5, max configurable), **Max Tool Calls**, **Execution Timeout**, and **Max Token Budget**.
   * Graceful **Tool Error Recovery**: If a tool fails validation or returns an error, the error observation is fed back to the LLM so it can self-correct parameters, try an alternate tool, or return a clear failure explanation rather than crashing silently.
4. **Layered Governance Alignment:**
   * Builds on the existing 3-tier governance model: **System Admins** define immutable base safety boundaries and allowed external systems; **Tenant Admins / Workflow Designers** select approved Model Profiles, attach entitled Tools, and configure Agent instructions within those boundaries.
5. **Universal Execution Contract (`PRD-EXEC-001 / FE-9`):**
   * To the outer deterministic DAG, the Agent Node behaves like any standard node: receives mapped upstream input (`query` / `context`, optional `session_id`) and outputs a clean structured final payload (`answer`, `usage`, `model`, `tools_used`, `iterations_count`, `finish_reason`) compatible with downstream guardrails and universal API responses.

---

#### `STORY-AGENT-004` — Built-In Multi-Turn Session Tracking & Conversation Memory
**Goal:** Provide native multi-turn conversational memory built directly on our chat models' existing history contract, without requiring extra control nodes on the canvas.

**Functional & UX Requirements:**
1. **Simple Agent Toggle:** Agent Node configuration includes a **Session Memory** toggle (`Off` / `On`), configurable **Window Size** (e.g., last *N* turns, default 10), and **Session TTL** (e.g., 24 hours).
2. **Automatic History Hydration:** When a request includes a `session_id` (or `conversation_id`), the runtime automatically fetches prior turns for that `(tenant, user, session_id)`, injects them into the chat model's existing `history` contract, and appends the new user/assistant turn upon completion.
3. **Stateless Compatibility:** When `session_id` is omitted, the Agent runs purely stateless (single-turn API/webhook execution). Callers may still explicitly pass manual `history` if desired.
4. **Strict Isolation:** Session records are strictly partitioned by tenant and user; cross-tenant session access is impossible.

---

#### `STORY-AGENT-005` — Governed MCP (Model Context Protocol) Client Tool Connector
**Goal:** Enable organizations to connect external **MCP Servers** as governed tool sources so Agents can auto-discover and invoke external ecosystem tools in Phase 1.

**Functional & UX Requirements:**
1. **MCP Server Registration & Governance:**
   * System Admins (and Tenant Admins, within approved external system boundaries) register an MCP Server via Studio (`Tools & MCP → Connect MCP Server`) specifying Name, Server Endpoint (HTTP/SSE), Authentication settings (API Key / Bearer / OAuth), and Timeout.
   * **Test & Discover Tools** button connects to the MCP Server, retrieves its exposed tool list (names, descriptions, JSON parameter schemas), and displays them for review.
2. **Per-Tool Enablement & Tenant Scoping:** Admins can selectively enable or disable individual tools discovered from an MCP Server for their tenant (least-privilege allowlisting).
3. **Seamless Agent Integration:** Enabled MCP tools appear alongside internal Single-Purpose Tools in the Agent Node's Tool Picker. Every MCP tool call is logged with inputs, outputs, latency, and errors in the standard execution trace.

---

#### `STORY-AGENT-006` — Visual Workflow Builder Enhancements & In-Builder Agent Test Runner
**Goal:** Enhance the existing Dify-style visual canvas and properties panel to make building, wiring, and testing Agents effortless.

**UI / UX Specifications:**
1. **Enhanced Agent Node Card on Canvas:**
   * Distinct visual header/accent for Agent Nodes displaying: Agent Name, Bound Model pill (e.g., *GPT-4o* / *Gemini*), Reasoning Strategy badge (*Function Calling* / *ReAct*), Memory indicator icon, and Attached Tool count badge (e.g., *3 Tools*).
2. **Agent Properties Panel (Dify-Style Clean Panel):**
   * **Model Section:** Dropdown of tenant-approved Model Profiles.
   * **Instructions & Goal Section:** Rich multiline editor with `{}` upstream variable picker (`{{ nodes.<id>.output.<field> }}`, `{{ state.<field> }}`) and read-only indicator showing inherited System Safety Guardrails are active.
   * **Attached Tools Section:** Searchable **Tool Picker** listing all entitled Single-Purpose Tools + enabled MCP Tools. Designers can toggle tools on/off, view each tool's exposed inputs, or override/lock a parameter specifically for this Agent instance.
   * **Memory & Limits Section:** Session Memory toggle + window size; Max Iterations, Timeout, Strategy selector.
3. **In-Builder Interactive Test Drawer:**
   * Slide-over drawer triggered by clicking **Test / Run** inside the builder or **Run** from the Studio Control Panel.
   * Supports both **Chat Mode** (interactive multi-turn messaging with auto-generated `session_id` and *Reset Session* button) and **JSON Payload Mode** (for API/webhook testing).
   * Displays expandable **Reasoning Trace Accordion** above each answer showing each step: `Thought → Called Tool (inputs) → Tool Result → Final Answer`, with per-step latency and token badges.

---

#### `STORY-AGENT-007` — Agent Reasoning Observability & Asset Profiling View
**Goal:** Extend execution traces to capture every autonomous reasoning iteration and surface actionable profiling insights in the Studio Control Panel.

**Functional & UX Requirements:**
1. **Nested Agent Reasoning Trace:** Every Agent Node execution record stores an ordered list of internal iterations (`iteration_index`, `thought`, `tool_name`, `tool_source` [Internal / MCP], `tool_input`, `tool_output`, `status`, `latency_ms`, `tokens`).
2. **Studio Asset Profile View (`/studio/profile` or modal/tab per Agent/Workflow):**
   * **Summary Metrics:** Total Runs, Success Rate %, Avg & P95 Latency, Total & Avg Tokens per Run, Avg Reasoning Iterations per Run.
   * **Tool Utilization Breakdown:** Bar/table breakdown showing which Tools were called most frequently, per-tool avg latency, and per-tool failure rate.
   * **Run History & Step Replay:** Clickable list of recent runs opening the full visual trace timeline (with existing Stop and Replay controls preserved).

---

### Phase 2: Real-Time Streaming & Interactive Polish

* **`STORY-AGENT-008` — Real-Time Event Streaming:** Add streaming execution delivery emitting live events (`agent_thought`, `tool_call_started`, `tool_call_completed`, `answer_token`, `run_completed`, `error`) consumed by external clients and the Studio Chat Runner.
* **`STORY-AGENT-009` — Reusable Specialized Agent Presets & Publishable Chat Widget:** Allow saving configured Agents as reusable templates in the Studio catalog and generating shareable/embeddable chat interfaces for end users.

### Phase 3: Composable Enterprise Ecosystem & HITL

* **`STORY-AGENT-010` — Workflow-as-a-Tool, Portable Tool JSON Import/Export & Multi-Agent Delegation:** Allow publishing any deterministic workflow or specialized Agent as a single-purpose Tool callable by another orchestrator Agent, plus portable JSON copy/import/export across single-node and multi-step workflow tools.
* **`STORY-AGENT-011` — Human-in-the-Loop (HITL) Approvals & OpenAPI Tool Importer:** Add tool risk classification (*Read-Only* vs. *Mutating/Sensitive*) with pause-and-approve workflows before executing sensitive actions, plus no-code OpenAPI/Swagger tool imports and per-tenant cost budgets.
* **`STORY-AGENT-012` — Node & Configured Tool Edit Version History & Rollback:** Record immutable version snapshots (`v1, v2, ...`) on every node/tool edit with diff inspection and 1-click rollback.

---

## 6. Demonstrable Product Showcase (End-to-End Live Demo Acceptance Script)

Upon completing Phase 1, the product must cleanly pass the following 10-minute live demo flow:

1. **Unified Studio Landing:** User logs in → lands on the **Studio Control Panel** (not a raw canvas) showing existing Workflows, Agents, Tools, and recent run health.
2. **Deterministic Workflow Run:** Click **Run** on an existing deterministic workflow from Studio → verify predictable step-by-step execution and output.
3. **Configure Single-Purpose Tool & Connect MCP:**
   * Open **Tools & MCP** → pick a Base Tool (e.g., CRM or Database) → configure and save a focused single-purpose Tool (e.g., *Get Customer Tickets*) with locked connection settings and 1 exposed dynamic input (`customer_email`) → click **Test Tool** to verify.
   * View/enable an external **MCP Server** tool in the same catalog.
4. **Create & Run Autonomous Agent:** Click `+ New Agent` → opens canvas with `Trigger → Agent Node` → select approved Model Profile → attach *Get Customer Tickets*, *Search Knowledge Base*, and an MCP tool → toggle **Session Memory ON** → write a natural-language goal → open the **Test Drawer** and ask a multi-part question + a follow-up question.
5. **Observe Autonomous Decisions & Profile:**
   * Watch the Agent independently select and chain tools to answer, remembering context on the follow-up turn.
   * Return to Studio → click **Profile** on the Agent → inspect latency, token metrics, tool usage breakdown, and full `Thought → Tool Call → Observation` trace.
   * Disable one tool for the tenant → re-run → confirm enterprise governance immediately blocks access.

---

## 7. Alignment & Drift Check with Existing Epics

| Existing Epic / PRD | Alignment Notes & Adjustments Needed |
| :--- | :--- |
| **`PRD-EXEC-001` (`FE-9` Isolated I/O & Universal Response)** | Fully preserved. Agent Node participates in `FE-9` isolated per-node I/O and replaces `final_response` cleanly; full reasoning steps stay in execution trace storage rather than bloating synchronous API responses. |
| **`EPIC-LLM-001` (Standardized LLM Nodes)** | Preserved for deterministic LLM nodes. **Alignment item to finalize before `STORY-AGENT-003` implementation:** Confirm exact role-permission boundaries for Agent Node prompts and model profile overrides between System Admin, Tenant Admin, and Workflow Designer (extending the existing 3-tier lock model). |
| **`EPIC-CUSTOMER-NODES` & `EPIC-NODE-SOT-001` (Tenant Entitlements & Manifest SOT)** | Directly reused and harmonized. Base Nodes remain strictly governed by `manifest.json` SOT, while `STORY-AGENT-002` unparks `NodesRegistry._load_cloned_nodes_from_db()` specifically for tenant-scoped **Configured Tools** (`is_configured_tool = True`), inheriting parent Base Tool tenant entitlements and credentials. |
| **`EPIC-OBS-001` & Tenant-Scoped Logging** | Extended additively with nested agent reasoning steps; existing Stop, Replay, and tenant log partitioning remain intact. |

---

## 8. Epic Acceptance Criteria (Phase 1 Sign-Off)

1. Logging in as a Workflow Designer or Tenant Admin lands on the responsive **Studio Control Panel**, displaying Agents, Workflows, Configured Tools, MCP Servers, and Run/Profile analytics with RBAC enforcement.
2. From the Studio Control Panel, users can **Run**, **Edit**, and **Profile** any authorized Agent or Workflow in one click.
3. Designers can create, test, and save reusable single-purpose **Tools** from entitled **Base Tools** with locked static parameters and exposed dynamic parameters, usable in both deterministic workflows and Agents.
4. System/Tenant Admins can register an approved **MCP Server**, auto-discover its tools, toggle per-tool enablement, and attach those tools to an Agent Node.
5. An **Agent Node** inside a deterministic workflow autonomously selects and invokes attached internal and MCP tools using Function Calling or ReAct within configured iteration/timeout/token caps, and supports multi-turn conversations via built-in session tracking.
6. Every autonomous reasoning step (`Thought → Tool Call → Observation`) is recorded in tenant-scoped observability logs and surfaced in the Studio **Profile** view.
7. Disabling a Base Tool, Single-Purpose Tool, or MCP tool for a tenant immediately prevents Agents from discovering or executing it.
