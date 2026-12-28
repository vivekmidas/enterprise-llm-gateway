"""
Unit tests for #67 Tenant Admin Agent Bundle Export (secret scrubbing, OAuth2, RBAC, tenant isolation).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.studio.bundle_export_service import (
    build_bundle_dict,
    resolve_export_tenant_id,
)


def _user(role: str, customer_id: str = "tenant-a"):
    return SimpleNamespace(
        id="u-1",
        role=role,
        role_type=role,
        customer_id=customer_id,
    )


def test_rbac_and_cross_tenant_guards():
    # tenant_user blocked with 403
    with pytest.raises(HTTPException) as exc:
        resolve_export_tenant_id(_user("tenant_user", "tenant-a"), None)
    assert exc.value.status_code == 403

    # tenant_admin scoped to own tenant
    assert resolve_export_tenant_id(_user("tenant_admin", "tenant-a"), None) == "tenant-a"
    assert resolve_export_tenant_id(_user("tenant_admin", "tenant-a"), "tenant-a") == "tenant-a"

    # tenant_admin cross-tenant blocked with 403
    with pytest.raises(HTTPException) as exc:
        resolve_export_tenant_id(_user("tenant_admin", "tenant-a"), "tenant-b")
    assert exc.value.status_code == 403

    # system_admin can export explicit tenant
    assert resolve_export_tenant_id(_user("system_admin", "sys"), "tenant-b") == "tenant-b"


def test_bundle_scrubs_secrets_and_oauth_tokens():
    bundle = build_bundle_dict(
        customer_id="tenant-a",
        node_configs=[
            {
                "slug": "gmail_smtp",
                "name": "Gmail Smtp",
                "base_node_name": "email_notification",
                "category_id": "approvals",
                "system_properties": {
                    "smtp_host": "smtp.gmail.com",
                    "smtp_port": "587",
                    "smtp_password": "SUPER-SECRET-APP-PASSWORD",
                    "api_key": "sk-live-secret-123",
                },
                "default_properties": {},
            },
            {
                "slug": "gmail_oauth",
                "name": "Gmail OAuth",
                "base_node_name": "gmail_reader",
                "system_properties": {
                    "auth_type": "oauth2",
                    "provider": "google",
                    "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
                    "client_secret": "GOCSPX-TOP-SECRET",
                    "refresh_token": "1//0gREFRESH-TOKEN",
                    "access_token": "ya29.ACCESS-TOKEN",
                },
            },
        ],
        tools=[
            {
                "slug": "send_alert",
                "name": "Send Alert",
                "base_node_name": "email_notification",
                "node_config_slug": "gmail_smtp",
                "locked_inputs": {"webhook_api_key": "LOCKED-KEY-999"},
                "exposed_schema": {"type": "object"},
            }
        ],
        agents=[
            {
                "id": "agent-1",
                "name": "Gmail processing agent",
                "description": "Triage inbox",
                "agent_config": {"instructions": "Summarize inbox", "max_iterations": 5},
                "bound_tool_slugs": ["send_alert"],
            }
        ],
        workflows=[],
    )

    serialized = json.dumps(bundle)
    assert bundle["schema_version"] == "1.0"
    assert bundle["export_type"] == "tenant_agents_bundle"
    assert bundle["source_customer_id"] == "tenant-a"

    # ZERO raw secrets leaked anywhere in JSON
    for secret in (
        "SUPER-SECRET-APP-PASSWORD",
        "sk-live-secret-123",
        "GOCSPX-TOP-SECRET",
        "1//0gREFRESH-TOKEN",
        "ya29.ACCESS-TOKEN",
        "LOCKED-KEY-999",
    ):
        assert secret not in serialized

    # OAuth connector downgraded to reconnect-only metadata
    oauth_props = bundle["node_configs"][1]["system_properties"]
    assert oauth_props == {
        "auth_type": "oauth2",
        "provider": "google",
        "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
        "reconnect_required": True,
    }

    # SMTP host preserved while password became ${ENV_VAR} placeholder
    smtp_props = bundle["node_configs"][0]["system_properties"]
    assert smtp_props["smtp_host"] == "smtp.gmail.com"
    assert smtp_props["smtp_password"].startswith("${")
    assert smtp_props["smtp_password"].endswith("}")

    # Checklist records every redacted secret + OAuth connector
    req_types = {r["type"] for r in bundle["required_secrets"]}
    assert req_types == {"secret", "oauth2"}
    assert len(bundle["required_secrets"]) == 4


def test_import_copy_collision_helpers():
    from app.api.studio.bundle_export_service import next_unique_name, next_unique_slug

    slugs = {"gmail_smtp"}
    assert next_unique_slug("gmail_smtp", slugs) == "gmail_smtp_2"
    assert next_unique_slug("gmail_smtp", slugs) == "gmail_smtp_3"
    assert next_unique_slug("new_slug", slugs) == "new_slug"

    names = {"gmail processing agent"}
    assert next_unique_name("Gmail processing agent", names) == "Gmail processing agent (Copy)"
    assert next_unique_name("Gmail processing agent", names) == "Gmail processing agent (Copy 2)"
    assert next_unique_name("Fresh Agent", names) == "Fresh Agent"
