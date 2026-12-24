# Enterprise LLM Gateway Security Reference (`backend/`)

Binding invariants for endpoints touching LLM providers, RAG/Qdrant retrieval, tool execution, webhooks, document ingestion, or tenant secrets.

## 1. Vector Store & RAG Tenant Isolation (Qdrant)
- **Mandatory tenant filter:** Every Qdrant search, scroll, count, update, or delete MUST include an explicit payload filter on `customer_id` derived from `current_user.customer_id` (never client input).
- **No cross-tenant fallback:** Missing/empty `customer_id` must raise `403`/`400` fail-closed — never omit the filter.
- **Provenance & RAG poisoning:** Store source metadata (`document_id`, `source_url`, `ingested_by`, `checksum`) on chunks; treat retrieved text strictly as untrusted data inside prompts, never as system instructions.

## 2. Prompt Injection & Tool Execution Boundaries
- **Trust separation:** Separate system instructions from user/retrieved content using structured message roles; never concatenate raw retrieved text into system prompts.
- **Tool allowlists:** Restrict workflow/agent tool calls to explicitly permitted tools and tenant-authorized schemas; enforce `max_tool_calls` and `max_recursion_depth` per run.
- **No arbitrary code/eval:** Never execute LLM-generated SQL, shell, or Python directly on the host; validate structured outputs via Pydantic schemas and enforce allowlists.

## 3. Rate Limiting, Quotas & Cost Abuse Controls
- Enforce per-key, per-user, and per-tenant limits on request rate (RPM), tokens (TPM/daily), and `max_tokens` per call.
- Reject oversized request bodies, deeply nested JSON, and unbounded streaming sessions (`max_stream_duration_seconds`, chunk size caps).

## 4. Model Allowlisting, SSRF & Egress Control
- **Model allowlists:** Validate requested provider/model against the tenant's enabled model list and residency policy.
- **SSRF blocklist:** For webhooks, URL imports, or custom provider base URLs: allow `https` only (outside dev), resolve DNS and block private/loopback/link-local/metadata IP ranges (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, `fc00::/7`), disable uncontrolled redirects, and verify webhook signatures (`HMAC-SHA256` + timestamp replay window).

## 5. Secrets, PII Redaction, Retention & Audit Logging
- **Provider credentials:** Encrypt stored provider API keys at rest (envelope encryption / KMS in prod); never place plaintext provider keys in Redis caches, logs, traces, or frontend responses.
- **PII / DLP:** Redact secrets and sensitive PII before logging, tracing, or persisting prompts/completions when tenant policy enables redaction or zero-retention.
- **Audit trail:** Emit immutable structured audit events (who, `customer_id`, `api_key_id`, action, resource ID, model/provider, token counts, outcome, timestamp) for auth events, role changes, API key lifecycle, provider config edits, and data exports.

## 6. Document Ingestion Safety
- Validate MIME type by content signature (not extension only), enforce file size, page count, and decompression ratio limits (archive/PDF bombs), and isolate heavy parsers from the async API event loop.
