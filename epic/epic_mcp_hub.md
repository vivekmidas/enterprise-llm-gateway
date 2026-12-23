# EPIC-MCP-001: Unified MCP Hub

**Status:** Planned (Backlog)
**Tracking Issue:** [#10](https://github.com/vivekmidas/enterprise-llm-gateway/issues/10)
**Related Epic:** `EPIC-RESOURCE-001` (Base Nodes, Tier-2 Tools, Read-Only Context Resources, `/studio/mcp`)
**Scope Decision:** Remote HTTP MCP servers only for v1 (no local command-line/stdio servers).

---

## 1. Vision & Goals

Provide **one unified MCP governance hub** in Studio where admins can:
1. **Expose our own Gateway MCP server** — let external MCP clients (e.g., Claude, Cursor, partner apps) discover and invoke approved tenant tools and read-only context resources.
2. **Connect external MCP servers** — register **generic (shared)** servers (System Admin) and **tenant-scoped** servers (Tenant Admin / System Admin).
3. **Control every tool independently** — decide per tool whether it is:
   - Enabled for **Agents** (internal use)
   - Exposed via **our Gateway MCP** (external use)
4. **Test everything from the UI** — test connections, sync discovered tools/resources, and execute test tool calls right inside Studio.

---

## 2. Personas & Permissions

| Persona | Capabilities |
| --- | --- |
| `system_admin` | Add, edit, enable/disable, remove, sync, and test **generic (shared)** MCP servers across tenants. View, modify, and enable/disable **any tenant's** MCP servers. |
| `tenant_admin` | Add, edit, enable/disable, remove, sync, and test their **own tenant's** MCP servers. Enable/disable specific MCP servers (generic or tenant) and specific tools for their tenant's agents and external Gateway MCP exposure. |
| `workflow_designer` | Browse and bind **enabled** MCP tools to Agents (with optional HITL approval). Cannot create/edit MCP server credentials. |
| `tenant_user` | Interact with Agents that use approved MCP tools. Cannot manage MCP servers or exposure settings. |

---

## 3. Stories, GitHub Issues & Feature Branches (1:1 Mapping)

No requirement is implemented until its GitHub Issue exists and work starts on its dedicated branch.

| Story ID | GitHub Issue | Branch | Outcome |
| --- | --- | --- | --- |
| `STORY-MCP-001` | [#10](https://github.com/vivekmidas/enterprise-llm-gateway/issues/10) | `feat/10-mcp-hub-spec` | Epic, personas, governance rules, and acceptance criteria aligned. |
| `STORY-MCP-002` | [#11](https://github.com/vivekmidas/enterprise-llm-gateway/issues/11) | `feat/11-external-mcp-registry` | External MCP server registry (generic System Admin + tenant-scoped), encrypted credentials, enable/disable toggles, tenant isolation. |
| `STORY-MCP-003` | [#12](https://github.com/vivekmidas/enterprise-llm-gateway/issues/12) | `feat/12-mcp-discovery-ui-test` | In-UI Test Connection, Sync/Discover tools & resources, live Test Tool Call runner, and per-tool toggles for Agent vs. Gateway MCP exposure. |
| `STORY-MCP-004` | [#13](https://github.com/vivekmidas/enterprise-llm-gateway/issues/13) | `feat/13-agent-mcp-tools` | Designers bind approved MCP tools to Agents with accurate input guidance, optional HITL gates, fail-closed disable enforcement, and trace logging. |
| `STORY-MCP-005` | [#14](https://github.com/vivekmidas/enterprise-llm-gateway/issues/14) | `feat/14-gateway-mcp-exposure` | Polished self-service Gateway MCP exposure (endpoint info, copy-ready client setup snippets, API key guidance, independent tools/resources toggles, in-UI self-test). |
| `STORY-MCP-006` | [#15](https://github.com/vivekmidas/enterprise-llm-gateway/issues/15) | `feat/15-mcp-gateway-federation` | Optional re-export of approved external MCP tools through our single Gateway MCP endpoint with collision-free namespacing, tenant isolation, and audit tracing. |
| `STORY-MCP-007` | [#16](https://github.com/vivekmidas/enterprise-llm-gateway/issues/16) | `feat/16-mcp-oauth2` | OAuth 2.0 authentication (`clientId`/`clientSecret`, browser consent, encrypted token refresh/revoke) for Gmail / Google Workspace & other OAuth MCP servers. |
| `STORY-MCP-008` | [#17](https://github.com/vivekmidas/enterprise-llm-gateway/issues/17) | `feat/17-mcp-stdio-sandbox` | Sandboxed local `stdio` MCP servers (e.g., `npx @playwright/mcp@latest`), System Admin only, command/env allowlists, default OFF. |

---

## 4. Rollout Order

`#10 (Spec)` → `#11 (Registry)` → `#12 (Discovery & UI Test)` → `#13 (Agents)` → `#14 (Gateway Exposure Polish)` → `#15 (Federation)`

---

## 5. Key Guardrails & Empty/Error States

- **Fail Closed:** Disabling an MCP server or a specific tool immediately blocks Agent execution and hides it from external MCP clients.
- **Generic Server Opt-In Default:** When a System Admin adds a generic (shared) MCP server, it defaults to **disabled (OFF) per tenant** until a Tenant Admin explicitly enables it for their tenant (e.g., after testing). A generic server is usable by a tenant only when **both** the System Admin global toggle **and** the tenant's opt-in toggle are ON.
- **Per-Tenant Credential Override:** Tenant Admins can supply their own encrypted auth credentials (auth type, header name, secret/token) on a generic MCP server, overriding the generic server's default credentials solely for their tenant.
- **Secret Protection:** Auth tokens/API keys are encrypted at rest, never shown in plain text after saving, and masked in all traces.
- **Host/Tool Allowlists:** Unauthorized target hosts or disallowed remote tools are blocked with clear UI/error feedback.
- **Health Visibility:** Each server clearly displays status (`healthy`, `degraded`, `error`, `untested`) and last-synced timestamp.
- **Empty States:** Studio guides admins to connect their first MCP server, sync tools, or expose internal tools/resources.

---

## 6. STORY-MCP-002 Detailed Spec (Issue #11)

**Branch:** `feat/11-external-mcp-registry`

### Confirmed Product Decisions
1. **All new MCP servers default OFF:** Both **generic** and **tenant** MCP servers start disabled (`OFF`) on creation. Admins must explicitly enable them after reviewing/testing (generic servers also require per-tenant opt-in).
2. **Tenant credential override (all-or-nothing):** Tenant Admins can override auth settings on generic MCP servers for their own tenant without affecting the global default or other tenants. Overrides are **all-or-nothing** (`inherit global` vs. full `override: auth type + header name + secret`), never mixed field-by-field.
3. **Global toggle vs. tenant opt-in preservation:** When System Admin turns a generic server globally OFF, each tenant's opt-in preference is **preserved** (UI shows `"Disabled globally by System Admin"`), so restoring global ON resumes prior opted-in tenants safely.
4. **System Admin override authority:** System Admin can always **force-disable/revoke** any tenant's opt-in or credential override. Force-enabling on behalf of a tenant is allowed only with an explicit audit reason tag (never silently).
5. **v1 Generic visibility:** Every generic server is visible (OFF) to all tenants. Restricted per-tenant visibility/plan allowlists are deferred post-v1.

### Access Matrix
- `system_admin`: Create/edit/delete/globally toggle **generic** servers; view/create/edit/delete/toggle **any tenant's** servers; force-disable tenant overrides (force-enable requires explicit reason + audit event).
- `tenant_admin`: Create/edit/delete/toggle **own tenant's** servers; enable/disable and set/reset **own tenant's** credential override on generic servers. Cannot widen `Allowed Hosts` on generic servers. Cannot infer other tenants' servers, slugs, or opt-in status.
- `workflow_designer`: Read-only view of **effectively enabled** servers (`global ON` AND `tenant ON` for generic; `ON` for tenant). Never sees auth configuration, credential overrides, or host allowlists.
- `tenant_user`: No access to MCP server registry or credentials.

### Server Fields & Validation Rules
- **Core:**
  - `Name` (required, editable)
  - `Slug` (required, immutable; unique per `(scope)` for `generic` and per `(tenant, scope)` for `tenant` — no cross-tenant slug leakage)
  - `Description` (optional, editable)
  - `Scope` (`Generic` / `Tenant`, immutable)
  - `Tenant` (auto for Tenant Admin / selectable for System Admin, immutable)
  - `Endpoint URL` (required, editable; must be `https://` whenever auth ≠ `none`, plain `http://` only allowed when auth is `none` or explicit dev-mode config flag is enabled)
  - `Allowed Hosts` (optional input, **defaults to the exact `Endpoint URL` host**; must always cover the `Endpoint URL` host; exact hostname match, lowercase)
- **Authentication:**
  - `Auth Type` (`none` / `bearer` / `api_key_header`)
  - `Auth Header Name` (only shown/used when `Auth Type = api_key_header`, default `X-API-Key`; ignored/hidden for `bearer` and `none`; validated against strict header-name format + reserved denylist blocking `Host`, `Content-Length`, `Transfer-Encoding`, `X-Forwarded-*`, `Cookie`, `Authorization` override, and Gateway-internal tenant/identity headers)
  - `Auth Secret / Token` (encrypted at rest, never returned in plain text, replace-only; blank on edit keeps existing; **switching Auth Type to `none` immediately purges stored ciphertext**)
- **Tenant Override (for generic servers):**
  - `Tenant Enabled` (defaults `OFF`)
  - `Auth Mode`: `inherit global` (default) or `override` (all-or-nothing: auth type + optional header name + secret)
  - Explicit **Reset to Global Default** action purges the tenant's stored override secret
- **System-managed (read-only):**
  - `Health Status`: separate **global** status and **tenant-effective** status (`untested` until `#12`; `#11` allows enabling `untested` servers with a clear warning badge)
  - `Last Synced`: separate **global** and **tenant-effective** timestamps (empty until `#12`)

### Security, Lifecycle & Guardrails
- **URL-Change Credential Protection (Generic Servers):** If System Admin edits a generic server's `Endpoint URL`, all existing tenant opt-ins and credential overrides are **automatically disabled/paused** until each Tenant Admin re-confirms (or re-enters credentials) for the new host. Audit event recorded.
- **SSRF & Self-Loop Contract (`#11` validation + `#12` execution):** Block loopback/localhost, private RFC 1918 networks, link-local/cloud metadata IPs, disallowed HTTP redirects to unlisted hosts, and self-registration of Gateway's own `/api/mcp` endpoint (prevents infinite recursion in `#15`).
- **BYOC Validation:** If a server requires auth (`auth_type != none`) and neither global nor tenant override has a secret configured, block enabling with a clear message.
- **Deletion Semantics:** Hard-delete server row, immediately purge all encrypted secrets (global + tenant overrides), and require a confirmation dialog naming the server and warning that downstream Agent bindings/exposures (`#13`/`#15`) will stop working (fail closed).
- **Federation Namespace Commitment (`#11` → `#15`):** Reserve scope-qualified namespaces for Gateway MCP federation (e.g., generic vs. tenant-scoped prefixes) so a tenant server can never collide with a generic server sharing the same slug.
- **Audit Events:** Log masked audit entries (actor, tenant, server id/slug, action, timestamp, optional reason; **never** secret values) for server create/update/URL-change/delete, secret set/rotate/purge, global/tenant enable/disable, and tenant override set/reset.

### Approved UI Placement (Studio)
- **Sidebar Navigation:** Reuse existing **`MCP Server`** item (`/studio/mcp`) — no new sidebar item.
- **Primary Page (`/studio/mcp`):** Place **External MCP Servers** section directly below the Gateway endpoint banner and above the existing 2-column **Exposed Tools** / **Exposed Resources** grid. Uses existing Studio tenant context, scope/tenant filters, warning badge for `untested` servers, `"Disabled globally by System Admin"` badge when applicable, and slide-over drawers (Add/Edit Server with **Import / Paste `mcpServers` JSON** helper + Tenant Credential Override with **Reset to Global Default**). OAuth blocks show a notice linking to `#16`.
- **Tools Page Placeholder (`/studio/tools` → `base-mcp` tab):** Replace the disabled placeholder action under **Connected External MCP Servers** with a link to manage servers in `/studio/mcp` (single source of truth for CRUD).
- **Overview KPI (`/studio`):** Wire the existing **Tools & MCPs** KPI card's MCP count to the count of **effectively enabled** MCP servers for the active tenant context (tenant-owned enabled + opted-in generic enabled for `tenant_admin`; scoped to selected tenant or total for `system_admin`).
- **Wireframe:** Approved interactive mockup (`mcp_hub_wireframe.html` in conversation artifacts).

### Deferred to `#12`–`#15` (Post-v1 / Later Stories)
- OAuth 2.1 / short-lived token refresh & mTLS
- Secret rotation metadata (`secret_updated_at`, `secret_updated_by`, last-4 fingerprint)
- Tool schema-drift re-approval on sync (`#12`/`#13`)
- Per-tenant/per-server quotas, rate limits, and payload caps (`#12`/`#15`)
- Optional maintenance reason text when System Admin globally disables a server

---

## 7. Telemetry, Audit & Model Autophagy Alerting

Prevent silent quality collapse, recursive self-calling loops, and runaway MCP/Agent feedback cycles ("model autophagy").

### Audit Trail (Starts in `#11`)
- Record masked, immutable audit entries for every config/lifecycle change:
  - Server create / edit / URL change / delete
  - Secret set / rotate / purge (never store raw secret values)
  - Global enable/disable & tenant opt-in/opt-out (including `system_admin` force actions with reason)
  - Tenant credential override set / reset
- Fields: actor, role, tenant, server id/slug/scope, action, timestamp, reason (when applicable), before/after non-secret diff.

### Runtime Telemetry & Provenance (`#12`–`#15`)
- Record per-call telemetry for every outbound MCP call (UI test, Agent tool call, federated `/api/mcp` proxy):
  - Trace ID, correlation ID, parent span, **hop count**, and call chain
  - Source persona/origin (`ui_test`, `agent`, `gateway_mcp_proxy`)
  - Server id/slug/scope, tool name, tenant id
  - **Input & output fingerprints (hashes)** to detect repeated/echoed payloads without logging sensitive content
  - **Content provenance tag** (`external_grounded` vs. `llm_generated` / `synthetic` vs. `unknown`)
  - Latency, status/error code, retry count, and approximate token/cost impact

### Model Autophagy & Loop Detectors
1. **Recursion / Self-Call Cycle Detection:** Track correlation/call-chain + hop count across Gateway and external MCP calls. Reject and alert immediately if a cycle (Gateway → MCP → Gateway) or max-hop limit is hit.
2. **Repetitive / Echo Loop Detection:** Alert when the same tenant/agent/server/tool receives identical or near-identical input/output hashes repeatedly within a short sliding window.
3. **Synthetic Feedback Ratio:** Track the share of MCP-supplied context/tool outputs flagged as `llm_generated` / `synthetic` vs. grounded external data. Alert when synthetic self-consumption crosses a configurable threshold over time.
4. **Latency / Error Spike Anomaly:** Detect abnormal retry storms or failure spikes indicating runaway loops or degraded upstream MCP servers.

### Alerting & Safeguards
- **Severity tiers:** `Warning` (notify admins; keep running) and `Critical` (immediate alert + optional auto-pause / circuit breaker on the offending server or tool).
- **Alert channels:** In-app Studio alert indicator (on `/studio/mcp` health badge & Overview) plus existing notification channels (email/webhook) for `system_admin` and affected `tenant_admin`.
- **Alert payload:** Tenant, server/tool, detector type (`cycle`, `echo_loop`, `synthetic_ratio`, `error_spike`), sample trace ID, hop count, timestamp, and recommended action (`Pause Server`, `Inspect Trace`).

---

## 8. STORY-MCP-003 Detailed Spec (Issue #12)

**Branch:** `feat/12-mcp-discovery-ui-test`
**Status:** Spec Approved (2 rounds internal review passed)

### Confirmed Product Decisions
1. **Generic server catalog scope (Q1):** Single shared global catalog (`server_id`, `name`) + per-tenant toggle overrides. Tenant-override Test/Sync checks connectivity and tenant health **only** (never mutates global catalog or global health).
2. **Missing/removed tools on re-sync (Q2):** Soft-mark `is_stale = true` + `removed_at`, fail closed (cannot run or toggle ON), show `"Missing from upstream"` badge, plus manual **Remove** button. If a missing tool reappears later, clear `is_stale` and keep it `OFF` until re-enabled.
3. **Schema drift on re-sync (Q3):** Canonical SHA-256 `schema_hash` change **auto-pauses both toggles to `OFF`** (`enabled_for_agent = false`, `exposed_via_gateway = false`) with `"Schema changed"` badge requiring explicit admin re-enable.
4. **Generic `exposed_via_gateway` gate (Q4):** Same dual-gate as `enabled_for_agent`: global server ON + tenant server ON + global tool allow ON + tenant tool toggle ON. `tenant_admin` toggles are disabled/blocked if global tool allow is `OFF`.
5. **SSRF & private networks (Q5):** Always block loopback, private RFC 1918, link-local/cloud metadata (`169.254.0.0/16`), CGNAT (`100.64.0.0/10`), benchmark (`198.18.0.0/15`), IPv6 ULA (`fc00::/7`), unspecified, and normalized `/api/mcp` self-loop across all environments. Optional explicit flag `MCP_ALLOW_PRIVATE_NETWORKS=false` (never tied to `ENVIRONMENT`) strictly for local dev/tests; cloud metadata and self-loop remain blocked even when enabled.
6. **Per-server optional auto-sync (default OFF, 24h interval):** `auto_sync_enabled = false` by default per MCP server with `auto_sync_interval_hours = 24` (bounds `1–168h`, e.g. `6h / 12h / 24h / 7d`) so admins can opt in for critical servers and leave non-critical ones manual.
   - `system_admin` controls `auto_sync_*` on generic (global schedule) and any tenant server.
   - `tenant_admin` controls `auto_sync_*` on own tenant servers only (cannot change global schedule on generic servers).
   - Runs the same safe Sync pipeline on enabled due servers, pauses on `endpoint_url` change, uses atomic multi-worker claim (`next_sync_at <= now`), and records masked audit entries with `actor_role: "system_scheduler"`.

### Access Matrix
- `system_admin`: Test, Sync, Test Tool Call (optional `reason` if testing disabled server), schedule auto-sync, toggle global defaults on generic + any tenant overrides, remove stale tools.
- `tenant_admin`: Test, Sync, Test Tool Call on own tenant servers + generic (blocked when `disabled_globally` or override paused after URL change); schedule auto-sync on own tenant servers only; toggle own tenant servers + own tenant overrides on generic.
- `workflow_designer`: Read-only **`View Tools`** drawer showing **effectively enabled** non-stale tools only (`403` on Test/Sync/Call/Toggle/Schedule).
- `tenant_user`: No access (`403`).

### Protocol, Security & Guardrails
- **MCP HTTP lifecycle:** `initialize` (`Accept: application/json, text/event-stream`) → capture `Mcp-Session-Id` & `MCP-Protocol-Version` → `notifications/initialized` → capability-gated `tools/list` / `resources/list` (max 5 pages / 500 items, duplicate-cursor guard) → best-effort `DELETE` teardown. SSE stops immediately on matching JSON-RPC `id`.
- **SSRF & transport:** IP-pinned connect (DNS rebinding defense), `ipv4_mapped` unwrap, reject non-canonical IPv4 literals, reject `3xx` redirects on MCP `POST`, normalized `/api/mcp` prefix + own-host self-loop guard, header isolation, decrypted-secret substring scrubbing on errors/bodies/traces.
- **Timeouts & caps:** Connect `5s`, Read `15s` (Test/Sync) / `30s` (Tool Call), streaming `2 MB` body cap, `64 KB` max `input_schema` and `tools/call` args.
- **URL change cascade (`#11` follow-up included):** Reset `health_status = "untested"`, clear `last_error`/`last_tested_at`/`last_synced_at`, pause `auto_sync_enabled = false`, mark tools/resources stale. For generic servers, also pause tenant overrides (`is_enabled = false`), reset `auth_mode = "inherit"` with `auth_secret_encrypted = None`, clear tenant health/error timestamps, and re-scope `allowed_hosts` to the new host.
- **Audit & telemetry:** Masked config/lifecycle/test/toggle/schedule events in `McpServerAuditLogDB`; structured call telemetry (`trace_id`, `correlation_id`, `parent_span`, `hop_count`, `call_chain`, `retry_count`, `origin: "ui_test"`, input/output SHA-256 hashes, `latency_ms`, `provenance`) for `tools/call`.

### UI Placement (`/studio/mcp`)
- Compact server rows with health pill (tooltip: `last_error` + timestamps), **Test**, **Sync**, and **`Tools`** (or **`View Tools`** for `workflow_designer`).
- Per-server drawer with explicit context badge (`Global Default` vs. `Tenant: <name>`), auto-sync toggle (`Off` by default, `24h` selector, next run time), **Tools** & **Resources** tabs, `"Pending #15"` tag on `Gateway MCP` toggle, stale **Remove** action, and **Tool Test Runner** (auto-generated form + Raw JSON fallback, safe `text`/`image`/`resource` rendering, `isError` vs protocol error, warning banner + **`Run Live Tool Call`**).

### Acceptance Criteria (Issue #12)
- [ ] Health status (`healthy` / `degraded` / `error` / `untested`) with `last_error`, `last_tested_at`, `last_synced_at`.
- [ ] Full MCP handshake + `Mcp-Session-Id` + `DELETE` teardown without running tools.
- [ ] Capability-gated, paginated, race-safe Sync persisting tools and read-only resources.
- [ ] New tools default `OFF`; schema drift auto-pauses; missing tools soft-mark `is_stale` with manual Remove.
- [ ] Optional per-server auto-sync (`OFF` default, `24h` interval) for critical servers; `system_admin` (generic + tenant) and `tenant_admin` (own tenant).
- [ ] URL change resets health, pauses auto-sync, marks tools/resources stale, resets generic tenant overrides.
- [ ] In-UI tool tester supports form + Raw JSON, safe rendering, `isError` vs protocol error, latency & `trace_id`.
- [ ] Per-tool `Agent` vs `Gateway MCP [Pending #15]` toggles persist and enforce dual-gate tenant isolation.
- [ ] `workflow_designer` sees read-only `View Tools` drawer only (`403` on mutations/tests).
- [ ] IP-pinned SSRF, 3xx rejection, self-loop guard, streaming `2 MB` cap, secret scrubbing, masked audit & telemetry enforced.
