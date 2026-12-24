"""
Safe HTTP MCP Protocol Client (EPIC-MCP-001 / STORY-MCP-003 / Issue #12).

Features:
- SSRF defense: canonical IPv4 check, DNS resolution of all records, IPv6-mapped IPv4 unwrap,
  blocking loopback/RFC1918/link-local/metadata/CGNAT/benchmark/ULA/multicast/unspecified,
  and normalized `/api/mcp` + own-host self-loop check.
- Explicit `MCP_ALLOW_PRIVATE_NETWORKS` flag (never tied to ENVIRONMENT); cloud metadata &
  self-loop remain blocked even when enabled.
- DNS-rebinding defense via validated IP pinning (`Host` header + TLS SNI preserved).
- Rejects `3xx` redirects outright on MCP POST requests.
- Streaming 2 MB body cap, strict timeouts (5s connect, 15s handshake/sync, 30s tool call).
- MCP Streamable HTTP lifecycle: `initialize` -> `notifications/initialized` ->
  capability-gated `tools/list` / `resources/list` (paginated, max 5 pages / 500 items,
  duplicate-cursor guard) -> `tools/call` -> best-effort `DELETE` teardown.
- Supports both `application/json` and `text/event-stream` (closes SSE stream on target `id`).
- Substring-scrubs decrypted secrets from errors and response bodies.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import posixpath
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import httpx

from app.core.config import get_settings

CONNECT_TIMEOUT_S = 5.0
SYNC_READ_TIMEOUT_S = 15.0
TOOL_CALL_TIMEOUT_S = 30.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_SCHEMA_BYTES = 64 * 1024          # 64 KB
MAX_ARGS_BYTES = 64 * 1024            # 64 KB
MAX_PAGES = 5
MAX_ENTITIES = 500

PREFERRED_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2025-06-18", "2025-03-26", "2024-11-05"}

_NON_CANONICAL_IPV4_RE = re.compile(r"^(0x[0-9a-fA-F]+|[0-9]+)(\.(0x[0-9a-fA-F]+|[0-9]+)){0,3}$")
_METADATA_NET = ipaddress.ip_network("169.254.0.0/16")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")


class McpClientError(Exception):
    """Classified error raised by the safe MCP HTTP client."""

    def __init__(
        self,
        message: str,
        code: str = "mcp_error",
        status_code: Optional[int] = None,
        stages: Optional[List[Dict[str, Any]]] = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.stages = stages or []


@dataclass
class McpDiscoveryResult:
    protocol_version: str
    capabilities: Dict[str, Any] = field(default_factory=dict)
    tools: List[Dict[str, Any]] = field(default_factory=list)
    resources: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    degraded: bool = False
    truncated: bool = False
    latency_ms: int = 0
    stages: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class McpToolCallResult:
    content: List[Dict[str, Any]] = field(default_factory=list)
    is_error: bool = False
    protocol_error: Optional[str] = None
    error_code: Optional[str] = None
    latency_ms: int = 0
    truncated: bool = False


def scrub_secret(text: Optional[str], secret: Optional[str]) -> str:
    """Remove any accidental reflection of a plaintext secret from error/output text."""
    if not text:
        return ""
    if secret and len(secret) >= 4:
        return text.replace(secret, "[REDACTED]")
    return text


def _scrub_obj(obj: Any, secret: Optional[str]) -> Any:
    if not secret or len(secret) < 4:
        return obj
    if isinstance(obj, str):
        return obj.replace(secret, "[REDACTED]")
    if isinstance(obj, list):
        return [_scrub_obj(item, secret) for item in obj]
    if isinstance(obj, dict):
        return {k: _scrub_obj(v, secret) for k, v in obj.items()}
    return obj


def _normalize_path(path: str) -> str:
    collapsed = posixpath.normpath("/" + (path or "").lstrip("/"))
    return collapsed.lower()


def _is_non_canonical_ipv4(host: str) -> bool:
    """Detect octal (0177.0.0.1), hex (0x7f000001), or decimal-int IPv4 literals."""
    if not _NON_CANONICAL_IPV4_RE.match(host):
        return False
    parts = host.split(".")
    if len(parts) != 4:
        return True
    for p in parts:
        if p.lower().startswith("0x"):
            return True
        if len(p) > 1 and p.startswith("0"):
            return True
    return False


def _validate_ip_address(ip_str: str, allow_private: bool) -> None:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    # Cloud metadata is ALWAYS blocked regardless of MCP_ALLOW_PRIVATE_NETWORKS
    if isinstance(ip, ipaddress.IPv4Address) and ip in _METADATA_NET:
        raise McpClientError("Blocked target IP (cloud metadata / link-local)", code="ssrf_blocked")
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise McpClientError(f"Blocked target IP range ({ip})", code="ssrf_blocked")

    if not allow_private:
        if ip.is_loopback or ip.is_private:
            raise McpClientError(f"Blocked private/loopback IP ({ip})", code="ssrf_blocked")
        if isinstance(ip, ipaddress.IPv4Address) and (ip in _CGNAT_NET or ip in _BENCHMARK_NET):
            raise McpClientError(f"Blocked restricted IP range ({ip})", code="ssrf_blocked")


def _check_self_loop(parsed) -> None:
    norm_path = _normalize_path(parsed.path)
    if norm_path == "/api/mcp" or norm_path.startswith("/api/mcp/"):
        raise McpClientError("Self-registration of Gateway /api/mcp endpoint is blocked", code="self_loop_blocked")

    pub_base = (get_settings().MCP_PUBLIC_BASE_URL or "").strip()
    if pub_base:
        pub_parsed = urlparse(pub_base)
        pub_host = (pub_parsed.hostname or "").lower()
        target_host = (parsed.hostname or "").lower()
        if pub_host and target_host == pub_host:
            if norm_path == "/api/mcp" or norm_path.startswith("/api/mcp/"):
                raise McpClientError("Self-call to Gateway host is blocked", code="self_loop_blocked")


async def _resolve_and_pin_url(endpoint_url: str, allowed_hosts: List[str]) -> Tuple[str, str, int, str]:
    """
    Validate URL scheme, allowed_hosts, self-loop guard, and DNS IPs.
    Returns (pinned_url, original_host_header, port, original_hostname).
    """
    parsed = urlparse(endpoint_url.strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise McpClientError("Endpoint URL must be a valid http(s) URL", code="invalid_url")

    _check_self_loop(parsed)

    normalized_allowed = {h.strip().lower() for h in (allowed_hosts or []) if h and h.strip()}
    if not normalized_allowed or host not in normalized_allowed:
        raise McpClientError(f"Target host '{host}' is not in Allowed Hosts", code="host_not_allowed")

    if _is_non_canonical_ipv4(host):
        raise McpClientError(f"Non-canonical IPv4 literal '{host}' is blocked", code="ssrf_blocked")

    port = parsed.port or (443 if scheme == "https" else 80)
    allow_private = bool(get_settings().MCP_ALLOW_PRIVATE_NETWORKS)

    # Resolve all DNS records and validate every single IP before connecting
    try:
        ipaddress.ip_address(host)
        resolved_ips = [host]
    except ValueError:
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise McpClientError(f"DNS lookup failed for '{host}': {exc}", code="dns_error") from exc
        resolved_ips = list({info[4][0] for info in infos if info and info[4]})
        if not resolved_ips:
            raise McpClientError(f"No IP addresses resolved for '{host}'", code="dns_error")

    for ip_str in resolved_ips:
        _validate_ip_address(ip_str, allow_private)

    pinned_ip = resolved_ips[0]
    netloc_ip = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    default_port = 443 if scheme == "https" else 80
    pinned_netloc = f"{netloc_ip}:{port}" if port != default_port else netloc_ip
    host_header = f"{host}:{port}" if port != default_port else host
    pinned_url = urlunparse((scheme, pinned_netloc, parsed.path, parsed.params, parsed.query, ""))
    return pinned_url, host_header, port, host


def _build_auth_headers(auth_type: str, auth_header_name: Optional[str], secret: Optional[str]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    if auth_type == "bearer" and secret:
        headers["Authorization"] = f"Bearer {secret}"
    elif auth_type == "api_key_header" and secret:
        header = (auth_header_name or "X-API-Key").strip()
        headers[header] = secret
    return headers


async def _read_bounded_bytes(resp: httpx.Response, max_bytes: int = MAX_RESPONSE_BYTES) -> Tuple[bytes, bool]:
    chunks: List[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            return b"".join(chunks), True
        chunks.append(chunk)
    return b"".join(chunks), False


async def _read_sse_jsonrpc(resp: httpx.Response, target_id: int, max_bytes: int = MAX_RESPONSE_BYTES) -> Dict[str, Any]:
    """Read an SSE stream incrementally, matching target JSON-RPC id and closing immediately."""
    total = 0
    buffer = ""
    data_lines: List[str] = []

    async for raw_line in resp.aiter_lines():
        total += len(raw_line.encode("utf-8")) + 1
        if total > max_bytes:
            raise McpClientError("MCP SSE response exceeded 2 MB limit", code="payload_too_large")

        line = raw_line.rstrip("\r")
        if line == "":
            if data_lines:
                payload_str = "\n".join(data_lines).strip()
                data_lines = []
                if payload_str and payload_str != "[DONE]":
                    try:
                        parsed = json.loads(payload_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("id") == target_id:
                        return parsed
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        else:
            buffer += line

    if data_lines:
        payload_str = "\n".join(data_lines).strip()
        try:
            parsed = json.loads(payload_str)
            if isinstance(parsed, dict) and parsed.get("id") == target_id:
                return parsed
        except json.JSONDecodeError:
            pass

    raise McpClientError("MCP SSE stream ended without matching response", code="protocol_error")


class SafeMcpHttpClient:
    """Single-operation HTTP MCP client (opens session, executes ops, tears down session)."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        allowed_hosts: List[str],
        auth_type: str = "none",
        auth_header_name: Optional[str] = None,
        secret: Optional[str] = None,
        read_timeout_s: float = SYNC_READ_TIMEOUT_S,
        correlation_headers: Optional[Dict[str, str]] = None,
    ):
        self.endpoint_url = endpoint_url
        self.allowed_hosts = allowed_hosts
        self.auth_type = auth_type
        self.auth_header_name = auth_header_name
        self.secret = secret
        self.read_timeout_s = read_timeout_s
        self.correlation_headers = correlation_headers or {}
        self._req_id = 0
        self.session_id: Optional[str] = None
        self.protocol_version: Optional[str] = None
        self._pinned_url: Optional[str] = None
        self._host_header: Optional[str] = None
        self._sni_host: Optional[str] = None

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _base_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Host": self._host_header or "",
        }
        headers.update(_build_auth_headers(self.auth_type, self.auth_header_name, self.secret))
        headers.update(self.correlation_headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def _extensions(self) -> Dict[str, Any]:
        if self._sni_host and self._pinned_url and self._pinned_url.startswith("https://"):
            return {"sni_hostname": self._sni_host}
        return {}

    async def _post_rpc(
        self,
        client: httpx.AsyncClient,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        is_notification: bool = False,
    ) -> Optional[Dict[str, Any]]:
        req_id = None if is_notification else self._next_id()
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params

        assert self._pinned_url is not None
        try:
            async with client.stream(
                "POST",
                self._pinned_url,
                json=payload,
                headers=self._base_headers(),
                extensions=self._extensions(),
            ) as resp:
                # Reject 3xx redirects outright to prevent auth leakage and redirect SSRF
                if 300 <= resp.status_code < 400:
                    loc = resp.headers.get("location", "unknown")
                    raise McpClientError(
                        f"Redirect ({resp.status_code}) rejected for MCP POST (target: {scrub_secret(loc, self.secret)})",
                        code="redirect_rejected",
                        status_code=resp.status_code,
                    )

                if resp.status_code == 401:
                    raise McpClientError(
                        f"Authentication failed (HTTP {resp.status_code})",
                        code="auth_failed",
                        status_code=resp.status_code,
                    )

                if resp.status_code == 403:
                    body, _ = await _read_bounded_bytes(resp, 4096)
                    err_txt = scrub_secret(body.decode("utf-8", errors="replace")[:300], self.secret)
                    raise McpClientError(
                        f"Permission denied (HTTP 403): {err_txt}" if err_txt else "Permission denied (HTTP 403)",
                        code="permission_denied",
                        status_code=resp.status_code,
                    )

                # Capture session id if server provides one; P0-5: fail closed if it changes mid-session
                sid = resp.headers.get("mcp-session-id")
                if sid:
                    if self.session_id and sid != self.session_id:
                        raise McpClientError(
                            "MCP server changed Mcp-Session-Id mid-session",
                            code="session_mismatch",
                            status_code=resp.status_code,
                        )
                    self.session_id = sid

                if is_notification:
                    if resp.status_code >= 400:
                        body, _ = await _read_bounded_bytes(resp, 4096)
                        err_txt = scrub_secret(body.decode("utf-8", errors="replace")[:300], self.secret)
                        raise McpClientError(
                            f"MCP notification '{method}' failed (HTTP {resp.status_code}): {err_txt}",
                            code="protocol_error",
                            status_code=resp.status_code,
                        )
                    return None

                if resp.status_code >= 400:
                    body, _ = await _read_bounded_bytes(resp, 4096)
                    err_txt = scrub_secret(body.decode("utf-8", errors="replace")[:300], self.secret)
                    raise McpClientError(
                        f"MCP server returned HTTP {resp.status_code}: {err_txt}",
                        code="http_error",
                        status_code=resp.status_code,
                    )

                content_type = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" in content_type:
                    assert req_id is not None
                    msg = await _read_sse_jsonrpc(resp, req_id)
                else:
                    raw, exceeded = await _read_bounded_bytes(resp, MAX_RESPONSE_BYTES)
                    if exceeded:
                        raise McpClientError("MCP response exceeded 2 MB limit", code="payload_too_large")
                    try:
                        msg = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise McpClientError("Invalid JSON-RPC response from MCP server", code="protocol_error") from exc

                if not isinstance(msg, dict):
                    raise McpClientError("Unexpected non-object JSON-RPC response", code="protocol_error")
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    if isinstance(err, dict):
                        em = scrub_secret(str(err.get("message") or err), self.secret)
                        raise McpClientError(f"MCP error ({err.get('code')}): {em}", code="jsonrpc_error")
                    raise McpClientError(f"MCP error: {scrub_secret(str(err), self.secret)}", code="jsonrpc_error")
                return msg.get("result") if isinstance(msg.get("result"), dict) else {}

        except McpClientError:
            raise
        except httpx.TimeoutException as exc:
            raise McpClientError("MCP request timed out", code="timeout") from exc
        except httpx.HTTPError as exc:
            raise McpClientError(
                f"Network/TLS error: {scrub_secret(str(exc), self.secret)}",
                code="network_error",
            ) from exc

    async def _teardown_session(self, client: httpx.AsyncClient) -> None:
        if not self.session_id or not self._pinned_url:
            return
        sid = self.session_id
        self.session_id = None
        try:
            headers = self._base_headers()
            headers["Mcp-Session-Id"] = sid
            # P0-7: follow_redirects=False guarantees DELETE never follows 3xx into internal IPs.
            resp = await client.delete(
                self._pinned_url,
                headers=headers,
                extensions=self._extensions(),
                timeout=3.0,
            )
            if 300 <= resp.status_code < 400:
                return
        except Exception:
            pass

    async def _initialize(self, client: httpx.AsyncClient) -> Tuple[str, Dict[str, Any]]:
        result = await self._post_rpc(
            client,
            "initialize",
            {
                "protocolVersion": PREFERRED_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "enterprise-llm-gateway", "version": "1.0.0"},
            },
        )
        assert result is not None
        srv_ver = str(result.get("protocolVersion") or "").strip()
        if not srv_ver or srv_ver not in SUPPORTED_PROTOCOL_VERSIONS:
            # P0-5: Fail closed on missing or unsupported MCP protocol version
            raise McpClientError(
                f"Unsupported MCP protocol version: {srv_ver or 'missing'}",
                code="protocol_error",
            )
        self.protocol_version = srv_ver
        capabilities = result.get("capabilities") if isinstance(result.get("capabilities"), dict) else {}
        # Strict MCP servers require notifications/initialized before subsequent calls
        await self._post_rpc(client, "notifications/initialized", is_notification=True)
        return srv_ver, capabilities

    async def _list_paginated(
        self,
        client: httpx.AsyncClient,
        method: str,
        items_key: str,
    ) -> Tuple[List[Dict[str, Any]], List[str], bool]:
        items: List[Dict[str, Any]] = []
        warnings: List[str] = []
        degraded = False
        seen_cursors: set[str] = set()
        cursor: Optional[str] = None

        for _ in range(MAX_PAGES):
            params = {"cursor": cursor} if cursor else {}
            res = await self._post_rpc(client, method, params)
            batch = (res or {}).get(items_key)
            if isinstance(batch, list):
                for entry in batch:
                    if isinstance(entry, dict):
                        items.append(entry)
                        if len(items) >= MAX_ENTITIES:
                            warnings.append(f"{method} capped at {MAX_ENTITIES} items")
                            return items, warnings, True
            next_cursor = (res or {}).get("nextCursor")
            if not next_cursor or not isinstance(next_cursor, str):
                break
            if next_cursor in seen_cursors:
                warnings.append(f"{method} returned duplicate nextCursor; pagination stopped")
                degraded = True
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            warnings.append(f"{method} reached max {MAX_PAGES} pages cap")
            degraded = True

        return items, warnings, degraded

    def _new_httpx_client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(
            connect=CONNECT_TIMEOUT_S,
            read=self.read_timeout_s,
            write=self.read_timeout_s,
            pool=CONNECT_TIMEOUT_S,
        )
        # P0-7: Backend MCP HTTP clients never follow 3xx redirects on any method (GET/POST/DELETE).
        # Browser-followed redirects are strictly limited to front-channel OAuth consent URLs.
        return httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    async def _run_init_stages(
        self,
        client: httpx.AsyncClient,
        stages: List[Dict[str, Any]],
    ) -> Tuple[str, Dict[str, Any]]:
        """Execute handshake, auth check, and notifications/initialized with per-stage timing."""
        t_hs = time.monotonic()
        try:
            result = await self._post_rpc(
                client,
                "initialize",
                {
                    "protocolVersion": PREFERRED_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "enterprise-llm-gateway", "version": "1.0.0"},
                },
            )
        except McpClientError as exc:
            ms = int((time.monotonic() - t_hs) * 1000)
            msg = scrub_secret(str(exc), self.secret)
            if exc.code == "auth_failed":
                stages.append({"stage": "authentication", "label": "Authentication", "status": "failed", "latency_ms": ms, "detail": msg})
                stages.append({"stage": "handshake", "label": "MCP Handshake (initialize)", "status": "skipped", "latency_ms": 0, "detail": "Blocked by authentication failure"})
            else:
                stages.append({"stage": "handshake", "label": "MCP Handshake (initialize)", "status": "failed", "latency_ms": ms, "detail": msg})
            stages.append({"stage": "initialized", "label": "Session Ready (initialized)", "status": "skipped", "latency_ms": 0, "detail": "Not reached"})
            exc.stages = list(stages)
            raise

        hs_ms = int((time.monotonic() - t_hs) * 1000)
        assert result is not None
        srv_ver = str(result.get("protocolVersion") or "").strip()
        if not srv_ver or srv_ver not in SUPPORTED_PROTOCOL_VERSIONS:
            msg = f"Unsupported MCP protocol version: {srv_ver or 'missing'}"
            stages.append({"stage": "handshake", "label": "MCP Handshake (initialize)", "status": "failed", "latency_ms": hs_ms, "detail": msg})
            raise McpClientError(msg, code="protocol_error", stages=list(stages))

        self.protocol_version = srv_ver
        capabilities = result.get("capabilities") if isinstance(result.get("capabilities"), dict) else {}
        auth_detail = "No auth configured" if self.auth_type == "none" else f"Accepted ({self.auth_type})"
        stages.append({"stage": "authentication", "label": "Authentication", "status": "passed", "latency_ms": 0, "detail": auth_detail})
        stages.append({"stage": "handshake", "label": "MCP Handshake (initialize)", "status": "passed", "latency_ms": hs_ms, "detail": f"Protocol {srv_ver}"})

        t_init = time.monotonic()
        try:
            await self._post_rpc(client, "notifications/initialized", is_notification=True)
        except McpClientError as exc:
            ms = int((time.monotonic() - t_init) * 1000)
            stages.append({"stage": "initialized", "label": "Session Ready (initialized)", "status": "failed", "latency_ms": ms, "detail": scrub_secret(str(exc), self.secret)})
            exc.stages = list(stages)
            raise
        stages.append({"stage": "initialized", "label": "Session Ready (initialized)", "status": "passed", "latency_ms": int((time.monotonic() - t_init) * 1000), "detail": "Session ready" + (" (Mcp-Session-Id received)" if self.session_id else "")})
        return srv_ver, capabilities

    async def test_connection(self) -> McpDiscoveryResult:
        t0 = time.monotonic()
        stages: List[Dict[str, Any]] = []
        t_val = time.monotonic()
        try:
            self._pinned_url, self._host_header, _, self._sni_host = await _resolve_and_pin_url(
                self.endpoint_url, self.allowed_hosts
            )
            stages.append({"stage": "validation", "label": "Target & SSRF Validation", "status": "passed", "latency_ms": int((time.monotonic() - t_val) * 1000), "detail": f"Allowed host: {self._sni_host}"})
        except McpClientError as exc:
            stages.append({"stage": "validation", "label": "Target & SSRF Validation", "status": "failed", "latency_ms": int((time.monotonic() - t_val) * 1000), "detail": scrub_secret(str(exc), self.secret)})
            exc.stages = list(stages)
            raise

        async with self._new_httpx_client() as client:
            try:
                ver, caps = await self._run_init_stages(client, stages)
                cap_names = ", ".join(sorted(caps.keys())) if caps else "none advertised"
                stages.append({"stage": "capabilities", "label": "Capabilities Check", "status": "passed", "latency_ms": 0, "detail": cap_names})
                return McpDiscoveryResult(
                    protocol_version=ver,
                    capabilities=caps,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stages=stages,
                )
            finally:
                await self._teardown_session(client)

    async def discover(self) -> McpDiscoveryResult:
        t0 = time.monotonic()
        stages: List[Dict[str, Any]] = []
        t_val = time.monotonic()
        try:
            self._pinned_url, self._host_header, _, self._sni_host = await _resolve_and_pin_url(
                self.endpoint_url, self.allowed_hosts
            )
            stages.append({"stage": "validation", "label": "Target & SSRF Validation", "status": "passed", "latency_ms": int((time.monotonic() - t_val) * 1000), "detail": f"Allowed host: {self._sni_host}"})
        except McpClientError as exc:
            stages.append({"stage": "validation", "label": "Target & SSRF Validation", "status": "failed", "latency_ms": int((time.monotonic() - t_val) * 1000), "detail": scrub_secret(str(exc), self.secret)})
            exc.stages = list(stages)
            raise

        warnings: List[str] = []
        degraded = False
        truncated = False
        tools: List[Dict[str, Any]] = []
        resources: List[Dict[str, Any]] = []

        async with self._new_httpx_client() as client:
            try:
                ver, caps = await self._run_init_stages(client, stages)

                # Capability-gated tools/list
                if "tools" in caps or not caps:
                    t_tools = time.monotonic()
                    try:
                        tools, w_t, deg_t = await self._list_paginated(client, "tools/list", "tools")
                        warnings.extend(w_t)
                        degraded = degraded or deg_t
                        if any(("capped at" in w or "max " in w) for w in w_t):
                            truncated = True
                        stages.append({
                            "stage": "tools_list",
                            "label": "Fetching Tools (tools/list)",
                            "status": "warning" if deg_t else "passed",
                            "latency_ms": int((time.monotonic() - t_tools) * 1000),
                            "detail": f"{len(tools)} tools discovered" + (f" ({'; '.join(w_t)})" if w_t else ""),
                        })
                    except McpClientError as exc:
                        stages.append({
                            "stage": "tools_list",
                            "label": "Fetching Tools (tools/list)",
                            "status": "failed",
                            "latency_ms": int((time.monotonic() - t_tools) * 1000),
                            "detail": scrub_secret(str(exc), self.secret),
                        })
                        exc.stages = list(stages)
                        raise
                else:
                    stages.append({"stage": "tools_list", "label": "Fetching Tools (tools/list)", "status": "skipped", "latency_ms": 0, "detail": "Not advertised by server"})

                # Capability-gated resources/list: only mark degraded if advertised and failed
                if "resources" in caps:
                    t_res = time.monotonic()
                    try:
                        resources, w_r, deg_r = await self._list_paginated(client, "resources/list", "resources")
                        warnings.extend(w_r)
                        degraded = degraded or deg_r
                        if any(("capped at" in w or "max " in w) for w in w_r):
                            truncated = True
                        stages.append({
                            "stage": "resources_list",
                            "label": "Fetching Resources (resources/list)",
                            "status": "warning" if deg_r else "passed",
                            "latency_ms": int((time.monotonic() - t_res) * 1000),
                            "detail": f"{len(resources)} resources discovered" + (f" ({'; '.join(w_r)})" if w_r else ""),
                        })
                    except McpClientError as exc:
                        msg = scrub_secret(str(exc), self.secret)
                        warnings.append(f"resources/list failed: {msg}")
                        degraded = True
                        stages.append({
                            "stage": "resources_list",
                            "label": "Fetching Resources (resources/list)",
                            "status": "failed",
                            "latency_ms": int((time.monotonic() - t_res) * 1000),
                            "detail": msg,
                        })
                else:
                    stages.append({"stage": "resources_list", "label": "Fetching Resources (resources/list)", "status": "skipped", "latency_ms": 0, "detail": "Not advertised by server"})

                return McpDiscoveryResult(
                    protocol_version=ver,
                    capabilities=caps,
                    tools=tools,
                    resources=resources,
                    warnings=warnings,
                    degraded=degraded,
                    truncated=truncated,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    stages=stages,
                )
            finally:
                await self._teardown_session(client)

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> McpToolCallResult:
        t0 = time.monotonic()
        serialized_args = json.dumps(arguments or {}, separators=(",", ":"))
        if len(serialized_args.encode("utf-8")) > MAX_ARGS_BYTES:
            raise McpClientError("Tool arguments exceed 64 KB limit", code="args_too_large")

        self._pinned_url, self._host_header, _, self._sni_host = await _resolve_and_pin_url(
            self.endpoint_url, self.allowed_hosts
        )
        async with self._new_httpx_client() as client:
            try:
                await self._initialize(client)
                result = await self._post_rpc(
                    client,
                    "tools/call",
                    {"name": tool_name, "arguments": arguments or {}},
                )
                raw_content = (result or {}).get("content")
                if not isinstance(raw_content, list):
                    raw_content = [{"type": "text", "text": json.dumps(result or {})}]
                content = _scrub_obj(raw_content, self.secret)
                is_error = bool((result or {}).get("isError", False))
                return McpToolCallResult(
                    content=content,
                    is_error=is_error,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
            except asyncio.CancelledError:
                # P1-11: Propagate client cancellation immediately after best-effort teardown.
                await self._teardown_session(client)
                raise
            except McpClientError as exc:
                return McpToolCallResult(
                    content=[],
                    is_error=True,
                    protocol_error=scrub_secret(str(exc), self.secret),
                    error_code=exc.code,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
            finally:
                await self._teardown_session(client)
