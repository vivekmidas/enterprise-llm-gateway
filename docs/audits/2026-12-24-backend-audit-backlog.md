# Backend Audit Backlog (2026-12-24)

Ephemeral codebase findings extracted from `.agents/skills/backend-api-development/references/` so timeless engineering standards stay separated from issue tracking. Convert each open item into a GitHub Issue and remove it once verified fixed.

## Auth & RBAC (from `auth-and-rbac.md`)

- `backend/app/core/security/jwt.py`: `create_refresh_token` references undefined `data`; `create_access_token` ignores `expires_delta`; `cors_json_response` reflects any `Origin` with credentials; missing `type == "access"` and `jti` revocation check.
- `backend/app/core/config.py`: `ACCESS_TOKEN_EXPIRE_MINUTES` defaults to `3600` (60h) and `SECRET_KEY` has an insecure default.
- `backend/app/core/security/hash.py`: `memory_cost=1024` is 1 MiB (needs `>= 19456` KiB minimum; `65536` KiB default); duplicate hasher and unused `passlib` import in `backend/app/api/auth/router.py`.
- `backend/app/api/auth/dependencies.py`: Stray `@staticmethod` on module-level `get_current_admin`; `dynamic_api_guard` is fail-open on unmapped paths.
- `backend/app/main.py`: `CORSMiddleware` allows `allow_origin_regex=r"https?://.*"` with `allow_credentials=True`.

## Caching & Hot Paths (from `caching-and-hot-paths.md`)

- `backend/app/api/auth/dependencies.py`: `get_current_user` executes 5–6 DB queries per request and writes `last_used_at` on every M2M call; `_CACHED_ROUTE_RULES` has no cross-worker Redis invalidation.
- `backend/app/core/cache.py`: `WorkflowCache._local_compiled_cache` is an unbounded `dict` and omits `customer_id` from keys; `TraceStore.get_traces_in_range` performs N+1 `GET` calls; `TraceStore.save_trace` sends sequential commands instead of a pipeline.

## Data Protection & Queries (from `data-protection-and-queries.md`)

- `backend/app/api/admin/users/router.py`: Uses `select(usersDb)` (fetches `password` hash), untyped `dict` request/response bodies, and unbounded `list_users`.
- `backend/app/core/backup_exporter.py:108`: Executes `text(f"SELECT * FROM {table}")` without column allowlisting or secret stripping.
- `backend/app/repositories/document_repository.py`: `update_chunk_count`, `update_status`, and `update_embedding_information` filter only by `document_id` without `customer_id`.
- `backend/app/api/nodes/router.py:254`: Runs per-row `select(NodeDB)` inside a loop over `CustomerNodeDB` (N+1 query).

## OSS Dependencies (`backend/pyproject.toml`, from `oss-library-governance.md`)

- **Redundant JWT package:** Remove `jose` (unused; `pyjwt` is used in `app/core/security/jwt.py`).
- **Redundant password hashing packages:** Remove `passlib[bcrypt]` and `bcrypt` once legacy bcrypt hashes are migrated/confirmed unused (keep `argon2-cffi`; remove unused `CryptContext` import in `backend/app/api/auth/router.py`).
- **Overlapping MySQL drivers:** Audit whether `mysql-connector-python` and `pymysql` are still needed alongside `aiomysql` (move connector-node-only drivers to optional extras).
- **Invalid PEP 621 key & typo:** Lines 52–62 define `dev = [...]` directly under `[project]` with typo `"pytest-syncio"` instead of `"pytest-asyncio"`; consolidate dev tools under `[dependency-groups] dev`.
- **Heavy NLP package in core deps:** `spacy>=3.7.0` is listed in both core `dependencies` and `[project.optional-dependencies] plugins`; keep only in `plugins` if optional.
- **Unpinned core dependencies:** Add minimum version bounds for `fastapi`, `sqlalchemy`, `pyjwt`, `argon2-cffi`, `httpx`, `uvicorn[standard]`, and regenerate `backend/uv.lock`.
