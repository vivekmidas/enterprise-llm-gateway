# EPIC: Streamlined Multi-Tenant RBAC & 3-Tier Module-Submodule-Permission Architecture

## Executive Summary
This EPIC defines the streamlined Role-Based Access Control (RBAC) and Domain-Driven Navigation architecture for the Enterprise LLM Gateway platform. It adopts the **Colon-Separated 3-Tier Format (`xx:yy:zzz`)** with **Tiered Wildcard Matching (`xx:*:*`, `xx:yy:*`, `*:*:*`)**, **Database-Backed Route Binding**, and **Mandatory Backend API Permission Enforcement**.

---

## Permission Key Format & Wildcard Specification (`xx:yy:zzz`)

> [!IMPORTANT]
> - **Syntax**: All permission IDs strictly follow `module:submodule:permission` (`xx:yy:zzz`).
> - **Casing & Character Rule**: Segments (`xx`, `yy`, `zzz`) use **lowercase only** with snake_case (`aa_bb`) for multi-word names.
> - **Tiered Wildcard Inheritance Rules**:
>   - `*:*:*`: Unrestricted Global Super Admin (access to all system modules, settings, and APIs).
>   - `xx:*:*`: Module-level wildcard. Grants access to **ALL submodules and permissions** under module `xx` (e.g. `legal:*:*` grants `legal:research:query`, `legal:case_management:view`, `legal:case_management:upload`).
>   - `xx:yy:*`: Submodule-level wildcard. Grants access to **ALL permission actions** under submodule `yy` of module `xx` (e.g. `legal:case_management:*` grants `view`, `edit`, `upload`, `delete`).
>   - `xx:yy:zzz`: Granular permission key for a specific action (e.g. `admin:provider_presets:view`).

### Matrix of Format Examples:

| Scope | Permission Key Pattern | Description & Effect |
| :--- | :--- | :--- |
| **Global Super Admin** | `*:*:*` | Unrestricted platform super admin access |
| **Module Wildcard** | `legal:*:*` | Grants full access to all submodules & permissions in `legal` domain |
| **Module Wildcard** | `admin:*:*` | Grants full access to all admin submodules |
| **Submodule Wildcard** | `legal:case_management:*` | Grants full access to all case management actions |
| **Granular Key** | `admin:provider_presets:view` | Protects Provider Presets menu & API routes |
| **Granular Key** | `admin:playground:view` | Protects Retrieval Playground menu & API routes |
| **Granular Key** | `admin:customer_management:view` | Protects System Customers menu & API routes |
| **Granular Key** | `admin:node_management:view` | Protects Node Registry menu & API routes |
| **Granular Key** | `legal:research:query` | Protects Legal Research query engine |

---

## 1. Where Navigation & Permission Bindings Are Stored

Permission bindings are stored and evaluated across two layers:

### A. Database Storage (`RoutePermissionDB`)
- **Table**: `route_permissions`
- **Columns**: `id`, `pattern` (e.g., `/admin/provider-presets`, `/api/admin/provider-presets/**`), `permission_id` (e.g., `admin:provider_presets:view`), `module`, `submodule`, `label`.
- **Seeded**: Baseline default bindings are seeded via `seed_rbac.py`.
- **UI Management**: System Admin manages route permission bindings dynamically via the **Module & Permission Binding Portal UI** (`/admin?tab=roles`).

### B. Frontend Navigation & Dynamic Evaluation
- `frontend/lib/config/route_permissions.ts` dynamically loads DB rules.
- `AdminSidebar.tsx` evaluates `hasPermissionScope(userPermissions, boundPermissionKey)` for every sidebar item.

---

## 2. Mandatory Backend API Enforcement (HTTP 403 Rejection)

Every backend API router endpoint requires permission verification using `Depends(require_permission("xx:yy:zzz"))`.

### Reusable Backend Permission Dependency (`require_permission`)
In `backend/app/api/auth/dependencies.py`:
```python
def require_permission(required_permission: str):
    async def dependency(current_user: User = Depends(get_current_user)):
        if not has_permission_scope(current_user.permissions, required_permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access Denied: Missing required permission '{required_permission}'"
            )
        return current_user
    return dependency
```

### Endpoint Protection Examples:
- **Provider Presets API**:
  `@router.get("/admin/provider-presets", dependencies=[Depends(require_permission("admin:provider_presets:view"))])`
- **Retrieval Playground API**:
  `@router.post("/admin/playground", dependencies=[Depends(require_permission("admin:playground:view"))])`
- **System Customers API**:
  `@router.get("/admin/customers", dependencies=[Depends(require_permission("admin:customer_management:view"))])`
- **Node Registry API**:
  `@router.get("/admin/nodes", dependencies=[Depends(require_permission("admin:node_management:view"))])`
- **Legal Research API**:
  `@router.post("/legal/search", dependencies=[Depends(require_permission("legal:research:query"))])`

---

## Universal Navigation & Permission Binding Matrix

| Module | Submodule | UI Nav / Sidebar Item | Backend API Route Pattern | Required Permission Key (`xx:yy:zzz`) | Default Granted Scope |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `legal` | `research` | Legal Research | `/api/legal/**` | `legal:research:query` | `*:*:*`, `legal:*:*`, `legal:research:*`, `tenant_admin` |
| `knowledge` | `base` | Knowledge Bases | `/api/knowledge/**` | `kb:base:view` | `*:*:*`, `kb:*:*`, `kb:base:*`, `tenant_admin` |
| `workflows` | `builder` | Workflows | `/api/workflows/**` | `workflow:builder:view` | `*:*:*`, `workflow:*:*`, `workflow:builder:*`, `tenant_admin` |
| `admin` | `user_management` | Users | `/api/admin/users/**` | `admin:user_management:read` | `*:*:*`, `admin:*:*`, `tenant_admin` |
| `admin` | `role_management` | Manage Roles | `/api/roles/**` | `admin:role_management:view` | `*:*:*`, `admin:*:*`, `tenant_admin` |
| `admin` | `provider_presets` | Provider Presets | `/api/admin/provider-presets/**` | `admin:provider_presets:view` | `*:*:*`, `admin:*:*` ONLY (Hidden from Customer Admin by default) |
| `admin` | `playground` | Retrieval Playground | `/api/admin/playground/**` | `admin:playground:view` | `*:*:*`, `admin:*:*` ONLY (Hidden from Customer Admin by default) |
| `admin` | `customer_management` | System Customers | `/api/admin/customers/**` | `admin:customer_management:view` | `*:*:*`, `admin:*:*` ONLY (Hidden from Customer Admin by default) |
| `admin` | `node_management` | Node Registry | `/api/admin/nodes/**` | `admin:node_management:view` | `*:*:*`, `admin:*:*` ONLY (Hidden from Customer Admin by default) |

---

## UI Wireframe: System Admin Module & Permission Binding Portal

```
+---------------------------------------------------------------------------------------------------+
| SYSTEM ADMIN - MODULE & PERMISSION BINDING PORTAL                                                  |
+---------------------------------------------------------------------------------------------------+
| [ + Bind New Module Route ]                                                                        |
|                                                                                                   |
| BIND / EDIT ROUTE PERMISSION MODAL:                                                                |
| Module (xx):       [ admin                                 v ]                                    |
| Submodule (yy):    [ provider_presets                      v ]                                    |
| Nav Label:         [ Provider Presets                        ]                                    |
| Route Pattern:     [ /admin/provider-presets                 ]                                    |
| Bound Permission:  [ admin:provider_presets:view             ] (xx:yy:zzz format)                 |
| Target Layer:      [ Both (UI + API)                       v ]                                    |
|                                                                                                   |
| [ Cancel ]                                                     [ Save Module Permission Binding ] |
+---------------------------------------------------------------------------------------------------+
```

---

## Use Cases

### Use Case UC-1: Wildcard Scope Granting (`legal:*:*`)
1. System Admin grants `legal:*:*` to Customer Admin A.
2. Customer Admin A logs in.
3. App checks permissions:
   - `legal:research:query` -> Matches `legal:*:*` -> Granted.
   - `legal:case_management:upload` -> Matches `legal:*:*` -> Granted.
   - `admin:provider_presets:view` -> Does not match `legal:*:*` -> Denied / Hidden.

### Use Case UC-2: Submodule Wildcard Granting (`legal:case_management:*`)
1. Customer Admin grants `legal:case_management:*` to Legal Analyst B.
2. Legal Analyst B gets full access to view, edit, and upload case management documents, but no access to administrative setup.

---

## STORY-TENANT-PROTECT-001: Tenant Deletion Protection (`is_protected`), Dev Bulk Deletion & Action Icons

### Overview
Adds a persistent `is_protected` boolean flag to customer tenants (`customers` table) to guard important tenants from accidental deletion, exposes a lock/unlock toggle directly inside the **Details & Info** tab of `/admin/customers`, introduces an environment-gated development **Select All / Bulk Delete** workflow that always exempts protected tenants, and upgrades row action buttons (`Add User`, `Manage Nodes`, `Delete`) to accessible icon buttons.

### User Stories & Acceptance Criteria

1. **Tenant `is_protected` Field & Default Semantics**
   - As a System Admin, I want every customer tenant to have an `is_protected` boolean field (`true`/`false`, stored as `1`/`0` in MySQL).
   - **AC1.1**: All newly created tenants default to `is_protected = false` unless explicitly specified.
   - **AC1.2**: Built-in system/default tenants (`Default Customer`, `System Account`, `system`) are marked `is_protected = true` during initial schema migration and seeding.
   - **AC1.3**: `is_protected` is returned on `GET /admin/customers`, `GET /admin/customers/{id}`, `POST /admin/customers`, and `PUT /admin/customers/{id}` as a boolean (`true`/`false`), and write payloads accept boolean or `1`/`0` values.

2. **Protected Tenant Deletion Guard (Backend + UI)**
   - As a System Admin, I want protected tenants to be blocked from deletion both visually and at the API layer.
   - **AC2.1**: `DELETE /admin/customers/{id}` returns HTTP `403 Forbidden` with a clear error message if `customer.is_protected` is `true`.
   - **AC2.2**: On `/admin/customers`, protected tenant rows display a Lock icon badge next to the tenant name and keep the Delete (bin) icon **disabled** with tooltip `"Tenant is protected"`.
   - **AC2.3**: Non-protected tenants (excluding built-in system accounts or tenants with `system_admin` users) can be deleted normally.

3. **Lock / Unlock Tenant Protection in Details & Info Tab**
   - As a System Admin, I want to lock or unlock any tenant's protection status from the **Details & Info** tab of `/admin/customers` without needing a separate page.
   - **AC3.1**: Opening a tenant's **Details & Info** tab displays its current protection state (`Protected` / `Unprotected`) and a **Lock Tenant** / **Unlock Tenant** toggle button (as well as a checkbox in the Edit form).
   - **AC3.2**: Toggling protection persists via `PUT /admin/customers/{id}` (`{ "is_protected": true|false }`) and immediately reflects in both the details view and the customer list table.
   - **AC3.3**: The Delete button in the tenant detail header is also disabled when the tenant is protected.

4. **Development-Only Bulk Delete with Select All (Protected Tenants Exempted)**
   - As a System Admin working in a development environment, I want a Select All control to bulk-delete multiple unprotected test tenants quickly while keeping protected tenants safe.
   - **AC4.1**: Controlled via `backend/app/core/config.py` (`ENVIRONMENT` + `ALLOW_BULK_TENANT_DELETE: bool = True`). Bulk deletion is active **only** when `ENVIRONMENT` is `development`/`dev` AND `ALLOW_BULK_TENANT_DELETE` is `True`.
   - **AC4.2**: `GET /admin/customers/system-settings` (System Admin only) exposes `{ "environment": str, "allow_bulk_tenant_delete": bool }` so the UI conditionally renders bulk selection controls.
   - **AC4.3**: When enabled, `/admin/customers` shows a header **Select All** checkbox and per-row selection checkboxes. Protected (and system) tenants have disabled checkboxes and are **never selected** when Select All is toggled.
   - **AC4.4**: `POST /admin/customers/bulk-delete` deletes eligible unprotected tenants and always exempts/skips protected tenants, system accounts, or tenants containing `system_admin` users, returning `{ "deleted_ids": [...], "skipped": [{"id": ..., "reason": ...}] }`. When disabled by config/environment, the endpoint returns HTTP `403 Forbidden`.

5. **Icon-Based Action Controls on `/admin/customers`**
   - As a System Admin, I want the row Actions column to use clean, accessible icon buttons instead of text links.
   - **AC5.1**: `Add User` renders a user icon (`UserPlus`), `Manage Nodes` renders a settings icon (`Settings`), and `Delete` renders a bin icon (`Trash2`), each with explicit `aria-label` and `title` tooltips.

### UI Wireframe (`/admin/customers`)

```
+----------------------------------------------------------------------------------------------------------+
| Customer Management                              [ Delete Selected (2) ] (dev only)   [ + Add Customer ] |
+----------------------------------------------------------------------------------------------------------+
| [ ] | Tenant Name          | Domain   | Custom Plugins | Storage Path | Status | Actions                 |
|----------------------------------------------------------------------------------------------------------|
| [x] | [Lock] Default Cust. | gateway  | [  o ]         | Default  [e] | ACTIVE | [User+] [Gear] [Bin*]   |
|     | (checkbox disabled)  |          |                |              |        | (*disabled + tooltip)   |
| [v] | Test Tenant A        | legal    | [  o ]         | Default  [e] | ACTIVE | [User+] [Gear] [Bin]    |
| [v] | Test Tenant B        | None     | [  o ]         | Default  [e] | ACTIVE | [User+] [Gear] [Bin]    |
+----------------------------------------------------------------------------------------------------------+

Inside Tenant Detail -> [ Details & Info ] tab:
+----------------------------------------------------------------------------------------------------------+
| Tenant Protection                                                                                        |
| Status: [Lock] Protected (Deletion Disabled)                                   [ Unlock Tenant ]         |
|         (or [Unlock] Unprotected — Deletion Allowed)                           [ Lock Tenant ]           |
+----------------------------------------------------------------------------------------------------------+
```

### API Endpoints & Data Models

- **Database Model (`CustomerDB`, table `customers`)**:
  - `is_protected = Column(Boolean, default=False, nullable=False)`
  - Migration in `backend/app/db/migrations.py` (`_refresh_customers_table`) adds `is_protected BOOLEAN NOT NULL DEFAULT 0` and backfills built-in system/default tenants to `1`.
- **System Config (`backend/app/core/config.py`)**:
  - `ALLOW_BULK_TENANT_DELETE: bool = True`
  - Effective helper: `settings.ENVIRONMENT.lower() in ("development", "dev") and settings.ALLOW_BULK_TENANT_DELETE`
- **Endpoints (System Admin only, guarded by `dynamic_api_guard` + `require_system_admin`)**:
  - `GET /admin/customers/system-settings` -> `CustomerSystemSettingsResponse` (`environment`, `allow_bulk_tenant_delete`)
  - `POST /admin/customers/bulk-delete` -> Request `BulkDeleteCustomersRequest(customer_ids: List[str], extra="forbid")` -> Response `BulkDeleteCustomersResponse(deleted_ids, skipped)`
  - `GET /admin/customers`, `GET /admin/customers/{id}`, `POST /admin/customers`, `PUT /admin/customers/{id}`, `DELETE /admin/customers/{id}` updated to include `is_protected` and enforce HTTP `403` when deleting protected tenants.

### Edge Cases & Error Handling
- Attempting to delete a protected tenant directly via API (`DELETE /admin/customers/{id}`) returns `403 Forbidden` even if UI protections are bypassed.
- Submitting a protected tenant ID inside `POST /admin/customers/bulk-delete` skips that ID with reason `"Protected tenant cannot be deleted"` while deleting eligible unprotected IDs cleanly.
- Calling `POST /admin/customers/bulk-delete` when `ENVIRONMENT != "development"` or `ALLOW_BULK_TENANT_DELETE=False` returns `403 Forbidden`.
- Sending non-`system_admin` credentials to any customer management, lock/unlock, system-settings, or bulk-delete endpoint returns `403 Forbidden`; unauthenticated requests return `401 Unauthorized`.
- Providing `is_protected` as `1`, `0`, `true`, or `false` is coerced cleanly into a strict boolean; invalid values or unexpected extra fields on strict DTOs return `422 Unprocessable Entity`.

### Testing & Validation
- **Backend Pytest** (`backend/tests/test_tenant_protection.py`): Positive & negative coverage (401, 403, 404, 422) for `is_protected` defaults, lock/unlock persistence, protected single-delete rejection, dev bulk-delete with protected exemption, and non-dev/disabled bulk-delete rejection.
- **Frontend E2E Playwright** (`e2e/specs/system-admin/admin-customers.spec.ts`): Verify icon buttons, Lock badge + disabled Delete icon on protected tenants, lock/unlock toggle in Details & Info tab, and Select All bulk delete exempting protected tenants; plus Major User Journeys (`@journey`) regression run.
