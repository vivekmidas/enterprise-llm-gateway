"""
===============================================================================
BLOCK COMMENT: GENERALIZED ON-DEMAND NER PROVIDER CACHE (DISK + RAM LRU/TTL)
Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002
Module: backend/app/nodes/built_in/nlp/nlp_analyzer/model_manager.py
Description:
    Thread-safe, serverless-compatible singleton caching loaded `NERProvider`
    instances keyed by provider registry key:
    1. Zero Startup Cost: Never loads models at FastAPI startup or `init()`.
    2. Engine-Agnostic Caching: Caches spaCy, HuggingFace, or custom plugin
       `NERProvider` instances via `get_or_load_provider(...)`.
    3. Concurrency & Memory Bounds:
       - Per-key `threading.Lock` prevents thundering-herd duplicate loads.
       - `OrderedDict` enforces `cache_max_models` (LRU) and `model_idle_ttl_seconds`
         (idle TTL eviction) using `time.monotonic()`.
    4. Status Inspection: `list_provider_status(...)` checks disk/env staging
       without loading any model into RAM.
===============================================================================
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

logger = structlog.get_logger("NLPModelManager")


class NLPModelNotAvailableError(RuntimeError):
    """Raised when a requested NER provider/model is missing from disk cache and runtime environment."""


class NLPModelManager:
    """Process-level singleton managing on-demand loaded `NERProvider` instances with LRU + idle TTL."""

    _instance: Optional["NLPModelManager"] = None
    _instance_lock = threading.Lock()

    def __init__(self, time_fn: Callable[[], float] = time.monotonic) -> None:
        self._cache: "OrderedDict[str, Tuple[Any, float]]" = OrderedDict()
        self._global_lock = threading.Lock()
        self._key_locks: Dict[str, threading.Lock] = {}
        self._time_fn = time_fn

    @classmethod
    def get_instance(cls) -> "NLPModelManager":
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @staticmethod
    def resolve_cache_dir(explicit_cache_dir: Optional[str] = None) -> Path:
        if explicit_cache_dir and str(explicit_cache_dir).strip():
            return Path(str(explicit_cache_dir).strip())
        env_override = os.getenv("NLP_MODEL_CACHE_DIR")
        if env_override and env_override.strip():
            return Path(env_override.strip())
        try:
            from app.core.config import get_settings
            return Path(get_settings().NLP_MODEL_CACHE_DIR)
        except Exception:
            return Path("./data/models/nlp")

    def _evict_expired_locked(self, now: float, idle_ttl_seconds: float) -> List[str]:
        if idle_ttl_seconds <= 0:
            return []
        evicted: List[str] = []
        for key, (_, last_used) in list(self._cache.items()):
            if (now - last_used) >= idle_ttl_seconds:
                self._cache.pop(key, None)
                evicted.append(key)
        return evicted

    def _enforce_lru_cap_locked(self, max_models: int) -> List[str]:
        cap = max(1, int(max_models))
        evicted: List[str] = []
        while len(self._cache) > cap:
            oldest_key, _ = self._cache.popitem(last=False)
            evicted.append(oldest_key)
        return evicted

    def _get_key_lock(self, cache_key: str) -> threading.Lock:
        with self._global_lock:
            if cache_key not in self._key_locks:
                self._key_locks[cache_key] = threading.Lock()
            return self._key_locks[cache_key]

    def get_or_load_provider(
        self,
        provider_key: str,
        loader_fn: Callable[[], Any],
        *,
        max_models: int = 2,
        idle_ttl_seconds: float = 300.0,
    ) -> Any:
        """
        Returns a cached loaded `NERProvider` for `provider_key` or invokes `loader_fn()`
        under a per-key lock. Thread-safe; safe to call inside `asyncio.to_thread`.
        """
        clean_key = str(provider_key or "").strip()
        if not clean_key:
            raise NLPModelNotAvailableError("NER provider key cannot be empty.")

        now = self._time_fn()
        with self._global_lock:
            expired = self._evict_expired_locked(now, idle_ttl_seconds)
            if expired:
                logger.info("nlp_providers_evicted_by_ttl", evicted=expired)
            if clean_key in self._cache:
                provider_obj, _ = self._cache[clean_key]
                self._cache.move_to_end(clean_key)
                self._cache[clean_key] = (provider_obj, now)
                return provider_obj

        key_lock = self._get_key_lock(clean_key)
        with key_lock:
            now = self._time_fn()
            with self._global_lock:
                self._evict_expired_locked(now, idle_ttl_seconds)
                if clean_key in self._cache:
                    provider_obj, _ = self._cache[clean_key]
                    self._cache.move_to_end(clean_key)
                    self._cache[clean_key] = (provider_obj, now)
                    return provider_obj

            provider_obj = loader_fn()
            loaded_at = self._time_fn()
            with self._global_lock:
                self._cache[clean_key] = (provider_obj, loaded_at)
                self._cache.move_to_end(clean_key)
                evicted_lru = self._enforce_lru_cap_locked(max_models)
                if evicted_lru:
                    logger.info("nlp_providers_evicted_by_lru", evicted=evicted_lru, max_models=max_models)
            return provider_obj

    def clear(self) -> None:
        """Clears all in-memory cached NER providers."""
        with self._global_lock:
            self._cache.clear()

    def loaded_models(self, *, idle_ttl_seconds: float = 0.0) -> List[str]:
        """Returns list of provider keys currently resident in RAM."""
        now = self._time_fn()
        with self._global_lock:
            if idle_ttl_seconds > 0:
                self._evict_expired_locked(now, idle_ttl_seconds)
            return list(self._cache.keys())

    def list_provider_status(
        self,
        providers_cfg: List[Dict[str, Any]],
        *,
        cache_dir: Optional[str] = None,
        plugin_dir: Optional[str] = None,
        idle_ttl_seconds: float = 0.0,
    ) -> Dict[str, Any]:
        """Inspects availability of all registered NER providers without loading models into RAM."""
        from app.nodes.built_in.nlp.nlp_analyzer.providers.registry import build_provider

        resolved_dir = self.resolve_cache_dir(cache_dir)
        in_memory = set(self.loaded_models(idle_ttl_seconds=idle_ttl_seconds))
        available_keys: List[str] = []
        details: List[Dict[str, Any]] = []

        for cfg in providers_cfg:
            key = cfg["key"]
            status_info = {"available": False, "on_disk": False, "in_python_env": False}
            err_msg: Optional[str] = None
            try:
                prov = build_provider(cfg, plugin_dir=plugin_dir)
                status_info = prov.check_availability(cache_dir=cache_dir)
            except Exception as exc:
                err_msg = str(exc)

            if status_info.get("available"):
                available_keys.append(key)
            entry = {
                "key": key,
                "engine": cfg.get("engine"),
                "model": cfg.get("model"),
                "available": bool(status_info.get("available")),
                "on_disk": bool(status_info.get("on_disk")),
                "in_python_env": bool(status_info.get("in_python_env")),
                "loaded_in_memory": key in in_memory,
            }
            if err_msg:
                entry["error"] = err_msg
            details.append(entry)

        return {
            "cache_dir": str(resolved_dir),
            "registered_providers": [p["key"] for p in providers_cfg],
            "available_providers": available_keys,
            "loaded_in_memory": list(in_memory),
            "providers": details,
        }
