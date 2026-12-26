import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.core import platform_settings


@pytest.mark.asyncio
async def test_observation_limits_precedence_and_ceiling():
    platform_settings.invalidate_local_cache()
    values = {
        platform_settings.KEY_MCP_OBSERVATION_MAX_CHARS: 2000,
        platform_settings.KEY_MCP_OBSERVATION_CEILING_CHARS: 10000,
        platform_settings.tenant_mcp_observation_key("t1"): 6000,
    }

    async def fake_get(_db, key, default):
        return values.get(key, default)

    with patch.object(platform_settings, "get_platform_setting", side_effect=fake_get):
        # Platform only
        res_p = await platform_settings.resolve_mcp_observation_limits(None)
        assert res_p["effective"] == 2000
        assert res_p["source"] == "platform"
        assert res_p["capped_by_ceiling"] is False

        # Tenant override
        res_t = await platform_settings.resolve_mcp_observation_limits(None, tenant_id="t1")
        assert res_t["effective"] == 6000
        assert res_t["source"] == "tenant"
        assert res_t["tenant_override"] == 6000
        assert res_t["capped_by_ceiling"] is False

        # Agent override within ceiling
        res_a = await platform_settings.resolve_mcp_observation_limits(
            None, tenant_id="t1", agent_override=8000
        )
        assert res_a["effective"] == 8000
        assert res_a["source"] == "agent"
        assert res_a["capped_by_ceiling"] is False

        # Agent override exceeding ceiling -> capped
        res_cap = await platform_settings.resolve_mcp_observation_limits(
            None, tenant_id="t1", agent_override=25000
        )
        assert res_cap["effective"] == 10000
        assert res_cap["source"] == "agent"
        assert res_cap["capped_by_ceiling"] is True


@pytest.mark.asyncio
async def test_description_limits_precedence():
    platform_settings.invalidate_local_cache()
    values = {
        platform_settings.KEY_MCP_DESCRIPTION_MAX_CHARS: 1000,
        platform_settings.tenant_mcp_description_key("t1"): 2500,
    }

    async def fake_get(_db, key, default):
        return values.get(key, default)

    with patch.object(platform_settings, "get_platform_setting", side_effect=fake_get):
        p = await platform_settings.resolve_mcp_description_limits(None, tenant_id="t2")
        assert p["effective"] == 1000
        assert p["source"] == "platform"
        assert p["tenant_override"] is None

        t = await platform_settings.resolve_mcp_description_limits(None, tenant_id="t1")
        assert t["effective"] == 2500
        assert t["source"] == "tenant"
        assert t["tenant_override"] == 2500


@pytest.mark.asyncio
async def test_delete_platform_setting_clears_cache():
    key = platform_settings.tenant_mcp_observation_key("t-del")
    platform_settings._local_cache[key] = (4000, 9e18)

    fake_row = MagicMock()
    fake_result = MagicMock()
    fake_result.scalar_one_or_none.return_value = fake_row
    fake_db = AsyncMock()
    fake_db.execute.return_value = fake_result

    fake_redis = AsyncMock()
    with patch.object(platform_settings, "get_redis_client", return_value=fake_redis):
        await platform_settings.delete_platform_setting(fake_db, key)

    fake_db.delete.assert_awaited_once_with(fake_row)
    fake_db.commit.assert_awaited_once()
    fake_redis.delete.assert_awaited_once_with(platform_settings._redis_key(key))
    assert key not in platform_settings._local_cache
