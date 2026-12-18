# [DEPRECATED] Epic: Simple Customer Node Assignment & Onboarding Scoping

> [!CAUTION]
> **Status: DEPRECATED — Superseded by [`EPIC-RESOURCE-001`](./epic_unified_resource_tool_hitl_model.md)**  
> The 1-to-1 `customer_nodes.properties` configuration model and onboarding node-copy flow documented below are superseded. Entitlements now live in `tenant_capability_entitlements`, and 1-to-many tenant configurations (`system_properties`, credentials, endpoints) live in Tier-1 `tenant_resources` with live-inheriting Tier-2 `tenant_tools`. Retained for historical reference only.

**Status**: Deprecated (Superseded by `EPIC-RESOURCE-001`)  
**Target File**: `epic/epic_customer_nodes.md`  

---

## 1. System Design Goals

This document outlines a simplified multi-tenant node management design to address the issue where onboarded users do not see their tenant's assigned nodes. 

Instead of dynamically merging default/fallback configurations at query time, we implement an **explicit assignment model** driven by a simple join table (`customer_nodes`).

A node is considered assigned/enabled for a customer only if there is a corresponding row in the `customer_nodes` table with `is_enabled = True`. If a row is missing, the node is considered **not assigned/disabled** for that customer tenant.

---

## 2. System Architecture Diagrams

### A. Sequence Diagram: Customer Onboarding & Node Copy
This diagram shows the sequence when a new customer tenant is onboarded, registering all current global nodes for them.

```mermaid
sequenceDiagram
    autonumber
    actor Admin as System Admin
    participant API as Admin API Router
    participant DB as Database
    
    Admin->>API: POST /admin/customers (name, domain)
    API->>DB: Insert new CustomerDB record
    DB-->>API: Return new customer_id
    API->>DB: SELECT * FROM nodes (Fetch all global nodes)
    DB-->>API: Return list of global nodes
    loop For each global node
        API->>DB: Insert CustomerNodeDB (customer_id, node_name, is_enabled=True)
    end
    API-->>Admin: 201 Created (customer details)
```

### B. Sequence Diagram: Querying Nodes (Admin vs. Standard User)
This diagram shows how nodes are resolved and filtered when queried by different roles under the tenant.

```mermaid
sequenceDiagram
    autonumber
    actor User as User / Admin
    participant API as Nodes API Router
    participant DB as Database
    
    User->>API: GET /nodes
    API->>DB: Fetch all global nodes (NodeDB)
    DB-->>API: Return global nodes
    API->>DB: SELECT * FROM customer_nodes WHERE customer_id = user.customer_id
    DB-->>API: Return customer-specific configs (cust_nodes)
    
    alt Role is Admin or System Admin
        API-->>User: Return all nodes (with is_enabled status and plaintext configs)
    else Role is Standard User
        loop For each node
            alt Node is present in cust_nodes AND is_enabled is True
                API->>API: Mask sensitive properties (passwords, apiKeys)
                API->>API: Append node to response list
            else Node is missing OR is_enabled is False
                API->>API: Exclude node from list (unassigned/disabled)
            end
        end
        API-->>User: Return filtered & masked nodes list
    end
```

### C. State Diagram: Workflow Executor Runtime Verification
This state diagram details how the Workflow Executor evaluates node enablement states during runtime execution.

```mermaid
stateDiagram-v2
    [*] --> StartWorkflow
    
    state StartWorkflow {
        [*] --> FetchWorkflowDefinition
        FetchWorkflowDefinition --> InitializeExecutor
    }
    
    InitializeExecutor --> EvaluateNextNode
    
    state EvaluateNextNode {
        [*] --> CheckCustomerScope
        CheckCustomerScope --> CheckGlobalWorkflow : customer_id is None
        CheckCustomerScope --> QueryCustomerNode : customer_id is set
        
        QueryCustomerNode --> IsNodeAssigned
        IsNodeAssigned --> HaltExecution : Record Missing (cust_node is None)
        IsNodeAssigned --> CheckIsEnabled : Record Found
        
        CheckIsEnabled --> ExecuteStep : is_enabled == True
        CheckIsEnabled --> HaltExecution : is_enabled == False
        
        CheckGlobalWorkflow --> ExecuteStep
    }
    
    ExecuteStep --> EvaluateNextNode : Has more steps
    ExecuteStep --> WorkflowComplete : No more steps
    
    HaltExecution --> [*] : Raise ValueError (Halt)
    WorkflowComplete --> [*]
```

---

## 3. Component Design & Workflow

### A. Database Table Design
We utilize the `customer_nodes` table to track the active nodes assigned to each customer tenant:
- **`customer_id`**: Foreign key pointing to `customers.id`.
- **`node_name`**: String key identifying the global node definition (e.g. `generic_llm_agent`, `api_webhook_agent`).
- **`is_enabled`**: Boolean flag indicating if this customer tenant has access to use and configure this node.
- **`properties`**: JSON payload for overrides (credentials, specific endpoints).

### B. Customer Onboarding & Copy Trigger
1. **At Customer Onboarding** (`POST /admin/customers`):
   - When a new customer tenant (e.g. Acme Corp) is onboarded, the system fetches all available global nodes from the `nodes` catalog.
   - For every registered node, a row is inserted into `customer_nodes` for the new `customer_id` with `is_enabled = True` (enabled by default) and an empty properties override dict `{}`.
   - This ensures a complete list of nodes is assigned to the customer immediately on customer onboarding.
2. **At Global Node Registration** (`POST /nodes` or startup sync):
   - **Crucial Rule**: When a new node is added globally, it only gets created in the main `nodes` table. It is **NOT** automatically propagated/inserted into `customer_nodes`.
   - The System Admin can later assign/enable this new node to specific customers through the administration console.

### C. Admin Node Assignment & Design Page
A dedicated administration interface is provided inside the super-admin console (`/admin`, "Customers" tab) to let system administrators selectively configure node eligibility and customize default settings for each tenant.

#### 1. Core UX Elements
*   **Manage Nodes Action**: Each customer row in the Customers table displays a prominent **"Manage Nodes"** action button.
*   **Customer Nodes Modal**: Clicking the button opens a modal overlay specifically branded for that customer tenant (e.g. `Acme Corp Node Control`).
*   **Metrics / Status Bar**: High-level counters display total nodes, total active/enabled nodes, and how many nodes are checked for bulk operations.
*   **Search & Filters**: A real-time filter input allows quick filtering of nodes by name, key, or category.
*   **Grid of Nodes**:
    *   **Bulk Checkboxes**: Checkboxes next to each node allow single, multi-select, or checking the master box ("Select All") at the header.
    *   **Quick Toggle**: A switch button next to each node toggles `is_enabled` on/off immediately.
    *   **Configure Node / "Design" Button**: A gear icon button that opens a secondary panel (within the modal or overlay) to input customer-specific environment variables/properties (e.g. Acme-specific OpenAI API keys or custom Slack webhook URLs).
*   **Bulk Selection Toolbar**:
    *   *Select All* / *Deselect All* checkboxes.
    *   *Enable Selected* / *Disable Selected* buttons, which update states for all checked rows.
    *   *Enable All* / *Disable All* buttons, which update states for every node in the tenant catalog.
*   **Confirmation & Save**: Clicking **"Save Changes"** makes a batch PUT request to update the entire list of nodes and custom configurations.

#### 2. Sequence Diagram: Admin Assign & Design Node Configuration

```mermaid
sequenceDiagram
    autonumber
    actor Admin as System Admin
    participant Frontend as Frontend UI
    participant API as Admin API Router
    participant DB as Database
    
    Admin->>Frontend: Click "Manage Nodes" on Customer
    Frontend->>API: GET /admin/customers/{customer_id}/nodes
    API->>DB: Fetch node assignments (CustomerNodeDB)
    DB-->>API: Return configs
    API-->>Frontend: Return list of assignments & overrides
    Frontend-->>Admin: Show Manage Nodes Modal with catalog & properties
    
    alt Select & Toggle Assignments
        Admin->>Frontend: Check single, multi-select, or select all checkboxes
        Admin->>Frontend: Choose "Enable/Disable Selected" or toggle individual switch
        Frontend->>Frontend: Update local state assignments
    else Design/Configure (Override Properties)
        Admin->>Frontend: Click "Configure Node" on a specific node row
        Frontend-->>Admin: Render properties form (User & System settings)
        Admin->>Frontend: Edit credentials, URLs, or custom tokens
        Frontend->>Frontend: Save properties to local customerNodeAssignments state
    end
    
    Admin->>Frontend: Click "Save Changes"
    Frontend->>API: PUT /admin/customers/{customer_id}/nodes (payload: {nodes: [...]})
    API->>DB: Insert or update CustomerNodeDB rows
    DB-->>API: Commit transaction
    API-->>Frontend: Returns HTTP 200 {"status": "success"}
    Frontend-->>Admin: Dismiss Modal & show success notification
```

---

## 4. Evaluation of Disabling a Node on Existing Workflows

If an administrator disables a node (sets `is_enabled = False` in the `customer_nodes` table) that is already used in one or more active workflows, the system behaves as follows:

### A. Impact on Workflow Canvas (Design-Time UI)
- The workflow canvas loads the workflow definition containing the disabled node.
- The node element on the canvas is visually flagged with a **warning state** (e.g. dashed red border and a label "Disabled by Admin").
- The user is blocked from executing manual tests/runs of that specific node from the builder panel.
- Adding *new* instances of this node from the library is disabled.

### B. Impact on Production Execution (Runtime Runner)
- When a workflow is triggered, the `WorkflowExecutor` builds the execution graph.
- Before executing any node's step, the executor queries the `customer_nodes` table.
- If the node is disabled or missing (`is_enabled == False` or `cust_node is None`), the executor **halts execution immediately** and logs a step failure.
- This guarantees that disabled features cannot be bypassed by existing background triggers or scheduled tasks.

---

## 5. Implementation Checklist

- `[ ]` **Database Seed/Trigger**: Write database creation code in `create_customer` (in `backend/app/api/admin/router.py`) to copy all registered nodes to `customer_nodes` upon customer creation.
- `[ ]` **Backend API Scoping**: Ensure `/nodes` router endpoints return nodes based on an explicit `is_enabled == True` check against `customer_nodes`. (Also verify category routers correctly filter based on `cust_node and cust_node.is_enabled` and support `system_admin`).
- `[ ]` **Execution Enforcement**: Update `WorkflowExecutor` to load and check `customer_nodes.is_enabled` before executing any node, raising a runtime error if disabled or missing.
- `[ ]` **Automated Tests**: Write tests in `test_saas.py` verifying that:
  - New customer onboarding automatically populates all nodes as enabled.
  - Disabling a node hides it from standard users.
  - Executing a workflow with a disabled node halts with an error.

---

## 6. Tenant-wide Node Input/Output Contract Customization & Inheritance

To support advanced customization (e.g. custom schemas, custom fields in a vector database query, or specialized request structures), tenants need to configure customer-specific input and output contracts that override global system defaults.

### A. Inheritance Sequence & Merging Order

When a workflow is built, loaded, or executed, the system resolves its nodes' contract schemas in the following order:

```
[System Registry Node (NodeDB)]
            │
            ▼ (Overridden by)
[Tenant Custom Node Configuration (CustomerNodeDB)]
```

1. **System Default Contract**: The system-level base schema stored in the `nodes` catalog (`NodeDB`).
2. **Tenant-wide Override**: If a tenant admin has configured custom input/output contracts (saved in `CustomerNodeDB`), these contracts override the system defaults for all workflows within that tenant.
3. **Workflow-Level Hydration**: The workflow storage engine (`backend/app/workflows/store.py`) merges the tenant-level overrides into the workflow definition at load time, ensuring standard users see the correct tenant-wide contracts on the canvas and in properties mapping dialogs.

### B. Access Control & Role-Scoped Node Governance (EPIC-PROPS-CONTRACT-001)

To prevent schema drift, secure infrastructure credentials, and protect workflow execution integrity, editing capabilities are strictly separated by persona:

| Action / Capability | System Admin | Tenant Admin (`/admin/nodes`) | Workflow Designer (`/workflow-builder`) |
| :--- | :--- | :--- | :--- |
| Edit Global Node Registry & Contracts | **Yes** | No | No |
| Edit Tenant-wide Override Contracts (`allowed_values`, `default`) | **Yes** (on behalf of tenant) | **Yes** | No |
| Clone / Create Named Tenant Node Configurations (e.g. `MySQL - Sales DB`) | **Yes** | **Yes** | No |
| Configure `system_properties` (system defaults) | **Yes** | No (Read-Only unless key also in `user_properties`) | No (Read-Only) |
| Configure `user_properties` (e.g. `host`, `port`, `database`, `username`, `password`) | **Yes** (defaults) | **Yes** (Tenant Overrides) | **No — Read-Only on Canvas** (values visible; passwords masked `••••••••`) |
| Configure `input_contract` Execution Inputs (Fixed values or mapped from `output_contract`) | **Yes** (schema/defaults) | **Yes** (schema/defaults) | **Yes** (Fixed value or `{{ ... }}` mapped from upstream `output_contract` / `state`) |
| Edit Node Display Label on Canvas | **Yes** | **Yes** | **Yes** |

#### Property Precedence & Resolution Hierarchy
When resolving the value of any node property at runtime or design-time, the system respects the following precedence order:
```
[Tenant-wide Node Overrides (customer_nodes.properties)] (Highest Precedence for user_properties)
            │
            ▼ (Falls back to)
[Global Catalog User Properties (nodes.user_properties)]
            │
            ▼ (Falls back to)
[Global Catalog System Properties (nodes.system_properties)] (Lowest Precedence)
```

- **`system_properties` -> `user_properties` Override**: System Admin defines baseline defaults in `system_properties`. If a property key is also exposed in `user_properties`, Tenant Admin can override its value in `/admin/nodes` (`customer_nodes.properties`). On the workflow canvas (`PropertiesPanel.tsx`), any key in `user_properties` is always displayed under **Node Configuration** (never hidden in `Runtime System`).
- **`user_properties` (Configured by Tenant Admin, Read-Only for Workflow Designer)**: Connection and tenant-level properties (such as `host`, `port`, `database`, `username`, `password`, LLM model endpoints) are configured by the Tenant Admin in `/admin/nodes`. On the workflow canvas, all non-sensitive `user_properties` are displayed as **Read-Only** so the Workflow Designer can see the active values, while sensitive fields (`password`, `secret`, `token`, `api_key`, `private_key`) are masked as `••••••••` with copy disabled.
- **Tenant Node Cloning (`POST /nodes/customer/clone`)**: When a tenant needs multiple configurations of the same node type (e.g. connecting to both `MySQL - Sales DB` and `MySQL - HR DB`), the Tenant Admin can clone any base node in `/admin/nodes`, assign a custom label and identifier, configure its `user_properties`, and enable it for Workflow Designers.
- **`input_contract` Execution Parameters (Configured by Workflow Designer)**: Workflow Designers configure operational execution inputs defined by the node's `input_contract` (e.g., `query_type`, `table_name`, `query`, `condition`, `condition_params`) directly in `PropertiesPanel.tsx` or `FieldMapperModal.tsx`—either by setting a **Fixed value** (dropdown from `allowed_values`, text, number, boolean, JSON) or by **Mapping a field from the upstream node's `output_contract`** (`{{ ... }}`) or workflow `state`. These values are stored in `workflow_node_properties.properties.mapping_template`.

---

## 7. Global End-User Node Visibility & Deletion Protection (`STORY-NODE-VISIBILITY-001`)

Abstract or structural base nodes (such as `base_node`) have no standalone workflow functionality and must not be exposed to designers or accidentally deleted, while remaining manageable by System Administrators.

### A. Database Schema (`nodes` table / `NodeDB`)
- **`available_for_end_user`** (`BOOLEAN NOT NULL DEFAULT TRUE`, indexed): Global catalog visibility flag controlling whether the node is exposed in designer surfaces. Default `TRUE` for functional nodes; seeded/migrated to `FALSE` for `base_node`.
- **`is_protected`** (`BOOLEAN NOT NULL DEFAULT FALSE`): Deletion protection flag. Default `FALSE`; seeded/migrated to `TRUE` for `base_node`.

### B. Governance & Visibility Rules
- **System Admin Management (`/admin/nodes`)**:
  - `system_admin` sees all global nodes (including `available_for_end_user = FALSE` and `is_protected = TRUE` rows) and can toggle `available_for_end_user` on/off via `/admin/nodes` (`PUT /nodes/customer/config/{node_name}` with `{ "fieldname": "available_for_end_user", "value": true|false }`).
  - Only `system_admin` may toggle `available_for_end_user` (non-`system_admin` attempts return `403 Forbidden`).
  - Existing `is_enabled` (Tenant Admin) and `show_in_palette` (per-tenant User palette) flags remain unchanged for all other nodes.
- **Designer Surfaces (Hidden for All Roles when `available_for_end_user = FALSE`)**:
  - **Workflow Builder (`/workflow-builder`, `AgentSidebar.tsx`)**: Excludes any node where `available_for_end_user === false` for all personas (including `system_admin`, `tenant_admin`, and `workflow_designer`).
  - **Studio Tools Catalog (`/studio/tools`, `GET /api/studio/tools`, Create Tool picker)**: Excludes any Base Node where `available_for_end_user = FALSE` for all personas; `POST /api/studio/tools/configured` rejects `available_for_end_user = FALSE` base nodes with `400 Bad Request`.
  - **Nodes API (`GET /nodes`, `GET /nodes/categories/{category_id}`)**: Automatically excludes `available_for_end_user = FALSE` rows for all non-`system_admin` callers (and when `designer_only=true` is passed).
- **Deletion Protection (Backend + Frontend)**:
  - `DELETE /nodes/{node_name}` returns `403 Forbidden` if `node.is_protected` is `TRUE`, `node.name == "base_node"`, or `node.available_for_end_user` is `FALSE`.
  - Frontend UI (`/admin/nodes` and `/workflow-builder` `PropertiesPanel.tsx`) displays a Protected badge for protected nodes and disables/blocks deletion actions.


