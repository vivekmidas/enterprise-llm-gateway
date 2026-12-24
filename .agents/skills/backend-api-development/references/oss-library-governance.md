# Third-Party Open-Source Library Governance (`backend/`)

## 1. Pre-Adoption Evaluation Gate

Before adding any package to `backend/pyproject.toml`, pass all five checks:

1. **Need vs. Stdlib / Existing Stack**
   - Prefer Python 3.11+ stdlib (`secrets`, `hmac`, `hashlib`, `asyncio`, `functools`, `ipaddress`, `urllib.parse`) or already-installed libraries (`httpx`, `pydantic`, `sqlalchemy`, `redis`, `structlog`, `pyjwt`, `argon2-cffi`).
   - Never add a second library that overlaps an existing capability.
2. **License Compatibility**
   - **Approved:** `MIT`, `Apache-2.0`, `BSD-2-Clause`, `BSD-3-Clause`, `ISC`, `PSF-2.0`.
   - **Requires explicit user approval:** `LGPL`, `MPL-2.0`.
   - **Blocked (copyleft / restrictive):** `GPL-*`, `AGPL-*`, `SSPL`, `BSL`, proprietary, or unlicensed packages.
   - Check transitive dependencies as well as the direct package.
3. **Maintenance, Community & CVE Health**
   - Verify active commits/releases within the last 12 months, Python 3.11+ wheel support, and no deprecation notices (e.g., `passlib` and `python-jose` are effectively unmaintained).
   - Run vulnerability scanning (`uv run pip-audit` or `uv audit`) before merging.
   - Prefer well-established libraries over tiny single-maintainer packages for security-critical paths (crypto, JWT, XML/HTML parsing, serialization).
4. **Dependency Hygiene & Optional Extras**
   - Pin minimum safe versions (and upper major bounds for breaking-change-prone packages) in `backend/pyproject.toml` and commit `backend/uv.lock`.
   - Place test/lint/audit tools strictly in `[dependency-groups] dev`.
   - Place heavy/optional ML, NLP, or plugin libraries (`spacy`, `presidio-*`, `transformers`) in `[project.optional-dependencies]` and lazy-import them so base API startup stays fast and lean.
5. **Thin Internal Adapter Boundary**
   - Never import third-party SDK internals across dozens of routers.
   - Wrap replaceable OSS libraries behind a focused internal module (e.g., `app/core/security/jwt.py`, `app/core/security/hash.py`, `app/core/cache.py`, `app/utils/http_client.py`) so swapping a library touches one file instead of the whole codebase.

## 2. Recommended Standard Stack for `backend/`

| Capability | Approved Library | Avoid / Do Not Add |
| --- | --- | --- |
| Web / Validation | `fastapi`, `pydantic>=2`, `pydantic-settings` | Flask/DRF, Pydantic v1 shims |
| JWT | `pyjwt[crypto]` | `jose`, `python-jose` (unmaintained / CVEs) |
| Password Hashing | `argon2-cffi` | `passlib`, `bcrypt` (redundant; `passlib` unmaintained on Py 3.12+) |
| Async ORM & MySQL | `sqlalchemy[asyncio]`, `aiomysql` (+ `aiosqlite` for unit tests) | Multiple MySQL drivers (`mysql-connector-python` + `pymysql` + `aiomysql`) unless explicitly required by a specific plugin |
| Migrations | `alembic` (or unified `app/db/migrations.py`) | Ad-hoc manual DDL in routers |
| Caching & L1 Bound | `redis>=5` (async) + `cachetools` (bounded L1 LRU/TTL) | Unbounded module-level `dict` caches |
| HTTP Client | `httpx` (async, pooled via lifespan) | `requests` inside `async def` handlers (blocks event loop) |
| Structured Logging | `structlog` + `opentelemetry-*` | Raw `print()` or untyped string interpolation for secrets |
| Testing | `pytest`, `pytest-asyncio`, `httpx`, `fakeredis` (optional) | Unisolated tests writing to dev DB |

## 3. Tracked Codebase Findings

Open `backend/pyproject.toml` cleanup items are tracked separately in [2026-12-24-backend-audit-backlog.md](../../../../docs/audits/2026-12-24-backend-audit-backlog.md).
