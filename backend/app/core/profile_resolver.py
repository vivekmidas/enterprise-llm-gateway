"""
ProfileResolver — resolves an LLMProfile into a fully-typed ProfileSettings object.

Resolution order (highest → lowest priority):
  1. Explicit profile_id
  2. Tenant's active_profile_id from CustomerDB.settings
  3. System config defaults (app.core.config.Settings)
"""
from __future__ import annotations

import logging
from typing import Optional, Union

from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.schemas.profile_sections import (
    EmbeddingSection,
    GenerationSection,
    ProfileSettings,
    RerankSection,
    SearchSection,
)

logger = logging.getLogger(__name__)
_settings = get_settings()


class ProfileResolver:
    """Load and resolve a ProfileSettings from the database."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def resolve(
        self,
        profile_id: Optional[Union[str, int]],
        customer_id: Optional[Union[str, int]],
        allow_fallback: bool = False,
    ) -> ProfileSettings:
        """
        Return a fully-typed ProfileSettings for the given profile or tenant default.
        If allow_fallback is False, raises HTTPException if customer_id or profile is missing/not found.
        """
        from fastapi import HTTPException

        if not customer_id and not profile_id:
            if not allow_fallback:
                raise HTTPException(status_code=400, detail="Customer ID is required to resolve LLM profile.")
            return self._system_defaults()

        raw = await self._load_raw(profile_id=profile_id, customer_id=customer_id)
        if raw:
            try:
                return ProfileSettings.from_db(raw)
            except Exception as exc:
                logger.warning(
                    "profile_parse_failed_using_defaults",
                    extra={"profile_id": profile_id, "error": str(exc)},
                )
                if not allow_fallback:
                    raise HTTPException(status_code=422, detail=f"Failed to parse LLM profile configuration: {exc}")

        if not allow_fallback:
            if profile_id:
                raise HTTPException(status_code=404, detail=f"LLM Profile '{profile_id}' not found for customer '{customer_id}'.")
            raise HTTPException(status_code=404, detail=f"No active or default LLM Profile found for customer '{customer_id}'. Please configure a profile before running search or generation.")

        return self._system_defaults()

    # ==============================================================================
    # BLOCK COMMENT: KNOWLEDGE BASE PROFILE RESOLUTION
    # Resolves ProfileSettings by giving priority to explicit profile_id, then
    # tenant's active/default profile, then KB attached profile fallback.
    # ==============================================================================
    async def resolve_for_knowledge_base(
        self,
        knowledge_base_id: Optional[Union[str, int]],
        customer_id: Optional[Union[str, int]] = None,
        profile_id: Optional[Union[str, int]] = None,
        allow_fallback: bool = False,
    ) -> ProfileSettings:
        """Resolve ProfileSettings using explicit profile_id, tenant active profile, or KB attached profile."""
        from fastapi import HTTPException
        from app.models.db_models import KnowledgeBaseDB

        target_profile_id = profile_id
        target_customer_id = customer_id

        if knowledge_base_id:
            kb_stmt = select(KnowledgeBaseDB).where(KnowledgeBaseDB.id == str(knowledge_base_id))
            if target_customer_id:
                kb_stmt = kb_stmt.where(KnowledgeBaseDB.customer_id == str(target_customer_id))
            kb_res = await self.db.execute(kb_stmt)
            kb = kb_res.scalar_one_or_none()
            if not kb:
                if not allow_fallback:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Knowledge Base '{knowledge_base_id}' not found or access denied."
                    )
            elif not target_customer_id:
                target_customer_id = kb.customer_id

        return await self.resolve(
            profile_id=target_profile_id,
            customer_id=target_customer_id,
            allow_fallback=allow_fallback,
        )

    async def resolve_section(
        self,
        profile_id: Optional[Union[str, int]],
        customer_id: Union[str, int],
        section: str,
    ):
        """Resolve and return a single named section from the profile."""
        profile = await self.resolve(profile_id=profile_id, customer_id=customer_id)
        return getattr(profile, section)

    async def resolve_execution_context(
        self,
        profile_id: Optional[Union[str, int]],
        customer_id: Union[str, int],
        model_type: str = "search",
    ) -> dict:
        """
        Resolves full target execution details including base_url, endpoint_path, final_url,
        model_name, api_key, temperature, max_tokens, and payload_structure.
        """
        profile = await self.resolve(profile_id=profile_id, customer_id=customer_id)
        section_key = model_type if model_type in ("search", "embedding", "reranking", "generation") else "generation"
        section = getattr(profile, section_key, None) or profile.generation

        provider_name = getattr(section, "provider", "ollama") or "ollama"
        model_name = getattr(section, "model", "llama3.2") or "llama3.2"
        endpoint_path = getattr(section, "endpoint_path", None)
        raw_url = getattr(section, "url", None) or "http://localhost:11434/api/chat"
        api_key = getattr(section, "api_key", None)
        payload_config = getattr(section, "payload_config", None) or {}

        # ==============================================================================
        # BLOCK COMMENT: SYSTEM ADMIN PROVIDER PRESET BASE_URL OVERRIDE
        # Force resolution of base_url and endpoint paths directly from ProviderPresetDB
        # defined by System Admin, ignoring any custom URLs in LLM Profile.
        # ==============================================================================
        from app.models.db_models import ProviderPresetDB
        result = await self.db.execute(
            select(ProviderPresetDB).where(ProviderPresetDB.provider_key == provider_name.lower())
        )
        preset = result.scalar_one_or_none()

        if preset:
            base_url = preset.base_url
            if model_type == "embedding":
                endpoint_path = preset.embedding_endpoint or "/api/embeddings"
            elif model_type == "reranking":
                endpoint_path = preset.rerank_endpoint or "/api/chat"
            else:
                endpoint_path = preset.search_endpoint or "/api/chat"
        else:
            base_url = raw_url.rsplit("/", 1)[0] if raw_url.startswith("http") else "http://localhost:11434"
            endpoint_path = endpoint_path or ("/api/embeddings" if model_type == "embedding" else "/api/chat")

        if preset and preset.model_types:
            for mt in preset.model_types:
                if isinstance(mt, dict) and mt.get("name") in (model_type, "search" if model_type == "generation" else model_type):
                    if mt.get("endpoint"):
                        endpoint_path = mt.get("endpoint")
                    if mt.get("payload_structure"):
                        payload_config = {**mt.get("payload_structure"), **payload_config}
                    if mt.get("api_key") and not api_key:
                        api_key = mt.get("api_key")
                    break

        final_url = f"{base_url.rstrip('/')}/{endpoint_path.lstrip('/')}"

        return {
            "provider": provider_name,
            "model_name": model_name,
            "base_url": base_url,
            "endpoint_path": endpoint_path,
            "final_url": final_url,
            "api_key": api_key,
            "payload_structure": payload_config,
            "temperature": float(getattr(section, "temperature", 0.7)),
            "max_tokens": int(getattr(section, "max_tokens", 1024)),
            "top_p": payload_config.get("top_p", getattr(section, "top_p", 1.0)),
            "top_k": payload_config.get("top_k", getattr(section, "top_k", None)),
            "context_length": (
                payload_config.get("num_ctx")
                or payload_config.get("context_length")
                or getattr(section, "context_length", None)
            ),
            "timeout_seconds": (
                payload_config.get("timeout_seconds")
                or getattr(section, "timeout_seconds", None)
            ),
            "system_prompt": getattr(section, "system_prompt", None),
        }


    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    # ==============================================================================
    # BLOCK COMMENT: STRING-SAFE PROFILE & CUSTOMER ID RESOLUTION
    # Ensures profile_id and customer_id string coercion matches String(36) DB columns.
    # ==============================================================================
    async def _load_raw(
        self,
        profile_id: Optional[Union[str, int]],
        customer_id: Union[str, int],
    ) -> dict | None:
        from app.models.db_models import CustomerDB, LLMProfileDB

        str_cid = str(customer_id) if customer_id is not None else None

        # Try explicit profile by ID or name
        if profile_id:
            str_pid = str(profile_id)
            stmt = select(LLMProfileDB).where(
                or_(LLMProfileDB.id == str_pid, LLMProfileDB.name == str_pid)
            )
            if str_cid:
                stmt = stmt.where(LLMProfileDB.customer_id == str_cid)
            result = await self.db.execute(stmt)
            profile = result.scalar_one_or_none()
            if not profile and str_cid:
                # Fallback to lookup without customer filter if shared or system-level profile
                res_fallback = await self.db.execute(
                    select(LLMProfileDB).where(
                        or_(LLMProfileDB.id == str_pid, LLMProfileDB.name == str_pid)
                    )
                )
                profile = res_fallback.scalar_one_or_none()
            if profile and profile.settings:
                logger.debug("profile_resolved_by_id", extra={"profile_id": str_pid})
                return profile.settings

        # Fall back to tenant active profile
        if str_cid:
            cust_result = await self.db.execute(
                select(CustomerDB).where(CustomerDB.id == str_cid)
            )
            customer = cust_result.scalar_one_or_none()
            if customer and customer.settings:
                active_id = (
                    customer.settings.get("active_profile_id")
                    or customer.settings.get("active_config_id")
                )
                if active_id:
                    result = await self.db.execute(
                        select(LLMProfileDB).where(
                            LLMProfileDB.id == str(active_id),
                            LLMProfileDB.customer_id == str_cid,
                        )
                    )
                    profile = result.scalar_one_or_none()
                    if profile and profile.settings:
                        logger.debug(
                            "profile_resolved_from_tenant_default",
                            extra={"active_id": active_id},
                        )
                        return profile.settings

            # Try is_default flag
            result = await self.db.execute(
                select(LLMProfileDB).where(
                    LLMProfileDB.customer_id == str_cid,
                    LLMProfileDB.is_default.is_(True),
                )
            )
            profile = result.scalar_one_or_none()
            if profile and profile.settings:
                logger.debug("profile_resolved_by_is_default_flag")
                return profile.settings

            # Try first available profile for tenant
            result_any = await self.db.execute(
                select(LLMProfileDB).where(LLMProfileDB.customer_id == str_cid).limit(1)
            )
            profile = result_any.scalar_one_or_none()
            if profile and profile.settings:
                logger.debug("profile_resolved_by_first_tenant_profile")
                return profile.settings

        # ==============================================================================
        # BLOCK COMMENT: GLOBAL DEFAULT PROFILE RESOLUTION FALLBACK
        # Module: app/core/profile_resolver.py
        # Purpose: Resolves default or first profile in database when customer_id is None.
        # ==============================================================================
        result_global_default = await self.db.execute(
            select(LLMProfileDB).where(LLMProfileDB.is_default.is_(True)).limit(1)
        )
        profile_global = result_global_default.scalar_one_or_none()
        if not profile_global:
            result_first = await self.db.execute(select(LLMProfileDB).limit(1))
            profile_global = result_first.scalar_one_or_none()
        if profile_global and profile_global.settings:
            logger.debug("profile_resolved_by_global_default")
            return profile_global.settings

        logger.info("no_profile_found_using_system_defaults", extra={"customer_id": customer_id})
        return None

    def _system_defaults(self) -> ProfileSettings:
        """Build a ProfileSettings from environment/config values."""
        return ProfileSettings(
            embedding=EmbeddingSection(
                provider=_settings.EMBEDDING_PROVIDER,
                url=f"{_settings.OLLAMA_BASE_URL.rstrip('/')}/api/embeddings",
                model=_settings.EMBEDDING_MODEL,
                dimension=_settings.EMBEDDING_DIMENSION,
            ),
            search=SearchSection(),
            reranking=RerankSection(
                enabled=_settings.RERANK_ENABLED,
                url=f"{_settings.OLLAMA_BASE_URL.rstrip('/')}/api/chat",
                model=_settings.RERANK_MODEL,
                candidate_limit=_settings.RERANK_CANDIDATE_LIMIT,
            ),
            generation=GenerationSection(
                url=f"{_settings.OLLAMA_BASE_URL.rstrip('/')}/api/chat",
                model=getattr(_settings, "OLLAMA_MODEL", getattr(_settings, "DEFAULT_MODEL", "llama3.2")),
            ),
        )


PROVIDER_TO_NODE_MAP: dict[str, str] = {
    "ollama": "ollama_node",
    "openai": "openai_node",
    "gemini": "gemini_node",
    "vllm": "ollama_node",
    "groq": "openai_node",
    "deepseek": "openai_node",
    "anthropic": "generic_llm_agent",
}


def get_node_name_for_provider(provider: str) -> str:
    """Map model provider key to corresponding registered node name."""
    if not provider:
        return "ollama_node"
    clean_p = str(provider).strip().lower()
    return PROVIDER_TO_NODE_MAP.get(clean_p, f"{clean_p}_node")


# Default read/connect timeouts when a provider preset row is absent or lacks explicit values.
_DEFAULT_CONNECT_TIMEOUT_S = 5.0
_DEFAULT_READ_TIMEOUT_S = 60.0
_LOCAL_PROVIDERS = frozenset({"ollama", "vllm"})
_LOCAL_DEFAULT_READ_TIMEOUT_S = 120.0


async def resolve_provider_timeout(db: AsyncSession, provider_key: str):
    """Return an httpx.Timeout sourced from ProviderPresetDB for `provider_key`."""
    import httpx
    from app.models.db_models import ProviderPresetDB

    key = (provider_key or "").strip().lower()
    fallback_read = _LOCAL_DEFAULT_READ_TIMEOUT_S if key in _LOCAL_PROVIDERS else _DEFAULT_READ_TIMEOUT_S
    connect_s = _DEFAULT_CONNECT_TIMEOUT_S
    read_s = fallback_read

    if key:
        try:
            row = (
                await db.execute(
                    select(
                        ProviderPresetDB.connect_timeout_seconds,
                        ProviderPresetDB.read_timeout_seconds,
                    ).where(ProviderPresetDB.provider_key == key)
                )
            ).first()
            if row:
                if row[0] is not None and row[0] > 0:
                    connect_s = float(row[0])
                if row[1] is not None and row[1] > 0:
                    read_s = float(row[1])
        except Exception as exc:
            # Keep request path resilient if preset lookup fails (e.g. unmigrated DB column).
            logger.debug("provider_timeout_lookup_fallback", provider=key, error=str(exc))

    return httpx.Timeout(read_s, connect=connect_s)
