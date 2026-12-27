# User Guide: Triggering Workflows via Schedule and Webagent/Webhook

Run workflows automatically on a schedule (`scheduler_agent`) or on demand from an external webagent/app (`api_webhook_agent`).

---

## 1. Run a Workflow on a Schedule (`scheduler_agent`)

### Configure in Studio
1. Open or create a workflow in **Studio → Workflows**.
2. Add the **`scheduler_agent`** trigger node as the entry node.
3. Configure properties:
   - **`schedule_mode`**: `cron`, `interval`, or `once`
   - For `cron`: **`cron_expression`** (5-field, e.g., `*/15 * * * *`) + **`timezone`** (e.g., `UTC`, `Asia/Kolkata`)
   - For `interval`: **`interval_value`** (e.g., `5`) + **`interval_unit`** (`seconds`, `minutes`, `hours`, `days`)
   - For `once`: **`run_at_iso`** (e.g., `2026-12-31T09:00:00Z`)
   - **`overlap_policy`**: `skip` (recommended) or `allow`
   - **`misfire_policy`**: `skip` or `run_once`
   - **`payload_template`**: Optional JSON object passed to downstream nodes (e.g., `{"job": "daily_digest"}`)
4. Connect `scheduler_agent` to your downstream nodes.
5. **Save and Enable** the workflow (`is_enabled = true`).
   - Triggers are activated immediately on save (no server restart required) and canceled immediately when disabled or deleted.

### Verify Execution
- Open **Studio → Runs** (`/studio/runs`) and filter by your workflow.
- Each scheduled fire records `trigger_type: "schedule"`, `schedule_mode`, `run_id`, and `fired_at`.

---

## 2. Trigger a Workflow from a Webagent (`api_webhook_agent`)

### Configure in Studio
1. Add the **`api_webhook_agent`** trigger node to your workflow.
2. Configure:
   - **`base_path`**: e.g., `itsm/ingest` (becomes `POST /webhooks/run/itsm/ingest`)
   - **`allowed_methods`**: e.g., `["POST"]` (default)
3. Connect downstream nodes (input JSON fields are emitted flat for easy mapping).
4. **Save and Enable** the workflow.
5. Click **API Details** on the workflow card to copy the full URL and sample `curl` snippet.

### Create a Tenant-Scoped API Key
1. Go to **Admin → API Keys** and create a key (`gw_live_...`).
2. Optionally restrict `allowed_workflow_ids` to the specific workflow.

### Call from a Webagent or `curl`
```bash
curl -X POST "http://localhost:8000/webhooks/run/itsm/ingest" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer gw_live_<YOUR_API_KEY>" \
  -d '{"source":"webagent","ticket_id":"TKT-1042","summary":"Checkout timeout"}'
```

> Both `Authorization: Bearer gw_live_...` and `X-API-Key: gw_live_...` are accepted by `dynamic_api_guard`, and `WebhookAgent.validate_request` requires a Bearer `Authorization` header (fail-closed).

### Security & Troubleshooting
| Response | Cause | Fix |
| :--- | :--- | :--- |
| `401 Unauthorized` | Missing/invalid Bearer token or signature | Pass valid `Authorization: Bearer ...` |
| `403 Forbidden` | Caller has no tenant or key lacks `allowed_workflow_ids` | Check tenant/key scoping |
| `404 Not Found` | `base_path` mismatch, workflow disabled, or wrong tenant | Verify `base_path` and `is_enabled=true` |
| `405 Method Not Allowed` | HTTP verb not in `allowed_methods` | Update `allowed_methods` or request method |
