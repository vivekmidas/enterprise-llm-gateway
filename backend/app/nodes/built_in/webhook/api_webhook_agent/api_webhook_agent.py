from fastapi import Request
from app.nodes.built_in.webhook.base.base_webhook_agent import BaseWebhookAgent


class WebhookAgent(BaseWebhookAgent):
    """
    Generic HTTP Webhook Trigger Agent (STORY-TRIGGER-CONTRACT-001).

    Gateway authentication (JWT or `gw_live_` API key, tenant ownership, and
    `allowed_workflow_ids`) is verified upstream by `dynamic_api_guard`.
    `validate_request` enforces that the caller supplied the token strictly via
    the `Authorization: Bearer <token>` header.
    """

    async def validate_request(self, request: Request, payload: str) -> bool:
        auth_header = (request.headers.get("Authorization") or "").strip()
        if not auth_header.lower().startswith("bearer "):
            return False
        token = auth_header[7:].strip()
        return bool(token)