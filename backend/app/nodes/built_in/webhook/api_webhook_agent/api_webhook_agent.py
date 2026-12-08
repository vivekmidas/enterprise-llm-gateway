import hmac
from fastapi import Request
from app.nodes.built_in.webhook.base.base_webhook_agent import BaseWebhookAgent


class WebhookAgent(BaseWebhookAgent):
    """
    Generic HTTP Webhook Trigger Agent (STORY-TRIGGER-CONTRACT-001).

    Layer 1 authentication (Gateway X-API-Key / JWT, tenant ownership, and
    allowed_workflow_ids) is enforced upstream by `dynamic_api_guard`.
    Layer 2 (`validate_request`) optionally verifies a dedicated non-conflicting
    header (`custom_header`) against `auth_token` using constant-time compare.
    """

    async def validate_request(self, request: Request, payload: str) -> bool:
        auth_mode = str(self.properties.get("auth_mode") or "gateway_only").strip().lower()
        expected_token = str(self.properties.get("auth_token") or "")

        # gateway_only relies solely on Layer 1 (dynamic_api_guard JWT / X-API-Key).
        if auth_mode == "gateway_only":
            return True

        if auth_mode == "custom_header":
            # Never allow checking Authorization here because Layer 1 reserves it for Gateway JWT / gw_live_ keys.
            header_name = str(self.properties.get("auth_header_name") or "X-Webhook-Secret").strip()
            if not header_name or header_name.lower() == "authorization":
                return False
            if not expected_token:
                return False

            provided_token = request.headers.get(header_name)
            if not provided_token:
                return False
            return hmac.compare_digest(provided_token.strip(), expected_token)

        # Unknown auth_mode fails closed so misconfiguration never bypasses auth.
        return False