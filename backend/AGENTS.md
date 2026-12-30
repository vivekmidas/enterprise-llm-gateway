# Backend Engineering Rules (`backend/`)

Always-on invariants for FastAPI, SQLAlchemy Async, Redis, and Pytest under `backend/`. For detailed templates and edge cases, load `.agents/skills/backend-api-development/SKILL.md` and its `references/*.md`.

## 1. AuthN, AuthZ & Tenant Isolation
- **Fail closed (AuthN + AuthZ formula)**: Every non-public route requires (a) **AuthN** (`get_current_user` or combined guard) AND (b) **AuthZ** (`dynamic_api_guard`, `require_permission("module:sub:action")`, `require_admin_or_system_admin`, or `require_system_admin`) unless explicitly allowlisted as authenticated-unscoped (e.g., `GET /auth/me`). Public endpoints require explicit `PUBLIC_PATHS` allowlisting only.
- **Tenant scope (IDOR block)**: Never trust client-supplied `customer_id`/`tenant_id` for non-`system_admin` callers; derive from `current_user.customer_id` in every `SELECT`/`UPDATE`/`DELETE` `WHERE` clause.
- **Tokens & M2M keys**: Validate `exp`, `iat`, `iss`, `aud`, `jti`, and `type == "access"` (default TTL `<= 15m`; hard cap `30m` with waiver). Hash M2M keys with `SHA-256` + `hmac.compare_digest`; never escalate M2M keys to `system_admin`/`*:*:*`; enforce `api_key.customer_id == user.customer_id` (403 on mismatch) in dual-auth. Argon2id passwords via `argon2-cffi` (OWASP floor `memory_cost >= 19456` KiB, repo default `65536` KiB, `time_cost >= 2`).

## 2. Data Protection, DTOs & Query Projection
- **Zero `SELECT *`**: Project explicit columns (`select(UserDB.id, UserDB.name, ...)`, `select(exists().where(...))`, or `.options(load_only(...))`). Never hydrate full ORM rows containing `password`, `key_hash`, or raw provider secrets on standard reads.
- **Strict Pydantic v2 DTOs**: Require `model_config = ConfigDict(extra="forbid")` on write payloads and explicit `response_model=...` DTOs. Never accept/return untyped `dict` or raw ORM models.
- **Bounded lists**: Cap collection `GET` endpoints with `limit` (e.g. `le=100`) and `offset`/cursor pagination.

## 3. Hot-Path Caching
- Namespace Redis keys as `{service}:{domain}:v{ver}:{tenant_id}:{entity_id}` with explicit TTL + ±10% jitter; bound L1 caches (`cachetools.TTLCache`/`LRUCache` with `maxsize`).
- Batch Redis lookups (`MGET`/`pipeline()`), never `KEYS *`, avoid per-request SQL writes on read hot paths (debounce `last_used_at` in Redis), and invalidate keys immediately on mutations. Fail closed on token revocation checks; degrade to DB for non-security caches.

## 4. Testing & Dependencies
- Ship every endpoint change with isolated `httpx.AsyncClient(transport=ASGITransport(app=app))` Pytest coverage (**strict ≥80% backend code coverage**, `--cov-fail-under=80` — distinct from E2E matrix coverage in `qa/coverage-matrix.yaml`), categorized by functionality: happy path + parameter-level positive/negative matrix (valid/invalid combos, invalid chars, invalid length) + `401`, `403` (RBAC + cross-tenant), `400`/`422` (`extra="forbid"`), `404`/`409`, secret-absence, and cache invalidation. Run via `.venv/bin/pytest backend/tests/<file>.py --cov=app/api/<module> --cov-fail-under=80`.
- **Manifest-to-route contract (no 404/405 drift)**: Whenever adding/editing a node `manifest.json` `"source": "/api/..."` URL or any FastAPI router endpoint, run `.venv/bin/pytest --noconftest backend/tests/test_node_manifest_sources.py -v` to confirm every manifest `source` maps to a registered `GET` route. Never add new entries to `LEGACY_MISSING_ALLOWLIST`.
- Before adding any package to `backend/pyproject.toml`, load `.agents/skills/backend-api-development/references/oss-library-governance.md` (check stdlib/existing libs, permissive license, CVEs, `[dependency-groups] dev`, adapter wrapper, and `uv.lock`).
