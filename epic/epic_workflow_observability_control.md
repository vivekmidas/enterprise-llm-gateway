# Epic: Workflow Observability, Run Control, and Multi-Version Commits (`EPIC-OBS-001`)

**Epic ID:** `EPIC-OBS-001`  
**Status:** Draft / Active  
**Product Requirements Document (PRD - Part 1):** [prd_workflow_observability.md](file:///Users/vivekjain/projects/enterprise-llm-gateway/epic/prd_workflow_observability.md)

---

## 1. Requirements

### 1.1 Business Objective
Provide enterprise administrators and workflow designers with complete visibility, operational control, and safe deployment lifecycles for their LLM orchestration workflows. This minimizes downtime, simplifies debugging, and prevents unverified changes from impacting production systems.

### 1.2 User Personas
-   **System Admin (Platform Operator)**: Manages global gateway infrastructure, customer tenant boundaries, global node catalogs, and cross-tenant execution logs.
-   **Tenant Admin (Company Administrator)**: Directs company-specific workflows, user accesses, local node overrides, and reviews auditing metrics/traces within their tenant.
-   **Workflow Designer (Workflow Author)**: Constructs and tests LLM pipelines, resolves validation errors, monitors draft node executions, and deploys workflows to production.
-   **DevOps Engineer**: Manages the deployment and monitoring of the gateway infrastructure.

---

## Part 1: Full Observability of Running Workflows in a Production Environment

This part covers the logging, tracking, visual representation, and operational controls (stopping and restarting) of active workflow executions.

### 2.1 Use Cases by Persona

#### UC-1.1: Live Run Progress Monitoring (Real-time Node Status)
*   **Persona**: Workflow Designer, Tenant Admin, System Admin
*   **Description**: Watch a workflow execution run in real-time on a graphical layout.
*   **Flow**:
    1. User opens a running execution trace log in the UI dashboard.
    2. The UI renders the ReactFlow canvas for that workflow.
    3. As the backend executes the graph, the nodes transition visual states dynamically:
        *   `Start Node`: Green border + check icon (Success).
        *   `PII Guard`: Pulsing blue border + spinner icon (Running).
        *   `LLM Node`: Gray border (Pending).
    4. Upon completion of each node, the state resolves to Success (green) or Failure (red).

#### UC-1.2: Node-level Payload Auditing
*   **Persona**: Workflow Designer, Tenant Admin
*   **Description**: Inspect exact input parameters, output parameters, and latency per node.
*   **Flow**:
    1. User clicks on the `PII Guard` node in a completed run graph.
    2. A drawer panel slides open from the right.
    3. The panel displays:
        *   **Inputs**: The raw text or JSON object passed into the node.
        *   **Outputs**: The sanitized, redacted text returned by the node.
        *   **Properties**: The configuration properties (e.g., confidence threshold) used during execution.
        *   **Timing**: Latency (`182ms`) and timestamp.

#### UC-1.3: Active Task Interruption (Stop Execution)
*   **Persona**: Tenant Admin, System Admin
*   **Description**: Cancel a workflow execution that is stuck in an infinite loop or taking too long.
*   **Flow**:
    1. User views the live runs list and spots a trace with status `Running` that has exceeded its timeout.
    2. User clicks the **Stop** button next to the run.
    3. The backend identifies the active asyncio task running the LangGraph loop and sends a cancel signal.
    4. The executor catches the interruption, stops downstream nodes, updates the trace status in Redis to `Stopped`, and terminates.

#### UC-1.4: Failed Task Replay (Restart Run)
*   **Persona**: Workflow Designer, Tenant Admin
*   **Description**: Re-trigger a failed execution with the exact same input to test if a database or connection issue is fixed.
*   **Flow**:
    1. User views a run in the dashboard with status `Failed`.
    2. User clicks **Restart**.
    3. The backend retrieves the original input payload and context from the Redis trace log.
    4. The backend spawns a new execution run with its own `trace_id`, linking it to the parent run for auditing history.

#### UC-1.5: Tenant-isolated Trace View
*   **Persona**: Tenant Admin
*   **Description**: Review execution logs restricted exclusively to workflows of their own organization.
*   **Flow**:
    1. Tenant Admin (Company A) opens the dashboard.
    2. The API retrieves and restricts all runs where `customer_id` matches the admin's organization ID. Traces of other tenants are completely hidden.

#### UC-1.6: Fleet-wide Observability
*   **Persona**: System Admin, DevOps Engineer
*   **Description**: View runs and latency profiles globally across all tenants.
*   **Flow**:
    1. System Admin opens the dashboard.
    2. The UI renders a customer selector dropdown.
    3. System Admin filters logs by specific customer names or views them globally.

---

### 2.2 User Journeys

#### Admin Diagnostic and Recovery Journey
```
[Admin spots Failed Run in logs]
               │
               ▼
[Clicks Run ID to open Graph Visualizer]
               │
               ▼
[Clicks Failed Red Node -> Reads SQL Timeout error in Drawer]
               │
               ▼
[Fixes MySQL connection configuration]
               │
               ▼
[Clicks "Restart" -> Monitor new running execution turn Green]
```

---

### 2.3 Visual Designs & Wireframes

#### Observability Runs Dashboard:
```
+---------------------------------------------------------------------------------------------------+
| RUN HISTORY                                                      [Filter: Running  |▼] [Filter Customer |▼] |
+---------------------------------------------------------------------------------------------------+
| Run ID      | Status     | Workflow       | Customer    | User ID  | Latency  | Actions               |
|-------------|------------|----------------|-------------|----------|----------|-----------------------|
| tr_91b2c3d4 | [Running]  | Email Router   | ACME Corp   | user123  | 820ms    | [Stop] [Logs] [Graph] |
| tr_02a8b9c1 | [Failed]   | PII Anonymizer | Initech     | user999  | 1450ms   | [Restart] [Logs] [Graph]|
| tr_7f3a9e1b | [Completed]| Lead Scraper   | ACME Corp   | user123  | 2100ms   | [Logs] [Graph]        |
+---------------------------------------------------------------------------------------------------+
```

#### Run Visualizer Canvas Modal:
```
+---------------------------------------------------------------------------------------------------+
| Run: tr_91b2c3d4   Status: RUNNING                            [Stop Execution] [Close]            |
+---------------------------------------------------------------------------------------------------+
|                                                                                                   |
|   +---------------+            +------------------+            +-----------------+                |
|   |  Start Node   |===========>|   Presidio NER   |===========>|    Main LLM     |                |
|   |   (Success)   |            |    (Running)     |            |    (Pending)    |                |
|   +---------------+            +------------------+            +-----------------+                |
|                                                                                                   |
+---------------------------------------------------------------------------------------------------+
```

---

### 2.4 Phased Implementation Plan (Part 1)

*   **Phase 1: In-Memory Task Registry & Stop/Cancel APIs (Ease: Medium | Changes: Moderate)**
    *   Implement task registry dict `active_tasks` mapping `trace_id` to `asyncio.Task` inside the backend.
    *   Expose `/api/observability/traces/{trace_id}/stop` endpoint.
    *   Handle `asyncio.CancelledError` in `executor.py` to write `Stopped` status in Redis.
*   **Phase 2: Redis State Tracking Hooks & Restart API (Ease: Hard | Changes: Moderate)**
    *   Update node run wrappers to write step-by-step trace updates into Redis.
    *   Expose `/api/observability/traces/{trace_id}/restart` endpoint.
*   **Phase 3: Observability Dashboard & Canvas Overlay UI (Ease: Hard | Changes: High)**
    *   Build Next.js runs dashboard table.
    *   Build `RunVisualizerModal` overlay leveraging ReactFlow to render dynamic node state.

---
---

## Part 2: Creating, Editing, and Publishing Workflows (Two-Level Commit)

This part covers multi-versioning, user-specific draft isolation, domain-isolated testing, and concurrent conflict resolution.

### 3.1 Use Cases by Persona

#### UC-2.1: Save Canvas Draft
*   **Persona**: Workflow Designer
*   **Description**: Modify node layouts on the canvas and save them as a private draft.
*   **Flow**:
    1. Designer adds a new database node to the workflow.
    2. Designer clicks "Save Draft".
    3. The application writes the nodes/edges definitions to `workflow_versions` with `status = "draft"` and `user_id = current_user.id`.
    4. The production pipeline is unaffected.

#### UC-2.2: Parallel Draft Workspaces
*   **Persona**: Workflow Designers (User A and User B)
*   **Description**: Edit the same workflow simultaneously without overwriting work.
*   **Flow**:
    1. User A opens the canvas and makes changes. Saves draft (v3-draft-UserA).
    2. User B opens the canvas and makes changes. Saves draft (v3-draft-UserB).
    3. Both developers maintain separate drafts in the `workflow_versions` table.

#### UC-2.3: Subdomain-isolated Sandbox Testing
*   **Persona**: Workflow Designer
*   **Description**: Test a draft layout with live requests without altering production traffic.
*   **Flow**:
    1. Designer configures an external webhook to call `dev.gateway.com/webhooks/incoming/lead-enrichment`.
    2. The router reads the hostname `dev.gateway.com` and resolves the designer's latest draft version.
    3. Sandbox execution logs are written with tag `mode="test"`.
    4. Live traffic hitting `gateway.com` continues executing the production version definition uninterrupted.

#### UC-2.4: Publish Draft Promotion
*   **Persona**: Workflow Designer
*   **Description**: Deploy the tested draft configuration to live production triggers.
*   **Flow**:
    1. Designer clicks "Publish".
    2. The backend validates parent references, sets draft status to `"published"`, increments version number, and updates `WorkflowDB.active_version`.
    3. Webhook listener registers the new version immediately.

#### UC-2.5: Publish Conflict Detection
*   **Persona**: Workflow Designer (User B)
*   **Description**: Prevent overwriting someone else's changes who published first.
*   **Flow**:
    1. User B click "Publish" on a draft based on v2.
    2. The backend detects that active production version is now v3 (published by User A).
    3. The publish action is blocked, and the UI displays a conflict merge/resolution dialog.

#### UC-2.6: Historical Version Rollback
*   **Persona**: Tenant Admin, Workflow Designer
*   **Description**: Revert live production triggers to run a stable older version.
*   **Flow**:
    1. User reviews version logs, selects v1, and clicks "Rollback".
    2. `WorkflowDB.active_version` points back to `v1`. Live listeners reload.

---

### 3.2 User Journeys

#### Collaborative Edit and Publish Journey
```
[User A & User B open same Canvas]
               │
               ▼
[User A Saves Draft A] ──► [User B Saves Draft B]
               │                         │
               ▼                         ▼
[User A Publishes Live v3]    [User B clicks Publish]
                                         │
                                         ▼
                            [System Flags 409 Conflict]
                                         │
                                         ▼
                            [User B Merges A's changes & Publishes v4]
```

---

### 3.3 Visual Designs & Wireframes

#### Version Conflict Warning Dialog:
```
+------------------------------------------------------------------------+
| ⚠️ Conflict Detected                                                    |
+------------------------------------------------------------------------+
| The active version in production was updated to v3 by UserA.            |
| Your draft is based on v2. Please select an option below:              |
|                                                                        |
|  [ ] Pull & Merge (Rebase your changes onto v3)                         |
|  [ ] Force Publish (Archive v3 and push your draft as v4)              |
|  [ ] Clone as Copy (Save your draft as a new workflow)                  |
|                                                                        |
|                                                     [Cancel] [Confirm] |
+------------------------------------------------------------------------+
```

---

### 3.4 Phased Implementation Plan (Part 2)

*   **Phase 1: Normalization & Draft Saves (Ease: Medium | Changes: Moderate)**
    *   Create `workflow_versions` schema in SQLite and migrate current workflows.
    *   Modify `/workflows` save API to target draft entries in the new table.
*   **Phase 2: Subdomain Sandbox Routing (Ease: Hard | Changes: Moderate)**
    *   Introduce host-detection middleware to FastAPI and Next.js layers.
    *   Route traffic to draft/published graphs based on `dev.gateway.com` vs `gateway.com`.
*   **Phase 3: Publish, Conflict Check, & UI Indicators (Ease: Hard | Changes: High)**
    *   Implement `/publish` endpoint with concurrency checks.
    *   Build "Save Draft", "Publish" controls, and conflict merge prompt inside the canvas UI.

---
---

## 8. Architectural Considerations

### 8.1 Database Schema (Multi-Version & Multi-Draft)

```mermaid
erDiagram
    workflows ||--o{ workflow_versions : "has many versions"
    workflows {
        string id PK
        integer customer_id FK
        integer active_version "points to published version"
        boolean is_enabled
        string created_at
        string updated_at
    }
    workflow_versions {
        integer id PK
        string workflow_id FK
        integer version_number
        string status "draft | published | archived"
        string name
        string description
        json definition "nodes and edges"
        string user_id "draft creator"
        string created_at
        string updated_at
    }
```

### 8.2 Subdomain Sandbox Routing Sequence

```mermaid
sequenceDiagram
    autonumber
    actor Trigger as External Client / Webhook
    participant Gateway as API Gateway / Router
    participant DB as SQLite DB
    participant Exec as Workflow Executor

    Trigger->>Gateway: POST /webhooks/incoming [Host: dev.gateway.com]
    Gateway->>DB: Query latest draft version of workflow
    DB-->>Gateway: Return draft definition
    Gateway->>Exec: execute_async(draft_definition)
    Exec-->>Trigger: Return Response

    Note over Trigger, Gateway: Production traffic remains isolated
    Trigger->>Gateway: POST /webhooks/incoming [Host: gateway.com]
    Gateway->>DB: Query definition where version = active_version
    DB-->>Gateway: Return production definition
    Gateway->>Exec: execute_async(production_definition)
    Exec-->>Trigger: Return Response
```

---

## 9. Impact Analysis (Codebase & Data Model)

### 9.1 Codebase Impact
- **Routing Infrastructure**: Request routers inside the FastAPI/Next.js layers need host header context mapping to resolve the target environment subdomain (`dev` vs production).
- **Trigger Lifecycle Listener**: `workflow_auto_discover` must run dual-trigger setups if webhook listeners need to register for drafts under dev domains.

### 9.2 Datamodel Impact
- **Database Schema Normalization**: Split current `workflows` columns (`definition`, `edges`, `nodes_structure`) into `workflow_versions` table. This creates a 1-to-many relationship supporting historical records and multi-developer drafts.
- **Run Tracking**: Trace schema adds execution status fields (`Running`, `Completed`, `Failed`, `Stopped`) and node progress states inside Redis.

---

## 10. Proposed Technical Implementation Plan

This section contains the implementation level details to carry out Phase 1 and Phase 2.

### 10.1 User Review Required Design Choices

> [!IMPORTANT]
> **Subdomain Host Isolation**:
> Webhook triggers and agent execution endpoints will intercept the incoming host header:
> *   Requests to **`dev.gateway.com`** will dynamically resolve and run the latest draft version for the matching workflow.
> *   Requests to **`gateway.com`** will resolve and run the `active_version` published definition.
> 
> *Note:* In local development, this will map to:
> *   `http://dev.localhost:8000/...` (Development Sandbox)
> *   `http://localhost:8000/...` (Production Environment)

> [!IMPORTANT]
> **Optimistic Publish Locks (Git-Style conflict warning)**:
> When a user clicks "Publish" on draft version, the backend validates if the draft's `parent_version` matches the workflow's current `active_version` in the database.
> If another user has published in the meantime, the publisher receives a `409 Conflict` error and must review/pull the latest version.

### 10.2 Detailed Proposed Code Changes

#### 10.2.1 Database Models
- **Modify** [db_models.py](file:///Users/vivekjain/projects/enterprise-llm-gateway/backend/app/models/db_models.py):
  - **Table `workflows`**: Remove columns: `edges`, `nodes_structure`, `definition`, `version`. Add column: `active_version = Column(Integer, nullable=True)`.
  - **Table `workflow_versions` [NEW]**:
    - `id = Column(Integer, primary_key=True, index=True)`
    - `workflow_id = Column(String, ForeignKey("workflows.id"), nullable=False, index=True)`
    - `version_number = Column(Integer, nullable=False)`
    - `parent_version = Column(Integer, nullable=True)`
    - `status = Column(String, default="draft")` (Values: `"draft"`, `"published"`, `"archived"`)
    - `name = Column(String)`
    - `description = Column(String, nullable=True)`
    - `definition = Column(JSON)`
    - `user_id = Column(String, nullable=False)`
    - `created_at = Column(String, default=utcnow)`
    - `updated_at = Column(String, default=utcnow)`

#### 10.2.2 Backend Stores & Services
- **Modify** [store.py](file:///Users/vivekjain/projects/enterprise-llm-gateway/backend/app/workflows/store.py):
  - Update loaders to join versions.
  - Implement user-scoped draft updates inside `workflow_versions`.
  - Implement promotion function: checks optimistic lock parent version, updates active production version, archives old version, invalidates compiler cache.
- **Modify** [service.py](file:///Users/vivekjain/projects/enterprise-llm-gateway/backend/app/workflows/service.py):
  - Refactor `workflow_auto_discover` and webhook interfaces to parse incoming host header. Execute the user's latest draft on `dev.gateway.com` / `dev.localhost`, and execute active version on production domains.

#### 10.2.3 Async Monitoring & Routing APIs
- **Modify** [executor.py](file:///Users/vivekjain/projects/enterprise-llm-gateway/backend/app/workflows/executor.py):
  - Track active tasks in a global registry dictionary.
  - Update progress trace states to Redis during runtime node-execution transitions.
- **Modify** [router.py](file:///Users/vivekjain/projects/enterprise-llm-gateway/backend/app/api/workflows/router.py):
  - Add endpoints:
    - `POST /api/workflows/{workflow_id}/versions/{version_id}/publish`
    - `POST /api/observability/traces/{trace_id}/stop`
    - `POST /api/observability/traces/{trace_id}/restart`

#### 10.2.4 Frontend Interfaces
- **Modify** [WorkflowHeader.tsx](file:///Users/vivekjain/projects/enterprise-llm-gateway/frontend/app/workflow-builder/components/WorkflowHeader.tsx):
  - Include Save Draft and Publish buttons, displaying optimistic concurrency conflict errors if raised.
- **Modify** [page.tsx](file:///Users/vivekjain/projects/enterprise-llm-gateway/frontend/app/admin/page.tsx):
  - Render execution states (`Running`, `Completed`, `Failed`, `Stopped`). Include trigger controls (Stop and Restart). Add customer filters for system admins.
- **New File** `RunVisualizerModal.tsx`:
  - Provide visual overlay mapping ReactFlow to execution node status markers from Redis logs.

### 10.3 Verification Plan
- **Unit Tests**: Validate draft saving, version promotion checks, parent version match assertions, and task registry cancellations.
- **Manual Steps**: Verify subdomain trigger routing locally using `dev.localhost:8000` vs `localhost:8000`. Test workflow execution interruption and failed task replay.

---

## Part 3: Workflow Builder Canvas Run-Status Lifecycle & Clear Controls (`STORY-OBS-CLEAR-001`)

### 11.1 Story Overview & Motivation
* **Story ID:** `STORY-OBS-CLEAR-001`
* **Parent Epic:** `EPIC-OBS-001`
* **Impacted Personas:** Workflow Designer, Tenant Admin, System Admin
* **Problem Statement:** When a workflow is executed in `/workflow-builder` and subsequently saved, transient ReactFlow node fields (`executionStatus: "success"`, `output`, `error`) are persisted inside `WorkflowDB.definition` and reloaded verbatim on subsequent visits—making every node appear already executed (`Done`) on initial load before any run occurs. Additionally, users lack a dedicated control to reset node execution badges/outputs and run logs after an in-builder test run without reloading the page.

### 11.2 User Stories & Acceptance Criteria
1. **Idle Initial Load State:**
   * **As a** Workflow Designer, Tenant Admin, or System Admin opening a saved, imported, newly created, or demo workflow in `/workflow-builder`,
   * **I want** every canvas node's `executionStatus` to be `undefined` (or `'idle'`) with no `Done` / `Err` status badge and no stale output/error preview,
   * **So that** visual execution indicators strictly reflect runs executed in the current session.
2. **Accurate Run-Time Status Transitions:**
   * **As a** Workflow Designer running a workflow on the builder canvas,
   * **I want** nodes to transition from `undefined`/`'idle'` (`Ready`) → `'running'` (`Run`) → `'success'` (`Done`) or `'error'` (`Err`) only when executed,
   * **So that** success and failure states represent real execution outcomes.
3. **Transient Execution State Persistence Hygiene (Frontend + Backend):**
   * **As a** platform operator,
   * **I want** transient runtime fields (`executionStatus`, `output`, `error`) stripped from node `data` both when saving/exporting (`onSave`, `onSaveAs`, `onExport`, and backend `_sanitize_workflow_definition` in `backend/app/workflows/store.py`) and when hydrating/loading (`getWorkflowNodes` and backend `_hydrate_workflow_definition`),
   * **So that** saved workflow definitions in MySQL never store stale run badges and any previously persisted `executionStatus: "success"` records load cleanly in idle state.
4. **Unified "Clear Run" Action in Toolbar & Run Log Dialog:**
   * **As a** Workflow Designer reviewing results after an in-builder execution,
   * **I want** a **Clear Run** button located both inside the **Run Log** dialog header and right-aligned at the far right of the **Workflow Builder Toolbar** (after `Run`),
   * **So that** I can reset all canvas node statuses/outputs and clear the Run Log in one click—even if I previously dismissed the Run Log panel with `X`.

### 11.3 Responsive UI Wireframes & Interaction Contract

#### Workflow Builder Toolbar (Right-Aligned Action Group)
```
+----------------------------------------------------------------------------------------------------------+
| [<- Studio] My Workflow [+] • v1 • (Saved) • [x] Enabled     [Validate] [Center] [Save As] [Export] [S] [Run] [Clear Run] |
+----------------------------------------------------------------------------------------------------------+
```
* **Visibility Rule:** `[Clear Run]` renders as the rightmost button on `WorkflowToolbar` **only** when an active or completed run status or `Run Log` trace exists (`hasRunStatus === true`). It is hidden on initial idle load and disappears immediately once clicked.
* **Executing Guard:** Disabled (`disabled={isExecuting}`) while a run is actively in progress to prevent race conditions against in-flight step updates.
* **Responsive Layout:** `WorkflowToolbar` uses `ml-auto flex-wrap justify-end` so the action group remains right-aligned across desktop, tablet, and narrow viewports.

#### Run Log Dialog (`ExecutionTracePanel`)
```
+--------------------------------------------------+
| (o) RUN LOG  [3 steps]             [Clear]  [X]  |
+--------------------------------------------------+
|  v  Base Webhook  [TRIGGER]               412ms  |
|  v  Ollama LLM    [LLM]                   528ms  |
+--------------------------------------------------+
```
* **`[Clear]` Button (`aria-label="Clear run status"`):** Resets all canvas nodes (`executionStatus` → `undefined`, `output` → `undefined`, `error` → `undefined`), clears `executionTrace`, and closes the `Run Log` dialog.
* **`[X]` Button (`aria-label="Hide run log"`):** Hides/dismisses only the `Run Log` floating dialog while preserving the `Done`/`Err` badges and node output previews on the canvas (keeping the toolbar's `[Clear Run]` button available to reset the canvas later).

### 11.4 Edge Cases & Isolation Boundaries
* **`RunVisualizerModal` Isolation:** Historical/live trace inspection in `RunVisualizerModal` (Studio & Admin Observability) derives node `executionStatus` dynamically from `trace.agents_executed` (`PRD-EXEC-001 / FE-9`) and is completely unaffected by stripping transient fields from `WorkflowDB.definition`.
* **Workflow Switching / New Canvas:** Switching workflows (`loadAgent`, `onGet`), starting a new workflow (`handleNewAgent`, `?mode=new`), or loading a demo flow (`?demo=<id>`) clears `executionTrace`, closes the `Run Log` panel, and loads all nodes with `executionStatus: undefined`.
* **Node Failure Outcome:** Non-condition nodes returning `status: "failure" | "error"` or `outcome: "failure"` (as well as thrown node errors) transition to `executionStatus: 'error'` and record an error step in `Run Log`.

### 11.5 Testing & Verification Requirements
* **Backend Unit Tests (`backend/tests/`):** Verify `_sanitize_workflow_definition` and `_hydrate_workflow_definition` strip `executionStatus`, `output`, and `error` from `node.data` while preserving `label`, `properties`, `input_contract`, and `output_contract`.
* **Frontend E2E UI Tests (`e2e/specs/`):**
  * Positive flow: Open `/workflow-builder` with a multi-node workflow (including one persisted with legacy `executionStatus: 'success'` in mock/API payload or loaded from store) → verify nodes display `Ready` and zero `Done`/`Err` badges on load and `Clear Run` is hidden → click `Run` → verify nodes show `Done` and `Run Log` dialog opens → click `X` on `Run Log` → verify `Run Log` hides while `Done` badges and toolbar `Clear Run` remain visible → click toolbar `Clear Run` (and test `Run Log` `Clear` button on second run) → verify `Done` badges, node outputs, `Run Log`, and `Clear Run` button all clear back to `Ready`.
  * Regression gate: Execute Major User Journeys (`@journey`) to confirm zero regressions across Auth, Admin, Studio, and Workflow Designer flows.

