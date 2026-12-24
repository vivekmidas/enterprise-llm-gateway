# Epic: System & Tenant Admin Execution Dashboard (`EPIC-DASHBOARD-001`)

**Epic ID:** `EPIC-DASHBOARD-001`
**Status:** Confirmed — OpenAI Review Incorporated (`gpt-4o`)
**Related Epics:**
- [epic_workflow_observability_control.md](./epic_workflow_observability_control.md) (`EPIC-OBS-001`)
- [epic_tenant_scoped_logging.md](./epic_tenant_scoped_logging.md)

---

## 1. Business Objective & Scope

Rechristen the admin landing overview experience to **Dashboard** and unify operational execution visibility for **System Admins** (fleet-wide across all tenants) and **Tenant Admins** (strictly scoped to their own tenant).

- **Phase 1 (Immediate Delivery — 24-Hour Window):** Real-time and near-real-time execution timeseries, stacked tool/agent activity, error rate & failure breakdown, latency/tool execution time charts, KPI strip, token/cost & guardrail triggers, and click-to-trace drill-down. Uses the existing 24-hour trace retention window.
- **Phase 2 (Specced & Ticketed — Deferred Delivery):** Long-term metric retention (7d/30d+ rollups) and Response Quality & Drift tracking (deterministic structural checks, retrieval grounding signals, sampled async LLM-as-a-judge evaluation, human feedback, and per-tenant baseline drift alerts).

---

## 2. Drift Check & Existing Surface Alignment

- Existing observability traces use Redis with a 24-hour TTL and role-scoped indexing (`traces:index`, `customer:{customer_id}:traces:index`, `user:{user_id}:traces:index`) for **live in-flight debugging, stop, and replay**.
- **Storage Decision (MySQL Primary, Redis Live/Cache):**
  - **MySQL** is the canonical backing store for **Metrics / KPI** execution & tool-invocation telemetry (both Phase 1 `24h` and Phase 2 `7d`/`30d`+ retention).
  - Structured, indexed summary tables (`workflow/agent executions` + `tool invocations`) are kept separate from large raw prompt/output JSON payloads so queries stay fast and tables stay lean.
  - Writes are **non-blocking / async** (never stalling or failing live LLM execution).
  - Start with **composite indexes + time-based range partitioning** (daily/monthly on timestamp) before considering read replicas or sharding.
  - **Redis** remains strictly for live in-flight run state, streaming/replay debugging, and optional short-TTL (`15s`–`60s`) caching of aggregated dashboard responses.
- Route permissions in code define `/admin/metrics` (`admin:metrics:view`, label `"Metrics & Telemetry"`), though it may not be surfaced as a visible tab in the user's current sidebar configuration. Separately, `"Overview"` belongs to **Studio Overview** (workflow/agent quick launch).
- **Locked Placement & Default Landing Decision:**
  - Add a dedicated first-class **Metrics / KPI** (`/admin/metrics`) entry in the Admin sidebar for System Admin & Tenant Admin (consolidated Admin telemetry destination).
  - Keep **Overview** as the default landing page for now (Studio Overview untouched).
- **Locked Label:** **Metrics / KPI**.

---

## 3. Personas & Permission Boundaries

| Persona | Dashboard Access | Data Scope | Restrictions |
| --- | --- | --- | --- |
| `system_admin` | Full Dashboard + Fleet widgets | Global across all tenants; optional tenant filter dropdown | Cannot bypass audit logging when viewing tenant traces |
| `tenant_admin` | Full Dashboard (excluding Fleet/noisy-neighbor widgets) | Strictly own `customer_id` | Cannot query, filter, or infer any other tenant's data |
| `workflow_designer` | No Admin Dashboard access (uses Studio/own traces) | N/A | Denied with `403` on admin dashboard APIs |
| `tenant_user` | No Admin Dashboard access | N/A | Denied with `403` on admin dashboard APIs |

---

## 4. Phase 1 Functional Specification (24-Hour Window)

### 4.1 Global Header Controls & Time Bucketing
- **Time Range Dropdown (default: `24h`):**
  - Options: `30m`, `1h`, `6h`, `12h`, `18h`, `24h`.
  - Auto-bucket granularity:
    - `30m` / `1h` → 1-minute buckets
    - `6h` → 15-minute buckets
    - `12h` / `18h` → 30-minute buckets
    - `24h` → 1-hour buckets
- **Filters:**
  - Tenant selector (`system_admin` only; defaults to `All Tenants`).
  - Workflow / Agent filter.
  - Tool / MCP server multi-select filter.
  - Status (`Completed`, `Running`, `Failed`, `Stopped`).
  - Environment (`Production`, `Sandbox`).
- **Auto-Refresh Toggle:** `Off`, `15s`, `60s` (paused automatically when tab is hidden).

### 4.2 KPI Summary Strip
Displayed at top of Dashboard for the selected time window:
1. **Total Executions** (with delta vs. prior equal window when available inside 24h).
2. **Error Rate %** (failed executions ÷ total terminal executions).
3. **P95 Execution Time** (end-to-end latency).
4. **Active / Running Now** (live in-flight count).
5. **Tokens & Estimated Cost** (prompt + completion totals).
6. **Pending HITL Approvals** (current backlog count).

### 4.3 Time-Series Charts & Widgets
1. **Executions Over Time (Primary Timeseries):**
   - Count on Y-axis, time on X-axis.
   - Stacked by status (`Completed`, `Running`, `Failed`, `Stopped`).
   - Clicking a bucket filters the execution table below to that window.
2. **Tool & Agent Activity Over Time (Stacked Bar):**
   - Always rendered as a **stacked bar chart** (preferred design).
   - Invocation count on Y-axis, time on X-axis, stacked by Tool (with Agent/Tool dimension toggle).
3. **Error Rate & Failure Breakdown:**
   - Error rate % timeseries line chart over the selected window.
   - Companion breakdown of top failure causes: upstream timeout, provider `429` rate limit, auth/API key error, tool execution error, schema/contract validation error.
4. **Response / Execution Time (Latency):**
   - End-to-end execution duration timeseries (`P50`, `P95`, `P99` lines).
   - **Agent & Tool Execution Time Chart:** Multi-line timeseries showing the **top 5 slowest tools** (or agents, via toggle) by default, paired with a **tool multi-select dropdown** to isolate or compare specific tools without visual clutter. Includes `P50` / `P95` toggle.
5. **Token Usage & Guardrail Triggers:**
   - Stacked prompt vs. completion token trend and estimated cost.
   - Content-guard / PII redaction / block event counts over time.
6. **System Admin Fleet Panel (`system_admin` only):**
   - Top tenants by volume, error rate, and token cost ("noisy neighbor" view).
   - Upstream LLM / MCP provider health (error rate and P95 latency per provider).
7. **Change Annotations:**
   - Vertical markers on timeseries indicating workflow/prompt/model publish events within the window (when event metadata exists).

### 4.4 Loading, Empty & Error States
- **Loading:** Skeleton placeholders for KPI cards and each chart independently (slow widget must not block the whole page).
- **Empty State:** Explicit message for selected window/filters (e.g., *"No executions in the last 6 hours matching these filters"*) with one-click **Reset Filters** / **Switch to 24h** CTA.
- **Partial / Full Error State:** Clear retry action per panel; never silently display zeros as real data when telemetry/Redis is unreachable.

---

## 5. Phase 2 Functional Specification (Retention, Quality & Drift)

> **Status:** Specced and ticketed here for roadmap continuity; deferred until after Phase 1 ships.

### 5.1 Long-Term Metric Retention (7d / 30d / 90d)
- Build hourly/daily pre-aggregated rollup tables on **MySQL** (same storage engine as Phase 1) and retain time-range partitions beyond the Phase 1 `24h` window.
- Extend time-range dropdown with `7d`, `30d`, and custom range once rollups are live.
- Enforce per-tenant retention policy and deletion/archival compliance (GDPR/tenant offboarding purges tenant partitions/rows).
- Keep large raw prompt/output payloads separated from structured metric tables (shorter TTL or object storage later) so costs stay predictable.

### 5.2 Response Quality Tracking (Layered Approach)
1. **Layer 1 — Deterministic & Structural Signals (100% of traffic, zero extra LLM cost):**
   - Output schema/contract validation pass rate.
   - Tool-call success & retry rates.
   - Citation presence rate (when retrieval ran).
   - Refusal/fallback rate and abnormal response length shifts.
   - Content-guard / PII trigger rate.
2. **Layer 2 — Retrieval & Grounding Signals (RAG / Knowledge Base flows, zero extra LLM cost):**
   - Retrieval similarity score distribution.
   - Empty / low-confidence retrieval rate ("no context found").
   - Citation-to-retrieved-chunk overlap check.
3. **Layer 3 — Async Sampled LLM-as-a-Judge (opt-in per tenant/workflow, extra token cost):**
   - Executed asynchronously after response delivery (zero user-facing latency impact).
   - Configurable sample rate (e.g., 5–10% or 100% for flagged/high-risk workflows).
   - Scores **Groundedness / Faithfulness**, **Answer Relevance**, and **Unsupported Claim / Hallucination flag**.
   - Opt-in control so tenants control both payload evaluation consent and token spend.
4. **Layer 4 — Human Feedback & Outcomes:**
   - Thumbs up/down, user edit/override rate, and escalation-to-human rate.

### 5.3 Drift Detection & Alerting
- Compare rolling current window (e.g., 24h) against a **per-tenant rolling baseline** (e.g., prior 7d or previous published version).
- Detect statistically significant shifts in:
  - Groundedness / relevance scores
  - Input topic/intent distribution
  - Tool-selection frequency mix
  - Refusal/fallback rate, error rate, and response length
- Strictly **no cross-tenant baseline pooling** to preserve tenant data isolation.

---

## 6. Planned Ticket / Story Breakdown

Create 1 GitHub Issue and 1 branch (`feat/<issue>-<slug>`) per slice once this epic is confirmed:

### Phase 1 Tickets
1. **`DASH-P1-01`: MySQL Execution & Tool Telemetry Schema + Async Writer** — Add indexed, partition-ready structured MySQL tables for execution summaries and tool invocations (separate from large raw JSON blobs) with non-blocking async writes; composite indexes on `(customer_id, started_at)`, `(customer_id, status, started_at)`, and `(customer_id, tool_name, started_at)`. Keep Redis strictly for live state/replay.
2. **`DASH-P1-02`: Aggregated Timeseries & KPI Backend API** — Role-scoped SQL endpoints returning bucketed executions, stacked tool/agent counts, error breakdown, latency percentiles (`P50`/`P95`/`P99` overall + per-tool/agent), tokens/cost, guardrail counts, and System Admin fleet metrics (`30m`–`24h`), with short-TTL Redis query cache, polling rate limits (`429`), and cross-tenant audit logging.
3. **`DASH-P1-03`: Admin Metrics / KPI Entry & Shell** — Surface dedicated **Metrics / KPI** (`/admin/metrics`) sidebar entry (keeping **Overview** as default landing page), implement global filter bar (`24h` default dropdown, secondary filters, auto-refresh), KPI summary strip, and skeleton/empty/error states.
4. **`DASH-P1-04`: Core Timeseries & Stacked Tool Activity Charts** — Executions Over Time (stacked by status), Tool & Agent Activity (**stacked bar**), click-to-filter drill-down to trace list, and change annotations.
5. **`DASH-P1-05`: Error Rate, Latency & Tool Execution Time Charts** — Error rate % + failure breakdown, P50/P95/P99 latency trend, and multi-line Agent/Tool execution time chart (top-5 default + tool multi-select dropdown).
6. **`DASH-P1-06`: Token/Cost, Guardrails & System Admin Fleet Widgets** — Token/cost chart, PII/content-guard trend, and `system_admin`-only tenant leaderboard + provider health panel.
7. **`DASH-P1-07`: E2E & Policy Verification Suite** — Backend pytest + RBAC/tenant-isolation/audit/rate-limit tests + Playwright/Cucumber coverage mapped to `qa/coverage-matrix.yaml`.

### Phase 2 Tickets (Backlog)
8. **`DASH-P2-01`: Long-Term MySQL Metric Rollups & Retention (>24h)** — Hourly/daily persistent rollup tables, automated partition pruning, `7d`/`30d` dropdown ranges, tenant deletion/TTL policies.
9. **`DASH-P2-02`: Quality Layer 1 & Layer 2 Signals** — Deterministic structural checks & RAG retrieval/citation grounding metrics surfaced on Metrics / KPI.
10. **`DASH-P2-03`: Opt-In Async LLM-as-a-Judge Evaluator (Layer 3)** — Per-tenant/workflow sampling config, async judge queue, groundedness/relevance timeseries, cost tracking, and flagged trace review queue.
11. **`DASH-P2-04`: Human Feedback Signals (Layer 4) & Per-Tenant Drift Alerts** — Feedback capture, 7d/version baseline comparison, drift detection alerts, and version correlation markers.

---

## 7. Atomic, Testable Acceptance Criteria (`qa/coverage-matrix.yaml`)

| ID | Phase | Persona | Criticality | Polarity | Criterion | Runner |
| --- | --- | --- | --- | --- | --- | --- |
| `DASH-001` | P1 | `system_admin` | critical | positive | Dashboard loads with `24h` default window, renders KPI strip, executions timeseries, and stacked tool activity bar chart across all tenants; switching tenant filter scopes all panels. | cucumber |
| `DASH-002` | P1 | `tenant_admin` | critical | positive | Dashboard loads strictly own tenant's data across `30m`, `1h`, `6h`, `12h`, `18h`, and `24h` presets with accurate bucket granularity. | cucumber |
| `DASH-003` | P1 | `tenant_admin` | critical | negative | Attempting to query another tenant's `customer_id` via API returns `403` / ignores override and never leaks cross-tenant counts, tool names, or errors. | pytest |
| `DASH-004` | P1 | `tenant_user` | critical | negative | Non-admin (`tenant_user`, `workflow_designer`) accessing admin dashboard route or APIs is denied (`403` / redirect). | cucumber |
| `DASH-005` | P1 | `system_admin` | important | positive | Stacked bar chart displays tool/agent invocation counts on Y-axis over time on X-axis; toggling Agent vs. Tool dimension updates stacks cleanly. | playwright |
| `DASH-006` | P1 | `tenant_admin` | important | positive | Error rate % chart and failure cause breakdown match terminal run outcomes; latency chart renders P50/P95/P99; tool execution time multi-line chart defaults to top 5 tools and supports multi-select filtering. | playwright |
| `DASH-007` | P1 | `tenant_admin` | important | positive | Clicking a time bucket filters the underlying execution list to that bucket's window and links to the trace viewer. | playwright |
| `DASH-008` | P1 | `all` (admins) | important | negative | Empty window renders explicit empty state with reset action; telemetry/Redis failure renders panel error state with retry (never silently shows `0` as real data). | playwright |
| `DASH-009` | P2 | `tenant_admin` | important | positive | With Phase 2 rollups enabled, `7d` and `30d` presets return aggregated historical metrics; tenant deletion removes that tenant's rollups. | pytest |
| `DASH-010` | P2 | `tenant_admin` | important | negative | Async LLM-as-a-judge evaluation does not run when opted out, never pools another tenant's data into drift baselines, and never adds synchronous latency to execution responses. | pytest |
| `DASH-011` | P1 | `system_admin` | critical | positive | Cross-tenant dashboard filtering or trace drill-down by `system_admin` records an audit log entry with actor, target `customer_id`, and timestamp. | pytest |
| `DASH-012` | P1 | `tenant_admin` | important | negative | Dashboard polling exceeding configured endpoint rate limit returns `429` with retry hint and does not degrade workflow execution traffic. | pytest |
| `DASH-013` | P1 | `all` (admins) | important | positive | Simulated DB/telemetry outage returns structured `503` panel error state (never fabricated zeros) and recovers automatically on retry; Redis cache outage falls back cleanly to MySQL without blocking live execution. | playwright |

---

## 8. Enterprise Gateway Impact Check

- **AuthZ / RBAC:** New/extended dashboard read endpoints must enforce `require_permission` for admin roles (`system_admin`, `tenant_admin`). System Admin tenant selector must be ignored/rejected for `tenant_admin`.
- **Tenant Isolation (SQL + Redis + Qdrant):** Every aggregation query and cache key must be partitioned by `customer_id` (or global admin scope only for verified `system_admin`). Phase 2 drift baselines and judge prompts must remain strictly single-tenant.
- **Audit Logging:** Log System Admin cross-tenant drill-downs into specific customer traces per existing observability policy.
- **Rate / Cost Quota Impact:** Dashboard polling (`15s`/`60s` auto-refresh) must use lightweight **MySQL-aggregated** endpoints backed by optional short-TTL (`15s`–`60s`) Redis query caching, enforce explicit read rate limits (`429` on abuse), and pause on hidden tabs to prevent read amplification. Avoid large raw JSON payloads in indexed metric tables; use composite indexes + time-based range partitioning before read replicas or sharding. Phase 2 LLM-as-a-judge must be explicitly budgeted and capped per tenant.
- **Expected Failure Modes:**
  - MySQL/telemetry query outage or timeout → return structured `503`/panel error state with retry; never return fabricated zero metrics.
  - Async telemetry write failure → log warning/metric and degrade gracefully without blocking or failing the live LLM execution.
  - Redis cache outage → fall back transparently to indexed MySQL query (with rate limiting active).
  - Upstream provider `429`/`500` or timeout → surfaced accurately in Error Breakdown and Provider Health widgets rather than dropped.
  - High tool cardinality → capped top-N stacking (e.g., top 8 tools + `Other`) and top-5 default lines to prevent browser rendering stalls.

---

## 9. Confirmation Status & Next Steps

1. **Confirmed Decisions:** Label set to **Metrics / KPI**; **Overview** remains default landing page for now; dedicated Admin entry consolidated at `/admin/metrics`; **MySQL** is the primary backing store for execution & tool telemetry (Redis strictly for live state + short-TTL query caching).
2. **External Review (Done):** Reviewed via OpenAI `gpt-4o-2024-08-06`. Incorporated pre-aggregated/indexed bucket guidance, explicit dashboard polling rate limits, cross-tenant `system_admin` audit logging (`DASH-011`), rate-limit validation (`DASH-012`), and outage/recovery verification (`DASH-013`).
3. **Next Step — Issue Creation:** Create GitHub Issues for Phase 1 (`DASH-P1-01`..`07`) and Phase 2 (`DASH-P2-01`..`04`) before starting `DASH-P1-01` on a dedicated feature branch.
