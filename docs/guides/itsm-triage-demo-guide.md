# User Guide: ITSM Stream-to-Incident Triage Demo (`#57`)

Demonstrate hybrid AIOps triage using **deterministic noise suppression** (`stream_gate`) followed by a **bounded Studio Investigator Agent** (`agent_invoke_node`) and **human approval** (`approval_gate`) — runnable completely in simulator mode with zero external Kafka broker required.

---

## 1. Architecture

```text
kafka_stream_listener (mode="simulator" | "kafka")
  └─▶ stream_gate (rule filter + sliding-window dedup + cooldown + spike gate)
        └─▶ agent_invoke_node (Investigator Agent w/ ops_runbooks RAG citations)
              └─▶ approval_gate (pauses Sev-1 / remediation into PendingActionDB)
                    └─▶ log_notification_node / email_notification_node (dry_run=true)
```

- **Why hybrid:** `stream_gate` collapses alert storms *before* any LLM call, keeping token costs flat and preventing hallucinations on raw telemetry noise.
- **Tier 1 / Tier 2 only:** Reuse existing `ops_runbooks` KB, `approval_gate`, and notification nodes via Tier-1/Tier-2 Studio configs.

---

## 2. Included Seed Fixtures

Located in `backend/data/showcase/itsm/`:
- `stream_events.jsonl` — simulated alert stream containing baseline `INFO` events, a transient single error blip, a storm of duplicate `payment-service` timeouts, correlated `checkout-api` / `postgres-primary` DB pool exhaustion events (Sev-1), and malformed payloads (routed to `dead_letter[]`).
- `ops_runbooks/db-connection-pool-exhaustion.md` — Sev-1 runbook for grounding RCA.
- `ops_runbooks/payment-gateway-timeout.md` — payment timeout runbook.

---

## 3. Run the Automated Demo Verification

```bash
backend/.venv/bin/python -m pytest \
  backend/tests/test_itsm_stream_pipeline_57.py \
  backend/tests/test_agent_invoke_node.py -v
```

This verifies:
- `kafka_stream_listener` simulator batching + malformed payload DLQ capture
- `stream_gate` dedup/cooldown storm collapse & Redis fallback behavior
- Strict tenant scoping (`customer_id` required for stream & dedup keys)
- `agent_invoke_node` structured output, HITL pause propagation, and DAG integration

---

## 4. Configure in Studio (Interactive Demo)

1. **Knowledge Base:** Ingest `backend/data/showcase/itsm/ops_runbooks/*.md` into a tenant-scoped `ops_runbooks` KB.
2. **Investigator Agent (Studio → Agents):** Bind the `ops_runbooks` KB as a read-only resource and instruct it to emit structured JSON (`severity`, `root_cause`, `citations[]`, `recommended_action`).
3. **Workflow (Studio → Workflows):**
   - `kafka_stream_listener`: set `mode = "simulator"` and point to `backend/data/showcase/itsm/stream_events.jsonl`.
   - `stream_gate`: configure drop filter (`level == "INFO"`), dedup key (`service` + `error_code`), and repeat threshold.
   - `agent_invoke_node`: point `agent_id` to your Investigator Agent.
   - `approval_gate`: pause when `severity == "sev1"` or remediation is requested.
   - Notification node: enable `dry_run = true` for safe demos.
4. **Run & Inspect:**
   - Open **Studio → Runs** to inspect collapsed counts (`suppressed_count`, `dedup_ratio`), `dead_letter[]`, and agent citations.
   - Open **Studio → Approvals** to approve or reject paused Sev-1 actions.

---

## 5. Switching from Simulator to Real Kafka

Change `kafka_stream_listener` from `mode = "simulator"` to `mode = "kafka"` and set `bootstrap_servers`, `topic`, and optional `allowed_topics` / SASL credentials via Tier-1 `tenant_node_configs`. Install optional `aiokafka` only when using live Kafka.
