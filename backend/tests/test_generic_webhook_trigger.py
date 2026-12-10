"""
Unit tests for STORY-TRIGGER-CONTRACT-001:
Generic Trigger Payload Contracts & API Webhook Metadata.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.api.webhooks.run import _resolve_allowed_methods
from app.core.types.common import NodeInput
from app.nodes.built_in.webhook.api_webhook_agent.api_webhook_agent import WebhookAgent
from app.nodes.contracts import build_node_output_contract, validate_contract
from app.utils.request_utils import extract_request_info
from app.workflows.store import is_trigger_node


def _make_request(
    method: str = "POST",
    path: str = "/webhooks/run/orders",
    query_string: str = "",
    headers: dict | None = None,
    client: tuple[str, int] = ("10.0.0.42", 54321),
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query_string.encode("utf-8"),
        "headers": raw_headers,
        "client": client,
        "server": ("gateway.local", 443),
    }
    return Request(scope)


def test_api_webhook_manifest_defines_generic_properties_and_request_metadata():
    manifest_path = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "nodes"
        / "built_in"
        / "webhook"
        / "api_webhook_agent"
        / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text())

    assert manifest["node_type"] == "TRIGGER"
    assert manifest["input_contract"] == {}

    prop_keys = [entry["key"] for entry in manifest["user_properties"]]
    assert prop_keys == ["allowed_methods"]

    method_entry = manifest["user_properties"][0]
    assert method_entry["options"] == ["POST", "PUT", "PATCH", "GET"]
    assert method_entry["default"] == ["POST"]
    assert method_entry["multiple"] is True

    req_props = manifest["output_contract"]["properties"]["request"]["properties"]
    for expected_key in (
        "client_ip",
        "forwarded_ip",
        "method",
        "url",
        "webhook_path",
        "query_params",
        "request_id",
        "received_at",
        "auth_scheme",
        "auth_verified",
    ):
        assert expected_key in req_props


@pytest.mark.asyncio
async def test_webhook_requires_bearer_authorization_header():
    agent = WebhookAgent()

    # Accepts Authorization: Bearer <token> (JWT or gw_live_ API key)
    req_jwt = _make_request(headers={"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"})
    req_apikey = _make_request(headers={"Authorization": "Bearer gw_live_123456"})
    assert await agent.validate_request(req_jwt, "{}") is True
    assert await agent.validate_request(req_apikey, "{}") is True

    # Rejects missing header, empty bearer, Basic auth, or X-API-Key without Bearer
    assert await agent.validate_request(_make_request(headers={}), "{}") is False
    assert await agent.validate_request(_make_request(headers={"Authorization": "Bearer   "}), "{}") is False
    assert await agent.validate_request(_make_request(headers={"Authorization": "Basic dXNlcjpwYXNz"}), "{}") is False
    assert await agent.validate_request(_make_request(headers={"X-API-Key": "gw_live_123456"}), "{}") is False


@pytest.mark.asyncio
async def test_webhook_execute_emits_flat_payload_and_sanitized_request_without_tokens():
    req = _make_request(
        method="POST",
        path="/webhooks/run/orders",
        query_string="env=prod&api_key=leak-me&token=secret123",
        headers={
            "Authorization": "Bearer gw_live_secret_gateway_key",
            "X-Forwarded-For": "203.0.113.9, 10.0.0.1",
            "X-Request-Id": "req-abc-123",
        },
        client=("10.0.0.42", 54321),
    )
    req_info = extract_request_info(
        req,
        body=b'{"order_id": 42, "url": "https://caller.example/item/42"}',
        source="webhook",
        trace_id="trace-1",
        extra={
            "webhook_path": "orders",
            "auth_verified": True,
        },
    )

    agent = WebhookAgent()
    inp = NodeInput(
        trace_id="trace-1",
        data=json.dumps({"order_id": 42, "url": "https://caller.example/item/42"}),
        context={"request": req_info},
    )

    out = await agent.execute(inp)
    assert out.status == "success"
    parsed = json.loads(out.data)

    # Caller payload stays flat at top level and does not collide with request.url
    assert parsed["order_id"] == 42
    assert parsed["url"] == "https://caller.example/item/42"

    # Sanitized HTTP metadata sits cleanly under request.*
    meta = parsed["request"]
    assert meta["client_ip"] == "10.0.0.42"
    assert meta["forwarded_ip"] == "203.0.113.9"
    assert meta["method"] == "POST"
    assert meta["webhook_path"] == "orders"
    assert meta["request_id"] == "req-abc-123"
    assert meta["auth_scheme"] == "api_key"
    assert meta["auth_verified"] is True
    assert meta["query_params"] == {"env": "prod", "api_key": "***", "token": "***"}
    assert "leak-me" not in meta["url"]
    assert "secret123" not in meta["url"]

    # Zero secret tokens anywhere in serialized output
    assert "gw_live_secret_gateway_key" not in out.data


def test_allowed_methods_resolution():
    assert _resolve_allowed_methods({}) == ["POST"]
    assert _resolve_allowed_methods({"allowed_methods": ["get", "post"]}) == ["GET", "POST"]
    assert _resolve_allowed_methods({"allowed_methods": "put, patch"}) == ["PUT", "PATCH"]


def test_trigger_only_gate_and_output_contract_merge():
    trigger_catalog = SimpleNamespace(node_type="TRIGGER")
    normal_catalog = SimpleNamespace(node_type="NODE")
    assert is_trigger_node(catalog_node=trigger_catalog) is True
    assert is_trigger_node(catalog_node=normal_catalog) is False
    assert is_trigger_node(node_data={"node_type": "TRIGGER"}) is True
    assert is_trigger_node(node_data={"node_type": "NODE"}) is False

    base_manifest_out = {
        "type": "object",
        "properties": {
            "request": {
                "type": "object",
                "properties": {
                    "client_ip": {"type": "string"},
                    "auth_verified": {"type": "boolean"},
                },
            }
        },
    }
    saved_custom_out = {
        "version": "1.0",
        "rules": [
            {"field_name": "order_id", "field_type": "integer", "required": True, "stateable": True},
        ],
    }

    # For TRIGGER nodes, custom fields merge alongside baseline request.* metadata.
    merged_trigger = build_node_output_contract(
        base_output_contract=base_manifest_out,
        saved_output_contract=saved_custom_out,
        preserve_saved_custom_rules=True,
    )
    trigger_names = {r["field_name"] for r in merged_trigger["rules"]}
    assert {"request", "request.client_ip", "request.auth_verified", "order_id"}.issubset(trigger_names)

    # For non-trigger NODEs, custom rules are ignored (manifest SOT stays locked).
    merged_node = build_node_output_contract(
        base_output_contract=base_manifest_out,
        saved_output_contract=saved_custom_out,
        preserve_saved_custom_rules=False,
    )
    node_names = {r["field_name"] for r in merged_node["rules"]}
    assert "order_id" not in node_names
    assert "request.client_ip" in node_names


def test_strict_schema_rejects_unknown_top_level_fields():
    strict_contract = {
        "version": "1.0",
        "additional_fields": False,
        "rules": [
            {"field_name": "order_id", "field_type": "integer", "required": True},
        ],
    }
    permissive_contract = {
        "version": "1.0",
        "additional_fields": True,
        "rules": [
            {"field_name": "order_id", "field_type": "integer", "required": True},
        ],
    }
    inp = NodeInput(trace_id="t1", data=json.dumps({"order_id": 7, "extra": "unexpected"}))

    strict_errors = validate_contract(strict_contract, inp, node_name="api_webhook_agent")
    assert any("unsupported field(s): extra" in err for err in strict_errors)

    permissive_errors = validate_contract(permissive_contract, inp, node_name="api_webhook_agent")
    assert permissive_errors == []
