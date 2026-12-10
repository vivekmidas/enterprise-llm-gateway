# Data Caching & Hot-Path Retrieval Reference (`backend/`)

## 1. When to Cache (Decision Gate)

Cache a query or computation **only** when it meets at least one criterion:
- Executed on every (or nearly every) HTTP request (auth/RBAC context, API key validation, route permission rules).
- Expensive to construct (compiled LangGraph workflows, domain schema graphs, LLM profile resolution).
- High read-to-write ratio (>10:1) with bounded cardinality and clear invalidation triggers.

Do **not** cache:
- Highly volatile transactional state (job progress counters already in Redis, write-heavy audit logs).
- Unbounded search queries with arbitrary user filters unless normalized and short-TTL.
- Raw secrets (never cache plaintext passwords, OAuth client secrets, or unhashed API keys).

## 2. Hot-Path Caching Patterns

### A. Cache-Aside with Jitter & Tenant Namespacing

```python
import json
import random
from typing import Optional

def _ttl_with_jitter(base_ttl: int, jitter_pct: float = 0.1) -> int:
    delta = int(base_ttl * jitter_pct)
    return max(1, base_ttl + random.randint(-delta, delta))

def auth_ctx_key(customer_id: str | None, user_id: str) -> str:
    tenant = customer_id or "system"
    return f"gw:auth_ctx:v1:{tenant}:{user_id}"

async def get_cached_auth_ctx(redis_client, customer_id: str | None, user_id: str) -> Optional[dict]:
    raw = await redis_client.get(auth_ctx_key(customer_id, user_id))
    return json.loads(raw) if raw else None

async def set_cached_auth_ctx(redis_client, customer_id: str | None, user_id: str, payload: dict, ttl: int = 120) -> None:
    await redis_client.setex(
        auth_ctx_key(customer_id, user_id),
        _ttl_with_jitter(ttl),
        json.dumps(payload),
    )
```

### B. Stampede Protection (Single-Flight / Lock)

For expensive cache rebuilds (e.g., compiling workflows or hydrating large tenant RBAC maps):
1. Use an in-process `asyncio.Lock` per key (prevents duplicate rebuilds inside one worker).
2. For cross-worker rebuilds, use a short Redis lock (`SET lock:{key} 1 NX EX 10`) or serve stale-while-revalidate when safe.

### C. Avoid Write Amplification on Read Hot Paths

Never execute a SQL `UPDATE` + `COMMIT` inside a read/auth dependency (such as updating `api_keys.last_used_at` on every API request). Instead, debounce with Redis:

```python
# Update DB at most once every 5 minutes per API key
touch_key = f"gw:apikey_touch:v1:{api_key_id}"
if await redis_client.set(touch_key, "1", ex=300, nx=True):
    await db.execute(
        update(APIKeyDB).where(APIKeyDB.id == api_key_id).values(last_used_at=datetime.now(timezone.utc))
    )
    await db.commit()
```

### D. Batch Redis Operations (`MGET` & Pipelines)

```python
# ✅ Single round-trip for multi-key reads
keys = [f"trace:{tid}" for tid in trace_ids]
raw_items = await redis_client.mget(keys) if keys else []

# ✅ Single round-trip for multi-key writes
async with redis_client.pipeline(transaction=False) as pipe:
    pipe.setex(key, 86400, serialized)
    pipe.zadd("traces:index", {trace_id: now})
    pipe.zremrangebyscore("traces:index", 0, now - 86400)
    await pipe.execute()

# ❌ N+1 round-trips inside a loop
for tid in trace_ids:
    data = await redis_client.get(f"trace:{tid}")
```

## 3. Two-Tier (L1 Memory + L2 Redis) Hybrid Caching

Used for non-serializable Python objects (compiled LangGraph graphs, compiled regex route tables):
- **Bound L1 memory:** Use `cachetools.TTLCache(maxsize=256, ttl=300)` or `LRUCache(maxsize=256)`—never an unbounded `dict`.
- **Cross-worker invalidation:** Store a monotonic version counter in Redis (e.g., `gw:rbac_routes:ver` via `INCR` on any `RoutePermissionDB` write). Workers compare local `version` against Redis (or check with a short local TTL of 5–10s) instead of holding stale worker-local state indefinitely.
- **Always include `customer_id` in cache keys** for tenant-owned resources (e.g., `compiled_workflow_data:{customer_id}:{agent_id}:v{version}`).

## 4. Mandatory Invalidation Matrix

| Write Operation | Cache Keys to Invalidate Immediately |
| --- | --- |
| User role/status updated or user deleted | `gw:auth_ctx:v1:{customer_id}:{user_id}` (+ add active `jti` to revocation list if suspended/deleted) |
| Role permissions updated (`RolePermissionDB`) | Bump `gw:role_ver:v1:{role_id}` (included in RBAC cache key) |
| Route permissions updated (`RoutePermissionDB`) | `INCR gw:rbac_routes:ver` + `reload_route_permissions_cache` |
| API key revoked / rotated / deactivated | `gw:apikey:v1:{key_hash}` |
| Workflow saved / published / deleted | `compiled_graph:{customer_id}:{agent_id}:*` + `compiled_workflow_data:{customer_id}:{agent_id}:*` |

## 5. Failure Mode Policy

- **Performance caches** (RBAC context, compiled graphs, schema metadata): Catch `redis.RedisError`, log structured warning with key prefix, fall back to DB.
- **Security caches** (JWT `jti` revocation blocklist): Fail closed or keep access token TTL very short (`<= 15m`) with circuit-breaker alerts.

## 6. Known Codebase Audit Items

- `backend/app/api/auth/dependencies.py`: `get_current_user` executes 5–6 DB queries per request and writes `last_used_at` on every M2M call; `_CACHED_ROUTE_RULES` has no cross-worker Redis invalidation.
- `backend/app/core/cache.py`: `WorkflowCache._local_compiled_cache` is an unbounded `dict` and omits `customer_id` from keys; `TraceStore.get_traces_in_range` performs N+1 `GET` calls; `TraceStore.save_trace` sends sequential commands instead of a pipeline.
