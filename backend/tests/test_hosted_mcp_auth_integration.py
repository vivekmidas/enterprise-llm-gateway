"""
Comprehensive HTTP integration tests for Gateway-Hosted MCP Servers (`POST /api/mcp/{tenant_slug}/{server_slug}`).

Covers:
1. Showstopper regression: `bearer` and `api_key_header` auth call `get_current_user(credentials=None)`
   cleanly (no `AttributeError: 'Depends' object has no attribute 'credentials'`).
2. `tools/list` authenticated vs unauthenticated (`require_auth_for_list=true/false`), exact match
   against enabled bindings, exclusion of disabled bindings/tools/servers.
3. All 4 `auth_type` values (`none`, `bearer`, `api_key_header`, `oauth2`) across 3 topic-based
   hosted MCP servers (`inventory-ops`, `support-ticketing`, `events-hub`).
4. Scope enforcement (exact subset check, no wildcard expansion, JSON-RPC `-32003 insufficient_scope`).
5. Ephemeral in-process `127.0.0.1` mock OAuth 2.0 / OIDC server (real RSA-2048 JWKS + RFC 7662
   introspection) verifying valid JWT, missing scope, wildcard scope, expired JWT, wrong aud/iss,
   `alg: none` rejection, `gw_live_` API key rejection on `oauth2`, and fail-closed unconfigured OAuth.
6. Cross-tenant isolation (wrong tenant slug, cross-tenant caller, dual-auth tenant mismatch,
   cross-tenant tool binding / oauth_app_id IDOR).
7. Same underlying `tenant_tool` bound to two hosted servers with different overrides & scopes.
"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict

import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.auth import dependencies as auth_deps
from app.api.studio import hosted_mcp_service, mcp_oauth_service, resources_service
from app.api.studio.mcp_server_schemas import McpServerToolBindingCreateRequest
from app.core.database import Base, get_db
from app.core.security.api_keys import generate_api_key
from app.core.security.jwt import create_access_token
from app.core.types.users import User
from app.main import app
from app.models.db_models import (
    APIKeyDB,
    CustomerDB,
    McpOAuthAppDB,
    McpServerDB,
    McpServerToolBindingDB,
    RoleDB,
    RolePermissionDB,
    TenantNodeConfigDB,
    TenantToolDB,
    UserDB,
)


def _b64url_uint(n: int) -> str:
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


class MockOAuthServer:
    """Real ephemeral 127.0.0.1 OAuth 2.0 / OIDC server for JWKS & introspection tests."""

    def __init__(self) -> None:
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_numbers = self.private_key.public_key().public_numbers()
        self.kid = "test-rsa-key-1"
        self.tokens: Dict[str, Dict[str, Any]] = {}

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/.well-known/openid-configuration":
                    self._send_json(
                        200,
                        {
                            "issuer": outer.issuer,
                            "jwks_uri": outer.jwks_url,
                            "introspection_endpoint": outer.introspection_url,
                            "token_endpoint": outer.token_url,
                            "scopes_supported": ["openid", "tickets/read", "tickets/write", "events/read"],
                        },
                    )
                    return
                if self.path == "/jwks.json":
                    self._send_json(
                        200,
                        {
                            "keys": [
                                {
                                    "kty": "RSA",
                                    "use": "sig",
                                    "alg": "RS256",
                                    "kid": outer.kid,
                                    "n": _b64url_uint(outer.public_numbers.n),
                                    "e": _b64url_uint(outer.public_numbers.e),
                                }
                            ]
                        },
                    )
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                form = urllib.parse.parse_qs(raw)
                if self.path == "/oauth/introspect":
                    tok = (form.get("token") or [""])[0]
                    info = outer.tokens.get(tok)
                    if info is None:
                        self._send_json(200, {"active": False})
                    else:
                        self._send_json(200, info)
                    return
                self._send_json(404, {"error": "not_found"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.issuer = self.base_url
        self.jwks_url = f"{self.base_url}/jwks.json"
        self.introspection_url = f"{self.base_url}/oauth/introspect"
        self.token_url = f"{self.base_url}/oauth/token"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def mint_jwt(
        self,
        *,
        scope: str = "",
        aud: str = "hosted-mcp-api",
        iss: str | None = None,
        expires_in: int = 300,
    ) -> str:
        now = int(time.time())
        claims = {
            "sub": "oauth-client-1",
            "iss": iss if iss is not None else self.issuer,
            "aud": aud,
            "iat": now,
            "exp": now + expires_in,
            "scope": scope,
        }
        return jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": self.kid})

    def register_opaque_token(self, token: str, *, active: bool = True, scope: str = "") -> None:
        self.tokens[token] = {"active": active, "scope": scope, "sub": "opaque-client"}

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(scope="module")
def mock_oauth() -> MockOAuthServer:
    srv = MockOAuthServer()
    yield srv
    srv.close()


def _rpc(method: str, params: Dict[str, Any] | None = None, req_id: int = 1) -> Dict[str, Any]:
    body: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


@pytest_asyncio.fixture
async def hosted_env(monkeypatch, mock_oauth: MockOAuthServer):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db():
        async with SessionLocal() as session:
            yield session

    async def _noop_revoked(_jti):
        return False

    executed_calls: list[dict[str, Any]] = []

    async def _fake_execute_mcp_v2_tool(db, current_user, tool_slug, arguments, **kwargs):
        executed_calls.append(
            {
                "tool_slug": tool_slug,
                "arguments": arguments,
                "customer_id": current_user.customer_id,
                "user_id": current_user.id,
            }
        )
        return SimpleNamespace(
            status="completed",
            output={"ok": True, "tool": tool_slug, "echo": arguments},
            error=None,
        )

    monkeypatch.setattr(auth_deps, "is_token_revoked", _noop_revoked, raising=False)
    monkeypatch.setattr(resources_service, "execute_mcp_v2_tool", _fake_execute_mcp_v2_tool)
    app.dependency_overrides[get_db] = _override_get_db

    raw_key_scoped, prefix_scoped, hash_scoped = generate_api_key()
    raw_key_limited, prefix_limited, hash_limited = generate_api_key()

    async with SessionLocal() as db:
        db.add_all(
            [
                CustomerDB(id="cust-a", name="Acme Corp", domain="acme", status="active"),
                CustomerDB(id="cust-b", name="Globex Corp", domain="globex", status="active"),
                RoleDB(id="role-tkt-full", customer_id="cust-a", role_name="Ticket Full", role_type="custom"),
                RoleDB(id="role-tkt-read", customer_id="cust-a", role_name="Ticket Read", role_type="custom"),
                RoleDB(id="role-evt-pub", customer_id="cust-a", role_name="Events Pub", role_type="custom"),
                RoleDB(id="role-evt-read", customer_id="cust-a", role_name="Events Read", role_type="custom"),
                RoleDB(id="role-b-admin", customer_id="cust-b", role_name="Globex Admin", role_type="tenant_admin"),
            ]
        )
        db.add_all(
            [
                RolePermissionDB(role_id="role-tkt-full", permission_id="tickets/read"),
                RolePermissionDB(role_id="role-tkt-full", permission_id="tickets/write"),
                RolePermissionDB(role_id="role-tkt-read", permission_id="tickets/read"),
                RolePermissionDB(role_id="role-evt-pub", permission_id="events/read"),
                RolePermissionDB(role_id="role-evt-pub", permission_id="events/publish"),
                RolePermissionDB(role_id="role-evt-read", permission_id="events/read"),
            ]
        )
        db.add_all(
            [
                UserDB(
                    id="u-a-full",
                    name="Alice Full",
                    email_id="alice@acme.test",
                    password="x",
                    role="custom",
                    role_id="role-tkt-full",
                    customer_id="cust-a",
                    status="active",
                ),
                UserDB(
                    id="u-a-read",
                    name="Bob Read",
                    email_id="bob@acme.test",
                    password="x",
                    role="custom",
                    role_id="role-tkt-read",
                    customer_id="cust-a",
                    status="active",
                ),
                UserDB(
                    id="u-b-admin",
                    name="Eve Globex",
                    email_id="eve@globex.test",
                    password="x",
                    role="tenant_admin",
                    role_id="role-b-admin",
                    customer_id="cust-b",
                    status="active",
                ),
                APIKeyDB(
                    id="key-evt-pub",
                    customer_id="cust-a",
                    role_id="role-evt-pub",
                    name="Events Publisher Key",
                    key_prefix=prefix_scoped,
                    key_hash=hash_scoped,
                    is_active=True,
                ),
                APIKeyDB(
                    id="key-evt-read",
                    customer_id="cust-a",
                    role_id="role-evt-read",
                    name="Events Reader Key",
                    key_prefix=prefix_limited,
                    key_hash=hash_limited,
                    is_active=True,
                ),
                TenantNodeConfigDB(
                    id="res-a",
                    customer_id="cust-a",
                    base_node_name="http_request",
                    slug="ops-api",
                    name="Ops API",
                ),
                TenantNodeConfigDB(
                    id="res-b",
                    customer_id="cust-b",
                    base_node_name="http_request",
                    slug="globex-api",
                    name="Globex API",
                ),
                # Topic tools for Tenant A
                TenantToolDB(
                    id="tool-stock-read",
                    customer_id="cust-a",
                    parent_resource_id="res-a",
                    slug="get_stock",
                    name="Get Stock",
                    description="Public inventory stock lookup",
                    is_enabled=True,
                ),
                TenantToolDB(
                    id="tool-stock-write",
                    customer_id="cust-a",
                    parent_resource_id="res-a",
                    slug="reserve_stock",
                    name="Reserve Stock",
                    description="Reserve inventory quantity",
                    is_enabled=True,
                ),
                TenantToolDB(
                    id="tool-ticket",
                    customer_id="cust-a",
                    parent_resource_id="res-a",
                    slug="manage_ticket",
                    name="Manage Ticket",
                    description="Read or create support tickets",
                    is_enabled=True,
                ),
                TenantToolDB(
                    id="tool-event-list",
                    customer_id="cust-a",
                    parent_resource_id="res-a",
                    slug="list_events",
                    name="List Events",
                    description="List platform events",
                    is_enabled=True,
                ),
                TenantToolDB(
                    id="tool-event-pub",
                    customer_id="cust-a",
                    parent_resource_id="res-a",
                    slug="publish_event",
                    name="Publish Event",
                    description="Publish domain event",
                    is_enabled=True,
                ),
                TenantToolDB(
                    id="tool-disabled",
                    customer_id="cust-a",
                    parent_resource_id="res-a",
                    slug="disabled_tool",
                    name="Disabled Tool",
                    description="Disabled underlying tool",
                    is_enabled=False,
                ),
                TenantToolDB(
                    id="tool-b-secret",
                    customer_id="cust-b",
                    parent_resource_id="res-b",
                    slug="globex_secret",
                    name="Globex Secret",
                    description="Belongs to Tenant B",
                    is_enabled=True,
                ),
                # OAuth apps for Tenant A
                McpOAuthAppDB(
                    id="oauth-jwks",
                    customer_id="cust-a",
                    name="Mock JWKS App",
                    provider_preset="custom",
                    auth_url=f"{mock_oauth.base_url}/authorize",
                    token_url=mock_oauth.token_url,
                    issuer=mock_oauth.issuer,
                    audience="hosted-mcp-api",
                    jwks_url=mock_oauth.jwks_url,
                    client_id_encrypted="enc-cid-1",
                    client_id_fingerprint="fp-1",
                ),
                McpOAuthAppDB(
                    id="oauth-introspect",
                    customer_id="cust-a",
                    name="Mock Introspect App",
                    provider_preset="custom",
                    auth_url=f"{mock_oauth.base_url}/authorize",
                    token_url=mock_oauth.token_url,
                    introspection_url=mock_oauth.introspection_url,
                    client_id_encrypted="enc-cid-2",
                    client_id_fingerprint="fp-2",
                ),
                McpOAuthAppDB(
                    id="oauth-unconfigured",
                    customer_id="cust-a",
                    name="Unconfigured App",
                    provider_preset="custom",
                    auth_url=f"{mock_oauth.base_url}/authorize",
                    token_url=mock_oauth.token_url,
                    client_id_encrypted="enc-cid-3",
                    client_id_fingerprint="fp-3",
                ),
                # 4 auth types across topic-based hosted MCP servers
                McpServerDB(
                    id="srv-inv-none",
                    scope="tenant",
                    server_kind="hosted",
                    customer_id="cust-a",
                    slug="inventory-ops",
                    name="Inventory Ops MCP",
                    endpoint_url="/api/mcp/acme/inventory-ops",
                    auth_type="none",
                    require_auth_for_list=False,
                    is_enabled=True,
                ),
                McpServerDB(
                    id="srv-tkt-bearer",
                    scope="tenant",
                    server_kind="hosted",
                    customer_id="cust-a",
                    slug="support-ticketing",
                    name="Support Ticketing MCP",
                    endpoint_url="/api/mcp/acme/support-ticketing",
                    auth_type="bearer",
                    require_auth_for_list=True,
                    is_enabled=True,
                ),
                McpServerDB(
                    id="srv-evt-apikey",
                    scope="tenant",
                    server_kind="hosted",
                    customer_id="cust-a",
                    slug="events-hub",
                    name="Events Hub MCP",
                    endpoint_url="/api/mcp/acme/events-hub",
                    auth_type="api_key_header",
                    require_auth_for_list=True,
                    is_enabled=True,
                ),
                McpServerDB(
                    id="srv-oauth-jwks",
                    scope="tenant",
                    server_kind="hosted",
                    customer_id="cust-a",
                    slug="oauth-ticketing",
                    name="OAuth Ticketing MCP",
                    endpoint_url="/api/mcp/acme/oauth-ticketing",
                    auth_type="oauth2",
                    oauth_app_id="oauth-jwks",
                    require_auth_for_list=True,
                    is_enabled=True,
                ),
                McpServerDB(
                    id="srv-oauth-introspect",
                    scope="tenant",
                    server_kind="hosted",
                    customer_id="cust-a",
                    slug="oauth-events",
                    name="OAuth Events MCP",
                    endpoint_url="/api/mcp/acme/oauth-events",
                    auth_type="oauth2",
                    oauth_app_id="oauth-introspect",
                    require_auth_for_list=True,
                    is_enabled=True,
                ),
                McpServerDB(
                    id="srv-oauth-unconf",
                    scope="tenant",
                    server_kind="hosted",
                    customer_id="cust-a",
                    slug="oauth-unconf",
                    name="OAuth Unconfigured MCP",
                    endpoint_url="/api/mcp/acme/oauth-unconf",
                    auth_type="oauth2",
                    oauth_app_id="oauth-unconfigured",
                    require_auth_for_list=True,
                    is_enabled=True,
                ),
                McpServerDB(
                    id="srv-disabled",
                    scope="tenant",
                    server_kind="hosted",
                    customer_id="cust-a",
                    slug="disabled-srv",
                    name="Disabled MCP",
                    endpoint_url="/api/mcp/acme/disabled-srv",
                    auth_type="none",
                    require_auth_for_list=False,
                    is_enabled=False,
                ),
                # Bindings
                McpServerToolBindingDB(
                    id="b-inv-read",
                    server_id="srv-inv-none",
                    target_type="TIER2_TOOL",
                    target_id="tool-stock-read",
                    required_scopes=[],
                    is_enabled=True,
                ),
                McpServerToolBindingDB(
                    id="b-inv-write",
                    server_id="srv-inv-none",
                    target_type="TIER2_TOOL",
                    target_id="tool-stock-write",
                    required_scopes=["inventory/write"],
                    is_enabled=True,
                ),
                McpServerToolBindingDB(
                    id="b-tkt-read",
                    server_id="srv-tkt-bearer",
                    target_type="TIER2_TOOL",
                    target_id="tool-ticket",
                    tool_name_override="read_ticket",
                    required_scopes=["tickets/read"],
                    is_enabled=True,
                ),
                McpServerToolBindingDB(
                    id="b-tkt-disabled-binding",
                    server_id="srv-tkt-bearer",
                    target_type="TIER2_TOOL",
                    target_id="tool-stock-read",
                    tool_name_override="hidden_stock",
                    required_scopes=[],
                    is_enabled=False,
                ),
                McpServerToolBindingDB(
                    id="b-tkt-disabled-tool",
                    server_id="srv-tkt-bearer",
                    target_type="TIER2_TOOL",
                    target_id="tool-disabled",
                    required_scopes=[],
                    is_enabled=True,
                ),
                McpServerToolBindingDB(
                    id="b-evt-list",
                    server_id="srv-evt-apikey",
                    target_type="TIER2_TOOL",
                    target_id="tool-event-list",
                    required_scopes=["events/read"],
                    is_enabled=True,
                ),
                McpServerToolBindingDB(
                    id="b-evt-pub",
                    server_id="srv-evt-apikey",
                    target_type="TIER2_TOOL",
                    target_id="tool-event-pub",
                    required_scopes=["events/publish"],
                    is_enabled=True,
                ),
                # Same tool bound to OAuth server with DIFFERENT override + scope
                McpServerToolBindingDB(
                    id="b-oauth-tkt-write",
                    server_id="srv-oauth-jwks",
                    target_type="TIER2_TOOL",
                    target_id="tool-ticket",
                    tool_name_override="create_ticket",
                    required_scopes=["tickets/write"],
                    is_enabled=True,
                ),
                McpServerToolBindingDB(
                    id="b-oauth-evt-read",
                    server_id="srv-oauth-introspect",
                    target_type="TIER2_TOOL",
                    target_id="tool-event-list",
                    required_scopes=["events/read"],
                    is_enabled=True,
                ),
                McpServerToolBindingDB(
                    id="b-oauth-unconf",
                    server_id="srv-oauth-unconf",
                    target_type="TIER2_TOOL",
                    target_id="tool-stock-read",
                    required_scopes=[],
                    is_enabled=True,
                ),
            ]
        )
        await db.commit()

    def _jwt(uid: str, role: str, cid: str) -> str:
        return create_access_token({"sub": uid, "role_type": role, "customer_id": cid})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield {
            "client": client,
            "session": SessionLocal,
            "executed_calls": executed_calls,
            "jwt_a_full": _jwt("u-a-full", "custom", "cust-a"),
            "jwt_a_read": _jwt("u-a-read", "custom", "cust-a"),
            "jwt_b_admin": _jwt("u-b-admin", "tenant_admin", "cust-b"),
            "key_evt_pub": raw_key_scoped,
            "key_evt_read": raw_key_limited,
        }

    # Prevent cross-test pollution of module-level OAuth state / locks
    mcp_oauth_service._LOCAL_STATE_STORE.clear()
    mcp_oauth_service._REFRESH_LOCKS.clear()
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_tools_list_auth_vs_unauth_and_exact_match(hosted_env):
    client: AsyncClient = hosted_env["client"]

    # 1. auth_type=none + require_auth_for_list=false -> 200 unauthenticated, exact bound tools
    r_pub = await client.post("/api/mcp/acme/inventory-ops", json=_rpc("tools/list"))
    assert r_pub.status_code == 200
    tools = r_pub.json()["result"]["tools"]
    assert {t["name"]: t["_meta"]["required_scopes"] for t in tools} == {
        "get_stock": [],
        "reserve_stock": ["inventory/write"],
    }

    # 2. require_auth_for_list=true -> unauthenticated denied 401
    r_unauth = await client.post("/api/mcp/acme/support-ticketing", json=_rpc("tools/list"))
    assert r_unauth.status_code == 401

    # 3. Authenticated bearer -> 200, disabled binding & disabled tool excluded
    r_auth = await client.post(
        "/api/mcp/acme/support-ticketing",
        headers={"Authorization": f"Bearer {hosted_env['jwt_a_read']}"},
        json=_rpc("tools/list"),
    )
    assert r_auth.status_code == 200
    tkt_tools = r_auth.json()["result"]["tools"]
    assert [t["name"] for t in tkt_tools] == ["read_ticket"]
    assert tkt_tools[0]["_meta"]["required_scopes"] == ["tickets/read"]

    # 4. Disabled server returns 404
    r_dis = await client.post("/api/mcp/acme/disabled-srv", json=_rpc("tools/list"))
    assert r_dis.status_code == 404


@pytest.mark.asyncio
async def test_tenant_public_tools_list_endpoint(hosted_env):
    client: AsyncClient = hosted_env["client"]

    # 1. Unauthenticated POST returns JSON-RPC with tools only from public, enabled hosted servers
    r = await client.post("/api/mcp/acme/tools/list", json=_rpc("tools/list"))
    assert r.status_code == 200
    body = r.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 1
    tools = body["result"]["tools"]
    assert {t["name"]: (t["_meta"]["server_slug"], t["_meta"]["required_scopes"]) for t in tools} == {
        "get_stock": ("inventory-ops", []),
        "reserve_stock": ("inventory-ops", ["inventory/write"]),
    }

    # 2. Empty body is accepted and returns JSON-RPC with id=None
    r_empty = await client.post("/api/mcp/acme/tools/list")
    assert r_empty.status_code == 200
    assert r_empty.json()["id"] is None
    assert len(r_empty.json()["result"]["tools"]) == 2

    # 3. Malformed JSON returns -32700 Parse error
    r_bad = await client.post(
        "/api/mcp/acme/tools/list",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
    )
    assert r_bad.status_code == 400
    assert r_bad.json()["error"]["code"] == -32700

    # 4. Non-POST is not bypassed by auth middleware
    r_get = await client.get("/api/mcp/acme/tools/list")
    assert r_get.status_code == 401

    # 5. Unknown tenant returns 404
    r_missing = await client.post("/api/mcp/no-such-tenant/tools/list", json=_rpc("tools/list"))
    assert r_missing.status_code == 404


@pytest.mark.asyncio
async def test_auth_type_none_public_vs_scoped_tool(hosted_env):
    client: AsyncClient = hosted_env["client"]

    # No required scope -> succeeds
    r_ok = await client.post(
        "/api/mcp/acme/inventory-ops",
        json=_rpc("tools/call", {"name": "get_stock", "arguments": {"sku": "SKU-1"}}),
    )
    assert r_ok.status_code == 200
    assert hosted_env["executed_calls"][-1]["tool_slug"] == "get_stock"

    # Non-empty required scope -> always denied 403 insufficient_scope
    r_denied = await client.post(
        "/api/mcp/acme/inventory-ops",
        json=_rpc("tools/call", {"name": "reserve_stock", "arguments": {"sku": "SKU-1"}}),
    )
    assert r_denied.status_code == 403
    err = r_denied.json()["error"]
    assert err["code"] == -32003
    assert err["data"]["error"] == "insufficient_scope"
    assert err["data"]["missing_scopes"] == ["inventory/write"]


@pytest.mark.asyncio
async def test_auth_type_bearer_regression_and_scope_checks(hosted_env):
    client: AsyncClient = hosted_env["client"]

    # Regression for router.py:346 AttributeError: valid bearer JWT succeeds
    r_ok = await client.post(
        "/api/mcp/acme/support-ticketing",
        headers={"Authorization": f"Bearer {hosted_env['jwt_a_read']}"},
        json=_rpc("tools/call", {"name": "read_ticket", "arguments": {"id": "TKT-1"}}),
    )
    assert r_ok.status_code == 200
    assert hosted_env["executed_calls"][-1]["tool_slug"] == "manage_ticket"

    # Missing Authorization header -> 401 JSON-RPC -32001
    r_missing = await client.post(
        "/api/mcp/acme/support-ticketing",
        json=_rpc("tools/call", {"name": "read_ticket", "arguments": {}}),
    )
    assert r_missing.status_code == 401
    assert r_missing.json()["error"]["code"] == -32001

    # Cross-tenant bearer token -> 403
    r_cross = await client.post(
        "/api/mcp/acme/support-ticketing",
        headers={"Authorization": f"Bearer {hosted_env['jwt_b_admin']}"},
        json=_rpc("tools/call", {"name": "read_ticket", "arguments": {}}),
    )
    assert r_cross.status_code == 403


@pytest.mark.asyncio
async def test_auth_type_api_key_header_regression_and_scope_checks(hosted_env):
    client: AsyncClient = hosted_env["client"]

    # Regression for router.py:346 AttributeError: valid X-API-Key with events/publish succeeds
    r_ok = await client.post(
        "/api/mcp/acme/events-hub",
        headers={"X-API-Key": hosted_env["key_evt_pub"]},
        json=_rpc("tools/call", {"name": "publish_event", "arguments": {"topic": "order.created"}}),
    )
    assert r_ok.status_code == 200
    assert hosted_env["executed_calls"][-1]["tool_slug"] == "publish_event"

    # Valid X-API-Key with only events/read -> 403 insufficient_scope on publish_event
    r_scope = await client.post(
        "/api/mcp/acme/events-hub",
        headers={"X-API-Key": hosted_env["key_evt_read"]},
        json=_rpc("tools/call", {"name": "publish_event", "arguments": {}}),
    )
    assert r_scope.status_code == 403
    assert r_scope.json()["error"]["data"]["missing_scopes"] == ["events/publish"]

    # Invalid API key -> 401
    r_bad = await client.post(
        "/api/mcp/acme/events-hub",
        headers={"X-API-Key": "gw_live_invalid_key_12345"},
        json=_rpc("tools/call", {"name": "list_events", "arguments": {}}),
    )
    assert r_bad.status_code == 401

    # Dual-auth tenant mismatch (Tenant A key + Tenant B JWT) -> 403
    r_dual = await client.post(
        "/api/mcp/acme/events-hub",
        headers={
            "X-API-Key": hosted_env["key_evt_pub"],
            "Authorization": f"Bearer {hosted_env['jwt_b_admin']}",
        },
        json=_rpc("tools/call", {"name": "list_events", "arguments": {}}),
    )
    assert r_dual.status_code == 403


@pytest.mark.asyncio
async def test_auth_type_oauth2_jwks_and_introspection_with_mock_server(
    hosted_env,
    mock_oauth: MockOAuthServer,
):
    client: AsyncClient = hosted_env["client"]

    # 1. JWKS mode: valid signed JWT with exact scope -> 200
    tok_write = mock_oauth.mint_jwt(scope="openid tickets/write")
    r_ok = await client.post(
        "/api/mcp/acme/oauth-ticketing",
        headers={"Authorization": f"Bearer {tok_write}"},
        json=_rpc("tools/call", {"name": "create_ticket", "arguments": {"subject": "Help"}}),
    )
    assert r_ok.status_code == 200
    assert hosted_env["executed_calls"][-1]["tool_slug"] == "manage_ticket"

    # 2. Wildcard scope must NOT satisfy tickets/write
    tok_wild = mock_oauth.mint_jwt(scope="tickets/*")
    r_wild = await client.post(
        "/api/mcp/acme/oauth-ticketing",
        headers={"Authorization": f"Bearer {tok_wild}"},
        json=_rpc("tools/call", {"name": "create_ticket", "arguments": {}}),
    )
    assert r_wild.status_code == 403
    assert r_wild.json()["error"]["data"]["missing_scopes"] == ["tickets/write"]

    # 3. Expired JWT -> 401
    tok_exp = mock_oauth.mint_jwt(scope="tickets/write", expires_in=-60)
    r_exp = await client.post(
        "/api/mcp/acme/oauth-ticketing",
        headers={"Authorization": f"Bearer {tok_exp}"},
        json=_rpc("tools/call", {"name": "create_ticket", "arguments": {}}),
    )
    assert r_exp.status_code == 401

    # 4. Wrong audience / wrong issuer -> 401
    tok_aud = mock_oauth.mint_jwt(scope="tickets/write", aud="other-api")
    r_aud = await client.post(
        "/api/mcp/acme/oauth-ticketing",
        headers={"Authorization": f"Bearer {tok_aud}"},
        json=_rpc("tools/call", {"name": "create_ticket", "arguments": {}}),
    )
    assert r_aud.status_code == 401

    tok_iss = mock_oauth.mint_jwt(scope="tickets/write", iss="https://evil.example.com")
    r_iss = await client.post(
        "/api/mcp/acme/oauth-ticketing",
        headers={"Authorization": f"Bearer {tok_iss}"},
        json=_rpc("tools/call", {"name": "create_ticket", "arguments": {}}),
    )
    assert r_iss.status_code == 401

    # 5. alg: none token -> 401
    tok_none = jwt.encode({"sub": "x", "scope": "tickets/write"}, "", algorithm="none")
    r_none = await client.post(
        "/api/mcp/acme/oauth-ticketing",
        headers={"Authorization": f"Bearer {tok_none}"},
        json=_rpc("tools/call", {"name": "create_ticket", "arguments": {}}),
    )
    assert r_none.status_code == 401

    # 6. Gateway gw_live_ API key rejected on oauth2 server -> 401
    r_gwkey = await client.post(
        "/api/mcp/acme/oauth-ticketing",
        headers={"Authorization": f"Bearer {hosted_env['key_evt_pub']}"},
        json=_rpc("tools/call", {"name": "create_ticket", "arguments": {}}),
    )
    assert r_gwkey.status_code == 401

    # 7. Introspection mode: active + scoped -> 200; inactive -> 401
    mock_oauth.register_opaque_token("opaque-good", active=True, scope="events/read")
    mock_oauth.register_opaque_token("opaque-revoked", active=False, scope="events/read")
    r_intro_ok = await client.post(
        "/api/mcp/acme/oauth-events",
        headers={"Authorization": "Bearer opaque-good"},
        json=_rpc("tools/call", {"name": "list_events", "arguments": {}}),
    )
    assert r_intro_ok.status_code == 200

    r_intro_bad = await client.post(
        "/api/mcp/acme/oauth-events",
        headers={"Authorization": "Bearer opaque-revoked"},
        json=_rpc("tools/call", {"name": "list_events", "arguments": {}}),
    )
    assert r_intro_bad.status_code == 401

    # 8. Unconfigured OAuth app (no jwks_url & no introspection_url) -> fails closed 403
    r_unconf = await client.post(
        "/api/mcp/acme/oauth-unconf",
        headers={"Authorization": "Bearer any-token"},
        json=_rpc("tools/call", {"name": "get_stock", "arguments": {}}),
    )
    assert r_unconf.status_code == 403


@pytest.mark.asyncio
async def test_cross_tenant_binding_idor_blocked(hosted_env):
    async with hosted_env["session"]() as db:
        admin_a = User(
            id="u-a-admin",
            email="admin@acme.test",
            name="Admin A",
            role="tenant_admin",
            role_type="tenant_admin",
            customer_id="cust-a",
            permissions=["studio:hub:manage", "admin:tenant_settings:configure"],
        )
        with pytest.raises(Exception) as exc_info:
            await hosted_mcp_service.create_server_tool_binding(
                db,
                admin_a,
                "srv-tkt-bearer",
                McpServerToolBindingCreateRequest(
                    target_type="TIER2_TOOL",
                    target_id="tool-b-secret",
                    required_scopes=[],
                ),
            )
        assert getattr(exc_info.value, "status_code", None) == 403
