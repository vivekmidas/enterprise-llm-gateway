# Spec: `#57` Service Management — Stream-to-Incident AIOps Pipeline

> **Issue:** [#57](https://github.com/vivekmidas/enterprise-llm-gateway/issues/57)  
> **Branch:** `feat/57-itsm-stream-incident`  
> **Parent Epic:** `EPIC-SHOWCASE-001`  
> **Priority:** P1  
> **Pattern:** **Hybrid — Deterministic DAG Workflow wrapping a bounded AI Investigator Agent**

---

## 1. Goal & Why Hybrid Wins

Listen to high-velocity operational telemetry/log streams (Kafka or compatible replay simulator), suppress alert storms and transient blips **deterministically before spending LLM tokens**, investigate genuine anomalies against internal ops runbooks with citations, gate risky actions behind human approval (`approval_gate`), and dispatch structured incident alerts across channels.

- **DAG owns:** Ingestion, schema validation, deduplication, sliding-window anomaly/threshold gating, routing, dry-run guards.
- **Agent owns (only after gate passes):** Root-cause hypothesis, correlating runbook passages, severity justification, recommended remediation steps.

---

## 2. Existing Assets Reused vs. New Nodes / Connectors Needed

### Reused (Already in Repo)
| Existing Node / Module | Role in Pipeline |
| :--- | :--- |
| `scheduler_agent` (`TRIGGER`) | Already exists (`cron` / `interval` / `once`) — optional periodic health/heartbeat sweep if needed. |
| `api_webhook_agent` (`TRIGGER`) | HTTP ingestion fallback for webhook-based log shippers (Datadog, Alertmanager, Fluent Bit). |
| `rag_node` / Knowledge Retrieval | Queries tenant-scoped `ops_runbooks` KB with source citations. |
| `generic_llm_agent` / LLM nodes | Runs bounded AI Investigator Agent to emit structured RCA JSON. |
| `approval_gate` | Pauses Sev-1 / remediation actions into `PendingActionDB` (fail-safe: never auto-approves on timeout). |
| `email_notification_node` / `webhook_notification_node` / `log_notification_node` | Dispatches enriched alerts with `dry_run` support. |
| `custom_rule_guard` / `output_guard` | Prevents secret/PII leaks in outbound alerts and enforces structured RCA contract. |

### New Nodes / Connectors Needed
| New Component | Type | Purpose & Contract |
| :--- | :--- | :--- |
| **`stream_consumer_trigger`** | `TRIGGER` | Consumes events from Apache Kafka (`bootstrap_servers`, `topic`, `group_id`, `max_batch_size`, `poll_window_ms`) **OR** `mode="simulator"` reading a local JSONL file/buffer for CI & demos without Kafka infrastructure. Emits `{ source, topic, partition, offset, events[], batch_id, received_at }`. |
| **`stream_gate`** *(reusable across `#57`, `#59`, `#62`, `#64`)* | `NODE` (Deterministic) | Single reusable filter + sliding-window deduplicator + anomaly/spike gate. Replaces niche per-domain filter nodes. Supports: rule-based drop/keep filters (e.g., drop `level == "INFO"` or spam regex), group-by/hash dedup + cooldown TTL, and repeat-count / z-score spike gating. Outputs: `{ passed: bool, items[], suppressed_count, dedup_ratio, anomaly_score, spike_type, reason }`. |
| **ITSM Ticket Connector *(Phase 2 / Optional MCP)*** | `MCP_TOOL` | Jira Service Management / ServiceNow / PagerDuty create/dedupe/update via `dedup_key` (tracked separately in `#58` / MCP Hub). Not required to complete `#57` dry-run showcase. |

---

### Node Contracts, Error Handling & Versioning (Round 1 Hardening)

- **`stream_consumer_trigger` (`version: "1.0.0"`, `input_contract`/`output_contract` `version: "1.0"`):**
  - *Kafka mode (`mode="kafka"`):* Exponential backoff reconnect (`initial_delay=1s`, `max_delay=30s`, `max_retries=5`), per-message schema validation (invalid items routed to `dead_letter[]` with `{ raw_payload, error, offset, partition }`), **at-least-once offset commit** executed *only* after downstream `stream_gate` handoff succeeds or DLQ write completes. Lazy-imports Kafka client so simulator/CI works without optional packages.
  - *Simulator mode (`mode="simulator"`):* Reads local tenant-scoped JSONL fixture in configurable batch size (`max_batch_size`, default `50`) using stdlib only; emits identical output envelope as Kafka mode (`{ schema_version: "1.0", source, topic, partition, offset, batch_id, events[], dead_letter[], received_at }`).
  - *Failure contract:* Broker unavailable after retries emits structured `status="error"`, `error_code="BROKER_UNAVAILABLE"`, never silently drops batch state.
- **`stream_gate` (`version: "1.0.0"`, `input_contract`/`output_contract` `version: "1.0"`):**
  - *State persistence & recovery:* Primary store is Redis using atomic `SET ... NX EX` / sorted-set window counters for dedup fingerprints and cooldown TTLs. On Redis outage, degrades gracefully to process-local bounded LRU/TTL cache and flags `degraded_state=true` in output metadata (so operators see recovery mode in traces). On worker restart, Redis-backed windows survive cleanly; local fallback starts cold and enforces conservative alerting (fail-open for critical severity).
  - *Backward compatibility:* All new fields are additive and optional (`additional_fields: true` on output contract); breaking contract changes require a `major` manifest version bump (`2.0.0`) with existing workflows pinned to their declared node version.
- **Code-Level Tenant Isolation:**
  - *Redis keys:* Mandatory prefix `stream_gate:{customer_id}:{workflow_id}:{fingerprint}` (assert non-empty `customer_id` at runtime; raise `ValueError` otherwise).
  - *Kafka binding:* Consumer group ID prefixed with `tenant_{customer_id}_` and topic allowlist verified against tenant config (`tenant_node_configs`) — prevents Tenant A from subscribing to Tenant B's topic or hijacking offsets.
  - *KB & HITL:* `rag_node` filters Qdrant/MySQL by `customer_id`; `PendingActionDB` records inherit `customer_id` from workflow execution context.

## 3. Identified Gaps in Current Platform

1. **No Streaming Broker Trigger (`kafka`):** Only HTTP webhook (`api_webhook_agent`), mail, and S3 watcher triggers exist today. Need a clean pluggable consumer abstraction with an optional Kafka dependency (`aiokafka` or `confluent-kafka` **NOT** required for simulator mode / CI tests).
2. **No Sliding-Window Dedup / Suppression Node:** Today's `transformer_node` and `set_variable` operate on a single payload per execution — they cannot collapse 100 duplicate errors over 60s into 1 incident or maintain a cooldown TTL across batches.
3. **No Dedicated Stateful Replay Runner:** Need a reproducible stream simulator script/endpoint to feed JSONL events at a controllable rate and prove storm collapse deterministically.
4. **Actionable HITL Outbound Link Gap (`#56`):** `approval_gate` creates `PendingActionDB` rows and pauses execution, but approvers must currently log in to the portal manually. `#57` emits an alert payload containing the `pending_action_id` and portal deep link today, and plugs cleanly into `#56` signed email/Slack buttons once merged.
5. **No Native PagerDuty/Slack/Teams Nodes (`#58`):** Phase 1 of `#57` dispatches via existing Email / Webhook / Log nodes (`dry_run=true` supported) with structured payloads compatible with Slack Block Kit / PagerDuty Event v2 adapters in `#58`.
6. **Anomaly Threshold Tuning Visibility:** OpenAI review flagged that false positives/negatives depend on threshold tuning; the gate node must emit `dedup_ratio`, `suppressed_count`, and `trigger_reason` into execution traces for operator tuning.

---

## 4. Possible Issues, Risks & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| **Alert storm floods LLM** | Massive token cost spike, provider `429` throttling, delayed paging | Mandatory `window_dedup_anomaly_gate` *before* LLM; strict `max_incidents_per_batch` cap + cooldown TTL per `fingerprint`. |
| **Kafka broker / Redis outage** | Lost alerts or stalled consumer lag | Explicit DLQ payload capture on malformed events; commit Kafka offsets only after durable gate/queue handoff; graceful in-memory TTL fallback if Redis unavailable in single-node/test mode. |
| **Malformed / poisonous event payload** | Crashes batch processing loop | Schema validation per event; invalid items routed to `dead_letter[]` with error reason rather than failing valid siblings. |
| **Hallucinated RCA or ungrounded fix** | Wrong remediation wakes or misleads on-call | Require runbook RAG citations (`citations[]`); mark `confidence: "low"` and omit auto-remediation if no runbook match passes threshold. |
| **Runaway auto-remediation** | Production outage from bad automated action | Force `approval_gate` for any `severity in ["sev1", "critical"]` or `action_type == "remediate"`; fail-safe SLA expiry (`EXPIRED`/`ESCALATED`, never auto-approve). |
| **Cross-tenant log leakage** | Tenant A sees Tenant B telemetry or runbooks | Enforce `customer_id` scoping on trigger config, dedup Redis keys (`dedup:{tenant_id}:{fingerprint}`), KB queries, and `PendingActionDB`. |
| **Secrets / PII inside stack traces** | Leaks credentials to LLM or outbound email | Run `custom_rule_guard` / PII redaction before LLM prompt construction and outbound notifications. |
| **Optional Kafka package missing in CI/dev** | Import crash during node discovery | Lazy-import Kafka client only when `mode="kafka"`; default `mode="simulator"` uses stdlib only. |

---

## 5. Seed Data Plan

Directory (to be created during implementation): `backend/data/showcase/itsm/`
- `stream_events.jsonl` (~140 events):
  - ~20 healthy / info baseline events (suppressed)
  - 1 transient single error blip (suppressed by `min_repeat_count`)
  - 105 duplicate `payment-service` timeout events within 30s (collapsed to **1 incident**)
  - 12 correlated `checkout-api` / `postgres-primary` DB pool exhaustion events (real **Sev-1 incident** matching seeded runbook)
  - 2 malformed events (verifies DLQ handling)
- `ops_runbooks/` markdown docs for KB ingestion:
  - `db-connection-pool-exhaustion.md`
  - `payment-gateway-timeout.md`

---

## 6. Enterprise Gateway Impact Check

- **AuthZ / RBAC:** Trigger & workflow scoped to tenant (`customer_id`); approval decisions restricted to assigned approver role/user.
- **Tenant Isolation:** SQL, Qdrant (`ops_runbooks`), Redis dedup keys, and traces strictly tenant-prefixed.
- **Audit & Observability:** Gate emits `suppressed_count`, `dedup_ratio`, `dead_letter_count`; Investigator emits `citations[]` and `latency_ms`; HITL logs approval decision & outcome edge.
- **Cost / Rate Quota:** Deterministic gate enforces hard cap on LLM invocations per window.
- **Failure Modes:** Provider `429`/`500` → deterministic fallback alert still fires with raw anomaly summary (never silently drops a Sev-1!).

---

## 7. Testable Acceptance Criteria

- [ ] `stream_consumer_trigger` loads cleanly without optional Kafka packages when `mode="simulator"`.
- [ ] Malformed events route to `dead_letter[]` without crashing valid events in the batch.
- [ ] 105 duplicate events collapse to 1 incident with accurate `suppressed_count` and `dedup_ratio`.
- [ ] Transient single blip below `min_repeat_count` is suppressed (zero LLM calls).
- [ ] Cooldown TTL prevents duplicate incident emission inside the suppression window.
- [ ] Real outage triggers RAG runbook lookup and produces structured RCA with non-empty `citations[]`.
- [ ] High-severity / remediation path pauses at `approval_gate` and never auto-approves on expiry.
- [ ] LLM failure/timeout still dispatches a fallback alert containing anomaly facts (fail-open alerting).
- [ ] Dedup keys, Kafka consumer groups/topic allowlists, and runbook queries enforce strict tenant isolation (including automated cross-tenant leakage test: Tenant A cannot suppress or read Tenant B).
- [ ] `stream_consumer_trigger` commits offsets only after gate/DLQ handoff and surfaces `BROKER_UNAVAILABLE` after bounded retries.
- [ ] `stream_gate` persists window state in Redis across restarts and degrades cleanly with `degraded_state=true` if Redis is unavailable.
- [ ] Both new node manifests declare explicit semantic `version` and `input_contract`/`output_contract` `version: "1.0"` with additive-only evolution rules.
- [ ] Full dry-run executes end-to-end with zero external network calls.

---

## 8. External Review Log (OpenAI `gpt-4o`)

- **Round 1 (`REVISE` — 4 blockers):** Flagged missing Kafka error/retry/offset contract, `stream_gate` state persistence/recovery, code-level tenant isolation (Redis/Kafka), and node versioning/backward compatibility. **Resolved:** Added dedicated *Node Contracts, Error Handling & Versioning* section + cross-tenant/recovery/offset acceptance criteria.
- **Round 2 (`CONVERGED` — 0 blockers):** All 4 Round 1 blockers verified resolved. Ready for implementation. *(Optional polish noted: pipeline diagram, operator troubleshooting guide, throughput benchmark targets.)*
