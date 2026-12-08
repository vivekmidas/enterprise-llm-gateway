"""
===============================================================================
BLOCK COMMENT: ENGINE-AGNOSTIC NER ANALYZER NODE (v3.0.0)
Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002 & STORY-NLP-NER-003
Module: backend/app/nodes/built_in/nlp/nlp_analyzer/nlp_analyzer_node.py
Description:
    1. NER-Only Responsibility:
       - Accepts a single `message` string (mapped from any upstream field via
         `mapping_template`). No `data` wrapper field in contracts.
       - Produces a static, deterministic `output_contract` (18 canonical NER
         fields + `email`, `phone` + `entities_raw` + `nlp_provider_used` +
         `analysis_source`), filling absent fields with literal `"NA"`.
       - `BaseNode.run()` additively preserves all upstream fields alongside
         these newly added NER fields (`STORY-NLP-ADDITIVE-001`).
    2. Engine-Agnostic Provider Registry & On-Demand Cache:
       - Resolves `nlp_provider` against System Admin `nlp_providers` JSON
         (`spacy`, `huggingface`, or system-level `custom` plugins under
         `NLP_CUSTOM_PLUGIN_DIR`).
       - Zero models loaded at startup or `init()`; `NLPModelManager` caches
         loaded providers with LRU + idle TTL eviction and runs CPU inference
         inside `asyncio.to_thread()`.
    3. LLM Fallback on Provider Failure ONLY:
       - Invokes tenant `llm_profile_id` strictly when the NER provider fails
         to load, raises an exception, or times out — AND both
         `llm_fallback_allowed` (System) and `llm_fallback_enabled` (User) are
         enabled. Never triggers LLM fallback when fields are simply `"NA"`.
===============================================================================
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx
import structlog

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode
from app.nodes.built_in.nlp.nlp_analyzer.model_manager import NLPModelManager
from app.nodes.built_in.nlp.nlp_analyzer.providers import (
    CANONICAL_NER_FIELDS,
    NA_VALUE,
    build_provider,
    extract_contact_fields,
    get_provider_config,
    normalize_entities_to_fields,
    parse_nlp_providers,
)

logger = structlog.get_logger("NLPQueryAnalyzerNode")


class NLPQueryAnalyzerNode(BaseNode):
    """
    Engine-Agnostic Named Entity Recognition (NER) Node.
    Delegates extraction to a System Admin registered provider (`spacy`,
    `huggingface`, or `custom`), normalizes entity labels into a fixed static
    `output_contract` with `"NA"` fallback, and optionally falls back to an LLM
    Profile strictly on provider failure.
    """

    name: str = "nlp_query_analyzer"
    label: str = "NLP NER Analyzer"
    description: str = (
        "Engine-agnostic Named Entity Recognition node: extracts 18 standard NER entities "
        "and contact fields (email, phone) from a message with LLM fallback on failure only."
    )
    version: str = "3.0.0"
    category: str = "NLP"
    group: str = "NLP"

    async def init(self) -> None:
        # STORY-NLP-PROVIDER-002: Strictly metadata initialization; never load models at startup.
        await super().init()
        self.logger.info("nlp_ner_analyzer_initialized_lazy", name=self.name, version=self.version)

    def _effective_system_props(self, inp: NodeInput) -> Dict[str, Any]:
        merged = dict(self.system_properties or {})
        cfg = inp.config or {}
        for k in (
            "nlp_providers",
            "default_provider",
            "cache_max_models",
            "model_idle_ttl_seconds",
            "llm_fallback_allowed",
            "llm_timeout_seconds",
            "llm_max_retries",
        ):
            if k in cfg and cfg[k] not in (None, ""):
                merged[k] = cfg[k]
        return merged

    def _resolve_provider_key(self, inp: NodeInput, sys_props: Dict[str, Any]) -> str:
        cfg = inp.config or {}
        providers = parse_nlp_providers(sys_props)
        default_key = str(sys_props.get("default_provider") or (providers[0]["key"] if providers else "spacy_sm")).strip()
        requested = cfg.get("nlp_provider") or self.properties.get("nlp_provider") or default_key
        return str(requested).strip()

    def _extract_message(self, inp: NodeInput) -> Optional[str]:
        if not inp.data:
            return None
        parsed = self.get_input_data(inp)

        if isinstance(parsed, str):
            return parsed
        if isinstance(parsed, dict):
            val = parsed.get("message")
            if isinstance(val, str):
                return val
        return None

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        await super().validate_input(inp)

        msg = self._extract_message(inp)
        if msg is None:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_code=400,
                error_message="Missing required string field 'message' in input.",
                violations=["contract_violation"],
            )

        sys_props = self._effective_system_props(inp)
        provider_key = self._resolve_provider_key(inp, sys_props)
        if get_provider_config(provider_key, sys_props) is None:
            valid_keys = [p["key"] for p in parse_nlp_providers(sys_props)]
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_code=400,
                error_message=(
                    f"NER provider '{provider_key}' is not registered. "
                    f"Allowed providers: {', '.join(valid_keys)}."
                ),
                violations=["unauthorized_nlp_provider"],
            )

        return None

    @staticmethod
    def _empty_na_output(provider_key: str, source: str = "local") -> Dict[str, Any]:
        out: Dict[str, Any] = {field: NA_VALUE for field in CANONICAL_NER_FIELDS}
        out["email"] = NA_VALUE
        out["phone"] = NA_VALUE
        out["entities_raw"] = []
        out["nlp_provider_used"] = provider_key
        out["analysis_source"] = source
        return out

    @staticmethod
    def _normalize_na(val: Any) -> str:
        if val is None:
            return NA_VALUE
        if isinstance(val, list):
            cleaned = [str(x).strip() for x in val if x is not None and str(x).strip() and str(x).strip().upper() != NA_VALUE]
            return ", ".join(cleaned) if cleaned else NA_VALUE
        s = str(val).strip()
        if not s or s.lower() in {"null", "none", "n/a", "na"}:
            return NA_VALUE
        return s

    def _resolve_customer_id(self, inp: NodeInput) -> Optional[str]:
        context = inp.context or {}
        user_data = context.get("user_data") or {}
        cid = (
            user_data.get("customer_id")
            or context.get("customer_id")
            or context.get("tenant_id")
            or self.customer_id
        )
        return str(cid) if cid is not None else None

    async def _resolve_llm_fallback_credentials(self, inp: NodeInput) -> Optional[Tuple[str, str, str]]:
        config = inp.config or {}
        customer_id = self._resolve_customer_id(inp)
        profile_identifier = (
            config.get("llm_profile_id")
            or config.get("profile_id")
            or self.properties.get("llm_profile_id")
        )
        if isinstance(profile_identifier, str):
            profile_identifier = profile_identifier.strip() or None

        direct_url = config.get("llm_endpoint") or config.get("url") or config.get("base_url")
        direct_model = config.get("model") or config.get("model_name")

        if profile_identifier or customer_id:
            try:
                from app.core.database import AsyncSessionLocal
                from app.core.profile_resolver import ProfileResolver

                async with AsyncSessionLocal() as session:
                    resolver = ProfileResolver(db=session)
                    resolved = await resolver.resolve_execution_context(
                        profile_id=str(profile_identifier) if profile_identifier else None,
                        customer_id=str(customer_id) if customer_id else "1",
                        model_type="generation",
                    )
                    if resolved and (resolved.get("final_url") or resolved.get("base_url")):
                        endpoint_url = str(resolved.get("final_url") or resolved.get("base_url")).rstrip("/")
                        api_key = str(resolved.get("api_key") or config.get("api_key") or "")
                        model_name = str(resolved.get("model_name") or direct_model or "llama3.2")
                        return endpoint_url, api_key, model_name
            except Exception as exc:
                self.logger.debug("llm_fallback_profile_not_resolved", error=str(exc))

        if profile_identifier and direct_url:
            return str(direct_url).rstrip("/"), str(config.get("api_key") or ""), str(direct_model or "llama3.2")

        return None

    async def _execute_llm_ner_fallback(
        self,
        message: str,
        base_url: str,
        api_key: str,
        model: str,
        sys_props: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Invoked strictly when the configured local NER provider fails."""
        timeout_seconds = float(sys_props.get("llm_timeout_seconds") or 15.0)
        max_retries = int(sys_props.get("llm_max_retries") or 1)

        schema_template = {field: NA_VALUE for field in CANONICAL_NER_FIELDS}
        system_instruction = (
            "You are a Named Entity Recognition (NER) extractor.\n"
            "Extract all matching entities for each canonical key from the user message.\n"
            "Join multiple matches for a key with ', '. If no entity exists for a key, set its value to \"NA\".\n"
            "Reply ONLY with valid JSON matching this exact structure:\n"
            f"{json.dumps(schema_template, indent=2)}"
        )

        if "chat/completions" in base_url or "api/chat" in base_url:
            endpoint = base_url
        else:
            endpoint = f"{base_url}/api/chat"

        headers = {"Content-Type": "application/json"}
        if api_key and api_key.strip() and api_key.strip() not in ("ollama", "EMPTY", "••••••••"):
            headers["Authorization"] = f"Bearer {api_key.strip()}"

        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": f"Message:\n\"\"\"{message}\"\"\""},
            ],
            "stream": False,
        }
        if "chat/completions" in endpoint:
            payload["temperature"] = 0.0
            payload["response_format"] = {"type": "json_object"}
        else:
            payload["format"] = "json"
            payload["options"] = {"temperature": 0.0}

        last_err: Optional[Exception] = None
        res_json: Dict[str, Any] = {}
        for attempt in range(max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                    resp = await client.post(endpoint, headers=headers, json=payload)
                    resp.raise_for_status()
                    res_json = resp.json()
                    break
            except Exception as exc:
                last_err = exc
                if attempt == max_retries:
                    raise last_err

        content_str = ""
        if "message" in res_json and isinstance(res_json["message"], dict):
            content_str = str(res_json["message"].get("content") or "")
        elif "choices" in res_json and isinstance(res_json["choices"], list) and res_json["choices"]:
            content_str = str((res_json["choices"][0].get("message") or {}).get("content") or "")
        elif "response" in res_json:
            content_str = str(res_json.get("response") or "")

        code_fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", content_str)
        if code_fence:
            content_str = code_fence.group(1)
        return json.loads(content_str) if content_str.strip() else {}

    async def execute(self, inp: NodeInput) -> NodeOutput:
        cfg = inp.config or {}
        sys_props = self._effective_system_props(inp)
        provider_key = self._resolve_provider_key(inp, sys_props)
        provider_cfg = get_provider_config(provider_key, sys_props)

        if provider_cfg is None:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_code=400,
                error_message=f"NER provider '{provider_key}' is not registered.",
            )

        message = self._extract_message(inp) or ""
        # Empty / whitespace message -> all fields "NA", zero model load
        if not message.strip():
            return NodeOutput(
                trace_id=inp.trace_id,
                data=self.set_output_data(inp, self._empty_na_output(provider_key, source="local")),
                status="success",
                metadata={"nlp_provider_used": provider_key, "analysis_source": "local", "reason": "empty_message"},
            )

        max_models = int(sys_props.get("cache_max_models") or 2)
        idle_ttl = float(sys_props.get("model_idle_ttl_seconds") or 300.0)
        cache_dir = cfg.get("nlp_model_cache_dir")
        plugin_dir = cfg.get("nlp_custom_plugin_dir")

        contact_fields = extract_contact_fields(message)

        def _load_and_run_provider():
            manager = NLPModelManager.get_instance()

            def _loader():
                prov = build_provider(provider_cfg, plugin_dir=plugin_dir)
                prov.load(cache_dir=cache_dir)
                return prov

            loaded_provider = manager.get_or_load_provider(
                provider_key,
                _loader,
                max_models=max_models,
                idle_ttl_seconds=idle_ttl,
            )
            return loaded_provider.extract(message)

        try:
            entities = await asyncio.to_thread(_load_and_run_provider)
            canonical_fields, entities_raw = normalize_entities_to_fields(
                entities, label_map=provider_cfg.get("label_map")
            )
            result_payload: Dict[str, Any] = {
                **canonical_fields,
                **contact_fields,
                "entities_raw": entities_raw,
                "nlp_provider_used": provider_key,
                "analysis_source": "local",
            }
            return NodeOutput(
                trace_id=inp.trace_id,
                data=self.set_output_data(inp, result_payload),
                status="success",
                metadata={"nlp_provider_used": provider_key, "analysis_source": "local"},
            )
        except Exception as provider_err:
            self.logger.warning(
                "nlp_provider_failed",
                trace_id=inp.trace_id,
                provider=provider_key,
                error=str(provider_err),
            )

            # STORY-NLP-NER-003: LLM fallback strictly on provider failure when BOTH system & user enable it
            fallback_allowed = bool(sys_props.get("llm_fallback_allowed", True))
            fallback_enabled = bool(
                cfg.get("llm_fallback_enabled")
                if "llm_fallback_enabled" in cfg
                else self.properties.get("llm_fallback_enabled", False)
            )
            if not (fallback_allowed and fallback_enabled):
                return NodeOutput(
                    trace_id=inp.trace_id,
                    data=inp.data,
                    status="failure",
                    error_code=500,
                    error_message=f"NER provider '{provider_key}' failed: {provider_err}",
                )

            creds = await self._resolve_llm_fallback_credentials(inp)
            if creds is None:
                return NodeOutput(
                    trace_id=inp.trace_id,
                    data=inp.data,
                    status="failure",
                    error_code=502,
                    error_message=(
                        f"NER provider '{provider_key}' failed ({provider_err}) and "
                        "no LLM Profile is configured for failure fallback."
                    ),
                )

            base_url, api_key, llm_model = creds
            try:
                llm_data = await self._execute_llm_ner_fallback(
                    message, base_url, api_key, llm_model, sys_props
                )
            except Exception as llm_err:
                self.logger.error(
                    "nlp_llm_fallback_failed",
                    trace_id=inp.trace_id,
                    provider=provider_key,
                    error=str(llm_err),
                )
                return NodeOutput(
                    trace_id=inp.trace_id,
                    data=inp.data,
                    status="failure",
                    error_code=502,
                    error_message=(
                        f"NER provider '{provider_key}' failed ({provider_err}) and "
                        f"LLM fallback also failed ({llm_err})."
                    ),
                )

            canonical_from_llm: Dict[str, str] = {}
            raw_from_llm: List[Dict[str, Any]] = []
            for field in CANONICAL_NER_FIELDS:
                val = self._normalize_na(llm_data.get(field) if isinstance(llm_data, dict) else None)
                canonical_from_llm[field] = val
                if val != NA_VALUE:
                    raw_from_llm.append(
                        {"text": val, "label": field.upper(), "start": 0, "end": 0, "score": None}
                    )

            fallback_payload: Dict[str, Any] = {
                **canonical_from_llm,
                **contact_fields,
                "entities_raw": raw_from_llm,
                "nlp_provider_used": provider_key,
                "analysis_source": "llm",
            }
            return NodeOutput(
                trace_id=inp.trace_id,
                data=self.set_output_data(inp, fallback_payload),
                status="success",
                metadata={
                    "nlp_provider_used": provider_key,
                    "analysis_source": "llm",
                    "provider_error": str(provider_err),
                },
            )
