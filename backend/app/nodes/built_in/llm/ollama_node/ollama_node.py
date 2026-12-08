"""
Ollama Provider Node implementation.
Thin provider adapter inheriting unified profile resolution, property merging,
extra-input filtering, and retry execution from BaseLLMNode.
"""

from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

from app.knowledge.context_builder import estimate_tokens
from app.nodes.built_in.llm.base_llm_node import BaseLLMNode


class OllamaNode(BaseLLMNode):
    """Ollama LLM provider adapter targeting native `/api/chat`."""

    def build_auth_headers(self, api_key: str) -> Dict[str, str]:
        """Constructs Authorization header only when a real API key is provided."""
        headers: Dict[str, str] = {}
        if api_key and api_key.strip() and api_key.strip() not in ("ollama", "EMPTY", "••••••••"):
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        return headers

    def get_completions_endpoint(self, base_url: str, model: str = "", api_key: str = "") -> str:
        """Constructs native Ollama chat endpoint (`/api/chat`) unless explicit path supplied."""
        url = (base_url or "http://127.0.0.1:11434").strip().rstrip("/")
        if url.endswith("/api/chat") or url.endswith("/chat/completions"):
            return url
        if url.endswith("/v1"):
            url = url[:-3].rstrip("/")
        return f"{url}/api/chat"

    def get_models_endpoint(self, base_url: str) -> Optional[str]:
        """Returns the endpoint URL for fetching available models in Ollama."""
        url = (base_url or "http://127.0.0.1:11434").strip().rstrip("/")
        for suffix in ("/v1/chat/completions", "/chat/completions", "/api/chat", "/v1"):
            if url.endswith(suffix):
                url = url[: -len(suffix)].rstrip("/")
                break
        return f"{url}/v1/models"

    def build_payload(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
        max_tokens: int,
        top_p: float = 1.0,
        context_length: int = 4096,
        top_k: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Constructs native Ollama `/api/chat` payload with `options.num_ctx` and sampling options."""
        options: Dict[str, Any] = {
            "temperature": temperature,
            "num_predict": max_tokens,
            "num_ctx": context_length,
        }
        if top_p is not None:
            options["top_p"] = top_p
        if top_k is not None:
            options["top_k"] = top_k

        return {
            "model": model or "llama3.2",
            "messages": messages,
            "stream": False,
            "options": options,
        }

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
        return self.build_payload(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            context_length=context_length,
            top_k=top_k,
        )

    def parse_response(self, response_json: Dict[str, Any]) -> str:
        """Parses text output from Ollama `/api/chat` or OpenAI-compatible response."""
        if "message" in response_json and isinstance(response_json["message"], dict):
            content = response_json["message"].get("content")
            if content is not None:
                return str(content)
        choices = response_json.get("choices", [])
        if isinstance(choices, list) and choices:
            first = choices[0] if isinstance(choices[0], dict) else {}
            msg = first.get("message") if isinstance(first.get("message"), dict) else {}
            content = msg.get("content")
            if content is not None:
                return str(content)
        if "response" in response_json and response_json["response"] is not None:
            return str(response_json["response"])
        raise ValueError("Ollama response does not contain 'message.content', 'choices', or 'response'.")

    def extract_usage_and_metadata(
        self,
        response_json: Dict[str, Any],
        messages: List[Dict[str, str]],
        answer: str,
        model: str,
    ) -> Dict[str, Any]:
        """Extracts native Ollama token counts, created_at timestamp, model, and done_reason."""
        usage_obj = response_json.get("usage") if isinstance(response_json.get("usage"), dict) else {}
        prompt_tokens = (
            response_json.get("prompt_eval_count")
            or usage_obj.get("prompt_tokens")
            or estimate_tokens(json.dumps(messages))
        )
        completion_tokens = (
            response_json.get("eval_count")
            or usage_obj.get("completion_tokens")
            or estimate_tokens(answer)
        )
        total_tokens = usage_obj.get("total_tokens") or (int(prompt_tokens) + int(completion_tokens))

        timestamp = response_json.get("created_at") or datetime.now(timezone.utc).isoformat()
        finish_reason = response_json.get("done_reason") or "stop"

        return {
            "usage": {
                "prompt_tokens": int(prompt_tokens),
                "completion_tokens": int(completion_tokens),
                "total_tokens": int(total_tokens),
            },
            "model": str(response_json.get("model") or model or "llama3.2"),
            "timestamp": str(timestamp),
            "finish_reason": str(finish_reason),
        }
