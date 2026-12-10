# Data Protection & Query Projection Reference (`backend/`)

## 1. Zero `*` Retrieval (Explicit Column Projection)

Never pull columns the caller does not need. Over-fetching wastes DB I/O, network bandwidth, ORM hydration CPU, and increases the blast radius of accidental serialization leaks.

### A. Read / List Endpoints (Preferred: Column-Tuple Select)

```python
from sqlalchemy import select
from app.models.db_models import UserDB

stmt = (
    select(
        UserDB.id,
        UserDB.name,
        UserDB.username,
        UserDB.email_id,
        UserDB.role,
        UserDB.role_id,
        UserDB.status,
        UserDB.customer_id,
    )
    .where(UserDB.customer_id == tenant_id)
    .order_by(UserDB.id)
    .limit(limit)
    .offset(offset)
)
rows = (await db.execute(stmt)).mappings().all()
return [UserListItem.model_validate(row) for row in rows]
```

### B. When an ORM Instance Is Required (`load_only`)

If you must mutate a single entity or access relationships, defer large or sensitive columns:

```python
from sqlalchemy.orm import load_only

stmt = (
    select(UserDB)
    .options(load_only(UserDB.id, UserDB.role, UserDB.role_id, UserDB.customer_id, UserDB.status))
    .where(UserDB.id == user_id, UserDB.customer_id == tenant_id)
)
```

### C. Existence & Uniqueness Checks (`exists()` or Primary Key Only)

```python
# ✅ Lightweight existence check
stmt = select(UserDB.id).where(UserDB.email_id == payload.email).limit(1)
if (await db.execute(stmt)).scalar_one_or_none() is not None:
    raise HTTPException(status_code=409, detail="Email already exists")

# ❌ Hydrating full UserDB row (including password hash) just to check duplicates
dup = (await db.execute(select(UserDB).where(UserDB.email_id == email))).scalar_one_or_none()
```

### D. Raw SQL Queries

- **Never** write `SELECT * FROM ...` in application or export code.
- Always enumerate an explicit column allowlist per table (excluding secrets such as `password`, `key_hash`, OAuth tokens, and encrypted API keys unless explicitly authorized for encrypted vault export).
- Always pass parameters via SQLAlchemy bound parameters (`text("SELECT id, name FROM users WHERE id = :id").bindparams(id=uid)`), never f-strings.

## 2. Strict Pydantic v2 DTO Boundaries

- **Request schemas (writes):** Use `ConfigDict(extra="forbid")` to reject unexpected/mass-assignment fields (e.g., `role`, `is_admin`, `customer_id`).
- **Response schemas (reads):** Always declare `response_model=...` on the FastAPI route decorator. Never return `dict`, `Dict[str, Any]`, or raw ORM models directly.
- **Secret redaction:**
  - Never include `password`, `password_hash`, `key_hash`, `client_secret`, or raw provider keys in any response DTO or structured log event.
  - On credential/API-key creation endpoints, return a dedicated one-time response schema (`APIKeyCreateResponse`) that exposes `plaintext_key` once, while `GET` list/detail schemas (`APIKeyReadResponse`) return only `key_prefix` + metadata.
  - Mask secrets in `structlog` / logging processors before emitting logs.

```python
from pydantic import BaseModel, ConfigDict, EmailStr, Field

class UserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)
    role_id: str | None = None
    role: str = Field(default="tenant_user", max_length=64)

class UserPublicResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    email_id: EmailStr
    role: str
    role_id: str | None = None
    status: str
    customer_id: str | None = None
```

## 3. Tenant Scoping & Bounded Queries

- **Defense-in-depth on repositories:** Every tenant-owned repository `get`, `list`, `update`, and `delete` method must require `customer_id` as a keyword-only parameter and include `.where(Model.customer_id == customer_id)` directly in SQL.
- **Pagination caps:** Every list endpoint must accept bounded pagination:
  ```python
  limit: int = Query(default=50, ge=1, le=100),
  offset: int = Query(default=0, ge=0),
  ```
- **Avoid N+1 SQL loops:** Never query `NodeDB` or related tables inside a `for` loop over rows (`backend/app/api/nodes/router.py`); use SQL `JOIN` or `WHERE id IN (...)` batch lookup.

## 4. Known Codebase Audit Items

- `backend/app/api/admin/users/router.py`: Uses `select(usersDb)` (fetches `password` hash), untyped `dict` request/response bodies, and unbounded `list_users`.
- `backend/app/core/backup_exporter.py:108`: Executes `text(f"SELECT * FROM {table}")` without column allowlisting or secret stripping.
- `backend/app/repositories/document_repository.py`: `update_chunk_count`, `update_status`, and `update_embedding_information` filter only by `document_id` without `customer_id`.
- `backend/app/api/nodes/router.py:254`: Runs per-row `select(NodeDB)` inside a loop over `CustomerNodeDB` (N+1 query).
