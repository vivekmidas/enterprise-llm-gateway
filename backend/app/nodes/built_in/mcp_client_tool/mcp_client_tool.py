import json
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

VALID_OPERATIONS = {"list_tools", "call_tool", "list_resources", "read_resource"}
VALID_AUTH_TYPES = {"none", "bearer", "api_key_header"}
DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_TIMEOUT_SECONDS = 60.0

_OP_TO_RPC = {
    "list_tools": "tools/list",
    "call_tool": "tools/call",
    "list_resources": "resources/list",
    "read_resource": "resources/read",
}


def _parse_csv(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(v).strip() for v in raw if str(v).strip()]
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def _build_auth_headers(cfg: Dict[str, Any]) -> Dict[str, str]:
    auth_type = str(cfg.get("auth_type") or "bearer").strip().lower()
    if auth_type not in VALID_AUTH_TYPES:
        raise ValueError(f"Invalid auth_type: {auth_type!r}")
    token = str(cfg.get("auth_token") or "").strip()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if auth_type == "none" or not token:
        return headers
    if auth_type == "bearer":
        headers["Authorization"] = f"Bearer {token}"
    else:
        hdr = str(cfg.get("auth_header_name") or "X-API-Key").strip() or "X-API-Key"
        headers[hdr] = token
    return headers


class MCPClientTool(BaseNode):
    """Outbound MCP client tool calling external Streamable HTTP JSON-RPC 2.0 servers."""

    async def init(self) -> None:
        await super().init()

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        cfg = inp.config or {}
        op = str(cfg.get("operation") or "list_tools").strip().lower()
        if op not in VALID_OPERATIONS:
            return self._fail(inp, f"Invalid MCP operation: {op!r}.", 400, "invalid_operation")
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        cfg = inp.config or {}
        payload = self._parse_payload(inp.data)

        server_url = str(cfg.get("server_url") or payload.get("server_url") or "").strip()
        if not server_url:
            return self._fail(inp, "MCP 'server_url' is required.", 400, "missing_server_url")
        parsed_url = urlparse(server_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
            return self._fail(inp, f"Invalid server_url: {server_url!r}.", 400, "invalid_server_url")

        allowed_hosts = {h.lower() for h in _parse_csv(cfg.get("allowed_hosts"))}
        if allowed_hosts and parsed_url.hostname.lower() not in allowed_hosts:
            return self._fail(
                inp,
                f"MCP host {parsed_url.hostname!r} is not in allowed_hosts.",
                403,
                "mcp_host_blocked",
            )

        operation = str(payload.get("operation") or cfg.get("operation") or "list_tools").strip().lower()
        if operation not in VALID_OPERATIONS:
            return self._fail(inp, f"Invalid MCP operation: {operation!r}.", 400, "invalid_operation")

        allowed_tools = set(_parse_csv(cfg.get("allowed_tools")))
        tool_name = str(payload.get("tool_name") or cfg.get("tool_name") or "").strip()

        params: Dict[str, Any] = {}
        if operation == "call_tool":
            if not tool_name:
                return self._fail(inp, "'tool_name' is required for call_tool.", 400, "missing_tool_name")
            if allowed_tools and tool_name not in allowed_tools:
                return self._fail(inp, f"Remote tool {tool_name!r} is not in allowed_tools.", 403, "mcp_tool_blocked")
            args = payload.get("arguments")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return self._fail(inp, "'arguments' must be a JSON object.", 400, "invalid_arguments")
            params = {"name": tool_name, "arguments": args}
        elif operation == "read_resource":
            uri = str(payload.get("uri") or "").strip()
            if not uri:
                return self._fail(inp, "'uri' is required for read_resource.", 400, "missing_uri")
            params = {"uri": uri}

        try:
            headers = _build_auth_headers(cfg)
        except ValueError as exc:
            return self._fail(inp, str(exc), 400, "invalid_auth_config")

        timeout_s = min(max(1.0, float(cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)), MAX_TIMEOUT_SECONDS)
        rpc_id = str(uuid.uuid4())
        rpc_body = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": _OP_TO_RPC[operation],
            "params": params,
        }

        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(server_url, json=rpc_body, headers=headers)
            if resp.status_code >= 400:
                return self._fail(inp, f"MCP server returned HTTP {resp.status_code}.", 502, "mcp_http_error")
            rpc_resp = resp.json()
        except Exception as exc:
            self.logger.error("mcp_client_call_failed", server_url=server_url, operation=operation, error=str(exc))
            return self._fail(inp, f"MCP request failed: {exc}", 502, "mcp_request_error")

        if isinstance(rpc_resp, dict) and rpc_resp.get("error"):
            err_obj = rpc_resp["error"]
            msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            return self._fail(inp, f"MCP RPC error: {msg}", 502, "mcp_rpc_error")

        result = rpc_resp.get("result", {}) if isinstance(rpc_resp, dict) else {}
        if operation == "list_tools" and allowed_tools and isinstance(result, dict) and isinstance(result.get("tools"), list):
            result = {
                **result,
                "tools": [t for t in result["tools"] if isinstance(t, dict) and t.get("name") in allowed_tools],
            }

        is_error = bool(result.get("isError", False)) if isinstance(result, dict) else False
        out_data: Dict[str, Any] = {
            "operation": operation,
            "server_url": server_url,
            "result": result,
            "is_error": is_error,
            "rpc_id": rpc_id,
        }
        if tool_name:
            out_data["tool_name"] = tool_name

        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(out_data),
            status="failure" if is_error else "success",
            error_message="Remote MCP tool returned isError=true." if is_error else None,
            error_code=502 if is_error else 200,
            violations=["mcp_tool_error"] if is_error else [],
            metadata={"operation": operation, "rpc_id": rpc_id, "server_host": parsed_url.hostname},
        )

    @staticmethod
    def _parse_payload(raw_data: str) -> Dict[str, Any]:
        if not raw_data:
            return {}
        try:
            parsed = json.loads(raw_data)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    @staticmethod
    def _fail(inp: NodeInput, message: str, code: int, violation: str) -> NodeOutput:
        return NodeOutput(
            trace_id=inp.trace_id,
            data=inp.data,
            status="failure",
            error_message=message,
            error_code=code,
            violations=[violation],
        )
