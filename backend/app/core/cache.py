from collections import OrderedDict
import json
import random
import time
import logging
from typing import Any, Optional, Dict, ClassVar
import redis.asyncio as redis

from app.core.config import get_settings, get_redis_client

settings = get_settings()
logger = logging.getLogger(__name__)

class WorkflowCache:
    """Handles hybrid caching for Compiled LangGraph objects."""
    
    @property
    def client(self) -> redis.Redis:
        return get_redis_client()

    def __init__(self, max_local_entries: int = 256):
        self.ttl = settings.REDIS_CACHE_TTL
        self._max_local_entries = max(1, max_local_entries)
        # Bounded LRU L1 cache (prevents unbounded in-process memory growth)
        self._local_compiled_cache: OrderedDict[str, Any] = OrderedDict()

    def _local_put(self, key: str, value: Any) -> None:
        self._local_compiled_cache[key] = value
        self._local_compiled_cache.move_to_end(key)
        while len(self._local_compiled_cache) > self._max_local_entries:
            self._local_compiled_cache.popitem(last=False)

    def _local_get(self, key: str) -> Any:
        value = self._local_compiled_cache[key]
        self._local_compiled_cache.move_to_end(key)
        return value

    async def set_compiled_graph(self, agent_id: str, version: str, compiled_graph: Any) -> bool:
        """Cache compiled LangGraph object locally and store a validity token in Redis."""
        key = f"compiled_graph:{agent_id}:v{version or 'latest'}"
        try:
            # 1. Store the actual object in bounded local LRU memory
            self._local_put(key, compiled_graph)
            
            # 2. Store a lightweight token in Redis for cross-worker invalidation
            await self.client.setex(key, self.ttl, "valid")
            
            logger.info(f"Cached compiled graph locally + Redis token: {key}")
            return True
        except Exception as e:
            logger.error(f"Failed to cache graph {key}: {e}")
            return False

    async def get_compiled_graph(self, agent_id: str, version: str | None = None) -> Optional[Any]:
        """Retrieve compiled graph from local memory, checking Redis for validity."""
        key = f"compiled_graph:{agent_id}:v{version or 'latest'}"
        try:
            # 1. Check local cache
            if key in self._local_compiled_cache:
                # 2. Check if the token still exists in Redis (hasn't been invalidated)
                if await self.client.exists(key):
                    logger.info(f"Hybrid cache hit for {key}")
                    return self._local_get(key)
                else:
                    # Token gone? Invalidate local entry
                    logger.info(f"Cache token expired or invalidated for {key}")
                    del self._local_compiled_cache[key]
            
            return None
        except Exception as e:
            logger.error(f"Failed to get cached graph {key}: {e}")
            return None

    async def set_compiled_workflow_data(self, agent_id: str, version: str, data: Dict[str, Any]) -> bool:
        """Cache compiled workflow data bundle locally and store a validity token in Redis."""
        key = f"compiled_workflow_data:{agent_id}:v{version or 'latest'}"
        try:
            self._local_put(key, data)
            await self.client.setex(key, self.ttl, "valid")
            logger.info(f"Cached compiled workflow data locally + Redis token: {key}")
            return True
        except Exception as e:
            logger.error(f"Failed to cache workflow data {key}: {e}")
            return False

    async def get_compiled_workflow_data(self, agent_id: str, version: str | None = None,customer_id: str | None = None) -> Optional[Dict[str, Any]]:
        """Retrieve compiled workflow data bundle from local memory, checking Redis for validity."""
        key = f"compiled_workflow_data:{agent_id}:v{version or 'latest'}"
        try:
            if key in self._local_compiled_cache:
                if await self.client.exists(key):
                    logger.info(f"Hybrid cache hit for {key}")
                    return self._local_get(key)
                else:
                    logger.info(f"Cache token expired or invalidated for {key}")
                    del self._local_compiled_cache[key]
            return None
        except Exception as e:
            logger.error(f"Failed to get cached workflow data {key}: {e}")
            return None

    async def invalidate_agent(self, agent_id: str) -> None:
        """Invalidate all versions across Redis and local cache."""
        try:
            # 1. Clear local cache entries for this workflow
            prefix_g = f"compiled_graph:{agent_id}:"
            prefix_w = f"compiled_workflow_data:{agent_id}:"
            local_keys = [k for k in self._local_compiled_cache if k.startswith(prefix_g) or k.startswith(prefix_w)]
            for k in local_keys:
                self._local_compiled_cache.pop(k, None)

            # 2. Delete tokens from Redis to notify other workers
            async for key in self.client.scan_iter(match=f"compiled_graph:{agent_id}:*"):
                await self.client.delete(key)
            async for key in self.client.scan_iter(match=f"compiled_workflow_data:{agent_id}:*"):
                await self.client.delete(key)
            logger.info(f"Invalidated cache for agent {agent_id}")
        except Exception as e:
            logger.warning(f"Cache invalidation failed for {agent_id}: {e}")

    async def clear_all(self) -> None:
        """Clear all cached compiled graphs/workflow data locally and in Redis."""
        try:
            # 1. Clear local cache
            self._local_compiled_cache.clear()

            # 2. Delete tokens from Redis
            async for key in self.client.scan_iter(match="compiled_graph:*"):
                await self.client.delete(key)
            async for key in self.client.scan_iter(match="compiled_workflow_data:*"):
                await self.client.delete(key)
            logger.info("Cleared entire workflow cache")
        except Exception as e:
            logger.warning(f"Failed to clear entire workflow cache: {e}")

class TraceStore:
    """Dedicated class for handling execution traces and observability data."""
    
    @property
    def client(self) -> redis.Redis:
        return get_redis_client()

    async def save_trace(self, trace_id: str, data: dict):
        """Store execution trace with a 24-hour TTL and index it by tenant, user, and globally."""
        key = f"trace:{trace_id}"
        customer_id = data.get("customer_id")
        user_id = data.get("user_id")
        now = time.time()
        raw_ts = data.get("timestamp") or data.get("start_time")
        score = float(raw_ts) if isinstance(raw_ts, (int, float)) else now
        try:
            # Store trace details as JSON string (decode_responses=True handles this)
            await self.client.setex(key, 86400, json.dumps(data))
            
            # 1. Global index (for system admins) — scored by trace timestamp for reverse-chronological retrieval
            await self.client.zadd("traces:index", {trace_id: score})
            await self.client.zremrangebyscore("traces:index", 0, now - 86400)
            
            # 2. Customer/Tenant index
            if customer_id is not None:
                cust_index_key = f"customer:{customer_id}:traces:index"
                await self.client.zadd(cust_index_key, {trace_id: score})
                await self.client.zremrangebyscore(cust_index_key, 0, now - 86400)
                
            # 3. User-specific index
            if user_id:
                user_index_key = f"user:{user_id}:traces:index"
                await self.client.zadd(user_index_key, {trace_id: score})
                await self.client.zremrangebyscore(user_index_key, 0, now - 86400)
                
        except Exception as e:
            logger.error(f"Failed to save trace {trace_id}: {e}")

    # =========================================================================
    # BLOCK COMMENT: SINGLE TRACE RETRIEVAL (EPIC-ARCH-001 / STORY-EXEC-01)
    # Allows decoupled domain plants (legal, education) to fetch execution
    # status, output payload, and observability metrics by trace_id.
    # =========================================================================
    async def get_trace(self, trace_id: str) -> Optional[dict]:
        """Retrieve a single trace by trace_id."""
        key = f"trace:{trace_id}"
        try:
            data = await self.client.get(key)
            if data:
                return json.loads(data) if isinstance(data, str) else data
            return None
        except Exception as e:
            logger.error(f"Failed to get trace {trace_id}: {e}")
            return None

    async def get_traces_in_range(
        self,
        start_time: float,
        limit: int = 100,
        customer_id: Optional[str] = None,
        user_id: Optional[str] = None,
        workflow_id: Optional[str] = None,
    ):
        """Retrieve traces within a timestamp range using batched Redis MGET (no N+1 GET loop)."""
        try:
            # Determine which index to query based on role boundaries
            if customer_id is not None:
                index_key = f"customer:{customer_id}:traces:index"
            elif user_id:
                index_key = f"user:{user_id}:traces:index"
            else:
                index_key = "traces:index"

            # When filtering by workflow_id in memory, fetch a slightly wider bounded window
            fetch_count = min(max(limit * 4, 200), 1000) if workflow_id else min(max(limit, 1), 1000)
            trace_ids = await self.client.zrevrangebyscore(index_key, "+inf", start_time, start=0, num=fetch_count)
            if not trace_ids:
                return []

            keys = [f"trace:{tid}" for tid in trace_ids]
            raw_payloads = await self.client.mget(keys)
            traces = []
            for data in raw_payloads:
                if not data:
                    continue
                try:
                    trace_dict = json.loads(data) if isinstance(data, str) else data
                except Exception:
                    continue
                if workflow_id and trace_dict.get("workflow_id") != workflow_id:
                    continue
                traces.append(trace_dict)
                if len(traces) >= limit:
                    break
            return traces
        except Exception as e:
            logger.error(f"Failed to get traces in range: {e}")
            return []


class StudioCache:
    """Tenant-scoped Studio read-cache with version-token invalidation (zero KEYS *) and TTL jitter."""

    @property
    def client(self) -> redis.Redis:
        return get_redis_client()

    async def _get_version(self, tenant_scope: str) -> str:
        ver_key = f"gw:studio:ver:{tenant_scope}"
        try:
            ver = await self.client.get(ver_key)
            return str(ver) if ver else "1"
        except Exception:
            return "1"

    async def get_json(self, domain: str, tenant_scope: str, entity_id: str) -> Optional[dict]:
        try:
            ver = await self._get_version(tenant_scope)
            key = f"gw:studio:{domain}:v{ver}:{tenant_scope}:{entity_id}"
            raw = await self.client.get(key)
            if raw:
                return json.loads(raw) if isinstance(raw, str) else raw
            return None
        except Exception as e:
            logger.debug(f"Studio cache get fallback ({domain}): {e}")
            return None

    async def set_json(self, domain: str, tenant_scope: str, entity_id: str, payload: dict, ttl_seconds: int = 30) -> None:
        try:
            ver = await self._get_version(tenant_scope)
            key = f"gw:studio:{domain}:v{ver}:{tenant_scope}:{entity_id}"
            # Apply ±10% jitter to avoid synchronized expiry storms
            jitter = max(1, int(ttl_seconds * 0.1))
            effective_ttl = max(5, ttl_seconds + random.randint(-jitter, jitter))
            await self.client.setex(key, effective_ttl, json.dumps(payload, default=str))
        except Exception as e:
            logger.debug(f"Studio cache set ignored ({domain}): {e}")

    async def invalidate_tenant(self, tenant_id: Optional[str]) -> None:
        """Bump version token for the tenant scope (and 'all' for system_admin views)."""
        scopes = ["all"]
        if tenant_id is not None and str(tenant_id).strip():
            scopes.append(str(tenant_id).strip())
        try:
            pipe = self.client.pipeline()
            for scope in scopes:
                ver_key = f"gw:studio:ver:{scope}"
                pipe.incr(ver_key)
                pipe.expire(ver_key, 86400)
            await pipe.execute()
        except Exception as e:
            logger.debug(f"Studio cache invalidation ignored: {e}")


# Singletons for application-wide use
workflow_cache = WorkflowCache()
trace_store = TraceStore()
studio_cache = StudioCache()