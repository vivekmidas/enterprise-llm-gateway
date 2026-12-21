import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.admin import oauth as oauth_mod
from app.core.types.common import NodeInput
from app.nodes.built_in.mails.mail_reader_tool import MailReaderTool
from app.nodes.properties import property_entries_to_dict


def _make_mail_tool() -> MailReaderTool:
    node = MailReaderTool(name="mail_reader_tool", description="Inbox reader", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


def test_csrf_state_nonce_is_opaque_one_time_and_provider_bound():
    nonce = oauth_mod.create_oauth_state(
        provider="google",
        customer_id="tenant-a",
        user_id="user-1",
        connection_name="Ops Gmail",
    )
    assert "secret" not in nonce and "|" not in nonce

    # Provider mismatch must fail and consume the nonce (prevent probing).
    with pytest.raises(HTTPException) as exc_mismatch:
        oauth_mod.consume_oauth_state(nonce, expected_provider="microsoft")
    assert exc_mismatch.value.status_code == 400

    # Valid consume works once; replay fails.
    nonce2 = oauth_mod.create_oauth_state(
        provider="google",
        customer_id="tenant-a",
        user_id="user-1",
        connection_name="Support Gmail",
    )
    record = oauth_mod.consume_oauth_state(nonce2, expected_provider="google")
    assert record["customer_id"] == "tenant-a"
    assert record["name"] == "Support Gmail"

    with pytest.raises(HTTPException) as exc_replay:
        oauth_mod.consume_oauth_state(nonce2, expected_provider="google")
    assert exc_replay.value.status_code == 400


def test_serialize_provider_never_exposes_client_secret():
    fake = SimpleNamespace(
        id="prov-1",
        name="google",
        label="Google / Gmail",
        description="desc",
        icon="mail",
        callback_url="http://localhost:8000/api/admin/oauth/callback/google",
        auth_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        default_scopes="gmail.readonly",
        client_id="google-client-id",
        client_secret="super-secret-value",
        is_enabled=True,
    )
    serialized = oauth_mod._serialize_provider(fake)
    assert serialized["has_client_secret"] is True
    assert "client_secret" not in serialized
    assert "super-secret-value" not in json.dumps(serialized)


def test_default_mail_oauth_presets_cover_google_microsoft_yahoo_imap():
    names = {p["name"] for p in oauth_mod.DEFAULT_MAIL_OAUTH_PROVIDERS}
    assert {"google", "microsoft", "yahoo", "imap"} == names


@pytest.mark.asyncio
async def test_mail_reader_resolves_credential_id_and_blocks_cross_tenant():
    tool = _make_mail_tool()

    # Cross-tenant denied with 403
    with patch(
        "app.api.admin.oauth.resolve_oauth_credential",
        new=AsyncMock(side_effect=PermissionError("OAuth credential belongs to another tenant.")),
    ):
        denied = await tool.execute(
            NodeInput(
                trace_id="t-oauth-deny",
                data="{}",
                config={"provider": "outlook_graph", "credential_id": "cred-other-tenant"},
                context={"customer_id": "tenant-a"},
                metadata={},
            )
        )
    assert denied.status == "failure" and denied.error_code == 403

    # Authorized tenant resolves token and calls Graph API
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"value": []}
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client

    with (
        patch(
            "app.api.admin.oauth.resolve_oauth_credential",
            new=AsyncMock(
                return_value={
                    "credential_id": "cred-tenant-a",
                    "provider_name": "microsoft",
                    "client_id": "ms-cid",
                    "client_secret": "ms-secret",
                    "access_token": "resolved-ms-token",
                    "refresh_token": "ms-rt",
                }
            ),
        ),
        patch("app.nodes.built_in.mails.mail_reader_tool.mail_reader_tool.httpx.AsyncClient", return_value=mock_cm),
    ):
        ok = await tool.execute(
            NodeInput(
                trace_id="t-oauth-ok",
                data="{}",
                config={"provider": "outlook_graph", "credential_id": "cred-tenant-a"},
                context={"customer_id": "tenant-a"},
                metadata={},
            )
        )
    assert ok.status == "success"
    assert mock_client.get.call_args.kwargs["headers"]["Authorization"] == "Bearer resolved-ms-token"
