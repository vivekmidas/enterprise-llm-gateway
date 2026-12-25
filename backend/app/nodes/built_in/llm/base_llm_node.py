import abc
import asyncio
from datetime import datetime, timezone
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import httpx

from app.core.database import AsyncSessionLocal
from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode
from app.knowledge.context_builder import estimate_tokens


class BaseLLMNode(BaseNode, abc.ABC):
    """
    Abstract Base Class for all LLM Provider Nodes (EPIC-LLM-001).

    Enforces unified governance and execution across Ollama, OpenAI, and Gemini:
    - Compulsory LLM Profile binding (`llm_profile_id`) for endpoint, model, and
      sampling parameters (`temperature`, `max_tokens`, `top_p`, `top_k`,
      `context_length`, `timeout_seconds`). RAG-only profile fields such as
      `score_threshold` are intentionally ignored.
    - Immutable `system_prompt` read strictly from node `system_properties`
      (never from LLM Profile, never overridable by workflow users).
    - Optional workflow `user_prompt` that falls back to the System Admin's
      configured default `user_prompt`.
    - Compulsory `context` mapped from `input_contract` (string, object, or array).
    - Standard single-system + context-bearing user message assembly so every
      outgoing LLM request always carries `system_prompt`, `user_prompt`, and `context`.
    """

    name: str = "base_llm_node"
    label: str = "Base LLM Node"
    description: str = "Abstract node for LLM execution."
    version: str = "2.1.0"
    category: str = "LLM"
    group: str = "LLM"
    node_type: str = "Node"

    _PROFILE_ID_KEYS = ("llm_profile_id", "llm_profile", "profile_name", "profile_id")
    _DEFAULT_INPUT_KEYS = {"context", "history"}
    _ALLOWED_ROLES = {"system", "user", "assistant"}
    # Match explicit Jinja placeholders referencing `context` (e.g. {{ context }}, {{ context.foo }}, {{ context | tojson }}).
    # Avoids false positives when a prompt merely contains the English word "context" alongside another variable.
    _CONTEXT_PLACEHOLDER_RE = re.compile(r"\{\{\s*context(?:\b|\.|\[|\s*\|)[^}]*\}\}")

    @abc.abstractmethod
    def build_auth_headers(self, api_key: str) -> Dict[str, str]:
        """Generate authorization headers for the provider API."""
        pass

    @abc.abstractmethod
    def build_payload(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
        max_tokens: int,
        top_p: float,
    ) -> Dict[str, Any]:
        """Construct the provider-specific JSON body payload."""
        pass

    def build_request_payload(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
        max_tokens: int,
        top_p: float,
        context_length: int = 4096,
        top_k: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Hook allowing providers (e.g. Ollama, Gemini) to consume extended generation options."""
        return self.build_payload(messages, model, temperature, max_tokens, top_p)

    @abc.abstractmethod
    def get_completions_endpoint(self, base_url: str, model: str = "", api_key: str = "") -> str:
        """Get completions endpoint URL."""
        pass

    @abc.abstractmethod
    def get_models_endpoint(self, base_url: str) -> Optional[str]:
        """Get models list endpoint URL if supported."""
        pass

    @abc.abstractmethod
    def parse_response(self, response_json: Dict[str, Any]) -> str:
        """Parse clean generated text from response JSON."""
        pass

    def extract_usage_and_metadata(
        self,
        response_json: Dict[str, Any],
        messages: List[Dict[str, str]],
        answer: str,
        model: str,
    ) -> Dict[str, Any]:
        """Extract standardized token usage, timestamp, model, and finish_reason."""
        usage_obj = response_json.get("usage") if isinstance(response_json.get("usage"), dict) else {}
        prompt_tokens = usage_obj.get("prompt_tokens") or estimate_tokens(json.dumps(messages))
        completion_tokens = usage_obj.get("completion_tokens") or estimate_tokens(answer)
        total_tokens = usage_obj.get("total_tokens") or (int(prompt_tokens) + int(completion_tokens))

        finish_reason = "stop"
        choices = response_json.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            finish_reason = choices[0].get("finish_reason") or finish_reason
        elif isinstance(response_json.get("candidates"), list) and response_json["candidates"]:
            cand = response_json["candidates"][0]
            if isinstance(cand, dict) and cand.get("finishReason"):
                finish_reason = str(cand["finishReason"]).lower()

        return {
            "usage": {
                "prompt_tokens": int(prompt_tokens),
                "completion_tokens": int(completion_tokens),
                "total_tokens": int(total_tokens),
            },
            "model": str(response_json.get("model") or model),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "finish_reason": str(finish_reason),
        }

    async def init(self) -> None:
        """Initializes the LLM node, loading DB default configurations."""
        await super().init()
        self.logger.info("llm_node_initialized", node_name=self.name)

    @staticmethod
    def _contract_failure(inp: NodeInput, message: str) -> NodeOutput:
        return NodeOutput(
            trace_id=inp.trace_id,
            data=inp.data,
            status="failure",
            error_code=400,
            error_message=message,
            violations=["contract_violation"],
        )

    @staticmethod
    def _to_int(val: Any, fallback: int) -> int:
        try:
            return int(val) if val is not None and str(val).strip() != "" else fallback
        except (ValueError, TypeError):
            return fallback

    @staticmethod
    def _to_optional_int(val: Any) -> Optional[int]:
        try:
            return int(val) if val is not None and str(val).strip() != "" else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _to_float(val: Any, fallback: float) -> float:
        try:
            return float(val) if val is not None and str(val).strip() != "" else fallback
        except (ValueError, TypeError):
            return fallback

    @staticmethod
    def _get_prop(container: Any, key: str) -> Any:
        """Safely read a property value from either a dict or a manifest-style list of dicts."""
        if isinstance(container, dict):
            return container.get(key)
        if isinstance(container, list):
            for entry in container:
                if isinstance(entry, dict) and entry.get("key") == key:
                    val = entry.get("value")
                    return val if val not in (None, "") else entry.get("default")
        return None

    def _resolve_customer_id(self, inp: NodeInput) -> Optional[str]:
        """Resolve customer ID scope from execution context."""
        context = inp.context or {}
        user_data = context.get("user_data") or {}
        customer_id = (
            user_data.get("customer_id")
            or context.get("customer_id")
            or context.get("tenant_id")
            or self.customer_id
        )
        return str(customer_id) if customer_id is not None else None

    def _resolve_profile_identifier(self, config: Dict[str, Any]) -> Optional[str]:
        """
        Resolve compulsory LLM profile identifier.
        Tenant-bound `llm_profile_id` (from CustomerNodeDB via config) or System Admin
        node default (`self.system_properties`) supplies the profile; workflow instance
        overrides of `llm_profile_id` are stripped upstream by the router & executor.
        """
        for source in (config, self.system_properties, self.properties):
            for key in self._PROFILE_ID_KEYS:
                val = self._get_prop(source, key)
                if val is not None and str(val).strip() not in ("", "null", "undefined"):
                    return str(val).strip()
        return None

    async def _load_profile_and_tenant(
        self, inp: NodeInput, config: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Load resolved LLMProfile execution context (EPIC-LLM-001).
        Profile binding is compulsory; no unverified CustomerDB.settings URL fallback.
        """
        customer_id = self._resolve_customer_id(inp)
        profile_identifier = self._resolve_profile_identifier(config)
        profile_config: Dict[str, Any] = {}

        if profile_identifier:
            try:
                from app.core.profile_resolver import ProfileResolver

                async with AsyncSessionLocal() as session:
                    resolver = ProfileResolver(db=session)
                    resolved = await resolver.resolve_execution_context(
                        profile_id=profile_identifier,
                        customer_id=str(customer_id) if customer_id else "1",
                        model_type="generation",
                    )
                    if resolved:
                        profile_config = resolved
            except Exception as exc:
                self.logger.warning(
                    "profile_resolution_failed",
                    trace_id=inp.trace_id,
                    profile_id=profile_identifier,
                    error=str(exc),
                )

        return profile_config, {}

    def _merge_execution_properties(
        self,
        config: Dict[str, Any],
        profile_config: Dict[str, Any],
        tenant_settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Unified EPIC-LLM-001 property merge:
        - Connection & generation parameters (`base_url`, `api_key`, `model`, `temperature`,
          `max_tokens`, `top_p`, `top_k`, `context_length`, `timeout_seconds`): strictly from
          the resolved `LLMProfile` (`score_threshold` on the profile is RAG-only and ignored).
        - `system_prompt` and `user_prompt`: strictly from node `system_properties` ONLY
          (never from LLM Profile and never overridable by workflow `config`).
        """
        def _first(*values: Any) -> Any:
            for v in values:
                if v is not None and str(v).strip() != "":
                    return v
            return None

        base_url = str(_first(profile_config.get("base_url"), profile_config.get("url")) or "").strip()
        api_key = str(_first(profile_config.get("api_key")) or "").strip()
        model = str(_first(profile_config.get("model_name"), profile_config.get("model")) or "").strip()

        temperature = self._to_float(_first(profile_config.get("temperature")), 0.7)
        max_tokens = self._to_int(_first(profile_config.get("max_tokens")), 1024)
        top_p = self._to_float(_first(profile_config.get("top_p")), 1.0)
        top_k = self._to_optional_int(_first(profile_config.get("top_k")))
        context_length = self._to_int(_first(profile_config.get("context_length")), 4096)
        timeout_seconds = self._to_float(_first(profile_config.get("timeout_seconds")), 60.0)
        max_retries = self._to_int(_first(profile_config.get("max_retries")), 3)

        # Immutable prompts: sourced ONLY from node system_properties (admin-configured).
        # Never read from LLMProfile and never overridable via workflow `config`.
        system_prompt = str(self._get_prop(self.system_properties, "system_prompt") or "").strip()
        user_prompt = str(self._get_prop(self.system_properties, "user_prompt") or "").strip()

        return {
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": top_p,
            "top_k": top_k,
            "context_length": context_length,
            "timeout_seconds": timeout_seconds,
            "max_retries": max(1, max_retries),
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
        }

    def _get_allowed_input_keys(self, inp: NodeInput) -> set[str]:
        schema = inp.input_schema if isinstance(inp.input_schema, dict) and inp.input_schema else self.input_contract
        if isinstance(schema, dict) and isinstance(schema.get("properties"), dict) and schema["properties"]:
            return set(schema["properties"].keys())
        return set(self._DEFAULT_INPUT_KEYS)

    def _extract_and_filter_input(
        self, inp: NodeInput
    ) -> Tuple[Optional[Dict[str, Any]], Optional[NodeOutput]]:
        """
        Parse incoming payload, validate declared field types (`context` accepts string,
        JSON object, or JSON array), and ignore + log extra upstream parameters not present
        in `input_contract`.
        """
        raw_payload = self.get_input_data(inp)
        if raw_payload is None:
            payload: Dict[str, Any] = {}
        elif isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            got_type = "array" if isinstance(raw_payload, list) else type(raw_payload).__name__
            return None, self._contract_failure(
                inp, f"Contract violation: '$' expected JSON object, got {got_type}."
            )

        allowed_keys = self._get_allowed_input_keys(inp)
        recognized_keys = allowed_keys | {"context", "history"}
        extra_keys = sorted(set(payload.keys()) - allowed_keys)
        if extra_keys:
            self.logger.warning(
                "llm_ignored_extra_input_fields",
                trace_id=inp.trace_id,
                node=self.name,
                ignored_keys=extra_keys,
                allowed_keys=sorted(allowed_keys),
            )

        filtered = {k: v for k, v in payload.items() if k in recognized_keys}

        # Validate `context`: accepts non-boolean string, object (dict), or array (list)
        if "context" in filtered and filtered["context"] is not None:
            ctx_val = filtered["context"]
            if isinstance(ctx_val, bool) or not isinstance(ctx_val, (str, dict, list)):
                return None, self._contract_failure(
                    inp,
                    f"Contract violation: '$.context' expected string, object, or array, got {type(ctx_val).__name__}.",
                )

        if "history" in filtered and filtered["history"] is not None:
            hist_val = filtered["history"]
            if not isinstance(hist_val, list):
                return None, self._contract_failure(
                    inp,
                    f"Contract violation: '$.history' expected array, got {type(hist_val).__name__}.",
                )
            for idx, item in enumerate(hist_val):
                if not isinstance(item, dict):
                    return None, self._contract_failure(
                        inp,
                        f"Contract violation: '$.history[{idx}]' expected object with 'role' and 'content', got {type(item).__name__}.",
                    )
                if item.get("role") not in self._ALLOWED_ROLES:
                    return None, self._contract_failure(
                        inp,
                        f"Contract violation: '$.history[{idx}].role' must be one of {sorted(self._ALLOWED_ROLES)}, got '{item.get('role')}'.",
                    )
                if not isinstance(item.get("content"), str):
                    return None, self._contract_failure(
                        inp,
                        f"Contract violation: '$.history[{idx}].content' expected string.",
                    )

        return filtered, None

    @staticmethod
    def _serialize_context(raw_context: Any) -> str:
        """Convert validated `context` (str | dict | list) into a clean non-empty string."""
        if isinstance(raw_context, (dict, list)):
            return json.dumps(raw_context, ensure_ascii=False) if raw_context else ""
        if isinstance(raw_context, str):
            return raw_context.strip()
        return ""

    def _assemble_messages(
        self,
        system_prompt_cfg: str,
        user_prompt_cfg: str,
        filtered_input: Dict[str, Any],
    ) -> Tuple[List[Dict[str, str]], str, str]:
        """
        Assemble standard chat messages guaranteeing `system_prompt`, `user_prompt`, and `context`:
        1. Single `{"role": "system", "content": system_prompt}` message (compatible with all
           Ollama, OpenAI, and Gemini chat templates).
        2. Optional `history` turns.
        3. Final `{"role": "user", "content": final_user_content}` message. If `{{ context }}`
           was explicitly templated in `system_prompt` or `user_prompt`, it is resolved in place;
           otherwise `Context:\\n<context>\\n\\n<user_prompt>` is placed in the user message.
        """
        raw_context = filtered_input.get("context")
        context_str = self._serialize_context(raw_context)
        history: List[Dict[str, str]] = filtered_input.get("history") or []

        template_vars: Dict[str, Any] = {
            "context": context_str if isinstance(raw_context, str) else (raw_context or ""),
            "data": filtered_input,
        }

        # Use exact placeholder regex (not substring `"context" in prompt`) so prose containing
        # the word "context" alongside another variable never suppresses context injection.
        context_in_template = False
        system_prompt = system_prompt_cfg
        if system_prompt and "{{" in system_prompt:
            if self._CONTEXT_PLACEHOLDER_RE.search(system_prompt):
                context_in_template = True
            system_prompt = str(self._resolve_variables(system_prompt, template_vars)).strip()

        rendered_user_prompt = user_prompt_cfg
        if rendered_user_prompt and "{{" in rendered_user_prompt:
            if self._CONTEXT_PLACEHOLDER_RE.search(rendered_user_prompt):
                context_in_template = True
            rendered_user_prompt = str(self._resolve_variables(rendered_user_prompt, template_vars)).strip()

        context_already_rendered = bool(context_str) and (
            context_str in rendered_user_prompt or context_str in system_prompt
        )
        if context_str and not context_in_template and not context_already_rendered:
            final_user_content = f"Context:\n{context_str}\n\n{rendered_user_prompt}"
        else:
            final_user_content = rendered_user_prompt

        messages: List[Dict[str, str]] = [
            {"role": "system", "content": system_prompt},
        ]

        for turn in history:
            messages.append({"role": turn["role"], "content": turn["content"]})

        messages.append({"role": "user", "content": final_user_content})
        return messages, final_user_content, context_str

    async def validate_input_contract(self, inp: NodeInput) -> Optional[NodeOutput]:
        """Validate incoming JSON envelope and enforce compulsory `input_contract` fields (`context`)."""
        raw_data = (inp.data or "").strip()
        if not raw_data:
            inp.data = "{}"
        else:
            try:
                parsed = json.loads(raw_data)
            except (json.JSONDecodeError, TypeError):
                return self._contract_failure(
                    inp,
                    "Contract violation: Input payload must be a valid JSON object.",
                )
            if parsed is None:
                inp.data = "{}"
            elif not isinstance(parsed, dict):
                got_type = "array" if isinstance(parsed, list) else type(parsed).__name__
                return self._contract_failure(
                    inp,
                    f"Contract violation: '$' expected JSON object, got {got_type}.",
                )
        return await super().validate_input_contract(inp)

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        """Validate input payload before execution."""
        await super().validate_input(inp)
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        start_time = time.perf_counter()
        config = inp.config or {}

        # 1. Validate & filter runtime input (extra upstream params are logged and ignored)
        filtered_input, validation_err = self._extract_and_filter_input(inp)
        if validation_err is not None:
            return validation_err
        filtered_input = filtered_input or {}

        # 2. Enforce compulsory `context` before calling LLM
        context_str = self._serialize_context(filtered_input.get("context"))
        if not context_str:
            return self._contract_failure(
                inp,
                "Contract violation: 'context' is compulsory and must be mapped to a non-empty value.",
            )

        # 3. Load compulsory LLM Profile & merge execution properties
        profile_config, tenant_settings = await self._load_profile_and_tenant(inp, config)
        if not profile_config:
            return self._contract_failure(
                inp,
                f"Configuration error: '{self.name}' requires a valid 'llm_profile_id' binding an approved server and model.",
            )

        merged = self._merge_execution_properties(config, profile_config, tenant_settings)

        if not merged["base_url"] or not merged["model"]:
            return self._contract_failure(
                inp,
                f"Configuration error: LLM Profile for '{self.name}' is missing required endpoint URL or model.",
            )
        if not merged["system_prompt"]:
            return self._contract_failure(
                inp,
                f"Configuration error: 'system_prompt' is compulsory and must be configured by System Admin on '{self.name}'.",
            )
        if not merged["user_prompt"]:
            return self._contract_failure(
                inp,
                f"Configuration error: 'user_prompt' is compulsory and must be configured by System Admin on '{self.name}'.",
            )

        # 4. Assemble standard messages guaranteeing system_prompt + context + user_prompt
        messages, final_user_prompt, _ = self._assemble_messages(
            merged["system_prompt"], merged["user_prompt"], filtered_input
        )

        # 5. Prepare HTTP request via provider hooks
        url = self.get_completions_endpoint(merged["base_url"], merged["model"], merged["api_key"])
        headers = self.build_auth_headers(merged["api_key"])
        headers["Content-Type"] = "application/json"
        payload = self.build_request_payload(
            messages=messages,
            model=merged["model"],
            temperature=merged["temperature"],
            max_tokens=merged["max_tokens"],
            top_p=merged["top_p"],
            context_length=merged["context_length"],
            top_k=merged["top_k"],
        )

        self.logger.info(
            "llm_execution_started",
            trace_id=inp.trace_id,
            node=self.name,
            url=url,
            model=merged["model"],
            temperature=merged["temperature"],
            max_tokens=merged["max_tokens"],
            top_k=merged["top_k"],
            context_length=merged["context_length"],
        )

        # 6. Execute HTTP request with retries
        response_json: Optional[Dict[str, Any]] = None
        last_error: Optional[Exception] = None
        max_retries = merged["max_retries"]

        for attempt in range(1, max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=float(merged["timeout_seconds"])) as client:
                    response = await client.post(url, headers=headers, json=payload)
                    response.raise_for_status()
                    response_json = response.json()
                    break
            except Exception as exc:
                last_error = exc
                self.logger.warning(
                    "llm_execution_attempt_failed",
                    trace_id=inp.trace_id,
                    node=self.name,
                    attempt=attempt,
                    error=str(exc),
                )
                if attempt < max_retries:
                    await asyncio.sleep(1.0 * attempt)

        if response_json is None:
            self.logger.error(
                "llm_execution_all_retries_failed",
                trace_id=inp.trace_id,
                node=self.name,
                error=str(last_error),
            )
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_code=502,
                error_message=f"LLM request failed after {max_retries} attempts: {str(last_error)}",
            )

        # 7. Parse response & package into output_contract
        try:
            answer = self.parse_response(response_json)
            meta = self.extract_usage_and_metadata(response_json, messages, answer, merged["model"])
            elapsed_ms = int((time.perf_counter() - start_time) * 1000)

            self.logger.info(
                "llm_execution_success",
                trace_id=inp.trace_id,
                node=self.name,
                elapsed_ms=elapsed_ms,
                total_tokens=meta["usage"]["total_tokens"],
            )

            output_payload: Dict[str, Any] = {
                "answer": answer,
                "usage": meta["usage"],
                "model": meta["model"],
                "timestamp": meta["timestamp"],
                "finish_reason": meta["finish_reason"],
            }
            out_props = (
                self.output_contract.get("properties", {})
                if isinstance(self.output_contract, dict)
                else {}
            )
            if "prompt" in out_props:
                output_payload["prompt"] = final_user_prompt

            out_data = self.set_output_data(inp, output_payload)
            return NodeOutput(
                trace_id=inp.trace_id,
                data=out_data,
                status="success",
            )
        except Exception as exc:
            self.logger.exception("llm_response_parsing_failed", trace_id=inp.trace_id, error=str(exc))
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_code=502,
                error_message=f"Failed to parse LLM completions response: {str(exc)}",
            )

    async def run_test_connection(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: Optional[httpx.Timeout] = None,
    ) -> str:
        """Executes a test chat request to verify endpoint reachability and output content."""
        messages = [{"role": "user", "content": "Hi, this is a test connection message"}]
        url = self.get_completions_endpoint(base_url, model, api_key)
        headers = self.build_auth_headers(api_key)
        headers["Content-Type"] = "application/json"
        payload = self.build_request_payload(messages, model, 0.0, 15, 1.0)

        # Long read timeout tolerates local model cold-load; short connect timeout fails fast.
        client_timeout = timeout or httpx.Timeout(60.0, connect=5.0)
        async with httpx.AsyncClient(timeout=client_timeout) as client:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return self.parse_response(response.json())
