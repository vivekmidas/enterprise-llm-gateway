import html
import json
import secrets
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import httpx
import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from app.api.auth.dependencies import dynamic_api_guard, get_current_user
from app.core.database import AsyncSessionLocal
from app.core.types.users import User
from app.models.db_models import CredentialDB, OAuthProviderDB

router = APIRouter(prefix="/admin/oauth", tags=["Authentication"])
logger = structlog.get_logger(__name__)

STATE_TTL_SECONDS = 600  # 10 minutes
# Process-local fallback store for one-time CSRF OAuth state nonces.
_OAUTH_STATE_STORE: Dict[str, Dict[str, Any]] = {}

# Standard presets seeded by scripts or referenced by System Admins.
DEFAULT_MAIL_OAUTH_PROVIDERS: List[Dict[str, Any]] = [
    {
        "name": "google",
        "label": "Google / Gmail",
        "description": "OAuth2 provider for reading Gmail mailboxes.",
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "default_scopes": "https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/gmail.modify",
        "callback_url": "http://localhost:8000/api/admin/oauth/callback/google",
        "icon": "mail",
    },
    {
        "name": "microsoft",
        "label": "Microsoft / Outlook",
        "description": "OAuth2 provider for reading Outlook/Microsoft 365 via Graph API.",
        "auth_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "default_scopes": "offline_access https://graph.microsoft.com/Mail.Read",
        "callback_url": "http://localhost:8000/api/admin/oauth/callback/microsoft",
        "icon": "mail",
    },
    {
        "name": "yahoo",
        "label": "Yahoo Mail",
        "description": "OAuth2 provider for Yahoo Mail access.",
        "auth_url": "https://api.login.yahoo.com/oauth2/request_auth",
        "token_url": "https://api.login.yahoo.com/oauth2/get_token",
        "default_scopes": "mail-r",
        "callback_url": "http://localhost:8000/api/admin/oauth/callback/yahoo",
        "icon": "mail",
    },
    {
        "name": "imap",
        "label": "IMAP (App Password)",
        "description": "Generic IMAP mailbox provider (Yahoo, Gmail App Password, Outlook, Zoho, Fastmail).",
        "auth_url": "",
        "token_url": "",
        "default_scopes": "",
        "callback_url": "",
        "icon": "mail",
    },
]


def _purge_expired_states(now: float) -> None:
    expired = [k for k, v in _OAUTH_STATE_STORE.items() if v.get("expires_at", 0) <= now]
    for key in expired:
        _OAUTH_STATE_STORE.pop(key, None)


def create_oauth_state(
    *,
    provider: str,
    customer_id: Optional[str],
    user_id: Optional[str],
    connection_name: str,
) -> str:
    """Issue a one-time opaque CSRF state nonce (never embeds client_secret)."""
    now = time.time()
    _purge_expired_states(now)
    nonce = secrets.token_urlsafe(32)
    _OAUTH_STATE_STORE[nonce] = {
        "provider": provider,
        "customer_id": customer_id,
        "user_id": user_id,
        "name": connection_name,
        "expires_at": now + STATE_TTL_SECONDS,
    }
    return nonce


def consume_oauth_state(nonce: str, *, expected_provider: str) -> Dict[str, Any]:
    """Validate and atomically consume an OAuth CSRF state nonce."""
    now = time.time()
    _purge_expired_states(now)
    record = _OAUTH_STATE_STORE.pop(nonce, None)
    if not record:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state.")
    if record.get("provider") != expected_provider:
        raise HTTPException(status_code=400, detail="OAuth state provider mismatch.")
    return record


def _serialize_provider(p: OAuthProviderDB) -> Dict[str, Any]:
    return {
        "id": p.id,
        "name": p.name,
        "label": p.label,
        "description": p.description,
        "icon": p.icon,
        "callback_url": p.callback_url,
        "auth_url": p.auth_url,
        "token_url": p.token_url,
        "default_scopes": p.default_scopes,
        "client_id": p.client_id,
        "has_client_secret": bool(p.client_secret),
        "is_enabled": bool(p.is_enabled) if p.is_enabled is not None else True,
    }


def _require_system_admin(current_user: User) -> None:
    if (current_user.role or "").lower() != "system_admin":
        raise HTTPException(status_code=403, detail="Only system_admin can manage OAuth providers.")


async def resolve_oauth_credential(
    credential_id: str,
    customer_id: Optional[str],
) -> Dict[str, Any]:
    """
    Resolve a tenant-scoped CredentialDB row joined with its system OAuthProviderDB app config.
    Raises PermissionError on cross-tenant access and LookupError when missing.
    """
    async with AsyncSessionLocal() as session:
        cred = (
            await session.execute(select(CredentialDB).where(CredentialDB.id == credential_id))
        ).scalar_one_or_none()
        if not cred:
            raise LookupError(f"OAuth credential {credential_id!r} not found.")
        if customer_id and cred.customer_id and cred.customer_id != customer_id:
            raise PermissionError("OAuth credential belongs to another tenant.")

        provider_name = cred.provider_name or (cred.type or "").replace("_oauth2", "")
        provider = (
            await session.execute(select(OAuthProviderDB).where(OAuthProviderDB.name == provider_name))
        ).scalar_one_or_none()
        if not provider or not provider.is_enabled:
            raise LookupError(f"OAuth provider {provider_name!r} is missing or disabled.")

        auth_data = cred.auth_data if isinstance(cred.auth_data, dict) else {}
        return {
            "credential_id": cred.id,
            "provider_name": provider.name,
            "client_id": provider.client_id or "",
            "client_secret": provider.client_secret or "",
            "token_url": provider.token_url or "",
            "access_token": auth_data.get("access_token") or "",
            "refresh_token": auth_data.get("refresh_token") or "",
        }


@router.get("/providers", response_model=List[Dict[str, Any]], dependencies=[Depends(dynamic_api_guard)])
async def list_providers():
    """Lists all configured OAuth providers (client_secret is never returned)."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(OAuthProviderDB))
        providers = result.scalars().all()
        return [_serialize_provider(p) for p in providers]


@router.post("/providers", dependencies=[Depends(dynamic_api_guard)])
async def create_provider(
    data: Dict[str, Any] = Body(...),
    current_user: User = Depends(get_current_user),
):
    """Creates a system-level OAuth provider configuration (system_admin only)."""
    _require_system_admin(current_user)
    name = str(data.get("name") or "").strip().lower()
    if not name:
        raise HTTPException(status_code=400, detail="'name' is required.")

    async with AsyncSessionLocal() as session:
        existing = (
            await session.execute(select(OAuthProviderDB).where(OAuthProviderDB.name == name))
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(status_code=409, detail=f"OAuth provider {name!r} already exists.")
        provider = OAuthProviderDB(
            name=name,
            label=str(data.get("label") or name.title()),
            description=data.get("description"),
            auth_url=data.get("auth_url"),
            token_url=data.get("token_url"),
            default_scopes=data.get("default_scopes"),
            callback_url=data.get("callback_url"),
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            is_enabled=bool(data.get("is_enabled", True)),
            icon=data.get("icon"),
        )
        session.add(provider)
        await session.commit()
        return {"status": "success", "id": provider.id, "provider": _serialize_provider(provider)}


@router.put("/providers/{provider_name}", dependencies=[Depends(dynamic_api_guard)])
async def update_provider(
    provider_name: str,
    data: Dict[str, Any] = Body(...),
    current_user: User = Depends(get_current_user),
):
    """Updates a system-level OAuth provider configuration (system_admin only)."""
    _require_system_admin(current_user)
    async with AsyncSessionLocal() as session:
        provider = (
            await session.execute(select(OAuthProviderDB).where(OAuthProviderDB.name == provider_name.lower()))
        ).scalar_one_or_none()
        if not provider:
            raise HTTPException(status_code=404, detail=f"OAuth provider {provider_name!r} not found.")
        for field in (
            "label",
            "description",
            "auth_url",
            "token_url",
            "default_scopes",
            "callback_url",
            "client_id",
            "client_secret",
            "is_enabled",
            "icon",
        ):
            if field in data:
                # Preserve existing secret if UI sends empty/masked placeholder.
                if field == "client_secret" and (not data[field] or data[field] == "••••••••"):
                    continue
                setattr(provider, field, data[field])
        await session.commit()
        return {"status": "success", "provider": _serialize_provider(provider)}


@router.get("/connect/{provider}", dependencies=[Depends(dynamic_api_guard)])
async def connect_provider(
    provider: str,
    name: str = Query("New Connection"),
    current_user: User = Depends(get_current_user),
):
    """Initiates OAuth consent flow using system-level OAuthProviderDB credentials."""
    prov_key = provider.strip().lower()
    async with AsyncSessionLocal() as session:
        provider_config = (
            await session.execute(select(OAuthProviderDB).where(OAuthProviderDB.name == prov_key))
        ).scalar_one_or_none()

    if not provider_config or not provider_config.is_enabled:
        raise HTTPException(status_code=400, detail="Unsupported or disabled OAuth provider.")
    if not provider_config.client_id or not provider_config.client_secret:
        raise HTTPException(
            status_code=400,
            detail=f"OAuth provider '{prov_key}' is missing system client_id/client_secret.",
        )

    state_nonce = create_oauth_state(
        provider=prov_key,
        customer_id=getattr(current_user, "customer_id", None),
        user_id=getattr(current_user, "id", None),
        connection_name=name.strip() or f"{prov_key} connection",
    )
    params = {
        "response_type": "code",
        "client_id": provider_config.client_id,
        "redirect_uri": provider_config.callback_url or "",
        "scope": provider_config.default_scopes or "",
        "access_type": "offline",
        "prompt": "consent",
        "state": state_nonce,
    }
    return RedirectResponse(f"{provider_config.auth_url}?{urlencode(params)}")


@router.get("/callback/{provider}")
async def auth_callback(provider: str, code: str, state: str):
    """Handles OAuth callback, validates one-time CSRF state, exchanges code, stores tenant credential."""
    prov_key = provider.strip().lower()
    state_data = consume_oauth_state(state, expected_provider=prov_key)
    connection_name = state_data["name"]
    customer_id = state_data.get("customer_id")

    async with AsyncSessionLocal() as session:
        provider_config = (
            await session.execute(select(OAuthProviderDB).where(OAuthProviderDB.name == prov_key))
        ).scalar_one_or_none()

    if not provider_config or not provider_config.is_enabled:
        raise HTTPException(status_code=400, detail="Unsupported or disabled OAuth provider.")

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.post(
                provider_config.token_url,
                data={
                    "code": code,
                    "client_id": provider_config.client_id,
                    "client_secret": provider_config.client_secret,
                    "redirect_uri": provider_config.callback_url,
                    "grant_type": "authorization_code",
                },
            )
            resp.raise_for_status()
            token_data = resp.json()
        except httpx.HTTPStatusError as exc:
            logger.error("oauth_token_exchange_failed", provider=prov_key, error=str(exc))
            raise HTTPException(status_code=exc.response.status_code, detail="Failed to exchange OAuth token.")
        except Exception as exc:
            logger.error("oauth_callback_error", provider=prov_key, error=str(exc))
            raise HTTPException(status_code=500, detail="OAuth authentication failed.")

    async with AsyncSessionLocal() as session:
        credential = CredentialDB(
            name=connection_name,
            type=f"{prov_key}_oauth2",
            provider_name=prov_key,
            customer_id=customer_id,
            config={"provider": prov_key, "scopes": provider_config.default_scopes},
            auth_data=token_data,
        )
        session.add(credential)
        await session.commit()
        await session.refresh(credential)

    query = urlencode({"credentialId": str(credential.id), "credentialName": connection_name})
    return RedirectResponse(url=f"/api/admin/oauth/callback/success?{query}", status_code=302)


@router.get("/callback/success", response_class=HTMLResponse)
async def auth_callback_success(credentialId: str, credentialName: str):
    """Renders an XSS-safe success popup closing page."""
    safe_id_js = json.dumps(credentialId)
    safe_name_js = json.dumps(credentialName)
    safe_name_html = html.escape(credentialName)
    return HTMLResponse(
        f"""
        <html>
            <head><title>Authentication Success</title></head>
            <body style="font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; flex-direction: column; color: #374151;">
                <p>Connected <strong>{safe_name_html}</strong> successfully. You can close this window.</p>
                <script>
                    if (window.opener) {{
                        window.opener.postMessage({{ type: 'CREDENTIAL_CREATED', credentialId: {safe_id_js}, credentialName: {safe_name_js} }}, window.location.origin);
                    }}
                    window.close();
                </script>
            </body>
        </html>
        """
    )


@router.get("/credentials", response_model=List[Dict[str, Any]], dependencies=[Depends(dynamic_api_guard)])
async def list_credentials(
    type: Optional[str] = None,
    provider_name: Optional[str] = None,
    current_user: User = Depends(get_current_user),
):
    """Lists OAuth credentials scoped to the current tenant (system_admin sees all)."""
    async with AsyncSessionLocal() as session:
        query = select(CredentialDB)
        if type:
            query = query.where(CredentialDB.type == type)
        if provider_name:
            query = query.where(CredentialDB.provider_name == provider_name.lower())
        if (current_user.role or "").lower() != "system_admin":
            query = query.where(CredentialDB.customer_id == current_user.customer_id)
        result = await session.execute(query)
        credentials = result.scalars().all()
        return [
            {
                "id": str(cred.id),
                "name": cred.name,
                "type": cred.type,
                "provider_name": cred.provider_name,
                "customer_id": cred.customer_id,
            }
            for cred in credentials
        ]


@router.delete("/credentials/{credential_id}", dependencies=[Depends(dynamic_api_guard)])
async def delete_credential(
    credential_id: str,
    current_user: User = Depends(get_current_user),
):
    """Deletes a tenant-scoped OAuth credential."""
    async with AsyncSessionLocal() as session:
        cred = (
            await session.execute(select(CredentialDB).where(CredentialDB.id == credential_id))
        ).scalar_one_or_none()
        if not cred:
            raise HTTPException(status_code=404, detail="Credential not found.")
        if (current_user.role or "").lower() != "system_admin" and cred.customer_id != current_user.customer_id:
            raise HTTPException(status_code=403, detail="Cannot delete another tenant's credential.")
        await session.delete(cred)
        await session.commit()
        return {"status": "deleted", "id": credential_id}
