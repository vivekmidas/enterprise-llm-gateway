# API Testing Matrix & Patterns Reference (`backend/`)

## 1. Mandatory Coverage & Positive/Negative Test Matrix

- **Strict ≥80% Backend Code Coverage Gate:** Every API module/router under `backend/app/api/` must maintain **at least 80% Python line/statement coverage** (`--cov-fail-under=80`). Do not conflate this with E2E journey coverage (see `qa/coverage-matrix.yaml`).
- **Categorize by Functionality:** Organize test files, `class Test<Functionality>` blocks, and pytest markers (`@pytest.mark.<domain>`) by functional domain (`auth`, `admin`, `studio`, `workflows`, `knowledge`, etc.).

Every new or modified endpoint under `backend/app/api/` must have pytest tests covering all applicable rows below:

| Category | Test Cases | Expected Result |
| --- | --- | --- |
| **Positive (Happy Path)** | Valid JWT / API key, authorized role, valid payload, valid tenant | `200` / `201` / `204`; response matches exact Pydantic DTO; DB state persisted |
| **Positive (Pagination & Filtering)** | `limit`, `offset`, tenant filter, empty result set | Bounded count returned; exact ordering; no cross-tenant rows |
| **Negative — AuthN (`401`)** | Missing `Authorization` + cookie; expired JWT; invalid signature/tampered payload; `refresh` token sent as access token; revoked or expired `X-API-Key` | `401 Unauthorized`; no side effects in DB |
| **Negative — AuthZ (`403`)** | Valid user missing required `x:y:z` permission; read-only role calling `POST`/`PUT`/`DELETE`; suspended/deactivated user; cross-tenant access (Tenant A reading/updating/deleting Tenant B resource); dual-auth JWT + API key tenant mismatch; tenant admin attempting `system_admin` escalation | `403 Forbidden`; target resource unchanged |
| **Parameter Combinations** | All valid/invalid param pairings (e.g., login: valid+valid, invalid user+valid pass, valid user+invalid pass, invalid+invalid) | Expected `2xx` only for fully valid combination; `401`/`400`/`422` otherwise |
| **Negative — Validation (`400`/`422`)** | Missing/empty/null fields; wrong types; invalid email/UUID; **invalid characters** (control chars, special chars, SQLi/XSS strings, malformed unicode); **invalid length** (too short / exceeding max length); negative/excessive `limit`; unexpected extra fields (`extra="forbid"` mass-assignment attempt); weak password | `422 Unprocessable Entity` (or `400`) with clear field error |
| **Negative — Resource & Conflict (`404`/`409`)** | Non-existent resource ID; duplicate unique field (e.g., duplicate email/slug); deleting already-deleted resource | `404 Not Found` / `409 Conflict` |
| **Negative — Data Protection** | Inspect raw JSON keys of every `200`/`201` response | Sensitive fields (`password`, `key_hash`, `client_secret`, internal tokens) strictly absent |
| **Caching Behavior** | Repeated hot-path read -> cache hit; write/update/delete -> cache invalidated; Redis outage -> graceful DB fallback (for perf caches) | DB query count drops on hit; fresh value served immediately after mutation |

## 2. Test Architecture & Isolation Rules

- **Never mutate the shared dev/production database:** Wrap each test in a transaction checkpoint rolled back after the test, injected via `app.dependency_overrides[get_db]`. Use `sqlite+aiosqlite:///:memory:` **only** for narrow unit tests — run integration tests touching SQL dialect behavior, JSON queries, locking, enums, or migrations against the real target DB engine.
- **Checkpoint & rollback:** Take a database transaction checkpoint before every test and roll back after the test completes.
- **Clean up `app.dependency_overrides`** in fixture teardown (`try ... finally: app.dependency_overrides.clear()`).
- **Reset global caches between tests:** Clear `workflow_cache`, `_CACHED_ROUTE_RULES`, or mock Redis (`fakeredis` / stub) so tests never leak state across files.
- **Test through the real ASGI stack:** Use `httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")` so middleware, CORS headers, FastAPI dependencies, validation, and response serialization are all exercised together.
- **Parametrize negative matrices:** Use `@pytest.mark.parametrize` for invalid tokens, disallowed roles, and malformed payloads to keep tests concise and readable.

## 3. Reference Pytest Template

```python
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base, get_db
from app.core.security.jwt import create_access_token
from app.main import app


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest.fixture
async def api_client(db_session: AsyncSession):
    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_endpoint_rejects_unauthenticated(api_client: AsyncClient):
    resp = await api_client.get("/api/admin/users")
    assert resp.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_token", ["not-a-jwt", "Bearer.invalid.sig"])
async def test_endpoint_rejects_malformed_jwt(api_client: AsyncClient, bad_token: str):
    resp = await api_client.get(
        "/api/admin/users",
        headers={"Authorization": f"Bearer {bad_token}"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_response_never_leaks_secret_fields(api_client: AsyncClient, tenant_admin_headers: dict):
    resp = await api_client.get("/api/admin/users", headers=tenant_admin_headers)
    assert resp.status_code == 200
    for user in resp.json():
        assert "password" not in user
        assert "key_hash" not in user
```

## 4. Running Backend Tests (With Mandatory ≥80% Coverage Gate)

```bash
.venv/bin/pytest backend/tests/test_<feature>.py -v
```

Mandatory coverage enforcement (must be ≥80%):

```bash
.venv/bin/pytest backend/tests/test_<feature>.py --cov=app/api/<module> --cov-report=term-missing --cov-fail-under=80
```
