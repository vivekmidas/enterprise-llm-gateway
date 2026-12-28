# User Guide: Running Studio Agents On Demand (`/home`) and on a Schedule

Trigger any tenant-scoped Studio Agent either **interactively** from the end-user workspace (`/home`) or **automatically** on a schedule via a workflow DAG (`scheduler_agent` → `agent_invoke_node`).

---

## 1. Run an Agent On Demand from `/home`

1. Ensure the agent is **enabled** and assigned to the user's tenant in **Studio → Agents**.
2. Sign in as a tenant user and open **`/home`**.
3. Pick your agent (or type a prompt; keyword matching routes e.g. mail/gmail queries to the matching agent).
4. If the agent uses an external MCP server requiring per-user OAuth, `/home` prompts you to click **Connect** in a popup before running.
5. Submit your prompt.
   - Calls `POST /api/studio/me/agents/{agent_id}/invoke` (tenant strictly derived from the authenticated user — never client-supplied).
   - Displays the agent response and latency, and refreshes your recent runs.

### Programmatic Equivalent
```bash
curl -X POST "http://localhost:8000/api/studio/me/agents/<agent_id>/invoke" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <USER_JWT>" \
  -d '{"message":"Summarize open Sev-1 incidents from the last 24h"}'
```

---

## 2. Run an Agent on a Schedule (`scheduler_agent` → `agent_invoke_node`)

Use a single workflow DAG to schedule any Studio Agent with full tracing, retries, and guardrails:

1. Open **Studio → Workflows** and create a new workflow.
2. Add **`scheduler_agent`** as the trigger node:
   - Set `schedule_mode` (`cron`, `interval`, or `once`), `cron_expression` / `interval_value` + `interval_unit`, `timezone`, and optional `payload_template`.
3. Add **`agent_invoke_node`** downstream and connect `scheduler_agent` → `agent_invoke_node`.
4. Configure `agent_invoke_node`:
   - **`agent_id`**: ID or slug of the target Studio Agent (must belong to the same tenant).
   - **`prompt_template`**: maps fields from `scheduler_agent`'s payload using `{{ field }}` or nested dot syntax (default `{{ message }}`; leave blank to pass full upstream JSON).
   - **`timeout_seconds`**: optional execution timeout guard (`0–300`, default `60`; `0` disables timeout).
   - **`max_depth`**: maximum allowed `DAG -> Agent -> Tool -> DAG` nesting depth (`1–10`, default `3`).
5. Optional: Add a notification node (`email_notification_node`, `webhook_notification_node`, or `log_notification_node`) downstream to deliver the agent's output.
6. **Save and Enable** the workflow.
   - Enabled workflows activate their triggers immediately on save and deactivate them when disabled or deleted.

### Verify Execution
- Inspect **Studio → Runs** (`/studio/runs`) for the workflow trace and nested agent tool-call spans.
- Cross-tenant `agent_id` references are rejected by `agent_invoke_node`.

---

## 3. Troubleshooting

| Issue | Likely Cause | Fix |
| :--- | :--- | :--- |
| Agent missing on `/home` | Agent disabled or belongs to another tenant | Enable agent in **Studio → Agents** for user's tenant |
| OAuth prompt blocks run | Per-user external MCP token missing/expired | Click **Connect** on `/home` to authorize |
| `agent_invoke_node` fails | Unknown `agent_id` or cross-tenant target | Verify `agent_id` belongs to the workflow's tenant |
