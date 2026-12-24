# API Reliability & Resilience Reference (`backend/`)

Binding production invariants for FastAPI handlers, async DB/Redis/Qdrant clients, streaming responses, and external LLM provider integrations.

## 1. Timeout Budgets & Endpoint-Class Reliability Matrix (Mandatory)
Every outbound I/O hop must declare an explicit connect + read timeout — never wait indefinitely. Reuse pooled `httpx.AsyncClient` managed via FastAPI `lifespan` — never instantiate per-request clients.

| Endpoint Class | Timeout Budget | Retries | Idempotency | Disconnect / Cancellation | Proof Artifact |
| --- | --- | --- | --- | --- | --- |
| **DB Read** | DB statement timeout; Redis `<= 1–2s` | Read-only transient retry (`<= 1`) | Naturally idempotent | Abort query on cancel | `pytest` integration |
| **State Write / Mutation** | DB statement timeout; Redis `<= 2s` | Only with `Idempotency-Key` | Required for billing/key/job writes | Complete or roll back atomically | `pytest` + duplicate-key test |
| **External Provider / LLM Call** | Connect `<= 5s`, read matches SLA | Max 2–3, exp backoff + jitter (`429`/`5xx`), honor `Retry-After` | Required on non-idempotent side effects | Cancel upstream on client disconnect | `pytest` mock `429`/`500`/timeout |
| **SSE / Token Stream** | Connect `<= 5s`, idle + max stream duration cap | No blind mid-stream retry | N/A | Prompt upstream cancel + error frame | `pytest` disconnect/timeout test |
| **Async Job / Ingestion** | Fast enqueue (`<= 2s`); worker job TTL | Bounded worker retries + DLQ | Dedup job key | Cooperative cancel flag | Worker retry + DLQ test |
| **Vector Search (Qdrant)** | `<= 5–10s` | Max 1 transient retry | Naturally idempotent | Cancel on request abort | `pytest` timeout + tenant-filter test |

## 2. Retries, Circuit Breakers & Load Shedding
- **Bounded retries with jitter:** Retry only idempotent operations and transient failures (`429`, `502`, `503`, `504`, connection reset). Cap retries (e.g., max 2–3) with exponential backoff + full jitter, honoring `Retry-After`.
- **Circuit breakers:** Fail fast and degrade cleanly when a downstream provider or vector DB crosses error/latency thresholds instead of exhausting worker concurrency.
- **Bounded concurrency:** Cap concurrent in-flight calls per tenant/provider/model using semaphores or queue limits.

## 3. Idempotency & Duplicate Protection
- Support `Idempotency-Key` headers on retry-prone or billing-affecting mutations (workflow runs, API key creation, async ingestion jobs) backed by Redis/DB TTL keys so client/LB retries do not duplicate work or cost.

## 4. Streaming Cancellation & Backpressure
- For SSE/WebSocket token streams: check client disconnect and cancel upstream LLM provider requests promptly so orphaned generations do not burn tokens or sockets.
- Enforce max stream duration and graceful error frame emission on upstream failure.

## 5. Async Jobs & Partial Failure Handling
- Offload long-running ingestion, embedding, and batch workflows to background workers rather than blocking HTTP requests.
- Design for partial failure across DB + Redis + Qdrant: treat Redis invalidation failure as alertable/recoverable via versioned keys or short TTL, and keep multi-step external writes retryable/idempotent.

## 6. Migrations, Health Probes & Observability
- **Migrations:** Use backward-compatible expand/contract schema changes; never drop/rename actively read columns in a single deploy.
- **Probes:** Separate lightweight `/health/live` (process up) from `/health/ready` (DB/Redis reachable; do not tie liveness to external LLM provider uptime).
- **Observability:** Emit structured logs with `request_id`/`trace_id`/`customer_id` (zero raw secrets/prompts), plus metrics for p95/p99 latency, error rate by route/provider/model, cache hit rate, and token usage.

## 7. Failure-Injection Tests Required for Critical Paths
- Cover at least: Redis unavailable (cache degrades cleanly, revocation fails closed), Qdrant timeout, LLM provider `429`/`500`/timeout, and client disconnect during streaming.
