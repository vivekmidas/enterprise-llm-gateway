# backend/app/nodes/built_in/webhook/api_webhook_agent.py

import abc
import asyncio
import json
import time
from typing import Any, ClassVar, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from pydantic import PrivateAttr
from uvicorn.config import Config

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import TriggerNode
from app.utils.time_utils import to_iso_utc
from app.utils.type_utils import safe_int


class BaseWebhookAgent(TriggerNode, abc.ABC):
    """
    Abstract Base Webhook Trigger.
    
    Manages Uvicorn/FastAPI server lifecycles on configured host/ports and 
    multiplexes dynamic workflow endpoints onto a shared FastAPI instance 
    using a catch-all wildcard router.
    """
    node_type: str = "trigger"

    # Shared class-level dictionaries mapping (host, port) to running server tasks and apps.
    # Annotated with ClassVar so Pydantic does not treat them as model fields.
    _server_tasks: ClassVar[Dict[Tuple[str, int], asyncio.Task]] = {}
    _fastapi_apps: ClassVar[Dict[Tuple[str, int], FastAPI]] = {}

    # Multiplexing registry mapping (host, port) -> { path_string: (agent_node_id, agent_instance) }
    _active_routes: ClassVar[Dict[Tuple[str, int], Dict[str, Tuple[str, Any]]]] = {}

    # Endpoint tracking: agent_node_id -> (server_key, path)
    _endpoint_to_server_map: ClassVar[Dict[str, Tuple[Tuple[str, int], str]]] = {}

    @abc.abstractmethod
    async def validate_request(self, request: Request, payload: str) -> bool:
        """
        Validate incoming request signatures or security tokens.
        Must be implemented by subclasses.
        """
        pass

    async def activate(self, agent_node_id: str, workflow_config: Dict[str, Any]):
        """
        Activates the webhook trigger node by registering its workflow config in memory.
        The actual routing is handled centrally via the /webhooks/run gateway endpoint.
        """
        self.logger.info("activating webhook agent (gateway routed)", agent_node_id=agent_node_id, name=self.name, function=__name__)
        await super().activate(agent_node_id, workflow_config)

    async def deactivate(self, agent_node_id: str):
        """
        Deactivates a specific workflow instance by removing its route config.
        """
        if agent_node_id in self._workflows:
            del self._workflows[agent_node_id]
            self.logger.info("webhook_deactivated", agent_node_id=agent_node_id)

    async def stop_all_servers(self):
        """Deregisters all active webhook trigger instances."""
        self.logger.info("stopping_all_webhook_agents")
        self._workflows.clear()
        self.logger.info("all_webhook_agents_stopped")

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        self.logger.info("webhook_validation_started")
        if inp.data is None or inp.data == "":
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_code=400,
                error_message="data is required",
            )

        # Reject malformed JSON strings that look like JSON objects/arrays, while allowing
        # empty JSON objects `{}` (e.g. GET triggers or open-schema webhooks with no required fields).
        if isinstance(inp.data, str):
            stripped = inp.data.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    json.loads(stripped)
                except (json.JSONDecodeError, TypeError):
                    return NodeOutput(
                        trace_id=inp.trace_id,
                        data=inp.data,
                        status="failure",
                        error_code=400,
                        error_message="Invalid trigger: malformed JSON payload",
                    )

        return None

    @staticmethod
    def _build_sanitized_request_metadata(req_info: Dict[str, Any]) -> Dict[str, Any]:
        """
        Extracts only safe, non-secret HTTP request metadata for downstream nodes
        (STORY-TRIGGER-CONTRACT-001). Never copies raw tokens, Authorization headers,
        or node properties.
        """
        path = str(req_info.get("path") or "")
        query_params = req_info.get("query_params") if isinstance(req_info.get("query_params"), dict) else {}

        # Assemble sanitized URL from path + already-masked query_params so raw query secrets never leak.
        sanitized_url = path
        if query_params:
            sanitized_url = f"{path}?{urlencode(query_params, doseq=True)}"

        return {
            "client_ip": req_info.get("client_ip"),
            "forwarded_ip": req_info.get("forwarded_ip"),
            "method": str(req_info.get("method") or "POST"),
            "url": sanitized_url,
            "webhook_path": str(req_info.get("webhook_path") or ""),
            "query_params": query_params,
            "request_id": str(req_info.get("request_id") or ""),
            "received_at": str(req_info.get("received_at_iso") or to_iso_utc(time.time())),
            "auth_scheme": str(req_info.get("auth_scheme") or "none"),
            "auth_verified": bool(req_info.get("auth_verified", False)),
        }

    async def execute(self, inp: NodeInput) -> NodeOutput:
        self.logger.info("webhook_execution_started", trace_id=inp.trace_id, agent_name=self.name)

        # Parse incoming payload into flat top-level keys; wrap non-dict payloads under raw_body.
        payload_dict: Dict[str, Any] = {}
        if isinstance(inp.data, str) and inp.data.strip():
            try:
                parsed = json.loads(inp.data)
                if isinstance(parsed, dict):
                    payload_dict = dict(parsed)
                else:
                    payload_dict = {"raw_body": parsed}
            except (json.JSONDecodeError, TypeError):
                payload_dict = {"raw_body": inp.data}
        elif isinstance(inp.data, dict):
            payload_dict = dict(inp.data)

        # Attach sanitized inbound HTTP metadata under reserved `request` key so caller body
        # fields (e.g. `url`, `method`) never collide with gateway request metadata.
        req_info = (inp.context or {}).get("request")
        if isinstance(req_info, dict) and req_info:
            payload_dict["request"] = self._build_sanitized_request_metadata(req_info)
        elif "request" not in payload_dict:
            payload_dict["request"] = self._build_sanitized_request_metadata({})

        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(payload_dict, default=str),
            status="success",
            metadata={"source": self.name},
        )

from app.nodes.built_in.webhook.api_webhook_agent.api_webhook_agent import WebhookAgent
