# Consolidated Manual Journey Test Runbook

Run these commands in order from the repo root (`/Users/vivekjain/projects/enterprise-llm-gateway`).

---

## 0. Setup Variables & Auth Tokens

```bash
export BASE_URL="http://127.0.0.1:8000"
export TENANT_ID="6961f1ba-d82a-4d8f-890b-40e959f7b4b9"
export TEST_MODEL_PROFILE_ID="98c11cb6-ccbf-4dcc-a722-50ccd4c94982"

# Login via /auth/login and export JWTs into env (no hardcoded passwords)
export USER_EMAIL="user@gateway.com"
export USER_PASSWORD="test"
export ADMIN_EMAIL="tenant_admin@gateway.com"
export ADMIN_PASSWORD="test"

export TOKEN_USER=$(curl -sS -X POST "$BASE_URL/auth/login" \
  -H "Content-Type: application/json" \
  -d "{\"email\":\"$USER_EMAIL\",\"password\":\"$USER_PASSWORD\"}" \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")

export TOKEN_ADMIN=$(curl -sS -X POST "$BASE_URL/auth/login" \
  -H "Content-Type: application/json" \
  -d "{\"email\":\"$ADMIN_EMAIL\",\"password\":\"$ADMIN_PASSWORD\"}" \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")

echo "TOKEN_USER len=${#TOKEN_USER}  TOKEN_ADMIN len=${#TOKEN_ADMIN}"
```

---

## 1. Restore / Load Seed Data (Idempotent)

```bash
# Load unified exact-table catalog (nodes/configs/agents/workflows)
backend/.venv/bin/python backend/scripts/load_workflows.py \
  --load backend/scripts/sample_agents_and_workflows.json \
  --tenant-id "$TENANT_ID"

# Optional: Ticket-support MCP & SQLite journey seed
backend/.venv/bin/python backend/scripts/seed_ticket_journey_sample.py \
  --tenant-id "$TENANT_ID" --reset
```

> Note: Existing non-empty secrets in `tenant_node_configs.system_properties` are preserved when env vars are unset. Pass `--tenant-id system-test` to isolate test rows into a dedicated tenant.

---

## 2. Backend Pytest Suites

```bash
backend/.venv/bin/python -m pytest \
  backend/tests/test_agent_invoke_node.py \
  backend/tests/test_itsm_stream_pipeline_57.py \
  backend/tests/test_scheduler_node.py \
  backend/tests/test_webhook_agent.py \
  backend/tests/test_generic_webhook_trigger.py \
  backend/tests/test_mcp_agent_ticket_journey.py \
  backend/tests/test_studio_configured_tools_mcp.py \
  backend/tests/test_workflow_run_tracing.py \
  -v --tb=short
```

---

## 3. Safe HTTP Smoke Check (`load_workflows.py --test`)

```bash
backend/.venv/bin/python backend/scripts/load_workflows.py \
  --test --base-url "$BASE_URL" --token "$TOKEN_ADMIN"

# Negative: missing workflow must exit 1 with "workflow does not exist, load or create new workflow"
backend/.venv/bin/python backend/scripts/load_workflows.py \
  --base-url "$BASE_URL" --token "$TOKEN_ADMIN" \
  --run-workflow "Does-Not-Exist"
```

---

## 4. Journey 1 — Agents (`/home` + Studio Test Panel)

```bash
# List /home agents (expect HTTP 200)
curl -sS -w "\nHTTP=%{http_code}\n" "$BASE_URL/api/studio/me/agents" \
  -H "Authorization: Bearer $TOKEN_USER"

# Run [TEST] Home On-Demand Helper Agent (expect HTTP 200, status=COMPLETED)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST \
  "$BASE_URL/api/studio/me/agents/11111111-1111-4111-8111-111111110101/invoke" \
  -H "Authorization: Bearer $TOKEN_USER" \
  -H "Content-Type: application/json" \
  -d '{"message":"Say hello and confirm you are ready."}'

# Studio test panel (expect HTTP 200, status=COMPLETED)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST \
  "$BASE_URL/api/studio/agents/7edea838-6d2c-4879-9cfb-e0e018633954/test" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"message":"Summarize your purpose in 1 line"}'

# Negatives: expect 401 and 404
curl -sS -w "\nHTTP=%{http_code}\n" "$BASE_URL/api/studio/me/agents"
curl -sS -w "\nHTTP=%{http_code}\n" -X POST \
  "$BASE_URL/api/studio/me/agents/nonexistent-agent/invoke" \
  -H "Authorization: Bearer $TOKEN_USER" \
  -H "Content-Type: application/json" \
  -d '{"message":"ping"}'
```

---

## 5. Journey 2 — MCP Discovery & Tool Calls

```bash
# Connection details (HTTP 200 once feat/mcp-tenant-details is merged; 404 before)
curl -sS -w "\nHTTP=%{http_code}\n" "$BASE_URL/api/mcp/details" \
  -H "Authorization: Bearer $TOKEN_ADMIN"

# tools/list (expect HTTP 200)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/api/mcp" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# resources/list (expect HTTP 200)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/api/mcp" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"resources/list","params":{}}'

# Negative: unexposed tool (expect JSON-RPC error -32603)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/api/mcp" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"save_events_to_event_table","arguments":{}}}'

# Negative: unauthenticated (expect HTTP 401)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/api/mcp" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/list","params":{}}'

# Negative: malformed JSON-RPC (expect error -32600)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/api/mcp" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"bad":"req"}'
```

---

## 6. Journey 3 — Webhook Trigger (`curl`)

```bash
# Positive (expect HTTP 200, status=completed)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/webhooks/run/test/itsm-ingest" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"source":"curl-smoke","ticket_id":"TKT-TEST-1","subject":"Checkout timeout"}'

# Negatives: expect 405, 401, 404
curl -sS -w "\nHTTP=%{http_code}\n" -X GET "$BASE_URL/webhooks/run/test/itsm-ingest" \
  -H "Authorization: Bearer $TOKEN_ADMIN"
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/webhooks/run/test/itsm-ingest" \
  -H "Content-Type: application/json" -d '{}'
curl -sS -w "\nHTTP=%{http_code}\n" -X POST "$BASE_URL/webhooks/run/test/does-not-exist" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" -d '{}'
```

---

## 7. Journey 4 — Scheduled Workflow, Scheduled Agent (`#65`), & ITSM Triage (`#57`)

```bash
# 7A. Scheduled-Workflow-Trigger (expect HTTP 200, status=completed)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST \
  "$BASE_URL/workflows/22222222-2222-4222-8222-222222220201/execute" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"input_data":{"job":"manual_sched_smoke","service":"gateway"}}'

# 7B. Scheduled-Agent-Invoke #65 (expect HTTP 200, status=completed)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST \
  "$BASE_URL/workflows/22222222-2222-4222-8222-222222220203/execute" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"input_data":{"job":"daily_digest","service":"checkout-api"}}'

# 7C. ITSM-Stream-Triage-57 (expect HTTP 200, status=paused at itsm-hitl)
curl -sS -w "\nHTTP=%{http_code}\n" -X POST \
  "$BASE_URL/workflows/22222222-2222-4222-8222-222222220204/execute" \
  -H "Authorization: Bearer $TOKEN_ADMIN" \
  -H "Content-Type: application/json" \
  -d '{"input_data":{}}'
```

---

## 8. Daily Cucumber E2E Suite

```bash
pnpm --dir e2e install
pnpm --dir e2e typecheck
pnpm --dir e2e test:cucumber --tags "@feature:platform-journeys"
```
