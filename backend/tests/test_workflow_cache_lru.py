"""Focused unit tests for bounded LRU L1 cache behavior in WorkflowCache."""

from unittest.mock import AsyncMock, patch

import pytest

from app.core.cache import WorkflowCache


@pytest.mark.asyncio
async def test_local_cache_evicts_least_recently_used_entry() -> None:
    cache = WorkflowCache(max_local_entries=2)
    fake_redis = AsyncMock()
    fake_redis.setex = AsyncMock(return_value=True)
    fake_redis.exists = AsyncMock(return_value=1)

    with patch.object(WorkflowCache, "client", fake_redis):
        await cache.set_compiled_graph("agent-1", "1", "graph-1")
        await cache.set_compiled_graph("agent-2", "1", "graph-2")
        # Touch agent-1 so agent-2 becomes least recently used
        assert await cache.get_compiled_graph("agent-1", "1") == "graph-1"
        await cache.set_compiled_graph("agent-3", "1", "graph-3")

        assert len(cache._local_compiled_cache) == 2
        assert "compiled_graph:agent-2:v1" not in cache._local_compiled_cache
        assert await cache.get_compiled_graph("agent-1", "1") == "graph-1"
        assert await cache.get_compiled_graph("agent-3", "1") == "graph-3"
