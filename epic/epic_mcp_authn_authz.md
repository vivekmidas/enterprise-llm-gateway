# EPIC-MCP-HOSTED-001: Multiple Gateway-Hosted MCP Servers, Per-Server Auth & Tool Scopes

**Status:** Spec Converged (Round 3 External Review: `CONVERGED`, 0 blockers, 0 warnings) — Ready for Build
**Related Epics:**
- `EPIC-MCP-001` ([epic_mcp_hub.md](./epic_mcp_hub.md)) — External (outbound) HTTP MCP registry & OAuth 2.0 (`#16`, **unchanged by this epic**)
- `EPIC-AUTH-001` ([epic_unified_api_key_auth_middleware.md](./epic_unified_api_key_auth_middleware.md)) — Tenant-scoped `gw_live_` API keys & JWT auth

> [!IMPORTANT]
> **Explicit Boundary:** Existing **external (outbound)** MCP tables (`mcp_servers`, `mcp_server_tools`, `mcp_oauth_apps`, `mcp_oauth_connections`) and their OAuth flow (`STORY-MCP-007` / `#16`) remain **untouched and backward-compatible**. This epic adds **inbound Gateway-hosted MCP servers** so tenants can create, secure, attach tools to, test, and expose *multiple* MCP endpoints from Studio.

---

## 1. Why, What, Who, When, and How

### Why
- Today, the Gateway exposes only **one** single MCP endpoint (`POST /api/mcp`) driven by a flat per-tool boolean (`expose_to_mcp`).
- A tool cannot be assigned to **multiple** MCP servers with **different scopes** (e.g., `read_ticket` exposed on both `support-mcp` and `ops-mcp`).
- Tenants cannot create separate MCP servers with their own slug, auth configuration, tool list, or observability.

### What
In **Studio → MCP Server (`/studio/mcp`)**, add a **Gateway-Hosted MCP Servers** section with **`+ Create New MCP Server`**:
1. **Multiple Hosted MCP Servers per Tenant:** Each server has a `name`, unique `slug`, description, and `is_enabled` toggle, exposed at **`POST /api/mcp/{tenant_slug}/{server_slug}`** (no `.mcp` suffix — avoids proxy/dot-segment issues). Existing `POST /api/mcp` stays working as the legacy default.
2. **Optional Per-Server Auth (`auth_type` on `mcp_servers`):** Choose how clients authenticate to this hosted server:
   - `bearer` / `api_key_header` — Gateway API key (`gw_live_...`) or JWT (must belong to `tenant_slug`)
   - `oauth2` — reuse an existing tenant OAuth app (`mcp_oauth_apps`) extended with optional inbound validation (`issuer`, `audience`, `jwks_url` for JWTs, or `introspection_url` for opaque tokens)
   - `none` — open/unauthenticated *(explicit admin opt-in only; disabled by default)*
3. **Many-to-Many Tool Attachment with Per-Binding Scopes:**
   - Attach internal Gateway tools (`tenant_tools` / workflows / resources) to any hosted server.
   - Define `required_scopes` **on the attachment** (`hosted_mcp_server_tools`), so the **same tool** can belong to multiple hosted servers with **different scopes**.
   - Replaces the flat `expose_to_mcp` assumption going forward (legacy flag kept readable for `/api/mcp` backward compat).
4. **Scoped `tools/list` & Fail-Closed `tools/call`:**
   - `tools/list` returns the server's attached tools **with each tool's declared `required_scopes`** metadata (controlled by `require_auth_for_list`, default `true`).
   - `tools/call` validates caller auth + exact `required_scopes` subset match for that `(hosted_server, tool)` binding and fails closed on missing/insufficient scope.
5. **In-UI Tester & MELT Baked In:**
   - Test `tools/list` and `tools/call` directly from the hosted server drawer.
   - Every request emits **Metrics, Events (Audit), Logs, and Traces** tagged with `customer_id`, `hosted_server_slug`, `tool_name`, `auth_mode`, `authz_decision`, and `trace_id`.

---

## 2. Minimal Data Model (Reuse `mcp_servers` + 1 Join Table)

**Reuses existing `mcp_servers`, `mcp_oauth_apps`, `mcp_server_audit_logs`, and `/studio/mcp` UI** — zero duplicate server table.

### Existing Table: `mcp_servers` *(add 2 columns only)*
Already has `id`, `customer_id`, `scope`, `slug`, `name`, `description`, `endpoint_url`, `auth_type` (`none | bearer | api_key_header | oauth2`), `oauth_app_id` (FK → `mcp_oauth_apps.id`), `is_enabled` (default `false`), `health_status`, `last_tested_at`, `created_by`, timestamps, and `UniqueConstraint(customer_id, scope, slug)`.

| New Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `server_kind` | `VARCHAR(16)` | `"external"` | `"external"` (existing outbound servers, zero breaking change) \| `"hosted"` (Gateway-exposed at `POST /api/mcp/{slug}`) |
| `require_auth_for_list` | `BOOLEAN` | `true` | Hosted only: if `false`, `tools/list` is readable without auth; `tools/call` still enforces server/tool auth |

**Guardrails when reusing `mcp_servers`:**
- Existing external discovery/sync scheduler & SSRF outbound checks filter `server_kind == "external"` (never try to HTTP-sync a hosted server).
- For `server_kind == "hosted"`, `endpoint_url` stores the canonical exposed path (`/api/mcp/{tenant_slug}/{slug}`) and `allowed_hosts` defaults to `[]`.
- **Inbound OAuth Token Validation (`auth_type == "oauth2"` on hosted servers):** Reuses `mcp_oauth_apps` with optional nullable inbound validation fields: `issuer`, `audience`, `jwks_url` (for JWT signature/`exp`/`iss`/`aud`/scope checks, auto-discovered via `/.well-known/openid-configuration` when supported), and optional `introspection_url` (RFC 7662 for opaque tokens). Fail closed on any mismatch or unreachable JWKS/introspection endpoint.
- Existing `McpServerDB` rows default to `server_kind = "external"` — **100% backward compatible**.

### New Table: `mcp_server_tool_bindings` *(Many-to-Many Internal Tool Attachment)*
Needed only because `mcp_server_tools` stores *discovered remote* tool schemas (with `schema_hash`, `is_stale`, etc.) whereas hosted servers attach *internal* Gateway tools with per-server scopes.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | `VARCHAR(36)` PK | UUID |
| `server_id` | `VARCHAR(36)` FK → `mcp_servers.id` | `CASCADE` (hosted server) |
| `target_type` | `VARCHAR(32)` | `TIER2_TOOL` \| `WORKFLOW` \| `RESOURCE` |
| `target_id` | `VARCHAR(36)` | ID of the attached internal tool/resource |
| `tool_name_override` | `VARCHAR(128)` NULL | Optional alias on this server |
| `required_scopes` | `JSON` NULL | e.g., `["tickets/write"]` — scoped to **this server + tool** |
| `is_enabled` | `BOOLEAN` | Default `true` |
| `created_at`, `updated_at` | `VARCHAR` | Audit fields |

Unique constraint: `(server_id, target_type, target_id)`.

---

## 3. Endpoint & Runtime Behavior

- **`POST /api/mcp/{tenant_slug}/{server_slug}`** *(new — unambiguous tenant isolation even when `require_auth_for_list = false` or `auth_type = none`)*
  - `initialize` / `ping` — standard MCP handshake
  - `tools/list` — if `require_auth_for_list = true`, authenticates caller first. Returns enabled attached tools + `required_scopes` metadata (e.g., `_meta.required_scopes`).
  - `tools/call` — checks:
    1. Tenant & hosted server (`server_kind == "hosted"`) exist & `is_enabled = true` (fail closed `404`/`403`).
    2. Auth check based on `auth_type`:
       - `bearer` / `api_key_header` (Gateway API key / JWT): tenant MUST match `tenant_slug` (`403` on cross-tenant).
       - `oauth2`: validate incoming Bearer token via `jwks_url`+`issuer`+`audience` (JWT) or `introspection_url` (opaque); extract verified `scopes`.
       - `none`: allowed only if explicitly opted in by admin.
    3. Tool is attached to this hosted server (`mcp_server_tool_bindings`) & `is_enabled = true`.
    4. Exact order-independent scope check: `set(required_scopes).issubset(set(caller_scopes))` (no implicit wildcard expansion).
    5. Executes underlying tool inside tenant boundary.
    6. Records **MELT** telemetry span + masked audit event (`allow` / `deny`, zero raw secrets).
- **`POST /api/mcp`** *(existing — unchanged legacy default)*

---

## 4. UI / UX Placement (`/studio/mcp` — MD3 Compliant)

Add a **Gateway-Hosted MCP Servers** section right above the existing **External MCP Servers** section:
- **`+ Create New MCP Server`** button → slide-over drawer:
  1. **Details:** `Name`, `Slug` (live preview of `/api/mcp/<slug>`), `Description`, `Enabled` toggle.
  2. **Auth:** `Gateway API Key / JWT` | `OAuth 2.0 (pick existing app)` | `None` + checkbox **`Require auth for tools/list`** (default ON).
  3. **Attached Tools:** Multi-select internal tools, set **`required_scopes`** per tool right inline. Same tool can be added to multiple servers with different scopes.
  4. **Test Tab:** Run `tools/list` and `tools/call` with a test token/scopes and view raw JSON + `trace_id`.
- **Server Card:** Copyable endpoint URL, auth badge, attached tool count, `Enabled` toggle, **Manage Tools / Test**, **Edit**, **Delete**.

---

## 5. MELT Observability Contract (Baked In)

| Signal | What Is Captured |
| --- | --- |
| **Metrics** | Request count, latency (ms), error rate, and `authz_deny` count per `(customer_id, hosted_server_slug, tool_name)` |
| **Events (Audit)** | Masked audit entries for server create/update/delete, tool attach/detach/scope change, and `tools/call` allow/deny |
| **Logs** | Structured `structlog` entries with `trace_id`, `server_slug`, `tool_name`, `auth_mode`, `decision` — zero raw secrets/tokens |
| **Traces** | Reuses `telemetry_span(..., span_type="mcp")` with `metadata.hosted_server_slug`, `metadata.required_scopes`, `metadata.authz_decision` |

---

## 6. User Journeys, Error States & Acceptance Criteria

### Personas & Granular RBAC Permissions
Matches the repo's `module:submodule:action` convention (no broad `manage` umbrella):

| Permission | Covers | Default Roles |
| --- | --- | --- |
| `studio:mcp:view` | List/view hosted & external MCP servers, attached tools, endpoint URLs | `system_admin`, `tenant_admin`, `workflow_designer` |
| `studio:mcp:create` | Create new hosted or external MCP servers | `system_admin`, `tenant_admin` |
| `studio:mcp:edit` | Edit server details, auth/OAuth config, `require_auth_for_list`, attach/detach tools, edit `required_scopes`, toggle enable/disable | `system_admin`, `tenant_admin` |
| `studio:mcp:delete` | Delete hosted or external MCP servers | `system_admin`, `tenant_admin` |
| `studio:mcp:test` | Run in-UI connection test and `tools/list` / `tools/call` tester | `system_admin`, `tenant_admin` |

- `external_mcp_client` — Calls `POST /api/mcp/{tenant_slug}/{server_slug}` for `tools/list` and `tools/call` (validated by the server's `auth_type` + per-tool `required_scopes`).
- `system_admin` retains access across all tenants; non-admin roles are strictly tenant-scoped.

### Key User Journeys
1. **Multi-Server Tool Reuse:** Tenant Admin creates `support-read` (`read_ticket` → `tickets/read`) and `support-ops` (`read_ticket` → `tickets/read`, `create_ticket` → `tickets/write`). Same internal tool works on both servers with different scopes.
2. **Inbound OAuth Enforcement:** Client calls `support-ops` with a JWT whose verified `scope` claim is `"tickets/read"`. `tools/list` returns both tools with `_meta.required_scopes`. Calling `read_ticket` succeeds (`200`); calling `create_ticket` fails closed (`403`, `insufficient_scope: ["tickets/write"]`) and emits a masked MELT deny event + trace.
3. **Unauthenticated Discovery (`require_auth_for_list = false`):** Client calls `tools/list` without a token → receives tools + required scopes metadata. Calling `tools/call` without a token still fails closed (`401`).
4. **External MCP Isolation:** Creating a hosted server never triggers outbound SSRF checks, `/sync`, or auto-sync scheduler runs.

### UI Error & Empty States (`/studio/mcp`)
- Duplicate slug in same tenant → inline `409` error (*"Slug already exists in this tenant"*).
- Invalid `issuer` / `jwks_url` / `introspection_url` (non-HTTPS in non-dev or SSRF target) → inline `400` validation error.
- Hosted server with zero attached tools → empty state prompting **Attach Internal Tools**.
- Enabling a hosted server with `auth_type = oauth2` and no validation URL configured → blocked with inline error.

### Acceptance Criteria & Test Matrix
- [ ] **Backward Compat:** Existing `POST /api/mcp` and `server_kind = "external"` servers + `#16` OAuth tests pass unchanged.
- [ ] **SSRF / Scheduler Guard:** Outbound `/test`, `/sync`, and scheduler skip `server_kind == "hosted"` (return `400` on manual outbound `/sync`).
- [ ] **Tenant Isolation:** `POST /api/mcp/{tenant_slug}/{server_slug}` resolves tenant deterministically; cross-tenant API key/JWT returns `403`.
- [ ] **Inbound OAuth:** Valid JWT verified via `jwks_url`+`issuer`+`audience` (or opaque token via `introspection_url`) allows matching scopes and fails closed (`401`/`403`) on bad signature, expired token, wrong `iss`/`aud`, unreachable JWKS, or missing scope.
- [ ] **Many-to-Many Scopes:** Same internal tool attached to 2 hosted servers with different `required_scopes` enforces each server's own binding independently.
- [ ] **Exact Scope Matching:** Order-independent subset match; no implicit wildcard expansion (`tickets/*` does not satisfy `tickets/write`).
- [ ] **MELT Verified:** Every `tools/list` and `tools/call` emits structured log, `telemetry_span`, and masked audit event (zero raw tokens/secrets).

## 8. Impacted Modules (No Drift Checklist)

| Module / File | Impact | Change |
| --- | --- | --- |
| `backend/app/models/db_models.py` | Low (additive) | Add `server_kind`, `require_auth_for_list` on `McpServerDB`; optional `issuer`/`audience`/`jwks_url`/`introspection_url` on `McpOAuthAppDB`; add `McpServerToolBindingDB`. |
| `backend/app/api/studio/mcp_servers_service.py` | Low (additive) | Pass `server_kind` & `require_auth_for_list` through; skip outbound host/SSRF validation when `server_kind == "hosted"`. |
| `backend/app/api/studio/mcp_discovery_service.py` | Minimal (safety) | Filter `server_kind == "external"` in `/test`, `/sync`, and auto-sync scheduler. |
| `backend/app/api/studio/hosted_mcp_service.py` | New | Tool bindings CRUD, inbound OAuth validation (JWKS / introspection), exact scope check, hosted `tools/list` & `tools/call`. |
| `backend/app/api/studio/router.py` | Low (additive) | Add `/mcp-servers/{server_id}/bindings` routes + granular RBAC check. |
| `backend/app/api/mcp/router.py` | Low (additive) | Add `POST /api/mcp/{tenant_slug}/{server_slug}` with MELT (`telemetry_span`, logs, audit). Legacy `POST /api/mcp` untouched. |
| `frontend/app/studio/mcp/page.tsx` & `StudioHostedMcpDrawer.tsx` | Low (additive) | `+ Create Hosted MCP Server` button, `Hosted`/`External` badge, tool binding & scope drawer, in-UI test tab. |
| `epic/epic_mcp_hub.md` | Doc sync | Cross-reference `EPIC-MCP-HOSTED-001` (external MCP registry unchanged). |

## 7. Stories (To Be Synced to GitHub Issues Upon Confirmation)

| Story | Deliverable |
| --- | --- |
| `STORY-HOSTED-MCP-001` | Spec confirmation (this doc) |
| `STORY-HOSTED-MCP-002` | `hosted_mcp_servers` & `hosted_mcp_server_tools` DB models + CRUD APIs (`/api/studio/hosted-mcp-servers`) |
| `STORY-HOSTED-MCP-003` | Runtime `POST /api/mcp/{slug}` handler (`tools/list` with scopes, fail-closed `tools/call`, MELT spans & audit) |
| `STORY-HOSTED-MCP-004` | Studio `/studio/mcp` UI (`+ Create New MCP Server`, attach tools + per-binding scopes, copy endpoint, in-UI tester) |
| `STORY-HOSTED-MCP-005` | Backend pytest + Playwright E2E coverage (multi-server, same tool with different scopes, `require_auth_for_list`, MELT assertions) |

---

## 7. Confirmed Decisions
1. **Endpoint URL:** `POST /api/mcp/{tenant_slug}/{server_slug}` (no `.mcp` suffix).
2. **Table Design:** Reuse `mcp_servers` (`server_kind = external | hosted`, `require_auth_for_list`) + 1 new join table `mcp_server_tool_bindings`.
3. **Inbound OAuth Validation:** Optional `issuer`, `audience`, `jwks_url` (JWT) or `introspection_url` (opaque) on `mcp_oauth_apps`; fail closed.
4. **Backward Compatibility:** Legacy `expose_to_mcp` boolean & `POST /api/mcp` remain untouched.
