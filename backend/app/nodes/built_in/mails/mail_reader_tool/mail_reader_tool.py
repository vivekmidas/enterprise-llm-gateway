import asyncio
import email
import imaplib
import json
from email.header import decode_header
from email.message import Message
from typing import Any, Dict, List, Optional

import httpx

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode
from app.nodes.built_in.mails.gmail.gmail_client import GmailClient

VALID_PROVIDERS = {"google", "gmail_oauth", "microsoft", "outlook_graph", "yahoo", "imap", "mock"}
_PROVIDER_ALIASES = {
    "google": "gmail_oauth",
    "microsoft": "outlook_graph",
    "yahoo": "imap",
}
HARD_MAX_MESSAGES = 50
MAX_BODY_CHARS = 16000
HTTP_TIMEOUT_SECONDS = 15.0

_MOCK_MESSAGES: List[Dict[str, Any]] = [
    {
        "id": "mock-msg-1",
        "from": "alerts@supplier.example",
        "to": "ops@gateway.com",
        "subject": "Low stock warning: SKU-900",
        "date": "2026-12-22T01:30:00Z",
        "snippet": "SKU-900 dropped below reorder threshold (12 remaining).",
        "body_text": "SKU-900 dropped below reorder threshold (12 remaining). Please reorder 50 units.",
        "is_read": False,
    },
    {
        "id": "mock-msg-2",
        "from": "billing@acme.example",
        "to": "support@gateway.com",
        "subject": "Invoice export returns 500",
        "date": "2026-12-22T01:45:00Z",
        "snippet": "Monthly PDF invoice export failed on workspace acme-corp.",
        "body_text": "Monthly PDF invoice export failed on workspace acme-corp with HTTP 500.",
        "is_read": False,
    },
    {
        "id": "mock-msg-3",
        "from": "newsletter@vendor.example",
        "to": "ops@gateway.com",
        "subject": "Weekly product digest",
        "date": "2026-12-21T09:00:00Z",
        "snippet": "Highlights from this week's release.",
        "body_text": "Highlights from this week's release.",
        "is_read": True,
    },
]


def _decode_mime_header(raw_value: Optional[str]) -> str:
    if not raw_value:
        return ""
    parts = []
    for chunk, charset in decode_header(raw_value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts)


def _extract_plain_text(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp.lower():
                payload = part.get_payload(decode=True) or b""
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")[:MAX_BODY_CHARS]
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")[:MAX_BODY_CHARS]


def _matches_filters(
    msg: Dict[str, Any],
    *,
    unread_only: bool,
    from_filter: str,
    subject_contains: str,
) -> bool:
    if unread_only and msg.get("is_read"):
        return False
    if from_filter and from_filter.lower() not in str(msg.get("from") or "").lower():
        return False
    if subject_contains and subject_contains.lower() not in str(msg.get("subject") or "").lower():
        return False
    return True


def _fetch_imap_sync(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    folder: str,
    unread_only: bool,
    max_messages: int,
    mark_as_read: bool,
) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    with imaplib.IMAP4_SSL(host, port) as client:
        client.login(username, password)
        client.select(folder, readonly=not mark_as_read)
        criteria = "UNSEEN" if unread_only else "ALL"
        status, data = client.search(None, criteria)
        if status != "OK" or not data or not data[0]:
            return []
        msg_ids = data[0].split()[-max_messages:]
        for mid in reversed(msg_ids):
            f_status, f_data = client.fetch(mid, "(RFC822)")
            if f_status != "OK" or not f_data or not isinstance(f_data[0], tuple):
                continue
            parsed = email.message_from_bytes(f_data[0][1])
            body_text = _extract_plain_text(parsed)
            messages.append(
                {
                    "id": mid.decode("ascii", errors="ignore"),
                    "from": _decode_mime_header(parsed.get("From")),
                    "to": _decode_mime_header(parsed.get("To")),
                    "subject": _decode_mime_header(parsed.get("Subject")),
                    "date": str(parsed.get("Date") or ""),
                    "snippet": body_text[:200],
                    "body_text": body_text,
                    "is_read": not unread_only,
                }
            )
            if mark_as_read:
                client.store(mid, "+FLAGS", "\\Seen")
    return messages


def _fetch_gmail_sync(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    unread_only: bool,
    from_filter: str,
    subject_contains: str,
    max_messages: int,
    mark_as_read: bool,
) -> List[Dict[str, Any]]:
    gm = GmailClient(client_id=client_id, client_secret=client_secret, refresh_token=refresh_token)
    service = gm.service()
    query_parts: List[str] = []
    if unread_only:
        query_parts.append("is:unread")
    if from_filter:
        query_parts.append(f"from:{from_filter}")
    if subject_contains:
        query_parts.append(f"subject:{subject_contains}")
    resp = service.users().messages().list(
        userId="me",
        q=" ".join(query_parts),
        maxResults=max_messages,
    ).execute()
    results: List[Dict[str, Any]] = []
    for item in resp.get("messages", [])[:max_messages]:
        detail = service.users().messages().get(userId="me", id=item["id"], format="full").execute()
        headers = {h["name"].lower(): h["value"] for h in detail.get("payload", {}).get("headers", [])}
        labels = detail.get("labelIds", [])
        snippet = str(detail.get("snippet") or "")
        results.append(
            {
                "id": item["id"],
                "from": headers.get("from", ""),
                "to": headers.get("to", ""),
                "subject": headers.get("subject", ""),
                "date": headers.get("date", ""),
                "snippet": snippet,
                "body_text": snippet[:MAX_BODY_CHARS],
                "is_read": "UNREAD" not in labels,
            }
        )
        if mark_as_read and "UNREAD" in labels:
            service.users().messages().modify(
                userId="me",
                id=item["id"],
                body={"removeLabelIds": ["UNREAD"]},
            ).execute()
    return results


class MailReaderTool(BaseNode):
    """Unified mailbox reader tool (Gmail OAuth, IMAP/Yahoo/Outlook, Outlook Graph, mock)."""

    async def init(self) -> None:
        await super().init()

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        cfg = inp.config or {}
        provider = str(cfg.get("provider") or "mock").strip().lower()
        if provider not in VALID_PROVIDERS:
            return self._fail(inp, f"Invalid mail provider: {provider!r}.", 400, "invalid_provider")
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        cfg = inp.config or {}
        payload = self._parse_payload(inp.data)

        raw_provider = str(payload.get("provider") or cfg.get("provider") or "mock").strip().lower()
        if raw_provider not in VALID_PROVIDERS:
            return self._fail(inp, f"Invalid mail provider: {raw_provider!r}.", 400, "invalid_provider")
        provider = _PROVIDER_ALIASES.get(raw_provider, raw_provider)

        folder = str(payload.get("folder") or cfg.get("folder") or "INBOX").strip()
        unread_only = bool(payload.get("unread_only", cfg.get("unread_only", True)))
        from_filter = str(payload.get("from_filter") or "").strip()
        subject_contains = str(payload.get("subject_contains") or "").strip()
        max_messages = min(max(1, int(payload.get("max_messages") or cfg.get("max_messages") or 10)), HARD_MAX_MESSAGES)
        mark_as_read = bool(payload.get("mark_as_read", cfg.get("mark_as_read", False)))

        # Optional: resolve tenant-scoped OAuth credential linked to system-level OAuthProviderDB.
        credential_id = str(payload.get("credential_id") or cfg.get("credential_id") or "").strip()
        resolved_cred: Dict[str, Any] = {}
        if credential_id:
            from app.api.admin.oauth import resolve_oauth_credential
            customer_id = (
                (inp.context or {}).get("customer_id")
                or (inp.metadata or {}).get("customer_id")
                or cfg.get("customer_id")
            )
            try:
                resolved_cred = await resolve_oauth_credential(credential_id, customer_id)
            except PermissionError as exc:
                return self._fail(inp, str(exc), 403, "credential_tenant_mismatch")
            except LookupError as exc:
                return self._fail(inp, str(exc), 404, "credential_not_found")

        try:
            if provider == "mock":
                source_msgs = payload.get("mock_messages") if isinstance(payload.get("mock_messages"), list) else _MOCK_MESSAGES
                messages = [
                    dict(m)
                    for m in source_msgs
                    if isinstance(m, dict)
                    and _matches_filters(m, unread_only=unread_only, from_filter=from_filter, subject_contains=subject_contains)
                ][:max_messages]
            elif provider == "imap":
                default_host = "imap.mail.yahoo.com" if raw_provider == "yahoo" else ""
                imap_host = str(cfg.get("imap_host") or default_host).strip()
                imap_user = str(cfg.get("imap_username") or "").strip()
                imap_pass = str(cfg.get("imap_password") or "").strip()
                if not imap_host or not imap_user or not imap_pass:
                    return self._fail(inp, "IMAP requires 'imap_host', 'imap_username', and 'imap_password'.", 400, "missing_imap_config")
                fetched = await asyncio.to_thread(
                    _fetch_imap_sync,
                    host=imap_host,
                    port=int(cfg.get("imap_port") or 993),
                    username=imap_user,
                    password=imap_pass,
                    folder=folder,
                    unread_only=unread_only,
                    max_messages=max_messages,
                    mark_as_read=mark_as_read,
                )
                messages = [
                    m for m in fetched
                    if _matches_filters(m, unread_only=False, from_filter=from_filter, subject_contains=subject_contains)
                ]
            elif provider == "gmail_oauth":
                client_id = str(resolved_cred.get("client_id") or cfg.get("gmail_client_id") or "").strip()
                client_secret = str(resolved_cred.get("client_secret") or cfg.get("gmail_client_secret") or "").strip()
                refresh_token = str(resolved_cred.get("refresh_token") or cfg.get("gmail_refresh_token") or "").strip()
                if not client_id or not client_secret or not refresh_token:
                    return self._fail(
                        inp,
                        "gmail_oauth requires 'credential_id' or ('gmail_client_id', 'gmail_client_secret', 'gmail_refresh_token').",
                        400,
                        "missing_gmail_config",
                    )
                messages = await asyncio.to_thread(
                    _fetch_gmail_sync,
                    client_id=client_id,
                    client_secret=client_secret,
                    refresh_token=refresh_token,
                    unread_only=unread_only,
                    from_filter=from_filter,
                    subject_contains=subject_contains,
                    max_messages=max_messages,
                    mark_as_read=mark_as_read,
                )
            else:  # outlook_graph
                token = str(resolved_cred.get("access_token") or cfg.get("outlook_access_token") or "").strip()
                if not token:
                    return self._fail(inp, "outlook_graph requires 'credential_id' or 'outlook_access_token'.", 400, "missing_outlook_config")
                params: Dict[str, Any] = {
                    "$top": max_messages,
                    "$select": "id,subject,from,toRecipients,receivedDateTime,bodyPreview,isRead",
                }
                if unread_only:
                    params["$filter"] = "isRead eq false"
                async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    resp = await client.get(
                        "https://graph.microsoft.com/v1.0/me/messages",
                        headers={"Authorization": f"Bearer {token}"},
                        params=params,
                    )
                if resp.status_code >= 400:
                    return self._fail(inp, f"Outlook Graph returned HTTP {resp.status_code}.", 502, "outlook_http_error")
                raw_items = resp.json().get("value", [])
                messages = []
                for item in raw_items:
                    sender = (item.get("from") or {}).get("emailAddress", {}).get("address", "")
                    to_list = [
                        r.get("emailAddress", {}).get("address", "")
                        for r in item.get("toRecipients", [])
                    ]
                    preview = str(item.get("bodyPreview") or "")
                    entry = {
                        "id": str(item.get("id") or ""),
                        "from": sender,
                        "to": ", ".join(filter(None, to_list)),
                        "subject": str(item.get("subject") or ""),
                        "date": str(item.get("receivedDateTime") or ""),
                        "snippet": preview[:200],
                        "body_text": preview[:MAX_BODY_CHARS],
                        "is_read": bool(item.get("isRead", False)),
                    }
                    if _matches_filters(entry, unread_only=False, from_filter=from_filter, subject_contains=subject_contains):
                        messages.append(entry)
        except Exception as exc:
            self.logger.error("mail_reader_failed", provider=provider, error=str(exc), trace_id=inp.trace_id)
            return self._fail(inp, f"Mail reader ({provider}) failed: {exc}", 502, "mail_provider_error")

        out_payload = {
            "provider": raw_provider,
            "folder": folder,
            "count": len(messages),
            "messages": messages,
        }
        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(out_payload),
            status="success",
            metadata={"provider": provider, "count": len(messages)},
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
