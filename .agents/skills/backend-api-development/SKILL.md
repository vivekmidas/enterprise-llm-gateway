---
name: backend-api-development
description: >-
  Backend API engineering standards and review checklist for FastAPI, SQLAlchemy Async,
  Redis, and Pytest under backend/. Use when designing, implementing, refactoring, or
  reviewing backend endpoints, authentication and authorization (JWT, API keys, RBAC,
  tenant isolation), hot-path Redis/L1 caching, data protection and column-projected
  database queries (no SELECT *), positive and negative API tests, or evaluating and
  adding third-party open-source Python libraries. Do not use for frontend Next.js/React
  data fetching (use frontend-data-fetching) or product scoping alone (use product-manager).
  Deep FastAPI, SQLAlchemy Async, Redis caching, Pytest matrix, and OSS dependency
  runbook for backend/. Everyday invariants auto-load via backend/AGENTS.md; load
  this skill when adding new endpoints, AuthN/AuthZ rules, Redis caches, API test
  suites, or pyproject.toml packages.
---

# Backend API Development Standards
# Backend API Development Runbook

Single source of truth for building and reviewing FastAPI endpoints, data access, caching, testing, and open-source dependency selection in `backend/`. Load the linked reference guides only when working in that specific area.
Everyday invariants auto-load in [backend/AGENTS.md](../../../backend/AGENTS.md). Open **only** the reference file matching your task:

| Area | Non-Negotiable Rule | Reference Guide |
| Task Area | Reference Guide | Key Contract |
| --- | --- | --- |
| **AuthN & AuthZ** | Default-deny; short-lived JWT + revocation; dual-auth tenant match; Argon2id OWASP params | [Auth & RBAC](./references/auth-and-rbac.md) |
| **Caching & Hot Paths** | Cache read-heavy hot paths with tenant-scoped keys, explicit TTL + jitter, write invalidation, and batched Redis calls | [Caching & Hot Paths](./references/caching-and-hot-paths.md) |
| **Data Protection** | Never `SELECT *` or hydrate full ORM rows when only a subset is needed; strict Pydantic v2 DTOs; tenant-scoped queries | [Data Protection & Queries](./references/data-protection-and-queries.md) |
| **API Testing** | Every endpoint ships with isolated positive + negative tests (401, 403, 400/422, 404/IDOR, 409, cache, no secret leaks) | [API Testing Matrix](./references/api-testing-matrix.md) |
| **3rd-Party OSS** | Justify every package; check license, maintenance, and CVEs; zero duplicate libraries; wrap replaceable libs behind adapters | [OSS Library Governance](./references/oss-library-governance.md) |
| **AuthN / AuthZ / RBAC** | [auth-and-rbac.md](./references/auth-and-rbac.md) | `Depends(get_current_user)` + `dynamic_api_guard` / `require_permission`; `customer_id` filter; dual-auth tenant match; Argon2id KiB params |
| **Hot-Path Caching** | [caching-and-hot-paths.md](./references/caching-and-hot-paths.md) | `{service}:{domain}:v{ver}:{tenant_id}:{id}` keys, TTL + ±10% jitter, `MGET`/`pipeline()`, write invalidation, Redis-debounced `last_used_at` |
| **DTOs & Query Projection** | [data-protection-and-queries.md](./references/data-protection-and-queries.md) | Explicit `select(Model.col1, ...)` / `load_only`; zero `SELECT *`; Pydantic `extra="forbid"` + `response_model`; capped `limit`/`offset` |
| **Endpoint Test Matrix** | [api-testing-matrix.md](./references/api-testing-matrix.md) | `ASGITransport(app=app)` fixtures covering `2xx`, `401`, `403` (RBAC + IDOR), `400/422`, `404/409`, secret exclusion, cache invalidation |
| **New Python Package** | [oss-library-governance.md](./references/oss-library-governance.md) | 5 gates: stdlib/existing check, MIT/Apache/BSD license, CVE audit, `[dependency-groups] dev` / optional extras, adapter wrapper + `uv.lock` |

---

## 1. Authentication & Authorization (AuthN / AuthZ)

- **Fail closed by default:** Every non-public router/endpoint must explicitly enforce authentication (`Depends(get_current_user)`) and authorization (`Depends(dynamic_api_guard)` or `Depends(require_permission("module:sub:action"))`). Public endpoints must be explicitly allowlisted (`PUBLIC_PATHS`), never accidentally open because a route pattern is missing.
- **Strict tenant isolation (IDOR prevention):** Never trust client-supplied `customer_id` / `tenant_id` for non-`system_admin` callers. Always derive tenant scope from `current_user.customer_id` and include it in every `WHERE` clause (reads, updates, and deletes).
- **Token hygiene:**
  - Validate `exp`, `iat`, `iss`, `aud`, `jti`, and explicit `type == "access"` on access tokens (reject refresh tokens on API routes).
  - Keep access tokens short-lived (15–30 minutes); use refresh token rotation with `jti` revocation in Redis on logout, password change, or deactivation.
  - Set auth cookies with `httponly=True`, `samesite="lax"` (or `"strict"`), and `secure=settings.ENVIRONMENT != "development"`.
- **M2M API keys & Dual-Auth:**
  - Store only cryptographic hashes (`SHA-256` with `hmac.compare_digest` for high-entropy keys); display raw key once at creation.
  - Never escalate M2M keys to `system_admin` or `*:*:*`. In dual-auth mode (`X-API-Key` + JWT), verify `api_key.customer_id == user.customer_id` (403 on mismatch).
- **Password hashing:** Use `argon2-cffi` (Argon2id) with OWASP minimums (`memory_cost >= 19456` KiB, `time_cost >= 2`, `parallelism >= 1`). Note: `argon2-cffi` measures `memory_cost` in **KiB**, not MiB.
- **CORS & secrets:** Never combine `allow_credentials=True` with wildcard origin regexes (`https?://.*`) or dynamic `Origin` reflection. Require non-default `SECRET_KEY` in non-development environments.

Read [Auth & RBAC](./references/auth-and-rbac.md) for detailed implementation patterns and security audit rules.

---

## 2. Data Caching (Hot-Path Retrieval)

Cache only read-heavy, latency-sensitive, or DB-intensive hot paths—never cache blindly.

- **Primary hot-path candidates in `backend/`:**
  1. Per-request identity & RBAC context (`get_current_user` / `resolve_user_rbac_and_modules` / `lookup_api_key`).
  2. Route permission rules (`RoutePermissionDB`) synchronized across workers via a Redis version key or pub/sub.
  3. Compiled workflows & read-heavy configuration (`WorkflowCache`, `DomainSchemaDB`, `LLMProfileDB` defaults).
- **Avoid write amplification on read hot paths:** Do not `UPDATE ... SET last_used_at` + `COMMIT` in SQL on every M2M API request; debounce via Redis (`SET key 1 EX 300 NX`) or flush asynchronously.
- **Key design:** Always namespace with `{service}:{domain}:v{schema_ver}:{tenant_id}:{entity_id}` so cross-tenant cache bleed is impossible.
- **TTL, jitter & bounding:** Every Redis key must have an explicit TTL (add ±10% jitter to prevent synchronized expiry storms). Bound all in-process L1 caches (e.g., `cachetools.TTLCache` / `LRUCache` with `maxsize`)—never use unbounded module-level `dict`s.
- **Batching & invalidation:**
  - Replace N+1 Redis `GET` loops with `MGET` or `pipeline()`.
  - Never run `KEYS *` in production; track version tokens or bounded index sets for invalidation.
  - Invalidate affected cache keys immediately on every write (user status change, role/permission edit, API key revoke, workflow update).
  - Degrade gracefully to DB on Redis failure for non-security caches; fail closed for token revocation checks.

Read [Caching & Hot Paths](./references/caching-and-hot-paths.md) for cache-aside, stampede protection, and Redis pipeline patterns.

---

## 3. Data Protection & Query Projection (No `*` Retrieval)

- **Zero `SELECT *` in raw SQL:** Always enumerate explicit columns. Never interpolate table/column names without strict allowlist validation.
- **Explicit column projection in SQLAlchemy:**
  - For read endpoints, list views, and existence checks, select only required columns—never hydrate full ORM entities (`select(UserDB)`) when only 4–6 fields are needed.
  - Use `select(UserDB.id, UserDB.name, UserDB.email_id, ...)` for read DTOs, `select(exists().where(...))` or `select(Model.id)` for existence checks, and `.options(load_only(...))` when an ORM instance is required.
- **Never fetch or serialize secrets/sensitive columns on standard paths:** Exclude `password`, `key_hash`, raw OAuth/provider credentials, and internal tokens at the query layer AND response schema layer.
- **Strict Pydantic v2 DTO boundaries:**
  - Every endpoint must declare typed Pydantic request models (`model_config = ConfigDict(extra="forbid")` on write payloads to block mass assignment) and explicit `response_model=...` DTOs.
  - Never accept or return untyped `dict` / `Dict[str, Any]` or raw SQLAlchemy ORM objects.
- **Bounded pagination & tenant-scoped mutations:**
  - Every collection `GET` endpoint must enforce `limit` (capped, e.g., `le=100`) and `offset` or cursor pagination.
  - Every `UPDATE`/`DELETE` repository method must accept and filter by `customer_id` (unless explicitly marked system-wide).

## Canonical Projected Query Pattern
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
    select(UserDB.id, UserDB.name, UserDB.email_id, UserDB.role_id, UserDB.status, UserDB.customer_id)
    .where(UserDB.customer_id == current_user.customer_id)
    .order_by(UserDB.id)
    .limit(limit)
    .offset(offset)
)
rows = (await db.execute(stmt)).mappings().all()

# ❌ Full-row ORM hydration (pulls password hash + unused columns) without pagination
rows = (await db.execute(select(UserDB))).scalars().all()
```

Read [Data Protection & Queries](./references/data-protection-and-queries.md) for DTO contracts, PII redaction, and repository rules.

---

## 4. API Testing (Strict ≥80% Coverage, Positive & Negative Matrix)

No backend API change is complete without automated pytest coverage exercising both success and failure boundaries via `httpx.AsyncClient(transport=ASGITransport(app=app))`.

- **Strict ≥80% coverage gate:** Every API module/endpoint must achieve **at least 80% test coverage** (`--cov=app/api/<module> --cov-fail-under=80`). Do not merge API code below 80% coverage.
- **Categorize by functionality:** Group test files, classes, and pytest markers by functional domain (e.g., `auth`, `admin`, `studio`, `workflows`, `knowledge`) so suites run cleanly per feature area.
- **Minimum test matrix for every endpoint:**
  1. **Positive (Happy Path):** Valid auth + role + tenant payload returns expected HTTP status (`200`/`201`/`204`), exact response schema, and persisted DB state.
  2. **Parameter-Level Input Matrix (Positive & Negative):** Test all parameter combinations, edge cases, and invalid inputs. Example for login (2 params: `username`, `password`): valid+valid (`200`), invalid username+valid password (`401`), valid username+invalid password (`401`), invalid+invalid (`401`), empty/missing fields (`422`), invalid characters (special/control/SQLi/XSS payloads), and invalid length (below min / above max).
  3. **AuthN Negative (`401`):** Missing token/key, expired JWT, malformed/tampered JWT, wrong token type (`refresh` used as `access`), revoked/expired API key.
  4. **AuthZ Negative (`403`):** Authenticated user lacking required permission, wrong HTTP method for granted permission, deactivated/suspended user, cross-tenant user accessing another tenant's resource, dual-auth API key + JWT tenant mismatch, privilege escalation attempt (e.g., tenant admin assigning `system_admin`).
  5. **Validation Negative (`400`/`422`):** Missing required fields, invalid types/formats, boundary violations (`limit=0`, `limit=10000`), invalid characters, invalid length, unexpected extra fields rejected by `extra="forbid"`.
  6. **Resource & State Negative (`404`/`409`):** Non-existent ID (`404`), cross-tenant ID lookup returns `403`/`404` without leaking existence, duplicate unique key (`409`).
  7. **Data Protection & Caching Assertions:** Assert secret fields (`password`, `key_hash`, tokens) are absent from response JSON; assert cache hit avoids DB query and mutation invalidates cached value.
- **Test isolation:** Never pollute the live/dev database. Use dedicated test DB fixtures with rollback/cleanup per test and dependency overrides (`app.dependency_overrides`) when isolating external services (Redis, Qdrant, LLM providers).

Read [API Testing Matrix](./references/api-testing-matrix.md) for reusable fixtures, parameter matrices, and pytest templates.

---

## 5. Third-Party Open-Source Library Governance

Before adding any new dependency to `backend/pyproject.toml`, verify all five gates:

1. **Necessity:** Can Python stdlib or an already-installed library solve this cleanly? Never add a second library for an existing capability.
2. **License compatibility:** Allow `MIT`, `Apache-2.0`, `BSD-2-Clause`, `BSD-3-Clause`, `ISC`, `PSF`. Block or escalate `GPL`, `AGPL`, `LGPL`, `SSPL`, or proprietary/unclear licenses.
3. **Health & security:** Active maintenance (recent releases, Python 3.11+ support), reputable maintainer, no unpatched high/critical CVEs (`pip-audit` / `uv audit`).
4. **Dependency hygiene:**
   - Declare minimal version bounds in `backend/pyproject.toml` and commit `backend/uv.lock`.
   - Keep dev-only tools (`pytest`, `pytest-asyncio`, `ruff`, `mypy`, `pip-audit`) strictly inside `[dependency-groups] dev`.
   - Keep heavy/domain-specific packages (`spacy`, `presidio-*`, `transformers`) in `[project.optional-dependencies]`.
5. **Thin adapter boundary:** Wrap replaceable OSS libraries (caching, vector DBs, PDF parsers, auth providers, LLM SDKs) behind small internal modules under `backend/app/core/` or `backend/app/utils/` so routers and services never couple directly to vendor internals.

Read [OSS Library Governance](./references/oss-library-governance.md) for the full rubric, license matrix, and current `backend/pyproject.toml` cleanup backlog.

---

## Verification Checklist (Run Before Completing Backend Changes)

- [ ] AuthN/AuthZ verified: endpoint protected, fail-closed, tenant-scoped, no privilege escalation.
- [ ] Queries projected: zero `SELECT *`, explicit columns / `load_only`, pagination bounds on lists.
- [ ] DTOs strict: Pydantic request (`extra="forbid"`) and `response_model` defined; zero secret fields exposed.
- [ ] Caching sound: hot paths cached with tenant-scoped keys + TTL + write invalidation; no N+1 Redis loops or per-request DB writes on read paths.
- [ ] Tests passing & ≥80% coverage: positive + negative parameter matrix (valid/invalid combos, invalid chars, invalid length), categorized by functionality, executed via `.venv/bin/pytest backend/tests/<test_file>.py --cov=app/api/<module> --cov-fail-under=80`.
- [ ] Dependencies clean: no redundant/unvetted OSS libraries added; `uv.lock` updated if `pyproject.toml` changed.
## Completion Gate
- [ ] Fail-closed auth + `current_user.customer_id` tenant filter on reads/mutations.
- [ ] Projected columns + `extra="forbid"` request DTO + explicit `response_model` (zero leaked secrets).
- [ ] Targeted Pytest positive + negative matrix green with **≥80% coverage**: `.venv/bin/pytest backend/tests/<test_file>.py --cov=app/api/<module> --cov-fail-under=80`.
