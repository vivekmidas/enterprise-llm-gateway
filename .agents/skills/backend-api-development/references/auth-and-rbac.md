# Authentication & Authorization Reference (`backend/`)

## 1. Layered Auth Architecture

```text
Request
  -> CORSMiddleware (strict allowlisted origins only)
  -> AuthenticationMiddleware (fast reject missing/invalid JWT; delegate API keys)
  -> FastAPI Dependencies:
       1. get_current_user (resolve JWT / API Key / Dual-Auth + tenant + active status)
       2. dynamic_api_guard / require_permission("module:sub:action") (RBAC + HTTP method)
       3. Service / Repository layer (enforce customer_id == current_user.customer_id)
```

## 2. JWT & Session Rules

- **Mandatory claims:** `sub`, `jti` (UUIDv4), `iat`, `exp`, `iss`, `aud`, `type` (`"access"` or `"refresh"`), `customer_id`, `role_type`.
- **Keep JWTs lean:** Do not stuff large mutable permission arrays or UI module lists into long-lived tokens; resolve permissions from short-TTL Redis cache keyed by `(role_id, customer_id)` so revocations take effect within seconds.
- **Explicit `type` validation:** `decode_access_token()` must assert `decoded.get("type") == "access"` so a refresh token can never authenticate API endpoints.
- **Respect `expires_delta` & keep TTL short:**
  - Access token: `15–30` minutes.
  - Refresh token: `7` days, rotated on use, with `jti` stored/revoked in Redis (`revoked:jti:{jti}`).
- **Cookie security flags:**
  ```python
  is_prod = settings.ENVIRONMENT != "development"
  response.set_cookie(
      key="token",
      value=token,
      httponly=True,
      secure=is_prod,
      samesite="lax",
      max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
      path="/",
  )
  ```
- **Secret key guard:** Refuse startup in non-development environments if `SECRET_KEY` is still the default placeholder or shorter than 32 bytes.

## 3. Password Hashing (Argon2id)

`argon2-cffi` measures `memory_cost` in **KiB** (1024 KiB = 1 MiB, NOT 1 GiB).

```python
from argon2 import PasswordHasher

# OWASP recommended baseline (~19 MiB - 64 MiB)
argon2_ph = PasswordHasher(
    time_cost=2,
    memory_cost=65536,  # 64 MiB (in KiB)
    parallelism=4,
    hash_len=32,
    salt_len=16,
)
```

- Keep a single `PasswordHasher` instance in `backend/app/core/security/hash.py` (never duplicate in routers).
- Do not `.strip()` passwords silently if you want full entropy; if trimming is required for legacy compatibility, document it and stay consistent across create/login.
- Rehash on login when `argon2_ph.check_needs_rehash(user.password)` returns `True`.

## 4. M2M API Keys & Dual-Auth

- Format: `gw_live_<secrets.token_urlsafe(32)>`. Store only `key_prefix` (for display) and `SHA-256` `key_hash`. Compare with `hmac.compare_digest`.
- Never resolve an API key to its creator's personal role or `system_admin`. Bind strictly to `api_key.customer_id` + explicit `role_id` / `scopes` / `allowed_workflow_ids`.
- Strip `*:*:*` from any API key permission set.
- Verify tenant `CustomerDB.status == "active"` and `expires_at` (use timezone-aware `datetime.now(timezone.utc)` consistently).
- In Dual-Auth (`X-API-Key` + `Authorization: Bearer <JWT>`), fail with `403` when `str(api_key.customer_id) != str(user.customer_id)`.

## 5. RBAC, Fail-Closed Guards & Privilege Escalation Prevention

- **Fail closed:** Unmatched routes in `dynamic_api_guard` should either require an explicit `require_permission(...)` dependency or default-deny rather than silently allowing access.
- **Role assignment guard:** When a `tenant_admin` creates or updates a user:
  - Reject assigning `system_admin` or any role with `is_system_preset` system-admin privileges (`403`).
  - Reject assigning a `role_id` belonging to another tenant (`403`).
  - Reject modifying `customer_id` unless caller is `system_admin`.
- **CORS:** Never use `allow_origin_regex=r"https?://.*"` with `allow_credentials=True`, and never echo arbitrary `request.headers["origin"]` in custom error responses (`cors_json_response`). Restrict origins to an explicit configured allowlist (`settings.CORS_ALLOWED_ORIGINS`).

## 6. Known Codebase Audit Items to Fix When Touching Auth Files

- `backend/app/core/security/jwt.py`: `create_refresh_token` references undefined `data`; `create_access_token` ignores `expires_delta`; `cors_json_response` reflects any `Origin` with credentials; missing `type == "access"` & `jti` revocation check.
- `backend/app/core/config.py`: `ACCESS_TOKEN_EXPIRE_MINUTES` defaults to `3600` (60h) and `SECRET_KEY` has an insecure default.
- `backend/app/core/security/hash.py`: `memory_cost=1024` is 1 MiB (needs `>= 19456` KiB); duplicate hasher & unused `passlib` import in `backend/app/api/auth/router.py`.
- `backend/app/api/auth/dependencies.py`: Stray `@staticmethod` on module-level `get_current_admin`; `dynamic_api_guard` is fail-open on unmapped paths.
- `backend/app/main.py`: `CORSMiddleware` allows `allow_origin_regex=r"https?://.*"` with `allow_credentials=True`.
