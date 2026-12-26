"""
Cached platform-wide runtime settings (L1 in-memory + Redis + MySQL persistence).

System Admins can update these from the Admin Panel without restarting workers
or changing code. Every write updates MySQL, Redis, and the local worker cache.
Other workers pick up updates immediately via Redis.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_redis_client
from app.models.db_models import PlatformSettingDB

logger = logging.getLogger(__name__)

# Keys & bounds
KEY_MCP_OBSERVATION_MAX_CHARS = "mcp.observation_max_chars"
KEY_MCP_OBSERVATION_CEILING_CHARS = "mcp.observation_ceiling_chars"
KEY_MCP_DESCRIPTION_MAX_CHARS = "mcp.description_max_chars"

DEFAULT_MCP_OBSERVATION_MAX_CHARS = 2000
DEFAULT_MCP_OBSERVATION_CEILING_CHARS = 100_000
MIN_MCP_OBSERVATION_MAX_CHARS = 500
MAX_MCP_OBSERVATION_MAX_CHARS = 100_000

DEFAULT_MCP_DESCRIPTION_MAX_CHARS = 1000
MIN_MCP_DESCRIPTION_MAX_CHARS = 200
MAX_MCP_DESCRIPTION_MAX_CHARS = 10_000


def tenant_mcp_observation_key(tenant_id: str) -> str:
    return f"mcp.tenant.{str(tenant_id).strip()}.observation_max_chars"


def tenant_mcp_description_key(tenant_id: str) -> str:
    return f"mcp.tenant.{str(tenant_id).strip()}.description_max_chars"

_REDIS_PREFIX = "platform_settings:"
_REDIS_TTL_SECONDS = 3600
_LOCAL_TTL_SECONDS = 30  # Short L1 TTL ensures other workers sync quickly from Redis

# key -> (value, expires_monotonic)
_local_cache: Dict[str, tuple[Any, float]] = {}


def _redis_key(key: str) -> str:
    return f"{_REDIS_PREFIX}{key}"


def _clamp_int(val: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, n))


def invalidate_local_cache(key: Optional[str] = None) -> None:
    if key is None:
        _local_cache.clear()
    else:
        _local_cache.pop(key, None)


async def get_platform_setting(
    db: Optional[AsyncSession],
    key: str,
    default: Any,
) -> Any:
    """Read a platform setting via L1 -> Redis -> DB, falling back safely to default."""
    now_mono = time.monotonic()
    cached = _local_cache.get(key)
    if cached is not None and cached[1] > now_mono:
        return cached[0]

    # Try Redis next (shared across workers)
    try:
        r = get_redis_client()
        raw = await r.get(_redis_key(key))
        if raw is not None:
            val = json.loads(raw)
            _local_cache[key] = (val, now_mono + _LOCAL_TTL_SECONDS)
            return val
    except Exception:
        pass

    # Fallback to DB
    if db is not None:
        try:
            row = (
                await db.execute(
                    select(PlatformSettingDB.value).where(PlatformSettingDB.key == key)
                )
            ).scalar_one_or_none()
            if row is not None:
                _local_cache[key] = (row, now_mono + _LOCAL_TTL_SECONDS)
                try:
                    r = get_redis_client()
                    await r.set(_redis_key(key), json.dumps(row), ex=_REDIS_TTL_SECONDS)
                except Exception:
                    pass
                return row
        except Exception as exc:
            logger.debug("platform_settings DB read failed for %s: %s", key, exc)

    _local_cache[key] = (default, now_mono + _LOCAL_TTL_SECONDS)
    return default


async def set_platform_setting(
    db: AsyncSession,
    key: str,
    value: Any,
    *,
    description: Optional[str] = None,
    updated_by: Optional[str] = None,
) -> Any:
    """Persist setting to DB, write-through to Redis and L1 cache."""
    now_iso = datetime.now(timezone.utc).isoformat()
    rec = (
        await db.execute(select(PlatformSettingDB).where(PlatformSettingDB.key == key))
    ).scalar_one_or_none()
    if rec is None:
        rec = PlatformSettingDB(
            key=key,
            value=value,
            description=description,
            updated_by=updated_by,
            updated_at=now_iso,
        )
        db.add(rec)
    else:
        rec.value = value
        if description is not None:
            rec.description = description
        rec.updated_by = updated_by
        rec.updated_at = now_iso

    await db.commit()

    # Write-through to Redis + local L1 cache
    try:
        r = get_redis_client()
        await r.set(_redis_key(key), json.dumps(value), ex=_REDIS_TTL_SECONDS)
    except Exception as exc:
        logger.debug("platform_settings Redis write failed for %s: %s", key, exc)

    _local_cache[key] = (value, time.monotonic() + _LOCAL_TTL_SECONDS)
    return value


async def delete_platform_setting(
    db: AsyncSession,
    key: str,
) -> None:
    """Remove an override row from DB and clear it from Redis + local L1 cache."""
    rec = (
        await db.execute(select(PlatformSettingDB).where(PlatformSettingDB.key == key))
    ).scalar_one_or_none()
    if rec is not None:
        await db.delete(rec)
        await db.commit()

    try:
        r = get_redis_client()
        await r.delete(_redis_key(key))
    except Exception as exc:
        logger.debug("platform_settings Redis delete failed for %s: %s", key, exc)

    _local_cache.pop(key, None)


def _optional_clamped_int(val: Any, min_val: int, max_val: int) -> Optional[int]:
    if val is None:
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return max(min_val, min(max_val, n))


async def get_mcp_observation_ceiling_chars(db: Optional[AsyncSession] = None) -> int:
    raw = await get_platform_setting(
        db, KEY_MCP_OBSERVATION_CEILING_CHARS, DEFAULT_MCP_OBSERVATION_CEILING_CHARS
    )
    return _clamp_int(
        raw,
        DEFAULT_MCP_OBSERVATION_CEILING_CHARS,
        MIN_MCP_OBSERVATION_MAX_CHARS,
        MAX_MCP_OBSERVATION_MAX_CHARS,
    )


async def resolve_mcp_observation_limits(
    db: Optional[AsyncSession] = None,
    *,
    tenant_id: Optional[str] = None,
    agent_override: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Resolve effective MCP observation char cap with precedence:
        effective = min(agent_override ?? tenant_override ?? platform_default, platform_ceiling)
    """
    platform_default = _clamp_int(
        await get_platform_setting(
            db, KEY_MCP_OBSERVATION_MAX_CHARS, DEFAULT_MCP_OBSERVATION_MAX_CHARS
        ),
        DEFAULT_MCP_OBSERVATION_MAX_CHARS,
        MIN_MCP_OBSERVATION_MAX_CHARS,
        MAX_MCP_OBSERVATION_MAX_CHARS,
    )
    platform_ceiling = await get_mcp_observation_ceiling_chars(db)

    tenant_override: Optional[int] = None
    if tenant_id and str(tenant_id).strip() and str(tenant_id).strip() != "all":
        raw_tenant = await get_platform_setting(
            db, tenant_mcp_observation_key(tenant_id), None
        )
        tenant_override = _optional_clamped_int(
            raw_tenant, MIN_MCP_OBSERVATION_MAX_CHARS, MAX_MCP_OBSERVATION_MAX_CHARS
        )

    clean_agent = _optional_clamped_int(
        agent_override, MIN_MCP_OBSERVATION_MAX_CHARS, MAX_MCP_OBSERVATION_MAX_CHARS
    )

    if clean_agent is not None:
        raw_effective = clean_agent
        source = "agent"
    elif tenant_override is not None:
        raw_effective = tenant_override
        source = "tenant"
    else:
        raw_effective = platform_default
        source = "platform"

    capped = raw_effective > platform_ceiling
    effective = min(raw_effective, platform_ceiling)
    return {
        "platform_default": platform_default,
        "platform_ceiling": platform_ceiling,
        "tenant_override": tenant_override,
        "agent_override": clean_agent,
        "effective": effective,
        "source": source,
        "capped_by_ceiling": capped,
    }


async def resolve_mcp_description_limits(
    db: Optional[AsyncSession] = None,
    *,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolve effective MCP tool description char cap with precedence:
        tenant_override ?? platform_default
    (No agent level: descriptions are truncated at sync/catalog time.)
    """
    platform_default = _clamp_int(
        await get_platform_setting(
            db, KEY_MCP_DESCRIPTION_MAX_CHARS, DEFAULT_MCP_DESCRIPTION_MAX_CHARS
        ),
        DEFAULT_MCP_DESCRIPTION_MAX_CHARS,
        MIN_MCP_DESCRIPTION_MAX_CHARS,
        MAX_MCP_DESCRIPTION_MAX_CHARS,
    )

    tenant_override: Optional[int] = None
    if tenant_id and str(tenant_id).strip() and str(tenant_id).strip() != "all":
        raw_tenant = await get_platform_setting(
            db, tenant_mcp_description_key(tenant_id), None
        )
        tenant_override = _optional_clamped_int(
            raw_tenant, MIN_MCP_DESCRIPTION_MAX_CHARS, MAX_MCP_DESCRIPTION_MAX_CHARS
        )

    if tenant_override is not None:
        return {
            "platform_default": platform_default,
            "tenant_override": tenant_override,
            "effective": tenant_override,
            "source": "tenant",
        }
    return {
        "platform_default": platform_default,
        "tenant_override": None,
        "effective": platform_default,
        "source": "platform",
    }


async def get_mcp_observation_max_chars(
    db: Optional[AsyncSession] = None,
    *,
    tenant_id: Optional[str] = None,
    agent_override: Optional[int] = None,
) -> int:
    resolved = await resolve_mcp_observation_limits(
        db, tenant_id=tenant_id, agent_override=agent_override
    )
    return int(resolved["effective"])


async def get_mcp_description_max_chars(
    db: Optional[AsyncSession] = None,
    *,
    tenant_id: Optional[str] = None,
) -> int:
    resolved = await resolve_mcp_description_limits(db, tenant_id=tenant_id)
    return int(resolved["effective"])
