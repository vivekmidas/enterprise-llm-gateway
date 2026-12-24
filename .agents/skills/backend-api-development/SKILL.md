---
name: backend-api-development
description: >-
  FastAPI, SQLAlchemy Async, Redis, Qdrant, and Pytest engineering runbook for
  backend/. Load when designing or reviewing endpoints, AuthN/AuthZ/RBAC, tenant
  isolation, caching, DTO/query projection, LLM gateway security, API reliability,
  API test matrices, or backend/pyproject.toml dependencies. Everyday invariants
  auto-load via backend/AGENTS.md.
---

# Backend API Development Runbook

Single source of truth for building and reviewing FastAPI endpoints, data access, caching, security, reliability, testing, and OSS dependencies in `backend/`. Everyday invariants auto-load in [backend/AGENTS.md](../../../backend/AGENTS.md). Open **only** the reference matching your task:

| Task Area | Reference Guide | Binding Contract |
| --- | --- | --- |
| **AuthN / AuthZ / RBAC** | [auth-and-rbac.md](./references/auth-and-rbac.md) | Fail-closed auth (`get_current_user` + `dynamic_api_guard` / `require_permission`); `customer_id` filter; dual-auth tenant match; JWT access TTL `<= 15m`; Argon2id (`>= 19456` KiB min, `65536` KiB default) |
| **LLM Gateway Security** | [llm-gateway-security.md](./references/llm-gateway-security.md) | Qdrant mandatory tenant filter; prompt/tool trust boundaries; rate limits & spend quotas; SSRF/egress allowlists; KMS/redaction; retention & audit logging |
| **API Reliability** | [api-reliability.md](./references/api-reliability.md) | Per-hop timeouts; bounded retries + jitter; circuit breakers; idempotency keys; streaming disconnect cancellation; migration safety; SLOs |
| **Hot-Path Caching** | [caching-and-hot-paths.md](./references/caching-and-hot-paths.md) | `{service}:{domain}:v{ver}:{tenant_id}:{id}` keys, TTL + ±10% jitter, `MGET`/`pipeline()`, write invalidation, Redis-debounced `last_used_at` |
| **DTOs & Query Projection** | [data-protection-and-queries.md](./references/data-protection-and-queries.md) | Explicit `select(Model.col1, ...)` / `load_only`; zero `SELECT *`; Pydantic `extra="forbid"` + `response_model`; capped `limit`/`offset` |
| **Backend API Test Matrix** | [api-testing-matrix.md](./references/api-testing-matrix.md) | `ASGITransport(app=app)` fixtures covering `2xx`, `401`, `403` (RBAC + IDOR), `400/422`, `404/409`, secret exclusion, cache invalidation; **≥80% backend code coverage** (distinct from E2E) |
| **New Python Package** | [oss-library-governance.md](./references/oss-library-governance.md) | 5 gates: stdlib/existing check, MIT/Apache/BSD license, CVE audit, `[dependency-groups] dev` / optional extras, adapter wrapper + `uv.lock` |

Open codebase audit findings live separately in [2026-12-24-backend-audit-backlog.md](../../../docs/audits/2026-12-24-backend-audit-backlog.md) — never mix stale issue backlogs into timeless policy.

---

## 1. Authentication & Authorization (AuthN / AuthZ)

- **Fail closed by default:** Protect every non-public route with `Depends(get_current_user)` and `Depends(dynamic_api_guard)` or `Depends(require_permission("module:sub:action"))`. Public routes require explicit `PUBLIC_PATHS` allowlisting.
- **Strict tenant isolation (IDOR prevention):** Never trust client-supplied `customer_id`/`tenant_id` for non-`system_admin` callers. Derive tenant scope from `current_user.customer_id` in every `WHERE` clause (reads, updates, deletes, and vector queries).
- **Token hygiene:** Validate `exp`, `iat`, `iss`, `aud`, `jti`, and `type == "access"`. Access token TTL: **15 minutes default (hard cap 30 minutes only with approved waiver)**; refresh token rotation with Redis `jti` revocation. Cookies: `httponly=True`, `samesite="lax"` (or `"strict"`), `secure=settings.ENVIRONMENT != "development"`.
- **M2M API keys & Dual-Auth:** Store only `SHA-256` hash (`hmac.compare_digest`), display raw key once. Never escalate M2M keys to `system_admin` or `*:*:*`. Verify `api_key.customer_id == user.customer_id` (`403` on mismatch) in dual-auth.
- **Password hashing:** Single `argon2-cffi` (Argon2id) `PasswordHasher` in `backend/app/core/security/hash.py`. **Policy hierarchy:** OWASP floor `memory_cost >= 19456` KiB, `time_cost >= 2`, `parallelism >= 1`; repo default `memory_cost = 65536` KiB (64 MiB), `time_cost = 2`, `parallelism = 4`.
- **CORS & secrets:** Never combine `allow_credentials=True` with wildcard origin regexes or dynamic `Origin` reflection. Require non-default `SECRET_KEY` (>= 32 bytes) outside development.

---

## 2. Data Caching (Hot-Path Retrieval)

- Cache only read-heavy hot paths (auth/RBAC context, route permission rules, compiled workflows, read-heavy config).
- Never `UPDATE ... SET last_used_at` + `COMMIT` in SQL per read request; debounce via Redis (`SET key 1 EX 300 NX`).
- Namespace keys `{service}:{domain}:v{schema_ver}:{tenant_id}:{entity_id}`, always set explicit TTL + ±10% jitter, bound L1 caches (`cachetools.TTLCache`/`LRUCache` with `maxsize`).
- Batch Redis reads/writes (`MGET`/`pipeline()`), never `KEYS *`, invalidate immediately on mutations, degrade to DB for non-security caches, and **fail closed** for token revocation checks.

---

## 3. Data Protection & Query Projection (No `*` Retrieval)

- Zero `SELECT *` in raw SQL; always enumerate explicit columns and bind parameters.
- Use explicit column projection in SQLAlchemy (`select(Model.col1, ...)` for reads, `select(Model.id)` / `exists()` for checks, `load_only(...)` when ORM mutation is required).
- Exclude `password`, `key_hash`, raw OAuth/provider credentials, and internal tokens at both query and DTO layers.
- Require `model_config = ConfigDict(extra="forbid")` on write payloads, explicit `response_model=...` on every route, and bounded `limit`/`offset` (e.g., `le=100`) on collection `GET` endpoints.

### Canonical Projected Query Pattern
```python
# ✅ Explicit column projection + tenant scope + bounded pagination
stmt = (
    select(
        UserDB.id,
        UserDB.name,
        UserDB.email_id,
        UserDB.role,
        UserDB.role_id,
        UserDB.status,
        UserDB.customer_id,
    )
    .where(UserDB.customer_id == current_user.customer_id)
    .order_by(UserDB.id)
    .limit(limit)
    .offset(offset)
)
rows = (await db.execute(stmt)).mappings().all()

# ❌ Full-row ORM hydration (pulls password hash + unused columns) without pagination
rows = (await db.execute(select(UserDB))).scalars().all()
```

---

## 4. Backend API Testing (Strict ≥80% Code Coverage)

> Note: `--cov-fail-under=80` measures **Python backend code coverage**, **not** E2E journey coverage (see [qa/coverage-matrix.yaml](../../../qa/coverage-matrix.yaml) for E2E).

- Test via `httpx.AsyncClient(transport=ASGITransport(app=app))` organized by functional domain (`auth`, `admin`, `studio`, `workflows`, `knowledge`).
- Minimum matrix per endpoint: `2xx` happy path + parameter combinations/invalid chars/invalid length + `401` AuthN + `403` AuthZ/IDOR/dual-auth mismatch + `400/422` (`extra="forbid"`) + `404/409` + secret-absence + cache hit/invalidation.
- Use SQLite only for narrow unit tests; verify SQL dialect, locking, transactions, and migrations against the real DB engine in integration tests.

---

## 5. Third-Party Open-Source Library Governance

Pass all 5 gates in [oss-library-governance.md](./references/oss-library-governance.md): necessity vs stdlib/existing, permissive license (`MIT`/`Apache-2.0`/`BSD`), active maintenance + CVE scan, hygiene (`[dependency-groups] dev` + optional extras + `uv.lock`), and thin internal adapter wrapper.

---

## Completion Gate (Verify Before Merging)

- [ ] Fail-closed auth + `current_user.customer_id` tenant filter on reads, mutations, and vector queries.
- [ ] Projected columns + `extra="forbid"` request DTO + explicit `response_model` (zero leaked secrets).
- [ ] LLM security & reliability invariants met for provider/RAG/streaming endpoints (timeouts, quotas, SSRF, cancellation).
- [ ] Targeted Pytest positive + negative matrix green with **≥80% backend code coverage**: `.venv/bin/pytest backend/tests/<test_file>.py --cov=app/api/<module> --cov-fail-under=80`.
- [ ] Route-protection audit green: `.venv/bin/pytest backend/tests/test_route_protection_audit.py`.
- [ ] Policy check green: `./scripts/check-policies.sh`.
